"""Dashboard and directory with synthetic, isolated store data."""
import csv
import html
import io
import json
import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiohttp import web
from aiohttp.test_utils import AioHTTPTestCase

import demo
import webadmin as admin
from db import DB, DBError


class AdminUITests(AioHTTPTestCase):
    async def get_application(self):
        self.db = AsyncMock()
        self.db.stats.return_value = dict(users=1587, orders=105, review=3, revenue=16, cost=7,
                                          balances=11, deposits=21)
        self.db._req.return_value = []
        self.db.search_users.return_value = []
        self.db.list_orders_admin.return_value = []
        app = web.Application()
        admin.setup(app, SimpleNamespace(db=self.db, bot=None, get_products=None, MARKUPS={},
                                         markup=None, set_runtime=None, E=None))
        self.path = admin.C.ADMIN_WEB_PATH
        self.auth = {"Cookie": "adm="+admin.make_token()}
        return app

    async def get(self, path):
        response = await self.client.get(self.path + path, headers=self.auth)
        self.assertEqual(response.status, 200)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        return await response.text()

    async def test_all_time_default_and_daily_export(self):
        db = object.__new__(DB)
        today = datetime.now(timezone.utc).date()
        old = (today - timedelta(days=124)).isoformat()
        orders = [dict(created_at=old, charged="16", cost_usdt=7, product_name="Early", quantity=1)]
        db._fetch_all = AsyncMock(side_effect=[orders, [{"created_at": today.isoformat()}]])
        series, products = await db.sales_report(0, product_days=0)
        self.assertEqual(series[0]["day"], old)
        self.assertEqual(series[0]["revenue"], 16)
        self.assertEqual(series[1]["revenue"], 0)
        self.assertEqual(series[-1]["users"], 1)
        self.assertEqual(products[0]["name"], "Early")
        for call in db._fetch_all.await_args_list:
            self.assertNotIn("created_at", call.args[1])
        self.db.sales_report.return_value = series, products
        with patch.object(admin.stock, "listings", AsyncMock(return_value=[])), patch.dict(admin.RATE, inr=Decimal(90)):
            page = await self.get("/")
        self.db.sales_report.assert_awaited_once_with(0, product_days=0)
        self.assertIn('<option value="0" selected>All time</option>', page)
        self.assertIn("All-time revenue", page)
        self.assertIn("₹1,440", page)
        self.assertIn("16.00 USDT", page)
        self.assertIn('data-interval="Monthly"', page)
        self.assertNotIn('data-spark', page)
        for key in ("recent", "products", "credits", "totals"):
            self.assertIn(f'aria-controls="{key}"', page)
        self.db.series.return_value = series
        rows = list(csv.reader(io.StringIO(await self.get("/?export=csv"))))
        self.db.series.assert_awaited_once_with(0)
        self.assertEqual(rows[1][0], old)
        self.assertEqual(len(rows), len(series) + 1)

    async def test_today_counts_only_elapsed_utc_hours(self):
        db = object.__new__(DB)
        orders = [dict(created_at=f"2026-04-{day}T{hour}:30:00+00:00", product_name=name, quantity=1,
                       charged=value, cost_usdt=1)
                  for day, hour, name, value in [(10, "23", "Yesterday", 12), (11, "00", "First", 2),
                                                 (11, "08", "Second", 3)]]
        db._fetch_all = AsyncMock(side_effect=[orders, [dict(created_at=row["created_at"]) for row in orders]])
        with patch("db.datetime") as clock:
            clock.now.return_value = datetime(2026, 4, 11, 8, 45, tzinfo=timezone.utc)
            series, products = await db.sales_report(2, product_days=1, hourly=True)
        self.assertEqual(len(series), 24 + 9)
        self.assertEqual(series[24]["day"], "2026-04-11T00")
        self.assertEqual(series[-1]["day"], "2026-04-11T08")
        self.assertEqual(sum(r["users"] for r in series[24:]), 2)
        self.assertEqual([p["name"] for p in products], ["First", "Second"])
        self.db.sales_report.return_value = series, products
        with patch.object(admin.stock, "listings", AsyncMock(return_value=[])), patch.dict(admin.RATE, inr=Decimal(90)):
            page = await self.get("/?days=1")
        self.db.sales_report.assert_awaited_once_with(2, product_days=1, hourly=True)
        self.assertIn('<option value="1" selected>Today</option>', page)
        self.assertIn("5.00 USDT", page)
        self.assertIn('data-interval="Hourly"', page)
        self.assertIn("₹450", page)
        self.assertNotIn("17.00 USDT", page)
        self.assertIn('aria-valuemax="1"', admin.trend_chart(series[24:25]))

    async def test_empty_store_has_zero_totals_and_no_invalid_chart(self):
        db = object.__new__(DB)
        db._fetch_all = AsyncMock(return_value=[])
        series, products = await db.sales_report(0, product_days=0)
        self.assertEqual(len(series), 1)
        self.assertEqual(series[0]["orders"], 0)
        self.assertEqual(products, [])
        self.assertIn('aria-valuemax="1"', admin.trend_chart(series))
        self.assertEqual(admin.attention(SimpleNamespace(p="/admin"), 0, []), "")

    async def test_users_graph_is_store_wide_and_filters_persist(self):
        counts = {f"2026-05-{i:02}": i for i in range(1, 8)}
        self.db.user_signups.return_value = counts
        row = dict(tg_id=10, first_name="Name", username=None, balance=1, total_spent=1,
                   is_banned=True, created_at="2026-05-07")
        self.db.search_users.return_value = [row] * (admin.PAGE + 1)
        page = await self.get("/users?q=ABC%26D&banned=1&days=7&page=1")
        self.assertIn("Total users</div><strong>1,587", page)
        self.assertIn("Joined today</span><b>7", page)
        self.assertIn("New in 7 days</span><b>28", page)
        self.assertIn('data-mode="total"', page)
        self.assertIn('page=2&amp;q=ABC%26D&amp;banned=1&amp;days=7', page)
        self.db.user_signups.assert_awaited_once_with(7)
        self.db.search_users.assert_awaited_once_with("ABC&D", admin.PAGE+1, admin.PAGE, True)
        data = json.loads(html.unescape(re.search('data-points="([^"]+)"', page)[1]))
        self.assertEqual(data[0], ["2026-05-01", 1, 1560])
        self.assertEqual(data[-1], ["2026-05-07", 7, 1587])
        self.db.search_users.return_value = []
        empty = await self.get("/users?q=absent&days=7")
        self.assertIn("No users found", empty)
        self.assertIn("Total users</div><strong>1,587", empty)
        self.db.user_signups.side_effect = DBError("offline")
        fallback = await self.get("/users")
        self.assertIn("temporarily unavailable", fallback)
        self.assertIn("Total users</div><strong>1,587", fallback)
        self.db.stats.side_effect = DBError("offline")
        self.assertIn("No users found", await self.get("/users"))

    async def test_report_inputs_are_bounded_and_do_not_include_delivery_items(self):
        db = object.__new__(DB)
        today = datetime.now(timezone.utc)
        old = (today - timedelta(days=8)).isoformat()
        now = today.isoformat()
        db._fetch_all = AsyncMock(side_effect=[
            [dict(created_at=old, charged=2, cost_usdt=0, product_name="Old", quantity=1),
             dict(created_at=now, charged=0, cost_usdt=4, product_name="Gift", quantity=1)],
            [dict(created_at=old), dict(created_at=now), dict(created_at=now)]])
        series, products = await db.sales_report(14, product_days=7)
        self.assertEqual(len(series), 14)
        self.assertEqual(products, [dict(name="Gift", qty=1, revenue=0)])
        self.assertEqual(series[-1]["profit"], -4)
        self.assertEqual(series[-1]["users"], 2)
        self.assertEqual(series[-2]["users"], 0)
        self.assertNotIn("items", db._fetch_all.await_args_list[0].args[1]["select"])
        self.assertEqual(db._fetch_all.await_args.args[1]["select"], "created_at")
        self.db.sales_report.return_value = series, products
        with patch.object(admin.stock, "listings", AsyncMock(return_value=[])):
            page = await self.get("/?days=7&rank=units")
        self.assertIn("Needs attention", page)
        self.assertEqual(re.findall(r'data-measure="(\w+)"', page), ["revenue", "profit", "orders", "users"])
        self.assertIn('data-mode="running"', page)
        self.assertEqual(page.count('class="report-view"'), 4)
        for key in ("recent", "products", "credits", "totals"):
            self.assertIn(f'href="#{key}"', page)
            self.assertIn(f'id="{key}"', page)
        current, prior = (json.loads(html.unescape(re.search(f'data-{attr}="([^"]+)"', page)[1]))
                          for attr in ("points", "previous"))
        self.assertEqual((len(current), len(prior)), (7, 7))
        self.assertLess(prior[-1][0], current[0][0])
        self.assertLess(current[-1][2], 0)
        self.assertEqual(current[-1][3:], [1, 2])
        self.assertEqual(prior[-2][3:], [1, 1])
        self.assertIn("Gift", page)
        self.assertNotIn(">Old<", page)
        self.assertNotIn("NaN", page)
        self.assertIn('href="'+self.path+'/orders?status=review"', page)
        self.db.sales_report.assert_awaited_once_with(14, product_days=7)
        self.db.top_products.assert_not_awaited()

    async def test_export_auth_and_static_allowlist(self):
        for path in ("/", "/users", "/?export=csv"):
            r = await self.client.get(self.path+path, allow_redirects=False)
            self.assertEqual(r.status, 302)
        self.db.series.assert_not_awaited()
        self.db.series.return_value = [dict(day="2026-05-01", revenue=Decimal(10), profit=Decimal(-2),
                                            orders=3, users=8)]
        with patch.dict(admin.RATE, inr=Decimal(90)):
            data = await self.get("/?days=3650&export=csv")
        self.db.series.assert_awaited_once_with(14)
        self.assertEqual(list(csv.reader(io.StringIO(data)))[1],
                         ["2026-05-01","10","-2","900.00","-180.00","3","8"])
        self.db.audit.assert_awaited_once()
        for name in ("admin.css", "admin.js", "dm.woff2", "mark.svg", "brands.svg"):
            r = await self.client.get(self.path+"/ui/"+name)
            self.assertEqual(r.status, 200)
            self.assertTrue(await r.read())
        self.assertEqual((await self.client.get(self.path+"/ui/webadmin.py")).status, 404)

    async def test_inventory_links_and_order_details(self):
        products = [dict(key="own_"+str(i).zfill(16), active=i!=3, launched=True, name=name,
                         category="AI", available=amount, low_at=2, price=2, sold=1, reseller=False)
                    for i,(name,amount) in enumerate([("ChatGPT",1),("Gemini",0),("Canva",3),("ChatGPT old",1)])]
        with patch.object(admin.stock, "listings", AsyncMock(return_value=products)):
            low = await self.get("/inventory?stock=low&q=chat")
            self.assertIn("ChatGPT",low)
            self.assertNotIn("ChatGPT old",low)
            self.assertNotIn("Gemini",low)
            out = await self.get("/inventory?stock=out")
            self.assertIn("Gemini",out)
            self.assertNotIn("ChatGPT",out)
        self.db.list_orders_admin.return_value = [dict(tg_id=12, order_id="ABC", product_name="<script>test",
            quantity=1, status="completed", charged=0, cost_usdt=1, created_at="2026", items=["private-content"])]
        details = await self.get("/orders")
        self.assertIn("Order details",details)
        self.assertIn("-1.00 USDT",details)
        self.assertIn("&lt;script&gt;test",details)
        self.assertNotIn("private-content",details)
