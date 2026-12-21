"""Async client for the Cuppon'sHub Reseller API v1."""
import asyncio
import logging
from decimal import Decimal

import httpx

log = logging.getLogger("cupponhub")


class APIError(Exception):
    """API answered with an error (or request provably never reached the server)."""

    def __init__(self, status: int, code: str):
        super().__init__(f"{status}:{code}")
        self.status, self.code = status, code


class APIUncertain(Exception):
    """Purchase request may or may not have been processed (timeout etc.)."""


def delivery(result, qty):
    order = result["order"]
    items, cost = order["items"], Decimal(str(order["total_usdt"]))
    if (not isinstance(items, list) or len(items) != qty or not cost.is_finite() or cost < 0
            or any(not isinstance(item, (str, dict)) or not item or not str(item).strip() for item in items)):
        raise APIUncertain("Incomplete supplier delivery")
    return order, items, cost


def uncertain(status):
    return status >= 500 or 0 < status < 400 or status == 408


class CupponAPI:
    def __init__(self, api_key: str, base: str):
        self.base = base
        self.http = httpx.AsyncClient(
            timeout=httpx.Timeout(30.0, connect=10.0),
            headers={
                "X-API-Key": api_key,
                "Accept": "application/json",
                "User-Agent": "CupponHubTelegramBot/1.0",
            },
            follow_redirects=True,
        )

    async def close(self):
        await self.http.aclose()

    async def _request(self, method, action, params=None, body=None, idem=None):
        q = {"action": action, **(params or {})}
        headers = {"Idempotency-Key": idem} if idem else {}
        try:
            r = await self.http.request(method, self.base, params=q, json=body, headers=headers)
        except (httpx.ConnectError, httpx.ConnectTimeout) as e:
            raise APIError(0, "unreachable") from e
        try:
            data = r.json()
        except ValueError:
            data = {}
        if r.status_code >= 400 or not data.get("ok"):
            raise APIError(r.status_code, str(data.get("error", "http_error")))
        return data

    async def balance(self) -> Decimal:
        d = await self._request("GET", "balance")
        return Decimal(d["balance_usdt"])

    async def products(self) -> list[dict]:
        d = await self._request("GET", "products")
        out = []
        for p in d.get("products", []):
            out.append(
                {
                    "key": p["key"],
                    "name": p.get("name", p["key"]),
                    "stock": int(p.get("stock", 0)),
                    "price": Decimal(str(p.get("price_usdt_from", "0"))),
                    "max": int(p.get("max_quantity", 500)),
                    "raw": p,
                }
            )
        return out

    async def order(self, order_id: str) -> dict:
        d = await self._request("GET", "order", {"order_id": order_id})
        return d["order"]

    async def purchase(self, product: str, quantity: int, idem_key: str) -> dict:
        """Retries with the SAME idempotency key, so a retry can never double-debit."""
        ambiguous = False
        last_exc: Exception | None = None
        for attempt in range(1, 4):
            try:
                d = await self._request(
                    "POST", "purchase", body={"product": product, "quantity": quantity}, idem=idem_key
                )
                return d
            except APIError as e:
                ambiguous |= uncertain(e.status)
                if e.status == 429 or e.status >= 500:
                    last_exc = e
                    await asyncio.sleep(2 * attempt)
                    continue
                if ambiguous:
                    raise APIUncertain("Supplier outcome unknown") from e
                raise
            except httpx.HTTPError as e:  # read timeout / dropped connection after sending
                ambiguous = True
                log.warning("purchase attempt %s uncertain: %r", attempt, e)
                last_exc = e
                await asyncio.sleep(2 * attempt)
        if not ambiguous and isinstance(last_exc, APIError):
            raise last_exc
        raise APIUncertain(repr(last_exc))
