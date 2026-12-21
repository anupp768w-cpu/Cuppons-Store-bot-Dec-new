"""CCPayment V2 client (https://ccpayment.com/api/doc) - the ONLY crypto gateway of the bot.

Two "Retail Checkout" (order mode) flows, both priced in USD:
  A) createAppOrderDepositAddress  -> coin + network picked INSIDE Telegram; the bot shows address, exact amount, QR.
                                      Confirmed with getAppOrderInfo.
  B) createInvoiceUrl              -> hosted checkout page, the customer picks any coin / network enabled in
                                      Dashboard > Settings > Tokens for your business. Confirmed with getInvoiceOrderInfo.

Webhook ("ApiDeposit") -> verify HMAC -> ask the API for the REAL status -> credit once (idempotent on recordId).
The webhook body itself is NEVER trusted (CCPayment docs, section 5.10).

Signature (requests AND webhooks): hex( HMAC-SHA256(app_secret, Appid + Timestamp + raw_json_body) )
"""
import asyncio
import hashlib
import hmac
import json
import time
from decimal import Decimal

import httpx

BASE = "https://ccpayment.com/ccpayment/v2"
UA = "CCPayment-Client/1.0"  # CCPayment's gateway answers 403 without a User-Agent


class CCPayError(Exception):
    def __init__(self, msg: str, code: int | None = None):
        super().__init__(msg)
        self.code = code


def sign(app_id: str, app_secret: str, ts: str, body: str) -> str:
    return hmac.new(app_secret.encode(), (app_id + ts + body).encode(), hashlib.sha256).hexdigest()


class CCPay:
    def __init__(self, app_id: str, app_secret: str):
        self.app_id = app_id
        self.secret = app_secret
        self.http = httpx.AsyncClient(timeout=20.0)
        self._usd_id: int | None = None
        self._coins: tuple[float, list] = (0.0, [])

    async def close(self):
        await self.http.aclose()

    async def _post(self, path: str, payload: dict | None = None, _try: int = 0) -> dict:
        # the signed text and the sent body must be byte-identical
        body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False) if payload else ""
        ts = str(int(time.time()))
        headers = {"Content-Type": "application/json", "Appid": self.app_id, "Timestamp": ts,
                   "Sign": sign(self.app_id, self.secret, ts, body), "User-Agent": UA}
        r = await self.http.post(f"{BASE}/{path}", content=body.encode(), headers=headers)
        try:
            d = r.json()
        except ValueError:
            raise CCPayError(f"{path}: HTTP {r.status_code} {r.text[:200]}")
        code = d.get("code") if isinstance(d, dict) else None
        if code == 11004 and _try < 3:  # rate limit -> exponential backoff
            await asyncio.sleep(1.5 * (2 ** _try))
            return await self._post(path, payload, _try + 1)
        if code != 10000:
            if code is None or not isinstance(d, dict):
                # not a normal CCPayment answer (WAF / IP block / wrong credentials): show HTTP status + raw body
                raise CCPayError(f"{path}: HTTP {r.status_code} {r.text[:300]}", None)
            raise CCPayError(f"{path}: {code} {d.get('msg')}", code)
        return d.get("data") or {}

    # ---------- common ----------
    async def usd_fiat_id(self) -> int:
        """fiatId of USD from getFiatList (looked up once, then cached)."""
        if not self._usd_id:
            d = await self._post("getFiatList")
            for f in d.get("fiats") or []:
                if str(f.get("symbol", "")).upper() == "USD":
                    self._usd_id = int(f["fiatId"])
                    break
            if not self._usd_id:
                raise CCPayError("USD not found in getFiatList")
        return self._usd_id

    async def usdt_coin_id(self) -> int:
        """coinId of USDT from getCoinList (USDT must be in Tokens for your business)."""
        for c in await self.coin_list():
            if str(c.get("symbol", "")).upper() == "USDT":
                return int(c["coinId"])
        raise CCPayError("USDT is not enabled in Dashboard > Settings > Tokens for your business")

    async def coin_list(self) -> list:
        """Tokens enabled under Dashboard > Settings > Tokens for your business (cached 10 min)."""
        t, coins = self._coins
        if time.time() - t > 600 or not coins:
            coins = (await self._post("getCoinList")).get("coins") or []
            self._coins = (time.time(), coins)
        return coins

    async def find_network(self, symbol: str, chain: str) -> dict | None:
        """{'coinId', 'symbol', 'chain', 'chainFullName', 'min', 'memo'} if this coin+chain can take deposits now."""
        for c in await self.coin_list():
            if str(c.get("symbol", "")).upper() != symbol.upper() or c.get("status") not in (None, "Normal", "Maintain"):
                continue
            for key, n in (c.get("networks") or {}).items():
                ch = str(n.get("chain") or key)
                if ch.upper() == chain.upper() and n.get("canDeposit", True):
                    return {"coinId": int(c["coinId"]), "symbol": c["symbol"], "chain": ch,
                            "chainFullName": n.get("chainFullName") or ch,
                            "min": Decimal(str(n.get("minimumDepositAmount") or 0)), "memo": bool(n.get("isSupportMemo"))}
        return None

    async def coin_usdt_price(self, coin_id: int) -> Decimal:
        d = await self._post("getCoinUSDTPrice", {"coinIds": [int(coin_id)]})
        return Decimal(str((d.get("prices") or {}).get(str(coin_id)) or 0))

    # ---------- deposit flow A: coin chosen in Telegram ----------
    async def create_order_address(self, order_id: str, coin_id: int, chain: str, amount_usd: Decimal, expires_at: int,
                                   product: str = "", return_url: str = "", close_url: str = "", notify_url: str = "") -> dict:
        """createAppOrderDepositAddress. Returns {address, amount, memo, checkoutUrl, confirmsNeeded}."""
        payload = {
            "coinId": int(coin_id), "chain": chain, "orderId": order_id,
            "fiatId": await self.usd_fiat_id(),
            "price": format(amount_usd.quantize(Decimal("0.01")), "f"),  # fiat price: max 2 decimals
            "expiredAt": int(expires_at),
            "generateCheckoutURL": True,
        }
        if product:
            payload["product"] = product[:110]
        if return_url:
            payload["returnUrl"] = return_url
        if close_url:
            payload["closeUrl"] = close_url
        if notify_url:
            payload["notifyUrl"] = notify_url
        d = await self._post("createAppOrderDepositAddress", payload)
        if not d.get("address") or not d.get("amount"):
            raise CCPayError(f"bad response: {str(d)[:200]}")
        return d

    async def order_info(self, order_id: str) -> dict:
        """getAppOrderInfo: order + every payment in the order's coin (paidList)."""
        return await self._post("getAppOrderInfo", {"orderId": order_id})

    # ---------- deposit flow B: hosted checkout page ----------
    async def create_invoice(self, amount_usd: Decimal, order_id: str, product: str, expires_at: int,
                             return_url: str = "", close_url: str = "", notify_url: str = "") -> str:
        """createInvoiceUrl priced in USDT (priceCoinId; falls back to USD priceFiatId - never both). Returns invoiceUrl.
        The customer still picks any enabled token / network on the checkout page."""
        payload = {"orderId": order_id, "product": product[:110],
                   "price": format(amount_usd.quantize(Decimal("0.01")), "f"), "expiredAt": int(expires_at)}
        try:
            payload["priceCoinId"] = str(await self.usdt_coin_id())
        except CCPayError:
            payload["priceFiatId"] = str(await self.usd_fiat_id())
        if return_url:
            payload["returnUrl"] = return_url
        if close_url:
            payload["closeUrl"] = close_url
        if notify_url:
            payload["notifyUrl"] = notify_url
        d = await self._post("createInvoiceUrl", payload)
        if not d.get("invoiceUrl"):
            raise CCPayError(f"bad response: {str(d)[:200]}")
        return d["invoiceUrl"]

    async def invoice_info(self, order_id: str) -> dict:
        """getInvoiceOrderInfo: invoice + every payment (paidList, paidValue already in USD)."""
        return await self._post("getInvoiceOrderInfo", {"orderId": order_id})

    # ---------- support ----------
    async def deposit_record(self, record_id: str) -> dict:
        return (await self._post("getAppDepositRecord", {"recordId": record_id})).get("record") or {}

    async def rescan(self, chain: str, to_address: str, txid: str, memo: str = "") -> str:
        """rescanLostTransaction: user paid on-chain but nothing arrived yet."""
        p = {"chain": chain, "toAddress": to_address, "txId": txid}
        if memo:
            p["memo"] = memo
        return str((await self._post("rescanLostTransaction", p)).get("description") or "")

    async def resend_webhooks(self, start_ts: int) -> int:
        d = await self._post("webhook/resend", {"startTimestamp": int(start_ts), "transactionType": "ApiDeposit"})
        return int(d.get("resendCount") or 0)


def verify_webhook(raw_body: bytes, headers, app_id: str, app_secret: str) -> bool:
    """Headers Appid, Timestamp, Sign. Sign = hex HMAC-SHA256(secret, Appid + Timestamp + raw body)."""
    got = (headers.get("Sign") or "").strip().lower()
    ts = (headers.get("Timestamp") or "").strip()
    if not got or not ts or (headers.get("Appid") or "").strip() != app_id:
        return False
    want = hmac.new(app_secret.encode(), (app_id + ts).encode() + raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(want, got)
