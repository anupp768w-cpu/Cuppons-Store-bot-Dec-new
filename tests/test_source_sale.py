"""The source ZIP uses the existing Telegram wallet without supplier stock."""
import asyncio
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

from aiohttp import web
from aiohttp.test_utils import AioHTTPTestCase

import demo
import main
import source_sale as sale
import webadmin
from db import DBError


def document(key="one"):
    return NS(file_id="tg-" + key, file_unique_id=key, file_name=key + ".zip")


def database():
    db = AsyncMock()
    settings = {}
    db.get_setting.side_effect = settings.get
    db.set_setting.side_effect = settings.__setitem__
    return db


def fields(item, **changes):
    return {**dict(revision=item["revision"], title="Store Bot", terms="Use <one> & only one.",
                   price="7.25", action="publish"), **changes}


class Checkout(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db = database()
        self.item = await sale.configure(self.db, fields(await sale.attach(self.db, document())))
        self.uid = 42
        self.token = sale.confirmation(self.item, self.uid, main.C.BOT_TOKEN)
        self.cb = NS(from_user=NS(id=self.uid), bot=AsyncMock(), answer=AsyncMock(),
                     data="sourcepay:" + self.token)
        self.enterContext(patch.object(main, "db", self.db))
        self.show = self.enterContext(patch.object(main, "show", AsyncMock()))

    async def pay(self):
        return await sale.checkout(self.db, self.uid, self.token, main.C.BOT_TOKEN)

    async def test_category_direct_terms_and_unpublish(self):
        with patch.object(main, "get_products", AsyncMock(return_value={})):
            await main.shop_screen(self.cb, {})
            self.assertEqual(self.show.await_args.args[2].inline_keyboard[0][0].callback_data, "source")
            await main.cb_source(self.cb, AsyncMock())
            _, text, buttons = self.show.await_args.args
            self.assertIn("Terms of Service", text)
            self.assertIn("&lt;one&gt; &amp;", text)
            self.assertNotIn("Quantity", text)
            self.assertEqual(buttons.inline_keyboard[0][0].callback_data, self.cb.data)
            await sale.configure(self.db, fields(self.item, action="unpublish"))
            await main.shop_screen(self.cb, {})
            self.assertNotIn("Source Code", str(self.show.await_args))
            with self.assertRaises(sale.ListingError):
                await self.pay()
            self.db.reserve.assert_not_awaited()

    async def test_reject_stale_and_cross_account_confirmations(self):
        with self.assertRaises(sale.ListingError):
            await sale.checkout(self.db, 43, self.token, main.C.BOT_TOKEN)
        await sale.configure(self.db, fields(self.item, price="8.50"))
        with self.assertRaises(sale.ListingError):
            await self.pay()
        self.db.reserve.assert_not_awaited()

    async def test_replay_replacement_and_order_ownership(self):
        holds = {}

        async def reserve(uid, oid, ref, p, qty, price):
            self.assertEqual(qty, 1)
            self.assertEqual(str(price), "7.25")
            row = holds.setdefault(ref, dict(tg_id=uid, product_key=p["key"], order_id=oid,
                                             held=price, status="pending", product_name=p["name"]))
            return dict(order=row)

        async def settle(oid, state, **kw):
            row, = holds.values()
            self.assertEqual(oid, row["order_id"])
            row.update(status=state, charged=kw["charge"], items=kw["items"])
            return dict(order=row, changed=True)

        self.db.reserve.side_effect = reserve
        self.db.settle.side_effect = settle
        first, second = await asyncio.gather(self.pay(), self.pay())
        self.assertEqual([first[1], second[1]], [True, False])
        self.db.settle.assert_awaited_once()
        order = first[0]
        draft = await sale.attach(self.db, document("two"))
        self.assertFalse(draft["published"])
        self.assertEqual(await sale.purchased_file(self.db, order, 42), "tg-one")
        with self.assertRaises(sale.ListingError):
            await sale.purchased_file(self.db, order, 43)
        self.db.get_order.return_value = order
        self.cb.data = "of:" + order["order_id"]
        await main.cb_order_file(self.cb)
        self.assertEqual(self.cb.bot.send_document.await_args.args, (42, "tg-one"))
        self.cb.from_user.id = 99
        await main.cb_order_file(self.cb)
        self.cb.bot.send_document.assert_awaited_once()

    async def test_insufficient_funds_and_admin_upload(self):
        self.db.reserve.side_effect = DBError("insufficient_balance")
        await main.cb_sourcepay(self.cb)
        self.cb.bot.send_document.assert_not_awaited()
        self.db.settle.assert_not_awaited()
        msg = NS(chat=NS(type="private"), from_user=NS(id=57), document=document("two"), answer=AsyncMock())
        with patch.object(main.C, "ADMIN_IDS", {42}):
            await main.cmd_sourcezip(msg, AsyncMock())
            self.assertTrue((await sale.load(self.db))["published"])
            msg.from_user.id = 42
            await main.cmd_sourcezip(msg, AsyncMock())
            self.assertFalse((await sale.load(self.db))["published"])


class Panel(AioHTTPTestCase):
    async def get_application(self):
        self.db = database()
        app = web.Application()
        webadmin.setup(app, NS(db=self.db, bot=None, get_products=AsyncMock(), MARKUPS={},
                               markup=None, set_runtime=None, E=None))
        self.path = main.C.ADMIN_WEB_PATH + "/source"
        token = webadmin.make_token()
        self.headers = {"Cookie": "adm=" + token}
        self.csrf = webadmin.csrf_for(token)
        return app

    async def test_publish_requires_zip_price_terms_admin_and_csrf(self):
        self.assertEqual((await self.client.get(self.path, allow_redirects=False)).status, 302)
        res = await self.client.post(self.path, headers=self.headers, data={})
        self.assertEqual(res.status, 403)
        item = await sale.load(self.db)
        with self.assertRaises(sale.ListingError):
            await sale.configure(self.db, fields(item))
        draft = await sale.attach(self.db, document())
        for invalid in [dict(price="0"), dict(price="NaN"), dict(terms=" "), dict(revision="stale")]:
            with self.assertRaises(sale.ListingError):
                await sale.configure(self.db, fields(draft, **invalid))
        response = await self.client.post(self.path, headers=self.headers, data=fields(draft, csrf=self.csrf))
        self.assertEqual(response.status, 200)
        html = await response.text()
        self.assertIn("Unpublish", html)
        self.assertIn("one.zip", html)
        self.assertNotIn("tg-one", html)
        self.assertIn("&lt;one&gt;", html)
        self.assertTrue((await sale.load(self.db))["published"])
