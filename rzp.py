"""Razorpay UPI QR (QR Codes API) + webhook signature check."""
import hashlib
import hmac
from decimal import Decimal

import httpx


class RazorpayError(Exception):
    pass


class Razorpay:
    def __init__(self, key_id: str, key_secret: str):
        self.http = httpx.AsyncClient(
            base_url="https://api.razorpay.com/v1",
            auth=(key_id, key_secret),
            headers={"Content-Type": "application/json"},
            timeout=20.0,
        )

    async def close(self):
        await self.http.aclose()

    async def create_qr(self, inr: Decimal, ref: str, name: str, desc: str, close_by: int, notes: dict) -> dict:
        """Single-use, fixed-amount UPI QR. Amount is sent in paise."""
        paise = int((Decimal(inr) * 100).to_integral_value())
        r = await self.http.post(
            "/payments/qr_codes",
            json={
                "type": "upi_qr",
                "name": name[:40],
                "usage": "single_use",
                "fixed_amount": True,
                "payment_amount": paise,
                "description": desc[:250],
                "close_by": int(close_by),
                "notes": {**notes, "ref": ref},
            },
        )
        if r.status_code >= 400:
            raise RazorpayError(f"{r.status_code} {r.text[:300]}")
        d = r.json()
        if not d.get("id"):
            raise RazorpayError(f"bad response: {str(d)[:200]}")
        return d

    async def qr_payments(self, qr_id: str) -> list[dict]:
        r = await self.http.get(f"/payments/qr_codes/{qr_id}/payments", params={"count": 20})
        if r.status_code >= 400:
            raise RazorpayError(f"{r.status_code} {r.text[:300]}")
        return r.json().get("items", [])

    async def close_qr(self, qr_id: str):
        r = await self.http.post(f"/payments/qr_codes/{qr_id}/close")
        if r.status_code >= 400:
            raise RazorpayError(f"{r.status_code} {r.text[:200]}")


def verify_webhook(raw: bytes, signature: str, secret: str) -> bool:
    good = hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    return hmac.compare_digest(good, (signature or "").strip().lower())
