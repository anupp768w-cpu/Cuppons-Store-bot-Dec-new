"""Binance auto-verification with a READ-ONLY API key (no payment gateway).

1) Binance Pay: customers send USDT to YOUR Binance Pay ID and submit the Order ID; we read /sapi/v1/pay/transactions.
2) On-chain (v50): customers send to YOUR Binance deposit address (/sapi/v1/capital/deposit/address) and submit the TxID;
   we read /sapi/v1/capital/deposit/hisrec. In both cases the amount that REALLY arrived is credited - no unique amount.
"""
import hashlib
import hmac
import time
from decimal import Decimal, InvalidOperation
from urllib.parse import urlencode

import httpx


class BinancePayError(Exception):
    pass


class BinancePay:
    def __init__(self, api_key: str, api_secret: str, base: str = "https://api.binance.com"):
        self.secret = api_secret.encode()
        self.key = api_key
        self.base = base.rstrip("/")
        self.http = httpx.AsyncClient(base_url=self.base, headers={"X-MBX-APIKEY": api_key}, timeout=20.0)
        self.alts: dict[str, httpx.AsyncClient] = {}

    async def close(self):
        await self.http.aclose()
        for c in self.alts.values():
            await c.aclose()

    async def _where(self) -> str:
        """Which country / IP Binance sees for this server (for the 451 message)."""
        try:
            async with httpx.AsyncClient(timeout=8.0) as c:
                d = (await c.get("https://ipinfo.io/json")).json()
            return f"{d.get('ip')} / {d.get('country')} / {d.get('region')}"
        except Exception:
            return "unknown"

    async def _get(self, path_q: str):
        r = await self.http.get(path_q)
        if r.status_code != 451 or self.base != "https://api.binance.com":
            return r
        # 451 on the main host: try Binance's other API hosts before giving up
        for host in ("https://api-gcp.binance.com", "https://api1.binance.com", "https://api2.binance.com",
                     "https://api3.binance.com", "https://api4.binance.com"):
            c = self.alts.get(host) or httpx.AsyncClient(base_url=host, headers={"X-MBX-APIKEY": self.key}, timeout=20.0)
            self.alts[host] = c
            try:
                r2 = await c.get(path_q)
            except Exception:
                continue
            if r2.status_code != 451:
                return r2
        return r

    async def signed_get(self, path: str, params: dict):
        params = {**params, "recvWindow": 10000, "timestamp": int(time.time() * 1000)}
        q = urlencode(params)
        sig = hmac.new(self.secret, q.encode(), hashlib.sha256).hexdigest()
        r = await self._get(f"{path}?{q}&signature={sig}")
        if r.status_code in (418, 429):
            raise BinancePayError(f"{r.status_code} Binance rate limit - too many requests, try again shortly")
        if r.status_code == 451:
            raise BinancePayError(f"451 Binance blocks this server's region - deploy the bot in Singapore/Frankfurt. Server seen as: {await self._where()}")
        if r.status_code >= 400:
            raise BinancePayError(f"{r.status_code} {r.text[:200]}")
        return r.json()

    async def deposit_address(self, coin: str, network: str) -> dict:
        """Your own Binance deposit address for coin+network: {address, tag, url, coin}."""
        d = await self.signed_get("/sapi/v1/capital/deposit/address", {"coin": coin, "network": network})
        if not isinstance(d, dict) or not d.get("address"):
            raise BinancePayError(f"api error: {str(d)[:200]}")
        return d

    async def deposits(self, start_ms: int, coin: str) -> list[dict]:
        """On-chain deposits of one coin since start_ms (newest first)."""
        d = await self.signed_get("/sapi/v1/capital/deposit/hisrec", {"coin": coin, "startTime": int(start_ms), "endTime": int(time.time() * 1000) + 60_000, "limit": 1000})
        if not isinstance(d, list):
            raise BinancePayError(f"api error: {str(d)[:200]}")
        return d

    async def price(self, symbol: str) -> Decimal:
        r = await self._get(f"/api/v3/ticker/price?symbol={symbol}")
        if r.status_code >= 400:
            raise BinancePayError(f"{r.status_code} {r.text[:200]}")
        return Decimal(str(r.json()["price"]))

    async def history(self, start_ms: int, end_ms: int | None = None) -> list[dict]:
        """Raw Pay transactions between start_ms and end_ms (newest first, max 100)."""
        now_ms = int(time.time() * 1000)
        # endTime is always sent: some accounts get an empty list when only startTime is given
        params = {"startTime": int(start_ms), "endTime": int(end_ms or now_ms + 60_000), "limit": 100, "recvWindow": 10000, "timestamp": now_ms}
        q = urlencode(params)
        sig = hmac.new(self.secret, q.encode(), hashlib.sha256).hexdigest()
        r = await self._get(f"/sapi/v1/pay/transactions?{q}&signature={sig}")
        if r.status_code in (418, 429):
            raise BinancePayError(f"{r.status_code} Binance rate limit - too many requests, the bot will retry")
        if r.status_code == 451:
            raise BinancePayError(f"451 Binance blocks this server's region - deploy the bot in Singapore/Frankfurt. Server seen as: {await self._where()}")
        if r.status_code >= 400:
            raise BinancePayError(f"{r.status_code} {r.text[:200]}")
        d = r.json()
        if str(d.get("code", "000000")) != "000000" or d.get("success") is False:
            raise BinancePayError(f"api error: {str(d)[:200]}")
        return d.get("data") or []

    async def history_all(self, start_ms: int, max_pages: int = 5) -> list[dict]:
        """Like history() but pages backwards in time, so a busy account (>100 transfers in the window) is not cut off."""
        out: list[dict] = []
        end = None
        for _ in range(max_pages):
            page = await self.history(start_ms, end)
            out += page
            if len(page) < 100:
                break
            oldest = min(int(x.get("transactionTime") or 0) for x in page)
            if not oldest or oldest <= start_ms:
                break
            end = oldest - 1
        return out

    async def incoming(self, start_ms: int, assets: set[str]) -> list[dict]:
        """Normalised INCOMING transfers: [{id, ids, ts (ms), amount (Decimal), asset, kind, payer}].
        `ids` holds every identifier Binance gives for the transfer (transactionId, orderId, ...): the Order ID the payer sees
        in the app can be any of them, so the bot accepts a match on any."""
        out = []
        for t in await self.history_all(start_ms):
            if t.get("orderType") not in ("C2C", "PAY"):  # personal transfers + pay-by-ID; refunds/crypto boxes ignored
                continue
            try:
                amount = Decimal(str(t.get("amount")))
            except (InvalidOperation, TypeError):
                continue
            if amount <= 0:  # negative = money that LEFT your account
                continue
            asset = str(t.get("currency") or "").upper()
            if not asset:
                fd = t.get("fundsDetail") or []
                asset = str(fd[0].get("currency") or "").upper() if fd else ""
            if asset not in assets:
                continue
            payer = t.get("payerInfo") or {}
            ids = [str(t.get(k)) for k in ("transactionId", "orderId", "tranId", "prepayId") if t.get(k)]
            out.append({
                "id": ids[0] if ids else "",
                "ids": ids,
                "ts": int(t.get("transactionTime") or 0),
                "amount": amount,
                "asset": asset,
                "kind": t.get("orderType"),
                "payer": str(payer.get("name") or payer.get("binanceId") or ""),
            })
        return [x for x in out if x["id"]]
