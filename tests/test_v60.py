"""Offline checks only. Use demo settings before importing the bot."""
import asyncio
import unittest
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import demo
import main
from cupponhub import delivery, APIUncertain, APIError
from db import DB, DBError


class CheckoutTests(unittest.IsolatedAsyncioTestCase):
    def test_quantities(self):
        for items in [[], ["a"], ["a", ""], ["a", {}], ["a", None]]:
            with self.assertRaises(APIUncertain):
                delivery({"order": {"items": items, "total_usdt": "3"}}, 2)
        self.assertEqual(delivery({"order": {"items": ["a","b"], "total_usdt":"3"}}, 2)[2], 3)

    async def test_price_and_replay(self):
        p = (await demo.products())["0"]
        user = {"tg_id": 123, "balance": 100}
        amount = main.markup(p["price"], p["key"])
        cb = SimpleNamespace(from_user=SimpleNamespace(id=123), answer=AsyncMock(), bot=None)
        with patch.object(main, "show", AsyncMock()), patch.object(main,"get_products",demo.products), \
                patch.object(main,"notify_admins",AsyncMock()), patch.object(main,"db",AsyncMock()) as db, \
                patch.object(main.api,"purchase",AsyncMock(return_value={"order":{"items":[],"total_usdt":3}})) as buy:
            cb.data = main.quote_button(123,p,1,amount-1)
            await main.cb_buy(cb,user)
            db.reserve.assert_not_awaited()
            cb.data = main.quote_button(123,p,1,amount)
            db.reserve.return_value = {"created":True}
            await main.cb_buy(cb,user)
            await main.cb_buy(cb,user)
            self.assertEqual(buy.await_count, 1)
            self.assertEqual(db.settle.await_args.args[1], "review")

    async def test_supplier_uncertainty_survives_retry(self):
        with patch.object(main.api, "_request", AsyncMock(side_effect=[APIError(503,"busy"),APIError(409,"stock")])), \
                patch.object(asyncio,"sleep",AsyncMock()):
            with self.assertRaises(APIUncertain):
                await main.api.purchase("x",1,"test")

    async def test_dashboard_and_optout(self):
        db = object.__new__(DB)
        db._req = AsyncMock(return_value=[])
        self.assertEqual(len(await db.series(14)),14)
        await db.find_user("-35")
        self.assertEqual(db._req.await_args.kwargs["params"]["tg_id"], "eq.-35")
        db._req = AsyncMock(side_effect=DBError("offline"))
        with self.assertRaises(DBError):
            await db.all_user_ids(alerts_only=True)
        self.assertEqual(db._req.await_count,1)

    async def test_timeout_does_not_unclaim(self):
        with patch.object(main,"db",AsyncMock()) as db:
            db.get_deposit.return_value={"tg_id":123,"credited":False,"amount":Decimal("5")}
            db._req.side_effect=TimeoutError
            with self.assertRaises(TimeoutError):
                await main.credit_deposit(None,"DP1",{"utr":"test"})
            db.update_deposit.assert_not_awaited()
            db.adjust_balance.assert_not_awaited()

    async def test_api_incomplete_delivery(self):
        import resellerapi as ra
        db = AsyncMock()
        row = dict(order_id="AP01",product_key="0",quantity=2,status="pending",held=10)
        db.reserve.return_value = {"created":True,"order":row}
        supplier = AsyncMock()
        supplier.purchase.return_value = {"order":{"total_usdt":4,"items":["one"]}}
        with patch.multiple(ra.ctx, db=db, markup=main.markup, supplier=supplier, get_products=demo.products):
            status, response = await ra._purchase_locked(1,"0",2,"test")
            self.assertEqual(status,202)
            self.assertEqual(response["order"]["status"],"processing")
            self.assertEqual(db.settle.await_args.args[1],"review")
            db.adjust_balance.assert_not_awaited()

    async def test_review_pagination(self):
        cb = SimpleNamespace(data="adm_rev:1", answer=AsyncMock())
        with patch.object(main,"_guard",AsyncMock(return_value=True)), patch.object(main,"db",AsyncMock()) as db, \
                patch.object(main,"show",AsyncMock()) as show:
            db.orders_by_status.return_value = [dict(order_id=str(i),product_name="Plan",held=2,tg_id=i) for i in range(9)]
            await main.cb_adm_rev(cb)
            db.orders_by_status.assert_awaited_once_with("review",9,8)
            self.assertEqual([b.callback_data for b in show.await_args.args[2].inline_keyboard[-2]],
                             ["adm_rev:0","adm_rev:1","adm_rev:2"])
