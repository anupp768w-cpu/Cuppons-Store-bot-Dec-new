import hashlib
import hmac
import json
import time
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch
from urllib.parse import urlencode

from aiohttp import web
from aiohttp.test_utils import AioHTTPTestCase
import demo
import main
import invites


class InviteTests(AioHTTPTestCase):
    async def get_application(self):
        app = web.Application()
        app["bot"] = AsyncMock()
        self.db = AsyncMock()
        self.next_step = AsyncMock()
        invites.setup(app, self.db, main.WEB.verify_webapp, self.next_step)
        return app

    def signed(self, age=0):
        fields = {"user": json.dumps({"id": 123}), "auth_date": str(int(time.time())-age)}
        data = "\n".join(f"{k}={v}" for k,v in sorted(fields.items()))
        secret = hmac.digest(b"WebAppData", main.C.BOT_TOKEN.encode(), "sha256")
        return urlencode(dict(fields, hash=hmac.new(secret,data.encode(),hashlib.sha256).hexdigest()))

    async def post(self, **body):
        return await self.client.post('/invite/verify', json=body)

    async def test_auth(self):
        for raw in ("fake",self.signed(600),self.signed()+"x"):
            response = await self.post(init=raw)
            self.assertEqual(response.status,403)
        self.db._req.assert_not_awaited()

    async def test_challenge(self):
        raw = self.signed()
        self.db._req.return_value = [{"tg_id":123}]
        self.assertIn("image",await (await self.post(init=raw)).json())
        self.db.get_user.return_value = {"captcha_hash": invites.digest(123,"ABC234")}
        await self.post(init=raw,answer="wrong")
        self.next_step.assert_not_awaited()
        self.assertFalse(self.db._req.call_args.kwargs["body"]["captcha_ok"])
        await self.post(init=raw,answer="abc234")
        self.next_step.assert_awaited_once()
        self.db._req.return_value = []
        await self.post(init=raw,answer="abc234")
        self.next_step.assert_awaited_once()

    async def test_referral_announcement_only_for_successful_captcha_write(self):
        self.next_step.side_effect = main.invite_captcha_passed
        self.db.get_user.return_value = {"captcha_hash": invites.digest(123, "ABC234"),
                                         "first_name": "Guest", "username": "guest123"}
        self.db._req.side_effect = [[{"tg_id": 123}], [], [{"tg_id": 123}], []]
        with (patch.object(main, "is_admin", return_value=False),
              patch.object(main.feed, "new_member", AsyncMock()) as announce,
              patch.object(main, "invite_join_prompt", AsyncMock()) as prompt):
            raw = self.signed()
            await self.post(init=raw, answer="wrong")
            await self.post(init=raw, answer="ABC234")  # expired or superseded challenge
            announce.assert_not_called()
            prompt.assert_not_awaited()
            response = await self.post(init=raw, answer="abc234")
            self.assertTrue((await response.json())["ok"])
            await self.post(init=raw, answer="abc234")  # stale replay
            announce.assert_awaited_once_with("Guest")
            prompt.assert_awaited_once_with(self.app["bot"], 123)
            self.assertTrue(all(c.kwargs["params"]["captcha_ok"] == "eq.false"
                                for c in self.db._req.await_args_list))

    async def test_signup_feed_respects_invite_gate(self):
        u = SimpleNamespace(id=456, username="guest", first_name="Guest", is_bot=False)
        event = main.Message(message_id=1, date=1, chat={"id":456, "type":"private"}, text="/start")
        handler = AsyncMock()
        with (patch.object(main, "db", self.db), patch.object(main, "is_admin", return_value=False),
              patch.object(main, "notify_new_user", AsyncMock()) as admin,
              patch.object(main, "_is_new", return_value=True), patch.object(main.C, "FORCE_JOIN", False),
              patch.object(main.C, "MAINTENANCE", False), patch.object(main,"invite_gate",AsyncMock()) as gate,
              patch.object(main.feed, "new_member", AsyncMock()) as announce):
            for row in ({"invite_owner":123}, {"invite_owner":123,"captcha_ok":True},
                        {"captcha_ok":True, "invite_risk":"repeat_browser"},
                        {"invite_owner":123,"captcha_ok":True,"verified_at":"now"}, {}):
                with patch.object(main, "_announced", set()):
                    self.db.upsert_user.return_value = row
                    await main.UserMW()._run(handler, event, {"event_from_user":u})
                    if row:
                        announce.assert_not_called()
            self.assertEqual(gate.await_count, 2)
            self.assertEqual(admin.call_count, 5)
            announce.assert_called_once_with("Guest")

    async def test_registration(self):
        u = SimpleNamespace(id=42)
        await invites.register(self.db,u,"123456")
        self.db._req.assert_not_awaited()
        self.db._req.return_value=[{"tg_id": 43}]
        await invites.register(self.db,u,"c"+"1"*32)
        self.assertIn("ignore-duplicates",self.db._req.call_args.kwargs["prefer"])

    async def test_fail_closed(self):
        with patch.object(main,"join_chat",return_value=123), patch.object(main,"is_member",side_effect=TimeoutError()):
            with self.assertRaises(TimeoutError):
                await main.fj_missing(AsyncMock(),42,strict=True)

    async def test_verified_only(self):
        cb = AsyncMock()
        cb.from_user.id = 123456789
        cb.bot.me.return_value = SimpleNamespace(username="store")
        user = {"invite_code":"c"+"b"*32,"bonus_credit":0,"referral_earned":0}
        with patch.object(main,"db",self.db), patch.object(main,"show",AsyncMock()) as show, patch.object(main,"invites_ready",return_value=True):
            self.db._req.return_value={"verified":1,"pending":1,"earned":1}
            await main.cb_ref(cb,user)
            text=show.call_args.args[1]
            self.assertIn(user["invite_code"],text)
            self.assertNotIn(str(cb.from_user.id),text)
            self.assertIn("CAPTCHA",text)
            self.assertIn("USDT",text)
            self.assertNotIn("₹",text)
            self.assertNotIn("REFERRAL_PERCENT",main.C.RUNTIME)
            self.assertNotIn("VERIFIED_INVITES",main.C.RUNTIME)

    @patch.object(main.db, "get_setting", AsyncMock(return_value=None))
    async def test_admin_rewards(self):
        cb, state = AsyncMock(), AsyncMock()
        cb.from_user.id = 42
        with patch.object(main, "is_admin", return_value=True), patch.object(main,"show",AsyncMock()) as show, patch.object(main,"set_runtime",AsyncMock()) as save:
            cb.data = "refadm:edit"
            await main.referral_admin(cb,state)
            labels=[b.text for row in show.call_args.args[2].inline_keyboard for b in row]
            self.assertIn("0.05 USDT", labels)
            cb.data = "refadm:pick:0.05"
            await main.referral_admin(cb,state)
            save.assert_not_awaited()
            cb.data = "refadm:save:0.05"
            await main.referral_admin(cb,state)
            save.assert_awaited_once_with("INVITE_REWARD","0.05","bot:42")
            state.get_data.return_value={"key":"INVITE_REWARD"}
            cb.text="0.000001"
            with patch.object(main,"answer_in",AsyncMock()):
                await main.msg_set_value(cb,state)
            save.assert_awaited_with("INVITE_REWARD","0.000001","bot:42")
            self.assertEqual(main.credit_usdt("0.000001"),"0.000001 USDT")
            for bad in ("0","-1","0.0000001","NaN","Infinity"):
                self.assertFalse(main.C.valid_reward(bad))

    async def test_non_admin(self):
        cb=AsyncMock()
        cb.data="refadm:save:0.10"
        with patch.object(main,"is_admin",return_value=False), patch.object(main,"set_runtime",AsyncMock()) as save:
            await main.referral_admin(cb,AsyncMock())
            save.assert_not_awaited()

    @patch.multiple(main.C, BASE_URL="https://old.example", RENDER_URL="https://example.onrender.com")
    async def test_first_visit(self):
        bot = AsyncMock()
        user = SimpleNamespace(id=789,first_name="Alex",username="alex",is_bot=False)
        message = main.Message(message_id=1, date=1, chat={"type":"private","id":789},
                               text="/start ref_c"+"f"*32).as_(bot)
        self.db._req.return_value = [{"tg_id":123}]
        self.db.upsert_user.return_value={"invite_owner":123,"tg_id":789}
        with patch.object(main,"join_chat",return_value=321), patch.object(main,"db",self.db), \
                patch.object(main,"_is_new",return_value=False), patch.object(main,"is_member",AsyncMock()) as check:
            await main.UserMW()._run(AsyncMock(),message,{"event_from_user":user})
            check.assert_not_awaited()
            button = bot.send_message.call_args.kwargs["reply_markup"].inline_keyboard[0][0]
            self.assertEqual(button.web_app.url,"https://example.onrender.com/invite/verify")
            self.assertEqual(self.db._req.call_args.kwargs["body"]["invite_owner"],123)

    async def test_short_link_and_program(self):
        code="EF101020BADA"
        self.assertEqual(invites.start_code("/start "+code),code)
        self.assertIsNone(invites.start_code("/start 123456789"))
        self.assertIsNone(invites.start_code("/start wl_"+24*"a"))
        self.db._req.return_value=[{"tg_id":123}]
        await invites.register(self.db,SimpleNamespace(id=456),code)
        self.assertEqual(self.db._req.await_args_list[0].kwargs["params"]["invite_alias"],"eq."+code)
        stats={"verified":5,"version":63,"available":"0.02","product":{"name":"A & B"}}
        with patch.object(main.C,"INVITE_REWARD","0.145"):
            text=invites.program_text(stats,0,"https://t.me/shop?start="+code)
        for expected in ["0.1450 USDT","0.0200 USDT","Active referrals",code,"How to earn"]:
            self.assertIn(expected,text)
        self.assertNotIn("₹",text)

    async def test_signals_and_network(self):
        req=SimpleNamespace(remote="8.8.8.8", headers={"X-Forwarded-For":"9.9.9.9, 1.1.1.1"})
        client={"installation":"a"*32}
        with patch.dict(invites.os.environ,INVITE_PROXY_HOPS="0",INVITE_BLOCKED_NETWORKS="1.1.1.0/24"):
            values=invites.referral_signals(req,client)
            self.assertIsNone(values["invite_risk"])
            self.assertNotIn("8.8.8.8",str(values))
            self.assertNotIn("a"*32,str(values))
            self.assertEqual(invites.referral_signals(req,dict(client,virtual=True))["invite_risk"],"virtual_client")
            self.assertEqual(invites.referral_signals(req,{})["invite_risk"],"missing_client")
            req.headers["User-Agent"]="Android sdk_gphone_x86"
            self.assertEqual(invites.referral_signals(req,client)["invite_risk"],"virtual_client")
            invites.os.environ["INVITE_PROXY_HOPS"]="1"
            self.assertEqual(invites.referral_signals(req,client)["invite_risk"],"blocked_network")

    async def test_product_selection(self):
        cb=AsyncMock()
        product={"key":"abc","name":"Test Item"}
        self.db.get_setting.return_value="{}"
        with patch.object(main,"get_products",AsyncMock(return_value={"abc":product})), patch.object(main,"db",self.db), \
                patch.object(main,"show",AsyncMock()) as show:
            await main.reward_product_picker(cb,"products:0")
            choice=show.call_args.args[2].inline_keyboard[0][0].callback_data
            await main.reward_product_picker(cb,choice.removeprefix("refadm:"))
            self.db.set_setting.assert_not_awaited()
            choose=show.call_args.args[2].inline_keyboard[0][0].callback_data
            await main.reward_product_picker(cb,choose.removeprefix("refadm:"))
            self.db.set_setting.assert_awaited_once_with("invite_product",json.dumps(product))

    async def test_membership_change(self):
        change=SimpleNamespace(chat=SimpleNamespace(id=-42,username="group"),
                 new_chat_member=SimpleNamespace(status="left",user=SimpleNamespace(id=2)),
                 old_chat_member=SimpleNamespace(status="member"),bot=AsyncMock(),date=main.datetime.now(main.timezone.utc))
        with patch.object(main,"required_chats",return_value=["@Group"]),patch.object(main,"revoke_guest",AsyncMock()) as revoke:
            await main.referral_membership(change)
            revoke.assert_awaited_once_with(change.bot,2,change.date,"@Group")
            change.chat.username="other"
            await main.referral_membership(change)
            change.bot.get_chat_member.side_effect=TimeoutError
            with self.assertRaises(TimeoutError):
                await main.check_guest(change.bot,2)
            self.assertEqual(revoke.await_count,1)

    async def test_check_guest_requires_admin_and_original_chat(self):
        bot=AsyncMock()
        with patch.object(main,"required_chats",return_value=[-11]), patch.object(main,"revoke_guest",AsyncMock()) as revoke:
            await main.check_guest(bot,77,["-22"])
            bot.get_chat_member.assert_not_awaited()
            bot.get_chat_member.side_effect=[SimpleNamespace(status="left"),SimpleNamespace(status="member")]
            await main.check_guest(bot,77,["-11"])
            revoke.assert_not_awaited()
            bot.get_chat_member.side_effect=[SimpleNamespace(status="left"),SimpleNamespace(status="administrator")]
            await main.check_guest(bot,77,["-11"])
            revoke.assert_awaited_once()

    async def test_risk_decline_only_affects_credit(self):
        bot=AsyncMock()
        guest=main.Message(message_id=1,date=1,chat={"id":456,"type":"private"})
        from aiogram.types import CallbackQuery
        event=CallbackQuery(id="invite",from_user={"id":456,"first_name":"Guest","is_bot":False},
                            data="joinchk",chat_instance="shop",message=guest).as_(bot)
        self.db._req.return_value=0
        with patch.object(main,"db",self.db),patch.object(main,"invites_ready",return_value=True), \
                patch.object(main,"required_chats",return_value=["@demo"]),patch.object(main,"fj_missing",AsyncMock(return_value=[])):
            await main.invite_gate(event,event.from_user,{"tg_id":456,"invite_alias":"ABCDEF123456",
                "invite_owner":123,"balance":0,"total_spent":0,"captcha_ok":True})
            self.assertEqual(self.db._req.call_args.kwargs["body"]["p_chats"],["@demo"])
            bot.send_message.assert_awaited_once()
            self.assertEqual(bot.send_message.call_args.args[0],456)
            keyboard=bot.send_message.call_args.kwargs["reply_markup"].inline_keyboard
            self.assertTrue(any(btn.callback_data=="shop" for row in keyboard for btn in row))
            self.assertFalse(any("USDT" in btn.text for row in keyboard for btn in row if btn.callback_data=="ref"))

    def test_referral_premium_emoji_and_fallback(self):
        slots = ("money", "gift", "pay", "group", "share", "star")
        icons = {slot: str(i) for i, slot in enumerate(slots, 100)}
        with patch.dict(main.EMO, icons, clear=True), patch.dict(main.CE, {"on": True}), patch.dict(main.T.FALLBACK):
            text = invites.program_text({"verified": 0, "version": 64}, 0, "https://t.me/store?start=ABC234")
            for slot, emoji_id in icons.items():
                self.assertIn(f'<tg-emoji emoji-id="{emoji_id}">{main.T.GLYPH[slot]}</tg-emoji>', text)
            main.CE["on"] = False
            plain = invites.program_text({"verified": 0, "version": 64}, 0, "https://t.me/store?start=ABC234")
            self.assertNotIn("<tg-emoji", plain)
            self.assertIn("⭐ <b>How to earn</b>", plain)

    async def test_v64_link_and_earning_steps(self):
        code = "H7J3PM"
        self.assertEqual(invites.start_code("/start "+code.lower()),code)
        self.assertEqual(invites.start_code("/start ref_c"+"a"*32),"c"+"a"*32)
        self.assertIsNone(invites.start_code("/start 123456"))
        self.db._req.return_value=[{"tg_id":123}]
        await invites.register(self.db,SimpleNamespace(id=19),code)
        self.assertEqual(self.db._req.await_args_list[0].kwargs["params"]["invite_short"],"eq."+code)
        cb = AsyncMock()
        cb.from_user.id = 123
        cb.bot.me.return_value = SimpleNamespace(username="store")
        user = {"invite_code":"c"+"a"*32,"invite_alias":"ABCDEF123456","bonus_credit":1}
        self.db._req.return_value={"version":64,"short_code":code,"verified":7,"product":{"name":"Plan"}}
        with patch.object(main,"db",self.db), patch.object(main,"show",AsyncMock()) as show, patch.object(main,"invites_ready",return_value=True):
            await main.cb_ref(cb,user)
        text,keys=show.call_args.args[1:3]
        link="https://t.me/store?start="+code
        self.assertIn(link,text)
        self.assertIn(link, [b.copy_text.text for row in keys.inline_keyboard for b in row if b.copy_text])
        self.assertNotIn(user["invite_alias"],text)
        for term in ("How to earn", "CAPTCHA", "USDT", "Active referrals"):
            self.assertIn(term,text)
        self.assertEqual(text.splitlines()[-2:], [
            "3. Once the invite passes our checks, your reward balance updates automatically.",
            "4. Your referral balance is automatically applied to every eligible purchase.",
        ])
        for term in ("₹", "%", "How much bonus", "Plan", "unused credit", "Duplicate invites"):
            self.assertNotIn(term,text)

    async def test_wallet_original_layout_and_customizations(self):
        cb, state = AsyncMock(), AsyncMock()
        cb.from_user.id = 123
        user = {"tg_id": 123, "balance": "0.1259", "total_spent": 5, "referral_earned": "0.5",
                "invite_short": "AA2345", "bonus_credit": "7.01"}
        with patch.object(main, "show", AsyncMock()) as show, patch.dict(main.S.OVR, {}, clear=True):
            for lang in ("en", *main.S.TR):
                token = main.S.LANG.set(lang)
                try:
                    await main.cb_wallet(cb, user, state)
                    text, keys = show.call_args.args[1:3]
                    self.assertIn("0.1259 USDT", text)
                    if lang == "en":
                        self.assertIn("Available referral credit: <b>7.01 USDT</b>", text)
                        self.assertNotIn("0.50 USDT", text)
                    else:
                        self.assertIn("0.50 USDT", text)
                    self.assertIn("CryptoBot" if lang == "en" else "CC Payment", text)
                    self.assertNotIn("Automatic bonus", text)
                    self.assertNotIn("%", text)
                    self.assertEqual([b.callback_data for row in keys.inline_keyboard for b in row],
                                     ["dep", "ord:0", "redeem", "shop", "home"])
                finally:
                    main.S.LANG.reset(token)
            main.S.OVR["wallet"] = {"text": "My balance {usdt}", "photo": "saved-photo",
                                    "hidden": ["redeem"], "buttons": {"add": "Top up"}}
            await main.cb_wallet(cb, user, state)
            text, keys, photo = show.call_args.args[1:]
            self.assertEqual(text, "My balance 0.1259 USDT")
            self.assertEqual(photo, "saved-photo")
            self.assertIn("Top up", keys.inline_keyboard[0][0].text)
            self.assertNotIn("redeem", [b.callback_data for row in keys.inline_keyboard for b in row])

    async def test_available_credit_is_separate_and_precise(self):
        cb, state = AsyncMock(), AsyncMock()
        cb.from_user.id = 123
        user = {"balance": 0, "total_spent": 0, "referral_earned": "2.00"}
        with patch.object(main, "show", AsyncMock()) as show, patch.dict(main.S.OVR, {}, clear=True):
            for credit in ("0.00", "0.05", "0.000001"):
                await main.cb_wallet(cb, dict(user, bonus_credit=credit), state)
                text = show.call_args.args[1]
                self.assertIn("Cash balance: <b>0.00 USDT</b>", text)
                self.assertIn(f"Available referral credit: <b>{credit} USDT</b>", text)
                self.assertNotIn("2.00 USDT", text)

    async def test_no_usage_guide_in_order_or_settings(self):
        from decimal import Decimal
        self.db._req.return_value = {"credit": "0.06", "percent": 2}
        self.db.get_setting.return_value = '{"name":"Plan"}'
        user = {"tg_id": 123, "balance": 10, "bonus_credit": 1, "invite_short": "ABC234"}
        product = {"key": "own_test", "name": "Plan", "price": Decimal("3"), "own": True}
        with patch.object(main, "db", self.db):
            review, _ = await main.order_review(user, product, 1)
            admin, _ = await main.referral_panel()
        self.assertIn("7.06 USDT", review)
        self.assertNotIn("Referral bonus", review)
        for text in [review, admin]:
            for term in ["₹100", "₹300", "2%", "3%", "Estimated credit", "Bonus rate"]:
                self.assertNotIn(term, text)


class ReferralEmojiTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = self.enterContext(patch.object(main, "db", AsyncMock()))
        self.db.get_setting.return_value = None
        self.original = {"money": "101", "gift": "102", "pay": "103", "refer": "104",
                         "share": "105", "star": "106", "wallet": "107"}
        self.enterContext(patch.dict(main.EMO, self.original, clear=True))
        self.enterContext(patch.dict(main.CE, {"on": True, "fail": 0}))
        self.enterContext(patch.dict(main.T.FALLBACK))
        self.enterContext(patch.dict(invites.PAGE_EMOJIS, clear=True))
        self.cb, self.state = AsyncMock(), AsyncMock()
        self.cb.from_user.id = 42
        self.cb.message = SimpleNamespace(chat=SimpleNamespace(id=42), message_id=7, photo=None)
        self.enterContext(patch.object(main, "is_admin", side_effect=lambda uid: uid == 42))
        self.show = self.enterContext(patch.object(main, "show", AsyncMock()))

    async def test_copy_current_theme_then_keep_all_six_independent_across_restarts(self):
        def page():
            return invites.program_text({"verified": 0, "version": 64}, 0, "link")

        before = page()
        await invites.load_page_emojis(self.db)
        self.assertEqual(page(), before)
        self.assertEqual(invites.PAGE_EMOJIS["group"], "104")  # inherits the refer alias once
        for i, slot in enumerate(("money", "gift", "pay", "group", "share", "star")):
            await invites.set_page_emoji(self.db, slot, str(200+i))
            self.assertIn(f'emoji-id="{200+i}"', page())
            self.assertNotIn(f'emoji-id="{101+i}"', page())
        self.assertEqual(main.EMO, self.original)
        for call in self.db.set_setting.await_args_list:
            self.assertEqual(call.args[0], "referral_emojis")
        expected = page()
        main.EMO.clear()
        invites.PAGE_EMOJIS.clear()
        self.db.get_setting.return_value = self.db.set_setting.await_args.args[1]
        await invites.load_page_emojis(self.db)
        self.assertEqual(page(), expected)
        main.CE["on"] = False
        self.assertNotIn("<tg-emoji", page())
        self.assertIn("⭐ <b>How to earn</b>", page())

    async def test_admin_picker_and_direct_emoji_save_only_to_referrals(self):
        def callbacks(keys):
            return [b.callback_data for row in keys.inline_keyboard for b in row]

        self.assertIn("reficons", callbacks(main.slots_view()[1]))
        self.assertIn("reficons", callbacks((await main.referral_panel())[1]))
        await main.cb_referral_icons(self.cb, self.state)
        self.assertIn("reficon:pay:0:0", callbacks(self.show.await_args.args[2]))
        self.cb.data = "reficon:pay:0:0"
        with patch.object(main, "get_pack", AsyncMock(return_value=[("555", "💳")])):
            await main.cb_referral_icon(self.cb, self.state)
            self.state.set_state.assert_awaited_with(main.EmojiSend.referral)
            self.assertIn("refpick:pay:0:0", callbacks(self.show.await_args.args[2]))
            self.cb.data = "refpick:pay:0:0"
            await main.cb_referral_icon(self.cb, self.state)
        self.assertIn('emoji-id="555"', invites.page_emoji("pay"))
        self.assertIn('emoji-id="103"', main.E("pay"))
        self.assertEqual(main.btn("Pay", icon="pay").icon_custom_emoji_id, "103")
        self.state.get_data.return_value = {"ref_slot": "share"}
        message = main.Message(message_id=8, date=1, chat={"type": "private", "id": 42},
                               from_user={"id": 42, "is_bot": False, "first_name": "Admin"}, text="🔗",
                               entities=[dict(type="custom_emoji", offset=0, length=2, custom_emoji_id="777")])
        main.CE["on"] = False
        with patch.object(main, "answer_in", AsyncMock()):
            await main.msg_referral_icon(message, self.state)
        self.assertFalse(main.CE["on"])
        self.assertEqual(invites.PAGE_EMOJIS["share"], "777")
        self.assertEqual(invites.PAGE_EMOJIS["pay"], "555")
        self.assertEqual(main.EMO, self.original)

    async def test_reject_non_admin_and_unrelated_slots(self):
        self.cb.from_user.id = 789
        self.cb.data = "refpick:gift:0:0"
        await main.cb_referral_icon(self.cb, self.state)
        await main.msg_referral_icon(self.cb, self.state)
        self.cb.from_user.id = 42
        self.cb.data = "refpick:wallet:0:0"
        await main.cb_referral_icon(self.cb, self.state)
        self.db.set_setting.assert_not_awaited()
        self.assertEqual(main.EMO, self.original)
        self.assertFalse(invites.PAGE_EMOJIS)


class TelegramRoutingTests(IsolatedAsyncioTestCase):
    async def test_webhook_follows_render_without_changing_store_url(self):
        bot = AsyncMock()
        dp = SimpleNamespace(resolve_used_update_types=lambda: ["message", "callback_query"])
        with patch.multiple(main.C, BASE_URL="https://store.example", RENDER_URL="https://bot.onrender.com"):
            with self.assertLogs(main.log) as logs:
                await main.register_telegram_webhook(bot, dp, "/webhook/test-path", "test-secret")
            bot.set_webhook.assert_awaited_once_with(
                "https://bot.onrender.com/webhook/test-path", secret_token="test-secret",
                allowed_updates=["message", "callback_query"], drop_pending_updates=False)
            self.assertEqual(main.C.BASE_URL, "https://store.example")
            self.assertNotIn("test-path", str(logs.output))
            self.assertNotIn("test-secret", str(logs.output))

    def test_non_render_urls(self):
        for base in ("https://store.example", ""):
            with patch.multiple(main.C, BASE_URL=base, RENDER_URL=""):
                self.assertEqual(main.C.telegram_base_url(), base)
