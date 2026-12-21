"""Offline HTTP integration tests. Uses isolated test credits and simulated external services."""

import asyncio
import time
import unittest
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiohttp.test_utils import AioHTTPTestCase

import demo
import payment_qr
import website as store
from cupponhub import APIError, APIUncertain


class StoreTests(AioHTTPTestCase):
    async def get_application(self):
        store._hits.clear()
        store._tgl.clear()
        store._pending.clear()
        return demo.demo_app()

    async def post(self, path, data, status=200):
        response = await self.client.post("/w/api/" + path, headers={"X-W": "1"}, json=data)
        body = await response.json()
        self.assertEqual(response.status, status, body)
        return body

    async def get(self, path, status=200):
        response = await self.client.get("/w/api/" + path)
        body = await response.json()
        self.assertEqual(response.status, status, body)
        return body

    async def signup(self, name="test"):
        await self.post(
            "signup", {"name": name, "email": name + "@example.invalid", "password": "sample-only"}
        )

    async def test_password_recovery(self):
        await self.signup()
        email = "test@example.invalid"
        with patch.object(store,"smtp_ready",return_value=True), patch.object(store,"_send_mail"), \
                patch.object(store.secrets,"randbelow",return_value=123456):
            await self.post("reset", {"email":email})
            data = {"email":email,"code":"123456","password":"new-password"}
            await self.post("reset", dict(data, code="000000"),422)
            await self.post("reset", data)
            await self.post("reset", data,410)
            await self.get("orders",401)
            await self.post("login",dict(data,password="sample-only"),401)
            await self.post("login",data)

    def line(self, **extra):
        return {"ref": "test-reference", "product": "0", "quantity": 1, "unit_usd": "4.990000", **extra}

    async def test_same_reference_concurrent_checkout_and_delivery(self):
        await self.signup()
        purchase = AsyncMock(side_effect=demo.purchase)
        store.ctx.supplier.purchase = purchase
        results = await asyncio.gather(*[self.post("buy", self.line()) for _ in range(3)])
        self.assertEqual(purchase.await_count, 1)
        self.assertEqual(len({r["order"]["order_id"] for r in results}), 1)
        self.assertEqual((await self.get("me"))["me"]["balance_usd"], 45.01)
        oid = results[0]["order"]["order_id"]
        self.assertEqual((await self.get("orders/" + oid))["order"]["items"], results[0]["order"]["items"])
        await self.post("buy", self.line(quantity=2), 409)
        await self.post("logout", {})
        await self.get("orders", 401)
        await self.signup("another")
        await self.get("orders/" + oid, 404)
        self.assertEqual((await self.get("orders"))["orders"], [])

    async def test_invalid_quantities_and_changed_price(self):
        await self.signup()
        await self.post("buy", self.line(quantity=0), 422)
        await self.post("buy", self.line(quantity=True), 422)
        await self.post("buy", self.line(quantity=6), 409)
        response = await self.post("buy", self.line(unit_usd="2.99"), 409)
        self.assertTrue(response["refresh"])
        self.assertEqual((await self.get("me"))["me"]["balance_usd"], 50)
        await self.post("buy", self.line(product="6", quantity=5, unit_usd="10.99"), 402)
        self.assertEqual((await self.get("orders"))["orders"], [])

    async def test_refund_is_final(self):
        await self.signup()
        purchase = AsyncMock(side_effect=APIError(409, "sold_out"))
        store.ctx.supplier.purchase = purchase
        for _ in range(2):
            result = await self.post("buy", self.line(), 409)
            self.assertTrue(result["refunded"])
        self.assertEqual(purchase.await_count, 1)
        self.assertEqual((await self.get("me"))["me"]["balance_usd"], 50)
        self.assertEqual((await self.get("orders"))["orders"][0]["status"], "failed")

    async def test_uncertain_supplier_goes_to_review(self):
        await self.signup()
        purchase = AsyncMock(side_effect=APIUncertain("test timeout"))
        store.ctx.supplier.purchase = purchase
        for _ in range(2):
            result = await self.post("buy", self.line(), 202)
            self.assertEqual(result["order"]["status"], "processing")
        self.assertEqual(purchase.await_count, 1)
        self.assertEqual(store.ctx.db.orders[0]["status"], "review")
        self.assertEqual((await self.get("me"))["me"]["balance_usd"], 45.01)

    async def test_incomplete_delivery_is_not_marked_complete(self):
        await self.signup()
        store.ctx.supplier.purchase = AsyncMock(return_value={"order": {"total_usdt": "3", "items": []}})
        await self.post("buy", self.line(), 202)
        self.assertEqual(store.ctx.db.orders[0]["status"], "review")

    async def test_one_time_telegram_confirmation(self):
        user = SimpleNamespace(id=902, first_name="Tester", username="test")
        store.ctx.db.users[902] = dict(tg_id=902, first_name=user.first_name, balance=Decimal(4))
        store.ctx.db.upsert_user = AsyncMock(return_value=store.ctx.db.users[902])
        with patch.object(store, "_bot_username", AsyncMock(return_value="DemoBot")):
            start = await self.post("tg/start", {"mode": "login"})
        token = start["token"]
        self.assertEqual(store.tg_peek(token), "login")
        self.assertTrue(store.tg_decide(token, user, True))
        self.assertEqual((await self.post("tg/poll", {"token": token}))["status"], "done")
        self.assertEqual((await self.get("me"))["me"]["id"], 902)
        self.assertEqual((await self.post("tg/poll", {"token": token}))["status"], "expired")

    async def test_email_code_confirmation(self):
        sent = []

        def mail(to, subject, text):
            sent.append(text.splitlines()[0].split()[-1])

        with patch.object(store, "smtp_ready", return_value=True), patch.object(store, "_send_mail", mail):
            await self.signup()
            self.assertFalse(store.ctx.db.accounts)
            await self.post("verify", {"email": "test@example.invalid", "code": sent[0]})
            self.assertEqual((await self.get("me"))["me"]["id"], -1)

    async def test_qr_status_and_amount(self):
        await self.signup()
        store.ctx.rzp_enabled = lambda: True
        store.ctx.render_qr = payment_qr.razorpay_png
        store.ctx.rzp = SimpleNamespace(
            create_qr=AsyncMock(
                return_value={"id": "qr", "image_content": "upi://pay?pa=demo@invalid&am=180&cu=INR"}
            )
        )
        db = store.ctx.db
        db.expire_upi = AsyncMock()
        db.update_deposit = AsyncMock()
        store.ctx.rzp_verify = AsyncMock(return_value=True)
        await self.post("deposit", {"inr": "25.05"}, 422)
        await self.post("deposit", {"inr": "NaN"}, 422)
        with patch.object(store, "_rpc", AsyncMock()) as rpc:
            result = await self.post("deposit", {"inr": 180})
            self.assertTrue(result["image"].startswith(payment_qr.PNG_PREFIX))
            self.assertEqual(result["usd"], 2)
            self.assertEqual(rpc.await_args.kwargs["p_uid"], -1)
        ref = result["ref"]
        db.get_deposit = AsyncMock(
            return_value={
                "payment_ref": ref,
                "method": "razorpay",
                "tg_id": -1,
                "credited": False,
                "status": "waiting",
            }
        )
        self.assertEqual((await self.get("deposit/" + ref))["status"], "paid")
        store.ctx.rzp_verify.assert_awaited_once()

    async def test_resume_qr_only_for_owner_and_before_expiry(self):
        await self.signup()
        result = await self.post("deposit", {"inr": 280})
        path = "deposit/" + result["ref"] + "/qr"
        row = store.ctx.db.deposits[0]
        self.assertEqual((await self.get(path))["image"], result["image"])
        row["invoice_url"] = "https://rzp.io/i/legacy"
        history = (await self.get("deposits"))["deposits"][0]
        self.assertTrue(history["has_qr"])
        self.assertNotIn("image", history)
        self.assertTrue((await self.get(path))["image"].startswith(payment_qr.PNG_PREFIX))
        row["tg_id"] = 100
        await self.get(path, 404)
        row["tg_id"] = -1
        row["credited"] = True
        await self.get(path, 409)
        row.update(credited=False, expires_at="2020-01-01T00:00:00+00:00")
        await self.get(path, 409)

    async def test_no_poster_on_decode_failure(self):
        await self.signup()
        store.ctx.render_qr = AsyncMock(side_effect=ValueError("no valid code"))
        store.ctx.rzp.close_qr = AsyncMock()
        with self.assertLogs("website", level="ERROR"):
            data = await self.post("deposit", {"inr": 180}, 502)
        self.assertNotIn("image", data)
        self.assertEqual(store.ctx.db.deposits[0]["status"], "failed")
        store.ctx.rzp.close_qr.assert_awaited_once()

    async def test_binance_can_run_alone(self):
        await self.post("binance", {"usdt": "10"}, 401)
        await self.signup()
        store.ctx.rzp_enabled = lambda: False
        cfg = await self.get("config")
        self.assertTrue(cfg["binance"] and cfg["topup"] and not cfg["upi"])
        self.assertNotIn("pay_id", cfg)
        await self.post("deposit", {"inr": "100"}, 503)
        self.assertEqual((await self.post("binance", {"usdt": "10"}))["pay_id"], "DEMO-ONLY")
        self.assertEqual(store.ctx.db.deposits, [])
        with patch.object(store.C, "MAINTENANCE", True):
            await self.post("binance", {"usdt": "10"}, 503)
        store.ctx.bpay = None
        await self.post("binance", {"usdt": "10"}, 503)
        self.assertFalse((await self.get("config"))["topup"])

    async def test_binance_verification_and_duplicate_ids(self):
        await self.signup()
        tx = dict(
            id="PRIMARY-123",
            ids=["PRIMARY-123", "DISPLAY-123"],
            amount=Decimal("5.70"),
            ts=int(time.time() * 1000),
            asset="USDT",
        )
        store.ctx.bpay.incoming = AsyncMock(return_value=[tx])
        submission = {"usdt": "5.70", "order_id": "DISPLAY-123"}
        await self.post("binance", dict(submission, usdt="10"), 422)
        await self.post("binance", dict(submission, order_id="WRONG-123"), 422)
        result = await self.post("binance", submission)
        self.assertEqual(result["me"]["balance_usd"], 55.70)
        await self.post("binance", dict(submission, order_id="PRIMARY-123"), 409)
        await self.post("binance", submission, 409)
        self.assertEqual(len(store.ctx.db.deposits), 1)
        self.assertEqual(store.ctx.db.deposits[0]["utr"], "PRIMARY-123")
        self.assertEqual((await self.get("me"))["me"]["balance_usd"], 55.70)

    async def test_binance_rejects_invalid_and_stale(self):
        await self.signup()
        for v in ("NaN", "-1", "0", "1e1", "5.0000001", "99999999"):
            await self.post("binance", {"usdt": v}, 422)
        submission = dict(usdt="10", order_id="DISPLAY-123")
        tx = dict(id="DISPLAY-123", amount=Decimal("10"), ts=1, asset="USDT")
        store.ctx.bpay.incoming = AsyncMock(return_value=[tx])
        await self.post("binance", submission, 422)
        tx.update(ts=int(time.time() * 1000), asset="ETH")
        await self.post("binance", submission, 422)
        store.ctx.bpay.incoming = AsyncMock(side_effect=TimeoutError)
        with self.assertLogs("website", level="WARNING"):
            await self.post("binance", submission, 503)
        for _ in range(3):
            await self.post("binance", dict(submission, order_id="!!!"), 422)
        await self.post("binance", submission, 429)
        self.assertEqual(store.ctx.db.deposits, [])
        self.assertEqual((await self.get("me"))["me"]["balance_usd"], 50)

    async def test_wallet_and_order_show_original_fields(self):
        wallet = store._me_json({"user": {"balance": 3, "bonus_credit": 1}, "uid": 123, "acc": None})
        order = store._order_json({"order_id": "WB1", "status": "completed", "charged": "2.94",
                                   "product_key": "test", "bonus_used": "0.06"})
        self.assertEqual(wallet["balance_usd"], 3)
        self.assertEqual(order["usd"], 2.94)
        self.assertNotIn("bonus_credit", wallet)
        self.assertNotIn("bonus_used", order)
        self.assertEqual((await self.client.post("/w/api/reward-preview", headers={"X-W": "1"})).status, 404)

    async def test_catalog_and_routes(self):
        self.assertEqual((await self.get("config"))["name"], "Cuppon's Store")
        self.assertEqual((await self.client.get("/health")).status, 200)
        self.assertEqual((await self.client.get("/")).status, 200)
        self.assertEqual((await self.client.get("/w/assets/shop.js")).status, 200)
        self.assertEqual(len((await self.get("products"))["products"]), len(demo.SAMPLES))
        with patch.object(store.ctx, "get_products", AsyncMock(side_effect=TimeoutError)):
            await self.get("products", 503)


if __name__ == "__main__":
    unittest.main()
