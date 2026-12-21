"""No production credentials, real invoices or wallet transfers."""
import asyncio
import json
import unittest
from decimal import Decimal
from unittest.mock import AsyncMock, patch

import httpx
import demo
import website
from cryptopay import CryptoPay, invoice_link
from aiohttp.test_utils import AioHTTPTestCase

MINI_APP = "https://t.me/CryptoBot/app?startapp=invoice-demo&mode=compact"
CRYPTOBOT_LOGO = "5361836987642815474"
BOT_CHAT = "https://t.me/CryptoBot?start=IVdemo"


class CryptoPayTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db = AsyncMock()
        self.credit = AsyncMock()
        self.pay = CryptoPay("dummy", self.db, self.credit)
        self.addAsyncCleanup(self.pay.http.aclose)
        self.row = dict(invoice_id="123", payment_ref="DPCTest", amount=Decimal("5.250000"))
        self.db._req.return_value = [self.row]
        self.invoice = dict(invoice_id=123, amount="5.25", asset="USDT", status="paid", payload="DPCTest")

    async def test_create_and_verify(self):
        def gateway(request):
            self.assertEqual(request.headers["Crypto-Pay-API-Token"], "dummy")
            body = json.loads(request.content)
            if request.url.path == "/api/createInvoice":
                self.assertEqual((body["asset"], body["amount"]), ("USDT", "5.25"))
                self.invoice["payload"] = body["payload"]
                self.row["payment_ref"] = body["payload"]
                data = dict(self.invoice, status="active", bot_invoice_url=BOT_CHAT, mini_app_invoice_url=MINI_APP)
            else:
                self.assertEqual(request.url.path, "/api/getInvoices")
                self.assertEqual(body["invoice_ids"], "123")
                data = {"items": [self.invoice, self.invoice]}
            return httpx.Response(200, json={"ok": True, "result": data})

        async with httpx.AsyncClient(transport=httpx.MockTransport(gateway),
                                     base_url=self.pay.http.base_url, headers=self.pay.http.headers) as http:
            self.pay.http = http
            result = await self.pay.create(-1, Decimal("5.25"))
            row = self.db.create_deposit.await_args.args[0]
            self.assertEqual((row["tg_id"], row["method"], row["invoice_id"]), (-1, "cryptobot", "123"))
            self.assertEqual(row["payment_ref"], result["ref"])
            self.assertEqual(row["invoice_url"], MINI_APP)
            self.assertEqual(result["url"], MINI_APP)
            self.assertNotIn("dummy", str(result))
            self.credit.assert_not_awaited()
            await self.pay.reconcile()
            self.credit.assert_awaited_once_with(result["ref"], {"utr": "cryptobot:123"})

    def test_fallback_when_mini_app_link_is_unavailable(self):
        for link in (None, "", "http://t.me/unsafe", "https://t.me.example.invalid/app", "https://["):
            self.assertEqual(invoice_link(dict(mini_app_invoice_url=link, bot_invoice_url=BOT_CHAT)), BOT_CHAT)
        self.assertEqual(invoice_link(dict(pay_url=BOT_CHAT)), BOT_CHAT)
        self.assertIsNone(invoice_link(dict(mini_app_invoice_url="javascript:invalid")))

    async def test_existing_unpaid_invoice_gets_mini_app_url_once(self):
        self.row["invoice_url"] = BOT_CHAT
        active = dict(self.invoice, status="active", mini_app_invoice_url=MINI_APP)
        self.pay.call = AsyncMock(return_value={"items": [active]})
        await self.pay.reconcile()
        self.db._req.assert_awaited_with("PATCH", "/deposits", params={
            "payment_ref":"eq.DPCTest", "status":"eq.waiting", "credited":"eq.false"
        }, body={"invoice_url": MINI_APP})
        self.row["invoice_url"] = MINI_APP
        self.db._req.reset_mock()
        await self.pay.reconcile()
        self.db._req.assert_awaited_once()
        self.credit.assert_not_awaited()

    async def test_mismatches_and_active_invoice_never_credit(self):
        for fields in ({"status":"active"}, {"invoice_id":234}, {"asset":"TON"}, {"amount":"5.24"},
                       {"payload":"another"}, {"amount":"5.250001"}, {"currency_type":"fiat"}):
            self.pay.call = AsyncMock(return_value={"items": [dict(self.invoice, **fields)]})
            await self.pay.reconcile()
        self.credit.assert_not_awaited()

    async def test_expiry_is_conditional(self):
        self.pay.call = AsyncMock(return_value={"items": [dict(self.invoice, status="expired")]})
        await self.pay.reconcile()
        change = self.db._req.await_args
        self.assertEqual(change.kwargs["params"]["credited"], "eq.false")
        self.assertEqual(change.kwargs["body"], {"status": "expired"})
        self.credit.assert_not_awaited()

    async def test_startup_verifies_token_before_enabling(self):
        self.assertFalse(self.pay.ready)
        self.pay.call = AsyncMock(return_value={"app_id": 123})
        self.pay.reconcile = AsyncMock(side_effect=asyncio.CancelledError)
        with self.assertRaises(asyncio.CancelledError):
            await self.pay.watch()
        self.pay.call.assert_awaited_once_with("getMe")
        self.assertTrue(self.pay.ready)

    async def test_invalid_invoice_not_saved(self):
        self.pay.call = AsyncMock(return_value=dict(self.invoice, status="active",
                                                   bot_invoice_url="https://example.invalid"))
        with self.assertRaises(ValueError):
            await self.pay.create(1, Decimal("5.25"))
        self.db.create_deposit.assert_not_awaited()

    async def test_recovery_after_timeout(self):
        self.pay.call = AsyncMock(side_effect=[httpx.ReadTimeout("timeout"), {"items":[self.invoice]}])
        with self.assertRaises(httpx.ReadTimeout):
            await self.pay.reconcile()
        self.credit.assert_not_awaited()
        await self.pay.reconcile()
        self.credit.assert_awaited_once_with("DPCTest", {"utr":"cryptobot:123"})


class WalletTests(AioHTTPTestCase):
    async def get_application(self):
        website._hits.clear()
        return demo.demo_app()

    async def test_wallet_access_limits_and_receipt(self):
        async def post(path, data):
            return await self.client.post("/w/api/" + path, json=data, headers={"X-W":"1"})

        self.assertEqual((await post("cryptobot", {"amount":"5"})).status, 401)
        self.assertEqual((await post("signup", {"name":"Buyer", "email":"pay@example.invalid",
                                                 "password":"sample-only"})).status, 200)
        self.assertEqual((await post("cryptobot", {"amount":"5"})).status, 503)
        gateway = AsyncMock()
        gateway.ready = False
        gateway.create.return_value = {"ref":"DPC1", "usd":"5", "url":MINI_APP}
        with patch.object(website.ctx, "cryptopay", gateway):
            self.assertFalse((await (await self.client.get("/w/api/config")).json())["cryptobot"])
            self.assertEqual((await post("cryptobot", {"amount":"5"})).status, 503)
            gateway.ready = True
            self.assertTrue((await (await self.client.get("/w/api/config")).json())["cryptobot"])
            for raw in ("-1", "NaN", "0", "999999", "5.0000001"):
                self.assertEqual((await post("cryptobot", {"amount":raw})).status, 422)
            r = await post("cryptobot", {"amount":"5", "uid":77})
            self.assertEqual(r.status, 200)
            self.assertEqual((await r.json())["url"], MINI_APP)
            gateway.create.assert_awaited_once_with(-1, Decimal("5"))
            row = dict(payment_ref="DPC1", tg_id=77, credited=False, method="cryptobot", status="waiting")
            website.ctx.db.deposits.append(row)
            url = "/w/api/deposit/DPC1"
            self.assertEqual((await self.client.get(url)).status, 404)
            row["tg_id"] = -1
            self.assertEqual((await (await self.client.get(url)).json())["status"], "waiting")
            row["credited"] = True
            result = await (await self.client.get(url)).json()
            self.assertEqual((result["status"], result["me"]["id"]), ("paid", -1))


class BotInvoiceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        import main
        self.main = main
        website._hits.clear()
        self.gateway = AsyncMock()
        self.gateway.ready = True
        self.state = AsyncMock()
        self.state.get_state.return_value = main.CryptoBotAmount.waiting.state
        self.cb = AsyncMock()
        self.cb.from_user.id = 701
        self.cb.text = "6.25"

    async def test_menu_keeps_methods_separate_and_hides_unavailable_crypto(self):
        main = self.main
        with patch.multiple(main, cryptopay=self.gateway, rzp_enabled=lambda: True,
                            bp_enabled=lambda: True, deposits_enabled=lambda: True,
                            pending_info=AsyncMock(return_value=None), show=AsyncMock()):
            for ready, expected in [(True, ["rz", "bp", "cryptobot", "depc"]),
                                    (False, ["rz", "bp", "depc"])]:
                self.gateway.ready = ready
                await main.cb_dep(self.cb, self.state, {})
                rows = main.show.await_args.args[2].inline_keyboard
                self.assertEqual([[b.callback_data for b in row] for row in rows[:-1]], [[c] for c in expected])

    def test_cryptobot_logo_is_independent_and_editable(self):
        main = self.main
        def button():
            return main.sb("deposit_menu", "cryptobot", "cryptobot")
        with patch.dict(main.EMO, {"pay": "111", "crypto": "222"}, clear=True), \
                patch.dict(main.CE, on=True), patch.dict(main.S.OVR, {}, clear=True):
            self.assertEqual(button().icon_custom_emoji_id, CRYPTOBOT_LOGO)
            self.assertEqual(main.sb("deposit_menu", "crypto", "depc").icon_custom_emoji_id, "222")
            self.assertIn("es:cryptobot", [b.callback_data for row in main.slots_view()[1].inline_keyboard for b in row])
            main.EMO["cryptobot"] = "333"
            self.assertEqual(button().icon_custom_emoji_id, "333")
            main.CE["on"] = False
            self.assertIsNone(button().icon_custom_emoji_id)
            self.assertTrue(button().text.startswith("🦋 "))

    async def test_waiting_invoice_keeps_logo_and_link(self):
        main = self.main
        self.cb.data = "dc:DPC1"
        pending = dict(tg_id=701, payment_ref="DPC1", method="cryptobot", amount=Decimal("6.25"),
                       invoice_url=MINI_APP, expires_at="2099-01-01T00:00:00Z", status="waiting", credited=False)
        with patch.object(main.db, "get_deposit", AsyncMock(return_value=pending)), \
                patch.object(main, "show", AsyncMock()), patch.dict(main.CE, on=True):
            await main.cb_dep_check(self.cb, {"balance": Decimal("0")})
            button = main.show.await_args.args[2].inline_keyboard[0][0]
            self.assertEqual((button.url, button.icon_custom_emoji_id), (MINI_APP, CRYPTOBOT_LOGO))

    async def test_repeated_unpaid_checks_always_show_an_alert(self):
        main = self.main
        self.cb.data = "dc:DPC1"
        pending = dict(tg_id=701, payment_ref="DPC1", method="cryptobot", amount=Decimal("6.25"),
                       status="waiting", credited=False)
        self.gateway.wake = asyncio.Event()
        with patch.object(main.db, "get_deposit", AsyncMock(return_value=pending)), \
                patch.multiple(main, cryptopay=self.gateway, show=AsyncMock(), credit_deposit=AsyncMock()):
            for _ in range(2):
                await main.cb_dep_check(self.cb, {"balance": 0})
            self.assertEqual(self.cb.answer.await_count, 2)
            for answer in self.cb.answer.await_args_list:
                self.assertTrue(answer.kwargs["show_alert"])
                self.assertIn("not confirmed yet", answer.args[0])
            self.assertTrue(self.gateway.wake.is_set())
            main.credit_deposit.assert_not_awaited()

    async def test_manual_check_uses_updated_payment_status(self):
        main = self.main
        self.cb.data = "dc:CC1"
        pending = dict(tg_id=701, payment_ref="CC1", method="crypto", amount=Decimal("5"),
                       status="waiting", credited=False)
        for status, credited, notice in [("waiting", False, "not confirmed"), ("confirming", False, "processed"),
                                         ("expired", False, "Expired"), ("finished", True, "credited")]:
            self.cb.answer.reset_mock()
            with patch.object(main.db, "get_deposit", AsyncMock(side_effect=[
                    pending, dict(pending, status=status, credited=credited)])), \
                    patch.object(main.db, "get_user", AsyncMock(return_value={"balance": 5})), \
                    patch.multiple(main, ccpay=object(), cc_settle=AsyncMock(), show=AsyncMock()):
                await main.cb_dep_check(self.cb, {"balance": 0})
                self.cb.answer.assert_awaited_once()
                self.assertTrue(self.cb.answer.await_args.kwargs["show_alert"])
                self.assertIn(notice, self.cb.answer.await_args.args[0])

    async def test_provider_failure_prompts_retry(self):
        main = self.main
        self.cb.data = "dc:CC1"
        pending = dict(tg_id=701, payment_ref="CC1", method="crypto", credited=False, status="waiting")
        with patch.object(main.db, "get_deposit", AsyncMock(return_value=pending)), \
                patch.multiple(main, ccpay=object(), cc_settle=AsyncMock(side_effect=TimeoutError), show=AsyncMock()):
            await main.cb_dep_check(self.cb, {})
            self.assertTrue(self.cb.answer.await_args.kwargs["show_alert"])
            self.assertIn("try again", self.cb.answer.await_args.args[0])
            main.show.assert_not_awaited()

    async def test_expired_callback_sends_private_feedback(self):
        self.cb.answer.side_effect = self.main.TelegramBadRequest(method=None, message="query is too old")
        await self.main._payment_alert(self.cb, "Payment pending")
        self.cb.bot.send_message.assert_awaited_once_with(701, "Payment pending")

    async def test_bot_invoice_uses_sender_and_shared_limits(self):
        main = self.main
        url = MINI_APP
        self.gateway.create.return_value = dict(ref="DPC1", usd="6.25", url=url)
        with patch.multiple(main, cryptopay=self.gateway, ask=AsyncMock(), answer_in=AsyncMock(),
                            retry_prompt=AsyncMock()):
            await main.cb_cryptobot(self.cb, self.state)
            self.assertEqual(main.ask.await_args.args[2], main.CryptoBotAmount.waiting)
            self.cb.text = "NaN"
            await main.msg_cryptobot_amount(self.cb, self.state)
            main.retry_prompt.assert_awaited_once()
            self.gateway.create.assert_not_awaited()
            self.cb.text = "6.25"
            await main.msg_cryptobot_amount(self.cb, self.state)
            self.gateway.create.assert_awaited_once_with(701, Decimal("6.25"))
            rows = main.answer_in.await_args.args[3].inline_keyboard
            self.assertEqual(rows[0][0].url, url)
            self.assertEqual(rows[0][0].icon_custom_emoji_id, CRYPTOBOT_LOGO)
            self.assertEqual(rows[1][0].callback_data, "dc:DPC1")

    async def test_status_rejects_someone_elses_invoice(self):
        main = self.main
        self.cb.data = "dc:DPC1"
        with patch.object(main.db, "get_deposit", AsyncMock(return_value={"tg_id":123})), \
                patch.object(main, "show", AsyncMock()):
            await main.cb_dep_check(self.cb, {})
            main.show.assert_not_awaited()
            self.cb.answer.assert_awaited_once_with("Not found", show_alert=True)

    async def test_dispatcher_starts_and_stops_one_verifier(self):
        from aiogram import Dispatcher
        dp = Dispatcher()
        gateway = CryptoPay("dummy", AsyncMock(), AsyncMock())
        started = asyncio.Event()
        async def watch():
            started.set()
            await asyncio.Event().wait()
        gateway.watch = watch
        dp.startup.register(gateway.start)
        dp.shutdown.register(gateway.close)
        await dp.emit_startup(bot=AsyncMock())
        await asyncio.wait_for(started.wait(), 1)
        await dp.emit_shutdown(bot=AsyncMock())
        self.assertTrue(gateway.task.done())
        self.assertTrue(gateway.http.is_closed)
