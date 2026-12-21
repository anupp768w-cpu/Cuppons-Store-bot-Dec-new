"""Offline checks for shared listings, private-first sales and supplier prices."""
import json
import unittest
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from aiohttp import web
from aiohttp.test_utils import AioHTTPTestCase

import demo
import main
import resellerapi as ra
import stock
import stock_admin
import supplier_pricing as pricing
import webadmin as admin
import website as site
from db import DBError

KEY = "plan_month"
LOCAL = "own_0123456789abcdef"
API = dict(key=KEY, name="Plan_Month", price=Decimal("2"), stock=8, max=8, raw={})
OWN = dict(key=LOCAL, name=" plan   MONTH ", price=Decimal("1.5"), stock=2,
           own=True, max=4, raw={}, reseller=False)


def listing(**changes):
    return stock.merge({KEY: API}, {LOCAL: dict(OWN, **changes)})[KEY]


def discard(task):
    task.close()


class SharedStock(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.dict(pricing.FIXED, {KEY: Decimal("3.25")}, clear=True))

    def test_exact_name_combines_stock_and_preserves_private_price(self):
        p = listing()
        self.assertEqual((p["key"], p["stock"], p["max"]), (KEY, 10, 2))
        self.assertEqual(main.unit_price(p), Decimal("1.5"))
        self.assertEqual(API["stock"], 8)
        self.assertEqual(OWN["stock"], 2)
        with patch.multiple(site.ctx, markup=main.markup, qty_limit=main.qty_limit):
            data = site._pub(p)
            self.assertEqual((data["stock"], data["max"], data["usd"]), (10, 2, 1.5))
            self.assertNotIn(LOCAL, json.dumps(data))
        self.assertEqual(stock.for_reseller(p), API)
        opted = stock.for_reseller(listing(reseller=True))
        self.assertEqual(ra.total_for(opted, 2), Decimal("3"))
        for qty in (0, 2):
            self.assertEqual(main.find_by_hash({KEY: listing(stock=qty)}, main.pkh(LOCAL))["key"], KEY)

    async def test_telegram_selector_keeps_supplier_range_with_four_private_items(self):
        api = dict(API, name="Gemini Plus 12m Links", stock=0, max=500)
        own = dict(OWN, name=api["name"], stock=4, max=10, price=Decimal("2.42"))
        p = stock.merge({KEY: api}, {LOCAL: own})[KEY]
        text, keyboard = main.product_screen(p, 1, 123)
        self.assertIn("4 in stock", text)
        self.assertIn("1–500", text)
        for tier in ("1–19", "20–49", "50–99", "100–500"):
            self.assertIn(tier, text)
        buttons = keyboard.inline_keyboard[:2]
        self.assertEqual([[b.text for b in row] for row in buttons],
                         [["1", "5", "10", "20"], ["30", "50", "100", "500"]])
        self.assertEqual(main.qty_limit(p), 4)
        self.assertEqual(main.quantity_selector_max(own), 10)
        cb = SimpleNamespace(data="pcq:" + KEY, answer=AsyncMock(), from_user=SimpleNamespace(id=123))
        state = AsyncMock()
        with patch.multiple(main, get_products=AsyncMock(return_value={KEY: p}), ask=AsyncMock(),
                            show=AsyncMock(), order_review=AsyncMock(return_value=("review", None))):
            await main.cb_custom_qty(cb, state)
            self.assertIn("500", main.ask.await_args.args[3])
            cb.data = buttons[1][-1].callback_data
            await main.cb_qty(cb, {"balance": 50}, state)
            self.assertIn("Only 4", cb.answer.await_args.args[0])
            self.assertTrue(cb.answer.await_args.kwargs["show_alert"])
            main.order_review.assert_not_awaited()
            cb.data = buttons[0][0].callback_data
            await main.cb_qty(cb, {"balance": 50}, state)
            main.order_review.assert_awaited_once_with({"balance": 50}, p, 1)

    def test_category_stays_with_listing_but_terms_follow_delivery(self):
        own = dict(OWN, raw={"category": "My products", "description": "Private terms"}, reseller=True)
        for raw in ({"category": "Premium Plans"}, {"category_name": {"title": "Original Brand"}}, {}):
            api = dict(API, raw=raw)
            original = {KEY: api}
            for left in (2, 0, 1):
                merged = stock.merge(original, {LOCAL: dict(own, stock=left)})
                p = merged[KEY]
                self.assertEqual(list(main.groups(merged)), list(main.groups(original)))
                self.assertEqual(main.T.category_of(stock.for_reseller(p)), main.T.category_of(api))
                with patch.multiple(site.ctx, markup=main.markup, qty_limit=main.qty_limit):
                    self.assertEqual(site._pub(p)["category"], site._pub(api)["category"])
                    self.assertEqual(site._pub(p)["desc"], "Private terms" if left else "")
                self.assertEqual(main.checkout_terms(p), "Private terms" if left else "")

    async def test_first_private_publish_is_stock_update_for_existing_api_product(self):
        suppliers = AsyncMock()
        for available, expected in ((8, "alert_stock"), (0, "alert_restock")):
            suppliers.return_value = {KEY: dict(API, stock=available)}
            broadcast = AsyncMock()
            with patch.object(stock, "catalog", AsyncMock(return_value={LOCAL: OWN})), \
                    patch.object(stock_admin.feed, "_on", return_value=True), \
                    patch.object(stock_admin.feed, "post") as post, \
                    patch.object(stock_admin.feed, "buy_button", AsyncMock()) as button:
                await stock_admin.dispatch(dict(kind="new", key=LOCAL, added=2), None, None,
                                           AsyncMock(), broadcast, get_suppliers=suppliers)
                broadcast.assert_awaited_once()
                _, kind, p = broadcast.await_args.args
                self.assertEqual(kind, expected)
                self.assertEqual((p["key"], p["stock"], main.unit_price(p)), (KEY, available+2, OWN["price"]))
                if available:
                    self.assertEqual(broadcast.await_args.kwargs, {"added": "2", "total": "10"})
                post.assert_called_once()
                button.assert_awaited_once_with(p)
                self.assertIn("Stock Added!", post.call_args.args[0])
                self.assertIn(f"+2 added · <b>{available+2}</b>", post.call_args.args[0])

    async def test_only_genuinely_new_product_gets_launch_alert(self):
        with patch.object(stock, "catalog", AsyncMock(return_value={LOCAL: OWN})), \
                patch.object(stock_admin.feed, "_on", return_value=False):
            for suppliers, expected in (
                    (AsyncMock(return_value={KEY: dict(API, name="Unrelated")}), "alert_new"),
                    (AsyncMock(side_effect=TimeoutError()), "alert_stock")):
                broadcast = AsyncMock()
                await stock_admin.dispatch(dict(kind="new", key=LOCAL, added=2), None, None,
                                           AsyncMock(), broadcast, get_suppliers=suppliers)
                self.assertEqual(broadcast.await_args.args[1], expected)

    async def test_no_duplicate_launch_or_restock_after_private_sellout(self):
        db = AsyncMock()
        db.get_setting.return_value = '{"other": {}}'
        with patch.multiple(main, db=db, get_products=AsyncMock(), _broadcast_alert=AsyncMock()):
            main.get_products.return_value = {KEY: listing()}
            await main.run_alerts(None)
            baseline = db.set_setting.await_args.args[1]
            self.assertEqual(json.loads(baseline)[KEY]["n"], API["stock"])
            main.get_products.return_value = {KEY: listing(stock=0)}
            for state in (baseline, '{"other": {}}'):
                db.get_setting.return_value = state
                await main.run_alerts(None)
            main._broadcast_alert.assert_not_awaited()

    def test_full_supplier_name_in_telegram_inventory_editor(self):
        form = stock.parse_form("Plus | 30 days | Software | 2 | 1 | 2 | 3")
        self.assertEqual(stock.metadata(form)["name"], "Plus | 30 days")

    def test_different_duration_and_ambiguous_supplier_are_not_guessed(self):
        self.assertEqual(len(stock.merge({KEY: API}, {LOCAL: dict(OWN, name="Plan Month 2")})), 2)
        duplicate = dict(API, key="other")
        self.assertEqual(len(stock.merge({KEY: API, "other": duplicate}, {LOCAL: OWN})), 3)

    async def test_fresh_inventory_and_api_outage(self):
        db = AsyncMock()
        row = dict(OWN, active=True, max_qty=4, category="Plans", description="", available=2)
        db._req.return_value = [row]
        cache = dict(data={KEY: API}, busy=False, ts=0)
        with patch.multiple(main, db=db, _cache=cache), patch.object(main.C, "CUPPON_API_KEY", "test"), \
                patch.object(main.api, "products", AsyncMock(return_value=[API])) as products:
            self.assertEqual(list(await main.get_products(force=True)), [KEY])
            row["available"] = 0
            self.assertEqual((await main.get_products(force=True))[KEY]["stock"], 8)
            row["available"] = 1
            products.side_effect = TimeoutError()
            self.assertEqual((await main.get_products(force=True))[KEY]["stock"], 1)
            db._req.side_effect = DBError("offline")
            with self.assertRaises(DBError):
                await main.get_products(force=True)

    async def test_website_sells_private_first_then_fixed_price_for_two_api_units(self):
        db, supplier = AsyncMock(), AsyncMock()
        state = {"left": 1}
        async def products(force=False):
            return {KEY: listing(stock=state["left"])}
        async def request(method, path, *, body):
            self.assertEqual(method, "POST")
            if path == "/rpc/stock_buy":
                self.assertEqual(body["p_key"], LOCAL)
                self.assertEqual(Decimal(body["p_price"]), OWN["price"])
                self.assertFalse(body["p_api"])
                state["left"] -= 1
                row = dict(order_id=body["p_id"], product_key=LOCAL, product_name=OWN["name"],
                           quantity=1, charged="1.50", cost_usdt="1", items=["local|raw"], status="completed")
                state["order"] = row
                return dict(changed=True, order=row, balance="30")
            if path == "/rpc/web_reserve_order":
                self.assertEqual(body["p_key"], KEY)
                self.assertEqual(body["p_held"], Decimal("6.50"))
                return dict(created=True, order=dict(order_id=body["p_id"]))
            if path == "/rpc/web_finish_order":
                self.assertEqual(body["p_charge"], Decimal("6.50"))
                self.assertEqual(body["p_cost"], Decimal("3.8"))
                row = dict(order_id=body["p_id"], product_key=KEY, quantity=2, charged=body["p_charge"],
                           items=body["p_items"], status="completed")
                return dict(changed=True, order=row, balance="23.5")
            self.fail(path)
        db._req.side_effect = request
        supplier.purchase.return_value = {"order": {"items": ["api1", "api2"], "total_usdt": "3.8"}}
        with patch.multiple(site.ctx, db=db, get_products=products, supplier=supplier, markup=main.markup,
                            qty_limit=main.qty_limit, item_text=str, spawn=discard, feed_purchase=AsyncMock()):
            me = {"uid": -9, "user": {}}
            with self.assertRaises(site.WErr):
                await site._buy_locked(me, KEY, 2, "too-many", "1.50")
            db._req.assert_not_awaited()
            first = await site._buy_locked(me, KEY, 1, "first", "1.50")
            self.assertEqual(json.loads(first.text)["order"]["items"], ["local|raw"])
            supplier.purchase.assert_not_awaited()
            self.assertTrue(await stock.same_product(state["order"], KEY, products))
            with self.assertRaises(site.WErr) as error:
                await site._buy_locked(me, KEY, 1, "old-price", "1.50")
            self.assertEqual(error.exception.status, 409)
            second = await site._buy_locked(me, KEY, 2, "second", "3.25")
            self.assertEqual(json.loads(second.text)["order"]["items"], ["api1", "api2"])
            supplier.purchase.assert_awaited_once_with(KEY, 2, "second")

    async def test_bot_uses_private_delivery_and_never_falls_through_on_race(self):
        db = AsyncMock()
        p = listing()
        cb = SimpleNamespace(from_user=SimpleNamespace(id=123, first_name="Test"), bot=None, answer=AsyncMock())
        db._req.side_effect = [DBError("stock_changed"), dict(changed=True, balance="5", order=dict(
            items=["local"], cost_usdt="1", charged="1.50", product_key=LOCAL))]
        with patch.multiple(main, db=db, show=AsyncMock(), deliver=AsyncMock(), spawn=discard, track=Mock(),
                            get_products=AsyncMock(return_value={KEY: p})), patch.object(main.api, "purchase", AsyncMock()) as buy:
            for _ in range(2):
                cb.data = main.quote_button(123, p, 1, OWN["price"])
                await main.cb_buy(cb, {"balance": 10})
            self.assertEqual(main.deliver.await_count, 1)
            self.assertEqual(main.deliver.await_args.kwargs["key"], LOCAL)
            buy.assert_not_awaited()
            db.reserve.assert_not_awaited()

    async def test_reseller_inventory_requires_opt_in_after_merge(self):
        db = AsyncMock()
        db._req.return_value = dict(changed=True, balance="8", order=dict(order_id="AP1", product_key=LOCAL,
                                    status="completed", charged="1.5", items=["local"]))
        products = AsyncMock(return_value={KEY: listing(reseller=True)})
        with patch.multiple(ra.ctx, db=db, supplier=AsyncMock(), get_products=products, feed_purchase=None):
            code, result = await ra._purchase_locked(10, KEY, 1, "abc")
            self.assertEqual((code, result["order"]["items"]), (200, ["local"]))
            self.assertTrue(db._req.await_args.kwargs["body"]["p_api"])
            self.assertEqual(db._req.await_args.kwargs["body"]["p_key"], LOCAL)
            ra.ctx.supplier.purchase.assert_not_awaited()
            db.reserve.assert_not_awaited()

    async def test_bot_fixed_price_quantity_and_final_charge(self):
        db = AsyncMock()
        db.reserve.return_value = {"created": True}
        db.settle.return_value = {"changed": True, "balance": "8", "order": {"charged": "6.50"}}
        cb = SimpleNamespace(from_user=SimpleNamespace(id=123, first_name="Test"), bot=None, answer=AsyncMock())
        result = {"order": {"items": ["one", "two"], "total_usdt": "2.1"}}
        with patch.multiple(main, db=db, show=AsyncMock(), deliver=AsyncMock(), spawn=discard, track=Mock(),
                            get_products=AsyncMock(return_value={KEY: API})), patch.object(main.api, "purchase", AsyncMock(return_value=result)):
            cb.data = main.quote_button(123, API, 2, Decimal("6.50"))
            await main.cb_buy(cb, {"balance": 15})
            self.assertEqual(db.reserve.await_args.args[-1], Decimal("6.50"))
            self.assertEqual(db.settle.await_args.kwargs["charge"], Decimal("6.50"))


class SupplierPriceAdmin(AioHTTPTestCase):
    async def get_application(self):
        self.enterContext(patch.dict(pricing.FIXED, {}, clear=True))
        self.enterContext(patch.dict(main.MARKUPS, {}, clear=True))
        self.db = AsyncMock()
        app = web.Application()
        admin.setup(app, SimpleNamespace(db=self.db, bot=None, get_products=AsyncMock(return_value={KEY: listing()}),
                                         MARKUPS=main.MARKUPS, markup=main.markup, set_runtime=None, E=None))
        self.path = main.C.ADMIN_WEB_PATH + "/pricing"
        token = admin.make_token()
        self.headers = {"Cookie": "adm=" + token}
        self.fields = {"key": KEY, "csrf": admin.csrf_for(token)}
        return app

    async def test_fixed_reload_percent_and_reset(self):
        async def submit(mode, value, suffix=""):
            res = await self.client.post(self.path+"/product"+suffix, headers=self.headers, allow_redirects=False,
                                         data=dict(self.fields, mode=mode, value=value))
            self.assertEqual(res.status, 302)
        await submit("fixed", "4.123456")
        self.db.get_setting.return_value = self.db.set_setting.await_args.args[1]
        pricing.FIXED.clear()
        await pricing.load(self.db)
        self.assertEqual(pricing.total(API, 2, main.markup), Decimal("8.246912"))
        page = await (await self.client.get(self.path, headers=self.headers)).text()
        self.assertIn("4.123456 USDT fixed", page)
        self.assertIn("Your stock first", page)
        self.assertIn("2 available · Current price 1.50 USDT", page)
        await submit("percent", "12.5")
        self.assertEqual(pricing.total(API, 2, main.markup), Decimal("4.5"))
        await submit("fixed", "3")
        await submit("", "", "/del")
        self.assertNotIn(KEY, pricing.FIXED)
        self.assertNotIn(KEY, main.MARKUPS)

    async def test_stock_shortcut_fills_new_draft_or_reopens_existing_stock(self):
        url = main.C.ADMIN_WEB_PATH + "/inventory?key=new&supplier=" + KEY
        self.db._req.return_value = []
        page = await (await self.client.get(url, headers=self.headers)).text()
        self.assertIn('value="Plan_Month"', page)
        self.db._req.return_value = [OWN]
        res = await self.client.get(url, headers=self.headers, allow_redirects=False)
        self.assertEqual(res.status, 302)
        self.assertTrue(res.headers["Location"].endswith(LOCAL + "#stock-import"))

    async def test_invalid_rules_and_missing_csrf(self):
        for value in ("0", "-2", "nan", "1.0000001", "1e10"):
            await self.client.post(self.path+"/product", headers=self.headers, allow_redirects=False,
                                   data=dict(self.fields, mode="fixed", value=value))
        res = await self.client.post(self.path+"/product", headers=self.headers, data={"key": KEY, "value": "2"})
        self.assertEqual(res.status, 403)
        self.db.set_setting.assert_not_awaited()
        self.db.set_markup.assert_not_awaited()
