"""Round-trip a synthetic gateway poster with a fictitious payee."""

import io
import unittest
from decimal import Decimal
from unittest.mock import AsyncMock, patch

import zxingcpp
from PIL import Image, ImageDraw

import payment_qr as qr


class QrTests(unittest.IsolatedAsyncioTestCase):
    payload = b"upi://pay?pa=demo@invalid&pn=Test%20Shop&tr=TEST-100&am=100.00&cu=INR&sign=TEST%2B%3D"

    def poster(self):
        card = Image.new("RGB", (920, 1300), "#114ce8")
        code = Image.open(io.BytesIO(qr.png(self.payload)))
        card.paste(code, ((card.width - code.width) // 2, 350))
        draw = ImageDraw.Draw(card)
        draw.text((280, 240), "Merchant poster", fill="white", font_size=36)
        draw.text((320, 1050), "Scan and pay", fill="white", font_size=36)
        out = io.BytesIO()
        card.save(out, format="JPEG", quality=85)
        return out.getvalue()

    async def test_poster_and_direct_uri_give_identical_square_code(self):
        with patch.object(qr, "_download", AsyncMock(return_value=self.poster())) as download:
            direct = await qr.razorpay_png({"image_content": self.payload.decode()}, Decimal("100"))
            download.assert_not_awaited()
            clean = await qr.razorpay_png({"image_url": "https://rzp.io/i/demo"}, Decimal("100"))
            download.assert_awaited_once()
        self.assertEqual(clean, direct)
        image = Image.open(io.BytesIO(clean))
        self.assertEqual(image.width, image.height)
        self.assertEqual(image.mode, "1")
        self.assertEqual(zxingcpp.read_barcode(image.convert("RGB")).bytes, self.payload)
        # Four clear modules on every edge.
        self.assertEqual(
            image.point(lambda p: 255 - p).getbbox(), (40, 40, image.width - 40, image.height - 40)
        )

    async def test_mismatched_amount_and_unrelated_code_are_rejected(self):
        for image in [self.poster(), qr.png(b"NOT A PAYMENT")]:
            with patch.object(qr, "_download", AsyncMock(return_value=image)):
                with self.assertRaises(ValueError):
                    await qr.razorpay_png({"image_url": "https://rzp.io/i/demo"}, Decimal("150"))

    def test_telegram_photo_preserves_payment_after_compression(self):
        clean = qr.png(self.payload)
        photo = Image.open(io.BytesIO(qr.telegram_png(clean)))
        self.assertEqual(photo.width, photo.height)
        self.assertTrue(1000 <= photo.width <= 1280)
        self.assertEqual(photo.mode, "1")
        preview = io.BytesIO()
        photo.convert("RGB").resize((360, 360)).save(preview, "JPEG", quality=70)
        self.assertEqual(zxingcpp.read_barcode(Image.open(preview)).bytes, self.payload)
