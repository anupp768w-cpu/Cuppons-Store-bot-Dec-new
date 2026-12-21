"""Shared USDT invoices. Only the authenticated Crypto Pay API confirms payment."""
import asyncio
import logging
import re
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from urllib.parse import urlsplit

import httpx

log = logging.getLogger(__name__)
LIFETIME = 30 * 60
BATCH = 50


def payment_link(url):
    if not isinstance(url, str):
        return False
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    return parsed.scheme == "https" and parsed.netloc.lower() in {"t.me", "pay.crypt.bot"}


def invoice_link(invoice):
    # Keep the provider's complete Mini App deep link, including its invoice payload.
    for field in ("mini_app_invoice_url", "bot_invoice_url", "pay_url"):
        url = invoice.get(field)
        if payment_link(url):
            return url
    return None


def matches(invoice, ref, amount):
    return (invoice.get("asset") == "USDT" and invoice.get("currency_type", "crypto") == "crypto"
            and invoice.get("payload") == ref and Decimal(str(invoice.get("amount"))) == amount)


class CryptoPay:
    def __init__(self, token, db, credit):
        self.db = db
        self.credit = credit
        self.ready = False
        self.task = None
        self.http = httpx.AsyncClient(base_url="https://pay.crypt.bot/api/", timeout=12,
                                      headers={"Crypto-Pay-API-Token": token})
        self.wake = asyncio.Event()

    async def call(self, method, **params):
        response = await self.http.post(method, json=params)
        if response.status_code in (401, 403):
            self.ready = False
        response.raise_for_status()
        data = response.json()
        if data.get("ok") is not True:
            if (data.get("error") or {}).get("code") == 401:
                self.ready = False
            raise ValueError("Crypto Pay request declined")
        return data["result"]

    async def create(self, uid, amount):
        ref = "DPC" + uuid.uuid4().hex
        expires = datetime.now(timezone.utc) + timedelta(seconds=LIFETIME)
        invoice = await self.call("createInvoice", asset="USDT", amount=format(amount, "f"),
                                  payload=ref, expires_in=LIFETIME, allow_comments=False,
                                  description="Store wallet top-up")
        url = invoice_link(invoice)
        invoice_id = str(invoice.get("invoice_id"))
        if (not re.fullmatch(r"[1-9][0-9]*", invoice_id) or invoice.get("status") != "active"
                or not url or not matches(invoice, ref, amount)):
            raise ValueError("Invalid Crypto Pay invoice")
        # Persist the binding before exposing a payable link.
        await self.db.create_deposit(dict(payment_ref=ref, method="cryptobot", status="waiting",
                                          tg_id=uid, amount=amount, invoice_id=invoice_id,
                                          invoice_url=url, expires_at=expires.isoformat()))
        self.wake.set()
        return dict(ref=ref, url=url, usd=format(amount, "f"), expires_at=expires.isoformat())

    async def reconcile(self):
        # Stable pagination even as paid rows disappear from the pending set.
        after = None
        while True:
            params = {"method": "eq.cryptobot", "status": "eq.waiting", "credited": "eq.false",
                      "order": "payment_ref.asc", "limit": BATCH, "select": "payment_ref,invoice_id,amount,invoice_url"}
            if after:
                params["payment_ref"] = "gt." + after
            rows = await self.db._req("GET", "/deposits", params=params)
            if not rows:
                return
            pending = {str(row["invoice_id"]): row for row in rows}
            result = await self.call("getInvoices", invoice_ids=",".join(pending), count=BATCH)
            for invoice in result["items"]:
                key = str(invoice.get("invoice_id"))
                row = pending.pop(key, None)
                if not row:
                    continue
                ref = row["payment_ref"]
                try:
                    if not matches(invoice, ref, Decimal(str(row["amount"]))):
                        log.warning("Crypto Pay invoice mismatch for %s", ref)
                        continue
                    if invoice["status"] == "paid":
                        # store_credit_deposit locks the row and enforces a unique transaction ID.
                        await self.credit(ref, {"utr": "cryptobot:" + key})
                    elif invoice["status"] == "active":
                        # Refresh old chat links for Payment status and View invoice.
                        url = invoice.get("mini_app_invoice_url")
                        if payment_link(url) and url != row.get("invoice_url"):
                            await self.db._req("PATCH", "/deposits", params={
                                "payment_ref": "eq." + ref, "status": "eq.waiting", "credited": "eq.false"
                            }, body={"invoice_url": url})
                    elif invoice["status"] == "expired":
                        await self.db._req("PATCH", "/deposits", params={
                            "payment_ref": "eq." + ref, "status": "eq.waiting", "credited": "eq.false"
                        }, body={"status": "expired"})
                except Exception as exc:
                    log.warning("Crypto Pay check failed for %s (%s)", ref, type(exc).__name__)
            if len(rows) < BATCH:
                return
            after = rows[-1]["payment_ref"]
            await asyncio.sleep(1)

    async def watch(self):
        while True:
            self.wake.clear()
            try:
                if not self.ready:
                    if not (await self.call("getMe")).get("app_id"):
                        raise ValueError("Crypto Pay app not recognized")
                    self.ready = True
                    log.info("Crypto Pay app verified for USDT deposits")
                await self.reconcile()
            except Exception as exc:
                log.warning("Crypto Pay verification will retry (%s)", type(exc).__name__)
            try:
                await asyncio.wait_for(self.wake.wait(), timeout=15 if self.ready else 120)
                await asyncio.sleep(3)
            except asyncio.TimeoutError:
                pass

    async def start(self):
        self.task = asyncio.create_task(self.watch())

    async def close(self):
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
        await self.http.aclose()
