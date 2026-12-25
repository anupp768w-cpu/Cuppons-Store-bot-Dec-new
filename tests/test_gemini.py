import json
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

import demo  # configure the offline bot
import gemini
import main


class GeminiTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = AsyncMock()
        self.db.get_setting.return_value = '{"enabled":true}'
        self.bot = AsyncMock()
        self.bot.me.return_value = SimpleNamespace(username="store")
        self.product = dict(key="own_123456789abcdef0", name="Gemini Plus 12M", active=True, available=2)
        self.issued = dict(state="awarded", first_name="Ananya", items=["private-link"], order_id="GM123",
                           key=self.product["key"], name=self.product["name"])

    def test_logo_and_distinct_credit_rows_with_saved_theme(self):
        stats = dict(verified=2, pending=0, available="0.1000")
        result = dict(state="progress", verified=2)
        saved = {"money": "111", "pay": "111", "gift": "222", "star": "222"}
        with (patch.dict(main.CE, {"on": True}), patch.dict(main.EMO, {"check": "333"}, clear=True),
              patch.dict(main.invites.PAGE_EMOJIS, saved, clear=True),
              patch.object(main.C, "INVITE_REWARD", "0.0500")):
            text = gemini.panel(result, stats, 0, "link")
            self.assertTrue(text.startswith('<tg-emoji emoji-id="5237697610856304903">'))
            self.assertIn('emoji-id="333">✔️</tg-emoji> Per verified invite   <b>0.0500 USDT', text)
            self.assertIn('emoji-id="111">💳</tg-emoji> Referral credits   <b>0.1000 USDT', text)
            self.assertIn("every verified invite, even after 15", text)
            self.assertNotIn("shopping credit", text.lower())
            self.assertEqual(main.invites.PAGE_EMOJIS, saved)
            main.invites.PAGE_EMOJIS["gift"] = "111"
            self.assertIn('emoji-id="333"', main.invites.page_emoji("gift"))
            main.invites.PAGE_EMOJIS["gift"] = "444"
            self.assertIn('emoji-id="444"', main.invites.page_emoji("gift"))
            main.CE["on"] = False
            plain = gemini.panel(dict(state="claimed"), stats, 0, "link")
            self.assertNotIn("<tg-emoji", plain)
            self.assertIn("🎁 Per verified invite", plain)
            self.assertIn("💳 Referral credits", plain)
            self.assertNotIn("shopping credit", plain.lower())

    async def test_progress_and_invite_link(self):
        self.db._req.side_effect = [
            dict(version=64, short_code="ABC234", verified=14, pending=7, available=1),
            dict(state="progress", verified=14)]
        event = AsyncMock()
        event.from_user.id = 42
        event.bot = self.bot
        with (patch.object(main, "db", self.db), patch.object(main, "invites_ready", return_value=True),
              patch.object(main, "show", AsyncMock()) as show):
            await main.cb_ref(event, dict(invite_code="old", bonus_credit=1))
        text, keys = show.await_args.args[1:]
        for expected in ("Gemini Plus 12M", "14/15", "1 more verified friend", "USDT", "CAPTCHA", "Pending"):
            self.assertIn(expected, text)
        self.assertIn("https://t.me/store?start=ABC234", text)
        self.assertNotIn("ref", [b.callback_data for row in keys.inline_keyboard for b in row])
        self.assertEqual(self.db._req.await_args.kwargs["body"], {"p_owner": 42})

    async def test_winner_gets_private_items_and_ordinary_credit_only_one_announcement(self):
        self.db._req.side_effect = [self.issued, dict(state="claimed", order_id="GM123")]
        with (patch.object(main, "db", self.db), patch.object(main, "deliver", AsyncMock()) as deliver,
              patch.object(main.feed, "post") as post):
            await main.notify_invite_reward(self.bot, 42, 0.05)
            again = await gemini.check(self.bot, self.db, 42, deliver)
        self.assertEqual(again, {"state": "claimed", "order_id": "GM123"})
        deliver.assert_awaited_once_with(self.bot, 42, "GM123", self.product["name"], ["private-link"],
                                         key=self.product["key"])
        self.assertIn("referral credit", self.bot.send_message.await_args.args[1])
        post.assert_called_once()
        text, kb = post.call_args.args
        self.assertIn("Gemini Plus 12M", text)
        self.assertIn("A•••a", text)
        self.assertEqual(kb.inline_keyboard[0][0].url, "https://t.me/store?start=gemini_reward")
        for secret in ("private-link", "GM123", "Ananya", self.product["key"]):
            self.assertNotIn(secret, str(post.call_args))

    async def test_waiting_and_restock(self):
        self.db._req.side_effect = [dict(state="waiting"), [42], self.issued]
        deliver = AsyncMock()
        with patch.object(main.feed, "post") as post:
            result = await gemini.check(self.bot, self.db, 42, deliver)
            self.assertIn("Waiting for stock", gemini.progress(result))
            deliver.assert_not_awaited()
            post.assert_not_called()
            with patch.object(gemini.asyncio, "sleep", side_effect=gemini.asyncio.CancelledError):
                with self.assertRaises(gemini.asyncio.CancelledError):
                    await gemini.watch(self.bot, self.db, deliver)
        deliver.assert_awaited_once()
        post.assert_called_once()

    async def test_off_or_unmigrated_does_not_change_credit(self):
        with patch.object(main, "db", self.db), patch.object(main.feed, "post") as post:
            for raw in (None, '{"enabled":false}'):
                self.db.get_setting.return_value = raw
                await main.notify_invite_reward(self.bot, 42, 0.05)
                text = self.bot.send_message.await_args.args[1]
                self.assertIn("referral credit", text)
                self.assertNotIn("Gemini", text)
        post.assert_not_called()
        self.db._req.assert_not_awaited()

    async def test_admin_confirmation_and_switch(self):
        self.db.get_setting.return_value = '{"enabled":false}'
        token = gemini.token(self.product)
        with (patch.object(gemini.stock, "listings", AsyncMock(return_value=[self.product])),
              patch.dict(main.feed.CFG, chat=-100)):
            for action in ("home", "select:"+token, "enable:badtoken"):
                await gemini.admin(self.db, action, "bot:1", True)
            self.db.set_setting.assert_not_awaited()
            await gemini.admin(self.db, "enable:"+token, "bot:1", True)
            key, raw = self.db.set_setting.await_args.args
            self.assertEqual(key, "gemini_reward")
            self.assertEqual(json.loads(raw), dict(enabled=True, key=self.product["key"], name=self.product["name"]))
            self.db.get_setting.return_value = raw
            await gemini.admin(self.db, "off", "bot:1", True)
            self.assertFalse(json.loads(self.db.set_setting.await_args.args[1])["enabled"])
            self.product["name"] = "Gemini other"
            await gemini.admin(self.db, "enable:"+token, "bot:1", True)
            self.assertEqual(self.db.set_setting.await_count, 2)

    async def test_non_admin_cannot_switch(self):
        event = AsyncMock()
        event.data = "refadm:gem:off"
        with patch.object(main, "is_admin", return_value=False), patch.object(gemini, "admin") as admin:
            await main.referral_admin(event, AsyncMock())
        admin.assert_not_called()
