"""Offline V61 checks. SQL invariants are exercised separately in stock.sql."""
import json
import unittest
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from aiohttp import web
from aiohttp.test_utils import AioHTTPTestCase
from aiogram import Bot, Dispatcher
from aiogram.types import Message, Update

import demo
import main
import stock
import stock_admin
import webadmin
import resellerapi as ra
import website as site
from db import DBError

KEY = "own_a1b2c3d4e5f60789"
ENTRY = "A1|x & <test>"
PRODUCT = dict(key=KEY, name="My <Pass>", category="My selection", price="2.125000",
               cost="0.5", available=4, sold=1, low_at=2, active=True, launched=True,
               max_qty=3, revision=1, reseller=False, description="30 <days> & support")
PRICE = Decimal(PRODUCT["price"])


def close_task(coro):
    coro.close()


def fake_db(product=PRODUCT):
    async def request(method, path, *, body=None, params=None):
        if path == "/rpc/stock_list":
            assert body["p_key"] in (None, KEY)
            return [product]
        if path == "/rpc/stock_batches":
            return [dict(created_at="2026-01-02", batch="b"*16, ready=4, sold=1, withdrawn=0)]
        if path == "/rpc/stock_manage":
            return dict(key=KEY, count=1, duplicates=0)
        if path == "/rpc/stock_buy":
            assert body["p_key"] == KEY and Decimal(body["p_price"]) == PRICE
            return {"changed": True, "balance": "7.875", "order": dict(
                product_key=KEY, order_id=body["p_id"], charged=PRICE,
                quantity=1, product_name=product["name"], items=[ENTRY],
                cost_usdt="0.5", status="completed", tg_id=body["p_uid"])}
        if path == "/orders" and params:
            return []
        raise AssertionError(path)
    db = AsyncMock()
    db._req.side_effect = request
    return db


class InventoryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = fake_db()

    def test_batch_validation(self):
        self.assertEqual(stock.parse_units("\ufeffA\r\nB\r\n \n"), ["A", "B"])
        self.assertEqual(stock.parse_units("A\nB\n---\nC\nD\n---"), ["A\nB", "C\nD"])
        for text in ("", "\x00", "A"*2001, "ok\n"*501, "---"):
            with self.assertRaises(stock.StockError):
                stock.parse_units(text)
        self.assertEqual(stock.parse_units(ENTRY), [ENTRY])
        self.assertIn("A1|x &amp; &lt;test&gt;", main.items_block([ENTRY], raw=True))
        self.assertIn(ENTRY, main.items_file("sample", [ENTRY], raw=True).data.decode())

    def test_admin_form(self):
        form = stock.parse_form("Demo | Games | 3.991 | 1 | 5 | 2\n30 days")
        self.assertEqual(stock.metadata(form)["description"], "30 days")
        for bad in ({"max_qty": 0}, {"price": "nan"}, {"price": "-1"}, {"price": "0"},
                    {"category": ""}, {"low_at": 100001}, {"description": "d"*401}):
            with self.assertRaises(stock.StockError):
                stock.metadata({**form, **bad})

    async def test_stock_error_privacy_and_edit(self):
        self.db._req.side_effect = DBError("stock error with " + ENTRY)
        with self.assertRaises(stock.StockError) as seen:
            await stock.manage(self.db, "web", "import", KEY, {"items": ENTRY})
        self.assertNotIn(ENTRY, str(seen.exception))
        self.db._req.side_effect = DBError("stale_edit")
        with self.assertRaisesRegex(stock.StockError, "Another admin"):
            await stock.manage(self.db, "web", "edit", KEY, PRODUCT)

    async def test_catalog_public_fields_fixed_price(self):
        p = (await stock.catalog(self.db))[KEY]
        self.assertNotIn("cost", p)
        with patch.object(site.ctx, "markup", main.markup), patch.object(site.ctx, "qty_limit", main.qty_limit):
            public = site._pub(p)
        self.assertEqual(public["category"], PRODUCT["category"])
        self.assertEqual(public["desc"], PRODUCT["description"])
        self.assertEqual(public["max"], 3)
        self.assertNotIn("reseller", public)
        self.assertEqual(main.markup(PRICE, KEY), PRICE)
        self.assertEqual(ra.total_for(p, 2), 2*PRICE)
        t, _ = main.product_screen(p, 1, 321)
        self.assertNotIn("&lt;days&gt;", t)
        self.assertNotIn("support", t.lower())
        self.assertEqual(await stock.catalog(fake_db({**PRODUCT, "active": False})), {})

    async def test_description_shown_after_quantity_and_on_resume(self):
        user = dict(tg_id=321, balance=50, pending_product_key=KEY, pending_qty=2)
        cb = SimpleNamespace(from_user=SimpleNamespace(id=321), data=f"q:{KEY}:2", answer=AsyncMock())
        state = AsyncMock()
        state.get_data.return_value = {"key": KEY}
        self.db.get_user.return_value = user
        with patch.multiple(main, db=self.db, show=AsyncMock(), answer_in=AsyncMock()):
            await main.cb_qty(cb, user, state)
            await main.msg_custom_qty(SimpleNamespace(text="2", from_user=cb.from_user), state, user)
            await main.cb_resume_buy(cb, user, state)
            self.assertEqual(main.show.await_count, 2)
            views = [call.args[1:3] for call in main.show.await_args_list]
            views.append(main.answer_in.await_args.args[2:4])
            for text, buttons in views:
                self.assertIn("Terms of Service", text)
                self.assertIn("30 &lt;days&gt; &amp; support", text)
                self.assertIn("× 2", text)
                pay = buttons.inline_keyboard[0][0]
                self.assertIn("I Agree — Pay Now", pay.text)
                self.assertTrue(pay.callback_data.startswith("buy:"))
                self.assertEqual(buttons.inline_keyboard[-1][0].callback_data, f"pq:{KEY}:2")
            self.assertFalse(any(c.args[1] == "/rpc/stock_buy" for c in self.db._req.await_args_list))

    async def test_changed_description_requires_new_agreement(self):
        p = (await stock.catalog(self.db))[KEY]
        user = dict(tg_id=321, balance=50)
        _, buttons = main.confirm_view(user, p, 1)
        cb = SimpleNamespace(from_user=SimpleNamespace(id=321), answer=AsyncMock(),
                             data=buttons.inline_keyboard[0][0].callback_data)
        db = fake_db({**PRODUCT, "description": "Updated terms"})
        with patch.multiple(main, db=db, show=AsyncMock()):
            await main.cb_buy(cb, user)
            self.assertIn("terms changed", main.show.await_args.args[1])
            self.assertEqual([c.args[1] for c in db._req.await_args_list], ["/rpc/stock_list"])

    async def test_description_and_existing_guide(self):
        p = (await stock.catalog(self.db))[KEY]
        with patch.dict(main.HOWTO, {KEY: "<b>Use once</b>"}):
            text, _ = main.confirm_view({"tg_id": 321, "balance": 50}, p, 1)
            self.assertIn("30 &lt;days&gt; &amp; support\n\n<b>Use once</b>", text)
            p["raw"]["description"] = "Use once"
            self.assertEqual(main.checkout_terms(p), "<b>Use once</b>")
            p["raw"]["description"] = ""
            self.assertEqual(main.checkout_terms(p), "<b>Use once</b>")
        with patch.dict(main.HOWTO, {}, clear=True):
            text, _ = main.confirm_view({"tg_id": 321, "balance": 50}, p, 1)
            self.assertNotIn("Terms of Service", text)
            supplier = dict(p, key="external", own=False, raw={"description": "Supplier metadata"})
            self.assertEqual(main.checkout_terms(supplier), "")

    async def test_catalog_mixed_and_local_only(self):
        other = (await demo.products())["0"]
        with patch.object(main, "db", self.db), patch.object(main.C, "CUPPON_API_KEY", ""), \
                patch.object(main.api, "products", AsyncMock(return_value=[other, dict(other, key=KEY)])) as call, \
                patch.object(main, "_cache", dict(data={}, busy=False, ts=0)):
            self.assertEqual(set(await main.get_products()), {KEY})
            call.assert_not_awaited()
            with patch.object(main.C, "CUPPON_API_KEY", "simulated"):
                mixed = await main.get_products()
                self.assertEqual(set(mixed), {KEY, "0"})
                self.assertEqual(mixed[KEY]["price"], PRICE)
                call.side_effect = RuntimeError("supplier offline")
                self.assertIn(KEY, await main.get_products(force=True))

    async def test_bot_direct_delivery_and_repeated_tap(self):
        p = (await stock.catalog(self.db))[KEY]
        user = SimpleNamespace(id=934, first_name="Test", username="test")
        cb = SimpleNamespace(from_user=user, answer=AsyncMock(), bot=None, data=main.quote_button(934, p, 1, PRICE))
        with patch.multiple(main, db=self.db, get_products=AsyncMock(), show=AsyncMock(), track=Mock(),
                            deliver=AsyncMock(), spawn=close_task), patch.object(main.api, "purchase", AsyncMock()) as buy:
            for _ in range(2):
                await main.cb_buy(cb, {"balance": 10})
            main.get_products.assert_not_awaited()
            buy.assert_not_awaited()
            self.db.reserve.assert_not_awaited()
            main.deliver.assert_awaited_once()
            self.assertEqual(main.deliver.await_args.args[4], [ENTRY])
            self.assertEqual(sum(c.args[1] == "/rpc/stock_buy" for c in self.db._req.await_args_list), 1)

    async def test_purchase_sends_terms_only_on_details_tap(self):
        p = (await stock.catalog(self.db))[KEY]
        user = SimpleNamespace(id=934, first_name="Test", username="test")
        cb = SimpleNamespace(from_user=user, answer=AsyncMock(), bot=AsyncMock())
        with patch.multiple(main, db=self.db, show=AsyncMock(), track=Mock(), spawn=close_task), \
                patch.dict(main.HOWTO, {KEY: "<b>Use once</b>"}), patch.object(main.C, "WELCOME_FX", True):
            cb.data = main.quote_button(user.id, p, 1, PRICE)
            await main.cb_buy(cb, {"balance": 10})
            cb.bot.send_message.assert_awaited_once()
            delivery = cb.bot.send_message.await_args
            self.assertIn("A1|x &amp; &lt;test&gt;", delivery.args[1])
            self.assertNotIn("Use once", delivery.args[1])
            button = delivery.kwargs["reply_markup"].inline_keyboard[0][0]
            self.assertEqual(button.text, "Details")
            self.assertLessEqual(len(button.callback_data.encode()), 64)
            order_id = next(c.kwargs["body"]["p_id"] for c in self.db._req.await_args_list
                            if c.args[1] == "/rpc/stock_buy")
            self.db.get_order.return_value = dict(order_id=order_id, tg_id=user.id, product_key=KEY, status="completed")
            cb.data = button.callback_data
            await main.cb_delivery_details(cb)
            self.db.get_order.assert_awaited_once_with(order_id)
            self.assertEqual(cb.bot.send_message.await_count, 2)
            uid, text = cb.bot.send_message.await_args.args
            self.assertEqual(uid, user.id)
            self.assertIn(main.checkout_terms(p), text)
            self.assertNotIn("Pay Now", text)
            cb.bot.edit_message_text.assert_not_awaited()

    async def test_redelivery_document_with_description_only(self):
        cb = SimpleNamespace(from_user=SimpleNamespace(id=321), answer=AsyncMock(), bot=AsyncMock(), data="of:CH1")
        self.db.get_order.return_value = dict(order_id="CH1", tg_id=321, product_key=KEY, status="completed",
                                              product_name="Test", items=[ENTRY] * 11)
        with patch.object(main, "db", self.db), patch.dict(main.HOWTO, {}, clear=True):
            await main.cb_order_file(cb)
            cb.bot.send_message.assert_not_awaited()
            cb.bot.send_document.assert_awaited_once()
            button = cb.bot.send_document.await_args.kwargs["reply_markup"].inline_keyboard[0][0]
            self.assertEqual(button.text, "Details")
            cb.data = button.callback_data
            await main.cb_delivery_details(cb)
            self.assertIn("30 &lt;days&gt; &amp; support", cb.bot.send_message.await_args.args[1])

    async def test_supplier_details_require_completed_order_and_owner(self):
        cb = SimpleNamespace(from_user=SimpleNamespace(id=321), answer=AsyncMock(), bot=AsyncMock())
        with patch.object(main, "db", self.db), patch.dict(main.HOWTO, {"external": "Guide"}, clear=True):
            await main.deliver(cb.bot, 321, "CH1", "Test", ["code"], fx=False, key="external")
            cb.bot.send_message.assert_awaited_once()
            cb.data = cb.bot.send_message.await_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data
            for uid, status in [(111, "completed"), (321, "pending")]:
                self.db.get_order.return_value = dict(tg_id=uid, product_key="external", status=status)
                await main.cb_delivery_details(cb)
                self.assertTrue(cb.answer.await_args.kwargs["show_alert"])
            cb.bot.send_message.assert_awaited_once()
            self.db.get_order.return_value["status"] = "completed"
            await main.cb_delivery_details(cb)
            self.assertIn("Guide", cb.bot.send_message.await_args.args[1])
            main.HOWTO.clear()
            await main.cb_delivery_details(cb)
            self.assertEqual(cb.bot.send_message.await_count, 2)
            await main.deliver(cb.bot, 321, "CH2", "Test", ["code"], fx=False, key="external")
            self.assertIsNone(cb.bot.send_message.await_args.kwargs.get("reply_markup"))
            self.db._req.assert_not_awaited()

    async def test_website_local_receipt_and_conflict(self):
        supplier, products = AsyncMock(), AsyncMock()
        with patch.multiple(site.ctx, db=self.db, supplier=supplier, get_products=products, markup=main.markup,
                            qty_limit=main.qty_limit, spawn=close_task, feed_purchase=AsyncMock()):
            args = ({"uid": -10, "user": {}}, KEY, 1, "web--10-test")
            r = await site._buy_locked(*args, str(PRICE))
            self.assertEqual(json.loads(r.text)["order"]["items"], [ENTRY])
            self.assertFalse(self.db._req.await_args.kwargs["body"]["p_api"])
            for price, changed in (("1", False), (str(PRICE), True)):
                with patch.object(stock, "buy", AsyncMock(side_effect=DBError("stock_changed"))) as buy:
                    with self.assertRaises(site.WErr) as err:
                        await site._buy_locked(*args, price)
                    self.assertEqual(err.exception.status, 409)
                    self.assertEqual(buy.called, changed)
        supplier.purchase.assert_not_awaited()
        products.assert_not_awaited()

    async def test_reseller_opt_in(self):
        supplier, products = AsyncMock(), AsyncMock()
        with patch.multiple(ra.ctx, db=self.db, get_products=products, supplier=supplier, feed_purchase=None):
            with self.assertRaises(ra.ApiError) as err:
                await ra.op_purchase(34, {"product": KEY}, None)
            self.assertEqual(err.exception.status, 404)
            ra.ctx.db = fake_db({**PRODUCT, "reseller": True})
            status, result = await ra.op_purchase(34, {"product": KEY, "client_ref": "my-test"}, None)
            self.assertEqual(status, 200)
            self.assertEqual(result["order"]["items"], [ENTRY])
            self.assertTrue(ra.ctx.db._req.await_args.kwargs["body"]["p_api"])
            supplier.purchase.assert_not_awaited()
            products.assert_not_awaited()

    async def test_alerts_and_opt_out(self):
        notify, broadcast = AsyncMock(), AsyncMock()
        for kind in ("new", "restock", "stock", "price"):
            event = dict(kind=kind, key=KEY, old_price=3, added=1)
            await stock_admin.dispatch(event, None, self.db, notify, broadcast)
            self.assertEqual(broadcast.await_args.args[1], "alert_"+kind)
        for kind, count in (("low", 2), ("out", 0)):
            db = fake_db({**PRODUCT, "available": count})
            await stock_admin.dispatch(dict(kind=kind, key=KEY), None, db, notify, broadcast)
            self.assertIn(str(count)+" left", notify.await_args.args[1])
        self.assertEqual(notify.await_count, 2)
        with patch.object(main.C, "ALERT_STOCK", False):
            await stock_admin.dispatch(dict(kind="stock", key=KEY, added=2), None, self.db, notify, broadcast)
        self.assertEqual(broadcast.await_count, 4)
        self.db.all_user_ids.return_value = []
        with patch.object(main, "db", self.db):
            await main._broadcast_alert(AsyncMock(), "alert_new", (await stock.catalog(self.db))[KEY])
            self.db.all_user_ids.assert_awaited_once_with(alerts_only=True)

    async def test_alert_queue_ack_and_group(self):
        event = dict(key=KEY, kind="stock", added=2, lease="unique-claim")
        notify, broadcast = AsyncMock(), AsyncMock()
        rpc = AsyncMock(side_effect=[event, [PRODUCT], None])
        with patch.object(stock, "rpc", rpc), patch.object(stock_admin.feed, "_on", return_value=True), \
                patch.object(stock_admin.feed, "post") as post, patch.object(stock_admin.feed, "buy_button", AsyncMock()), \
                patch.object(stock_admin.asyncio, "sleep", AsyncMock(side_effect=RuntimeError("end cycle"))):
            with self.assertRaisesRegex(RuntimeError, "end cycle"):
                await stock_admin.watch(None, self.db, notify, broadcast, 100, Decimal(3))
            post.assert_called_once()
            broadcast.assert_awaited_once()
            self.assertEqual(broadcast.await_args.kwargs, {"added": "2", "total": "4"})
            rpc.assert_awaited_with(self.db, "ack", p_lease=event["lease"])

    async def test_admin_navigation_and_txt(self):
        entries = await stock.rpc(self.db, "batches", p_key=KEY)
        for text, markup in (stock_admin.home([PRODUCT]), stock_admin.detail(PRODUCT),
                             stock_admin.batches(PRODUCT, entries, 0)):
            self.assertNotIn("<Pass>", text)
            for row in markup.inline_keyboard:
                self.assertTrue(all(len(b.callback_data.encode()) <= 64 for b in row))
        doc = SimpleNamespace(file_name="list.txt", file_size=12)
        def download(doc, destination):
            destination.write(b"\xef\xbb\xbfA\nB")
        m = SimpleNamespace(document=doc, bot=SimpleNamespace(download=AsyncMock(side_effect=download)))
        self.assertEqual(await stock_admin.read_upload(m), "A\nB")
        doc.file_name = "bad.bin"
        with self.assertRaises(stock.StockError):
            await stock_admin.read_upload(m)

    async def test_admin_router_authorization_and_import(self):
        dp, bot = Dispatcher(), Bot("1234:test")
        show, ask, retry, answer = (AsyncMock() for _ in range(4))
        dp.include_router(stock_admin.make_router(self.db, lambda uid: uid == 99, show, ask, retry, answer))
        async def message(uid, text):
            msg = Message.model_validate({"date": 1, "message_id": 42, "text": text,
                "chat": {"type": "private", "id": uid}, "from": {"id": uid, "first_name": "Test", "is_bot": False}})
            await dp.feed_update(bot, Update(update_id=77, message=msg))
        try:
            await message(11, "/stock")
            self.db._req.assert_not_called()
            await message(99, "/stock")
            show.assert_awaited_once()
            state = dp.fsm.get_context(bot=bot, chat_id=99, user_id=99)
            await state.set_state(stock_admin.Input.waiting)
            await state.set_data(dict(action="import", key=KEY))
            await message(99, "One\nTwo")
            answer.assert_awaited_once()
            body = self.db._req.await_args_list[-2].kwargs["body"]
            self.assertEqual(body["p_data"]["items"], ["One", "Two"])
            doc = Message.model_validate({"date": 1, "message_id": 43, "chat": {"type": "private", "id": 99},
                "from": {"id": 99, "first_name": "Test", "is_bot": False},
                "document": {"file_id": "id", "file_unique_id": "uid", "file_name": "codes.txt", "file_size": 9}})
            with patch.object(stock_admin, "read_upload", AsyncMock(return_value="From file")):
                await dp.feed_update(bot, Update(update_id=78, message=doc))
            self.assertEqual(answer.await_count, 2)
            body = self.db._req.await_args_list[-2].kwargs["body"]
            self.assertEqual(body["p_data"]["items"], ["From file"])
        finally:
            await bot.session.close()


class WebInventoryTests(AioHTTPTestCase):
    async def get_application(self):
        self.db = fake_db()
        app = web.Application()
        webadmin.setup(app, SimpleNamespace(db=self.db, bot=None, get_products=AsyncMock(), MARKUPS={},
                                           markup=main.markup, set_runtime=None, E=None))
        self.url = main.C.ADMIN_WEB_PATH + "/inventory"
        return app

    async def test_inventory_pages_and_csrf(self):
        r = await self.client.get(self.url, allow_redirects=False)
        self.assertEqual(r.status, 302)
        tok = webadmin.make_token()
        headers = {"Cookie": "adm="+tok}
        for suffix, expected in [("", "Manage"), ("?key=new", "Create draft"), ("?key="+KEY, "Remove unused")]:
            r = await self.client.get(self.url+suffix, headers=headers)
            self.assertEqual(r.status, 200)
            html = await r.text()
            self.assertIn(expected, html)
            self.assertNotIn("<Pass>", html)
            self.assertNotIn(ENTRY, html)
        data = dict(action="import", key=KEY, items=ENTRY)
        r = await self.client.post(self.url, headers=headers, data=data)
        self.assertEqual(r.status, 403)
        data["csrf"] = webadmin.csrf_for(tok)
        r = await self.client.post(self.url, headers=headers, data=data, allow_redirects=False)
        self.assertEqual(r.status, 302)
        self.assertNotIn(ENTRY, r.headers["Location"])
        self.assertEqual(self.db._req.await_args.kwargs["body"]["p_data"]["items"], [ENTRY])
