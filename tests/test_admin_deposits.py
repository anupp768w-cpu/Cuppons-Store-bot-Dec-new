"""Admin reporting uses synthetic records and an isolated HTTP test client."""
import csv
import io
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiohttp import web
from aiohttp.test_utils import AioHTTPTestCase

import demo  # Configure disposable environment before importing the bot.
import admin_deposits as D
import webadmin as W
from db import DBError


def payment(uid=40, **changes):
    ts = "2026-12-01T00:00:00Z"
    row = dict(tg_id=uid, payment_ref=f"REF-{uid}", amount=Decimal("0.100001"), inr_amount=None,
               method="cryptobot", credited=True, status="finished", created_at=ts, credited_at=ts,
               utr="txn-123", users=dict(first_name="Riya <Test>", username="some_user"))
    return {**row, **changes}


class DepositTests(unittest.IsolatedAsyncioTestCase):
    def test_only_wallet_credits_count_and_late_confirmation_wins(self):
        late = payment(credited_at="2026-12-03T01:00:00Z")
        rows = [late, payment(payment_ref="other", method="upi", credited_at=None, amount="3.45"),
                payment(-45, users=None, amount="10", method="binancepay", credited_at="2026-12-02T01:00:00Z"),
                payment(43, credited=False, status="waiting"), payment(44, credited=False, status="failed"),
                payment(40, credited=False, status="finished")]
        report = D.Report(rows, D.options({}))
        self.assertEqual((report.unique, report.count, report.repeat), (2, 3, 1))
        self.assertEqual(report.amount, Decimal("13.550001"))
        self.assertEqual(report.methods["Binance Pay"], Decimal("10"))
        self.assertEqual(report.rows[0], dict(latest=late, total=Decimal("3.550001"), count=2))
        by_amount = D.Report(rows, D.options({"sort": "amount"}))
        self.assertEqual(D.name(by_amount.rows[0]["latest"]), "Web user")
        attempts = D.Report(rows, D.options({"view": "payments"}))
        self.assertEqual(len(attempts.rows), 6)
        self.assertEqual(attempts.amount, report.amount)

    def test_search_and_filters(self):
        for term in ("@Some_User", "RIYA", "40", "Ref-40", "Txn-123"):
            self.assertEqual(D.Report([payment()], D.options({"q": term})).unique, 1)
        self.assertEqual(D.Report([payment()], D.options({"q": "not found"})).unique, 0)
        self.assertEqual(D.filters(D.options({"status": "finished"})), {"credited": "eq.true"})
        self.assertEqual(D.filters(D.options({"status": "waiting"}))["credited"], "eq.false")
        self.assertEqual(D.filters(D.options({"uid": "1,2", "method": "*", "period": "-5"})), {"credited": "eq.true"})
        opts = D.options({"period": "7", "uid": "-45", "method": "binancepay"})
        with patch.object(D, "TZ", timezone.utc):
            params = D.filters(opts, datetime(2026, 12, 18, 9, tzinfo=timezone.utc))
        self.assertEqual(params["tg_id"], "eq.-45")
        self.assertEqual(params["method"], "eq.binancepay")
        self.assertIn("credited_at.gte.2026-12-12T00:00:00", params["or"])
        self.assertIn("credited_at.is.null,created_at.gte.", params["or"])

    async def test_legacy_relationship_fallback_batches_users(self):
        db = AsyncMock()
        db._fetch_all.side_effect = [DBError("400 PGRST200"), [payment(i, users=None) for i in range(101)]]
        db._req.return_value = [dict(tg_id=32, first_name="Older account", balance=Decimal("1.03"))]
        report = await D.Report.load(db, {"q": "older account"})
        self.assertEqual(db._req.await_count, 2)
        self.assertEqual(report.rows[0]["latest"]["tg_id"], 32)
        self.assertIn("balance", db._req.await_args.kwargs["params"]["select"])
        self.assertEqual(D.user(report.rows[0]["latest"])["balance"], Decimal("1.03"))

    async def test_optional_report_failure_is_not_an_empty_balance(self):
        db = AsyncMock()
        db._req.side_effect = DBError("503")
        self.assertIsNone(await W.optional_deposits(D.recent(db)))
        self.assertIn("temporarily unavailable", W.deposit_table(None, None))
        db._req.assert_awaited_once()


class DepositPageTests(AioHTTPTestCase):
    async def get_application(self):
        self.db = AsyncMock()
        app = web.Application()
        W.setup(app, SimpleNamespace(db=self.db, bot=None, get_products=None, MARKUPS={},
                                     markup=None, set_runtime=None, E=None))
        self.path = W.C.ADMIN_WEB_PATH + "/deposits"
        self.auth = {"Cookie": "adm=" + W.make_token()}
        return app

    async def test_login_required_for_page_and_export(self):
        for suffix in ("", "?export=csv"):
            result = await self.client.get(self.path + suffix, allow_redirects=False)
            self.assertEqual(result.status, 302)
        self.db._fetch_all.assert_not_awaited()

    async def test_page_history_and_paging_preserve_filters(self):
        self.db._fetch_all.return_value = [payment(i) for i in range(1, 30)]
        response = await self.client.get(self.path + "?q=riya&method=cryptobot", headers=self.auth)
        body = await response.text()
        self.assertEqual(response.status, 200)
        self.assertIn("29 depositors", body)
        self.assertEqual(body.count('class="dep-user"'), W.PAGE)
        self.assertIn("Riya &lt;Test&gt;", body)
        self.assertIn("page=1&amp;view=people&amp;method=cryptobot&amp;q=riya", body)
        self.assertIn("view=payments&amp;method=cryptobot&amp;uid=", body)
        params = self.db._fetch_all.await_args.args[1]
        self.assertEqual(params["credited"], "eq.true")
        self.assertIn("users(first_name,username,balance)", params["select"])

    async def test_current_wallet_is_separate_from_filtered_deposit_totals(self):
        customer = dict(first_name="A", balance=Decimal("0.125913"))
        self.db._fetch_all.return_value = [
            payment(1, users=customer), payment(1, users=customer, payment_ref="second"),
            payment(-2, users={"balance": 0}), payment(3, users=None),
        ]
        url = self.path + "?period=7&method=cryptobot"
        with patch.dict(W.RATE, {"inr": Decimal("100")}):
            body = await (await self.client.get(url, headers=self.auth)).text()
        self.assertIn("<th>Wallet balance</th>", body)
        self.assertEqual(body.count("<strong>0.125913</strong>"), 1)
        self.assertIn("≈ ₹12.59", body)
        self.assertIn("<strong>0.00</strong>", body)
        self.assertIn("Unavailable", body)
        response = await self.client.get(url + "&export=csv", headers=self.auth)
        records = csv.DictReader(io.StringIO((await response.read()).decode("utf-8-sig")))
        users = {r["User ID"]: r for r in records}
        self.assertEqual(users["1"]["Total USDT"], "0.200002")
        self.assertEqual(users["1"]["Wallet balance USDT"], "0.125913")
        self.assertEqual(users["-2"]["Wallet balance USDT"], "0")
        self.assertEqual(users["3"]["Wallet balance USDT"], "")

    async def test_export_is_filtered_audited_and_formula_safe(self):
        rows = [payment(i, users={"first_name": "=cmd"}, utr="+secret") for i in range(30)]
        self.db._fetch_all.return_value = rows + [payment(90, utr="excluded")]
        res = await self.client.get(self.path+"?view=payments&q=secret&export=csv", headers=self.auth)
        self.assertEqual(res.content_type, "text/csv")
        self.assertIn("no-store", res.headers["Cache-Control"])
        output = list(csv.DictReader(io.StringIO((await res.read()).decode("utf-8-sig"))))
        self.assertEqual(len(output), 30)
        self.assertNotIn("Wallet balance USDT", output[0])
        self.assertNotIn("balance", self.db._fetch_all.await_args.args[1]["select"])
        self.assertEqual(output[0]["Name"], "'=cmd")
        self.assertEqual(output[0]["UTR"], "'+secret")
        self.db.audit.assert_awaited_once_with("web", "deposit_export", "transactions", "30 rows")
