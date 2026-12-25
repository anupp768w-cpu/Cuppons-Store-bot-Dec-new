"""Local reseller panel integration tests. No external accounts or payments."""
from collections import defaultdict, deque
from decimal import Decimal
from unittest.mock import AsyncMock, patch

from aiohttp import web
from aiohttp.test_utils import AioHTTPTestCase

import demo
import main
import resellerapi as api
import reseller_panel as panel

BASE = "https://store.example"
PATH = panel.PATH
HEADERS = {"Origin": BASE, "X-Panel": "1"}
UID = 1234
KEY = "own_1234567890abcdef"


class PanelTests(AioHTTPTestCase):
    async def get_application(self):
        self.enterContext(patch.multiple(api.C, BASE_URL=BASE, API_ENABLED=True,
                          API_DISCOUNT=Decimal(15), API_MIN_MARGIN=Decimal(0),
                          MARKUP_PERCENT=Decimal(20), API_RATE=60, MAINTENANCE=False))
        self.enterContext(patch.multiple(api, KEYS={}, BY_USER={}, BLOCKED=set(), _ban_cache={},
                          _dirty={"v":False}, _hits=defaultdict(deque), _fails=defaultdict(deque)))
        self.enterContext(patch.object(api.pricing, "FIXED", {}))
        self.enterContext(patch.object(api, "ctx", AsyncMock()))
        self.db = AsyncMock()
        self.db._req.return_value = []
        self.db.get_user.return_value = {"tg_id":UID, "balance":"42.53"}
        self.catalog = await demo.products()
        self.catalog[KEY] = dict(key=KEY, name="Private", price=Decimal("1.125"),
                                 max=2, stock=4, own=True, reseller=False)
        app = web.Application()
        api.setup(app, db=self.db, get_products=AsyncMock(return_value=self.catalog),
                  supplier=AsyncMock(), markup=main.markup, qty_limit=main.qty_limit,
                  item_text=str, feed_purchase=None)
        self.key = await api.create_key(UID)
        self.token = ""
        return app

    async def call(self, path, data=None, *, token=None, status=200):
        response = await self.client.request("POST" if data is not None else "GET", PATH + path,
            cookies={panel.COOKIE:self.token if token is None else token}, headers=HEADERS, json=data)
        body = await response.json()
        self.assertEqual(response.status, status, body)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        return body

    async def login(self):
        response = await self.client.post(PATH + "/login", json={"key":self.key}, headers=HEADERS)
        self.assertEqual(response.status, 200)
        cookie = response.cookies[panel.COOKIE]
        self.assertTrue(cookie["httponly"] and cookie["secure"])
        self.assertEqual(cookie["samesite"], "Strict")
        self.assertEqual(cookie["path"], PATH)
        self.assertNotIn(self.key, cookie.value + await response.text())
        self.token = cookie.value
        return self.token

    async def test_telegram_link_opens_panel(self):
        _, keyboard = await api._menu(UID)
        link = next(b for row in keyboard.inline_keyboard for b in row if b.text.endswith("Reseller Web Panel"))
        self.assertEqual(link.url, BASE + PATH)
        for path in (PATH, PATH + "/", "/reseller/assets/panel.css", "/reseller/assets/panel.js", "/api/docs"):
            response = await self.client.get(path)
            self.assertEqual(response.status, 200)
            self.assertNotIn(self.key, await response.text())

    async def test_key_instructions_match_the_bot_button(self):
        for buttons, label in [({}, "API"), ({"api": "Keys & Apps"}, "Keys &amp; Apps")]:
            with patch.dict(main.S.OVR, {"home": {"buttons": buttons}}):
                for path in (PATH, "/api/docs"):
                    page = await (await self.client.get(path)).text()
                    self.assertIn(f"<b>{label}</b> → <b>Generate API Key</b>", page)

    async def test_login_and_origin(self):
        await self.call("/products", status=401)
        await self.call("/login", {"key":"invalid"}, status=401)
        response = await self.client.post(PATH + "/login", json={"key":self.key},
                                          headers={**HEADERS,"Origin":"https://other.example"})
        self.assertEqual(response.status, 403)
        await self.login()
        profile = await self.call("/account")
        self.assertEqual(profile["balance"], "42.53")
        self.assertNotIn(self.key, str(profile))
        await self.call("/logout", {})
        await self.call("/account", status=401)

    async def test_revoke_and_rotate(self):
        other = await self.login()
        await self.login()
        await self.call("/revoke", {})
        await self.call("/account", token=other, status=401)
        await self.call("/rotate", {"key":"wrong"}, status=401)
        new_key = (await self.call("/rotate", {"key":self.key}))["key"]
        await self.call("/account", status=401)
        await self.call("/login", {"key":self.key}, status=401)
        self.key = new_key
        await self.login()
        await api.revoke_key(UID)
        await self.call("/products", status=401)

    async def test_access_rules_and_expiry(self):
        await self.login()
        with patch.object(api.C, "API_ENABLED", False):
            await self.call("/products", status=503)
        with patch.object(api.C, "MAINTENANCE", True):
            await self.call("/orders", status=503)
        api.BLOCKED.add(UID)
        await self.call("/quote", {"product":"0","quantity":1}, status=403)
        api.BLOCKED.clear()
        with patch.object(panel, "TTL", 0):
            await self.login()
        await self.call("/products", status=401)

    async def test_product_visibility_and_prices_match_rest_api(self):
        await self.login()
        self.assertNotIn(KEY, [p["key"] for p in (await self.call("/products"))["products"]])
        self.catalog[KEY]["reseller"] = True
        api.pricing.FIXED["1"] = Decimal(8)
        response = await self.client.get("/api/v1/products", headers={"X-API-Key":self.key})
        products = (await self.call("/products"))["products"]
        for product in products:
            product.pop("brand")
        self.assertEqual(products, (await response.json())["products"])
        prices = {p["key"]:p["price_usd"] for p in products}
        self.assertEqual(prices[KEY], "1.125")
        self.assertEqual(prices["1"], "6.8")
        self.assertEqual(prices["0"], "5.0898")

    async def test_confirm_and_replay_same_wallet_order(self):
        await self.login()
        quote = await self.call("/quote", {"product":"0","quantity":2})
        self.assertEqual(quote["total"], "10.1796")
        self.db.reserve.assert_not_awaited()
        self.db.reserve.return_value = {"created":True}
        api.ctx.supplier.purchase.side_effect = demo.purchase
        row = dict(tg_id=UID, quantity=2, product_key="0", order_id="AP0123456789",
                   status="completed", charged="10.1796", items=["one","two"])
        self.db.settle.return_value = dict(order=row, balance="32.3504")
        result = await self.call("/purchase", {"ref":quote["ref"],"total":0,"quantity":10})
        self.assertEqual(result["order"]["items"], ["one","two"])
        self.assertEqual(self.db.reserve.await_args.args[-2:], (2,Decimal("10.1796")))
        self.assertEqual(self.db.reserve.await_args.args[2], f"api-{UID}-{quote['ref']}")
        self.db._req.return_value = [row]
        result = await self.call("/purchase", {"ref":quote["ref"]})
        self.assertTrue(result["idempotent_replay"])
        self.db.reserve.assert_awaited_once()
        api.ctx.supplier.purchase.assert_awaited_once()

    async def test_no_charge_on_changes_or_invalid_quantity(self):
        await self.login()
        for qty in (0, -1, True, 1.5, 100):
            await self.call("/quote", {"product":"0","quantity":qty}, status=422)
        quote = await self.call("/quote", {"product":"0","quantity":1})
        self.catalog["0"]["price"] += 1
        error = await self.call("/purchase", {"ref":quote["ref"]}, status=409)
        self.assertEqual(error["error"]["code"], "price_changed")
        self.catalog["0"]["stock"] = 0
        await self.call("/purchase", {"ref":quote["ref"]}, status=409)
        await self.login()
        await self.call("/purchase", {"ref":quote["ref"]}, status=409)
        self.db.reserve.assert_not_awaited()

    async def test_wallet_and_order_history(self):
        await self.login()
        quote = await self.call("/quote", {"product":"0","quantity":1})
        self.db.reserve.side_effect = RuntimeError("insufficient_balance")
        await self.call("/purchase", {"ref":quote["ref"]}, status=402)
        api.ctx.supplier.purchase.assert_not_awaited()
        row = dict(order_id="AP123456", product_key="0", status="completed", quantity=1,
                   items=["private delivery"], tg_id=UID, idem_key="api-1234-demo")
        self.db._req.return_value = [row]
        page = await self.call("/orders")
        filters = self.db._req.await_args.kwargs["params"]
        self.assertEqual((filters["tg_id"],filters["idem_key"]), ("eq.1234","like.api-*"))
        self.assertNotIn("items", page["orders"][0])
        self.db.get_order.return_value = row
        detail = await self.call("/orders/AP123456")
        self.assertEqual(detail["order"]["items"], row["items"])
        for changes in ({"tg_id":77},{"idem_key":"store-1"}):
            self.db.get_order.return_value = {**row, **changes}
            await self.call("/orders/AP123456", status=404)
