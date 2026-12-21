"""Render only the UPI QR, preserving the gateway's complete payment payload."""

import asyncio
import base64
import io
from decimal import Decimal, InvalidOperation
from urllib.parse import parse_qs, urlsplit

import httpx
import qrcode
import zxingcpp
from PIL import Image

PNG_PREFIX = "data:image/png;base64,"
_MAX_BYTES = 5 * 1024 * 1024
_workers = asyncio.Semaphore(3)


_BOX = 10


def png(payload: bytes) -> bytes:
    qr = qrcode.QRCode(box_size=_BOX, border=4, error_correction=qrcode.constants.ERROR_CORRECT_M)
    qr.add_data(payload, optimize=0)
    buf = io.BytesIO()
    qr.make_image().save(buf, format="PNG")
    return buf.getvalue()


def telegram_png(clean: bytes) -> bytes:
    """Scale our 10-pixel modules to whole pixels within a 1280px photo."""
    with Image.open(io.BytesIO(clean)) as image:
        modules = image.width // _BOX
        side = modules * (1280 // modules)
        out = io.BytesIO()
        image.resize((side, side), Image.Resampling.NEAREST).save(out, format="PNG")
        return out.getvalue()


def image_uri(data: bytes) -> str:
    return PNG_PREFIX + base64.b64encode(data).decode("ascii")


def _upi(payload: bytes, inr: Decimal) -> bool:
    # Parse a copy for validation. Do not re-encode the actual signed URI.
    try:
        if len(payload) > 2200 or not payload.lower().startswith(b"upi://pay?"):
            return False
        params = parse_qs(urlsplit(payload.decode()).query)
        return (
            bool(params.get("pa"))
            and params.get("cu", ["INR"]) == ["INR"]
            and ("am" not in params or (len(params["am"]) == 1 and Decimal(params["am"][0]) == inr))
        )
    except (ValueError, InvalidOperation):
        return False


def _read_poster(data: bytes, inr: Decimal) -> bytes:
    with Image.open(io.BytesIO(data)) as im:
        if im.width * im.height > 10_000_000:
            raise ValueError("Payment image too large")
        codes = zxingcpp.read_barcodes(im.convert("RGB"), formats=zxingcpp.BarcodeFormat.QRCode)
    payloads = {code.bytes for code in codes if code.valid and _upi(code.bytes, inr)}
    if len(payloads) != 1:
        raise ValueError("Could not identify a single UPI QR")
    return payloads.pop()


async def _download(url: str) -> bytes:
    # This is an image URL from the gateway or a previously stored Razorpay invoice.
    # Never send credentials or follow a redirect outside the payment provider.
    async with httpx.AsyncClient(timeout=9) as client:
        for _ in range(4):
            remote = httpx.URL(url)
            host = remote.host.lower()
            if (
                remote.scheme != "https"
                or remote.port not in (None, 443)
                or not any(
                    host == domain or host.endswith("." + domain)
                    for domain in ("rzp.io", "razorpay.com", "rzp.me")
                )
            ):
                raise ValueError("Unexpected payment image URL")
            async with client.stream("GET", remote) as response:
                if response.is_redirect and response.next_request:
                    url = str(response.next_request.url)
                    continue
                response.raise_for_status()
                data = bytearray()
                async for part in response.aiter_bytes():
                    if len(data) + len(part) > _MAX_BYTES:
                        raise ValueError("Payment image too large")
                    data.extend(part)
                return bytes(data)
    raise ValueError("Too many payment image redirects")


async def razorpay_png(qr: dict, inr: Decimal) -> bytes:
    async with _workers:
        payload = str(qr.get("image_content") or "").encode()
        if not _upi(payload, inr):
            poster = await asyncio.wait_for(_download(qr["image_url"]), timeout=12)
            payload = await asyncio.to_thread(_read_poster, poster, inr)
        return await asyncio.to_thread(png, payload)
