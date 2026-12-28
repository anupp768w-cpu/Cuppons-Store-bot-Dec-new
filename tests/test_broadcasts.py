"""Only synthetic chats are used in these Web Admin integration tests."""
import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, call, patch

from aiogram import Bot
from aiogram.exceptions import TelegramRetryAfter
from aiohttp import web
from aiohttp.test_utils import AioHTTPTestCase

import demo
import broadcasts as bc
import group_cleanup
import webadmin as admin

TEXT = '<tg-emoji emoji-id="5364257510951762757">⚡</tg-emoji> <b>Reseller Panel is Live!</b>\n\nBuy &amp; sell'
STORE_LOGO = "1112223334445556667"  # synthetic saved chatgpt mapping
NOW = datetime.now(timezone.utc) - timedelta(minutes=8)


def message(uid, mid, **changes):
    values = dict(chat=NS(id=uid), message_id=mid, date=NOW, text=bc.plain(TEXT),
                  from_user=NS(id=900), edit_date=None, reply_markup=None)
    return NS(**{**values, **changes})


class FakeDB:
    def __init__(self):
        self.settings = {}
        self.audit = AsyncMock()
        self.all_user_ids = AsyncMock(return_value=[10, 11, 12])
        self.segment_counts = AsyncMock(return_value={"all":3})
        self.logs = [
            dict(id=2, target="all", action="broadcast_done", detail="3 sent, 0 failed, 3 pinned",
                 at=(NOW+timedelta(seconds=30)).isoformat()),
            dict(id=1, target="all", action="broadcast_start", detail=TEXT[:80]+" [pin]",
                 at=(NOW-timedelta(seconds=1)).isoformat())]

    async def get_setting(self, key):
        return self.settings.get(key)

    async def _req(self, method, path, *, params, body=None, prefer=None):
        if path == "/audit_log":
            return self.logs
        assert path == "/settings"
        if method == "POST":
            assert params == {"on_conflict":"key"} and prefer == "resolution=merge-duplicates"
            self.settings.update({i["key"]:i["value"] for i in body})
            return
        prefix = params["key"].removeprefix("like.").removesuffix("*")
        records = [dict(value=self.settings[key]) for key in sorted(self.settings, reverse=True)
                   if key.startswith(prefix)]
        return records[params["offset"]:params["offset"]+params["limit"]]


def app_with_mocks():
    app = web.Application()
    bot = AsyncMock()
    bot.id = 900
    bot.delete_message.return_value = True
    bot.send_message.side_effect = lambda chat_id, **kw: message(chat_id, chat_id+200)
    bot.get_chat.side_effect = lambda chat_id: NS(type="private", id=chat_id, pinned_message=message(chat_id, 888))
    ctx = NS(db=FakeDB(), bot=bot, get_products=None, MARKUPS={}, markup=None, set_runtime=None, E=None)
    admin.setup(app, ctx)
    return app, ctx


class BroadcastTests(AioHTTPTestCase):
    async def get_application(self):
        app, self.ctx = app_with_mocks()
        self.db, self.bot, self.manager = self.ctx.db, self.ctx.bot, self.ctx.broadcasts
        self.path = admin.C.ADMIN_WEB_PATH + "/broadcast"
        token = admin.make_token()
        self.headers = {"Cookie":"adm="+token}
        self.csrf = admin.csrf_for(token)
        return app

    async def post(self, path="", **fields):
        response = await self.client.post(self.path + path, headers=self.headers,
            data={"csrf":self.csrf, **fields}, allow_redirects=False)
        self.assertEqual(response.status, 302)
        await asyncio.gather(*list(self.ctx.bg))
        self.assertFalse(self.manager.busy)
        return response.headers["Location"]

    async def newest(self):
        return (await self.manager.history())[0][0]

    async def test_authorization_and_confirmation(self):
        self.assertEqual((await self.client.get(self.path, allow_redirects=False)).status, 302)
        for path in ("", "/manage", "/recover"):
            r = await self.client.post(self.path+path, headers=self.headers, data={})
            self.assertEqual(r.status, 403)
        await self.post(target="all", text=TEXT, segment="all")
        await self.post(target="all", text=TEXT, segment="invalid", confirm="on")
        await self.post(target="other", text=TEXT, segment="all", confirm="on")
        self.bot.send_message.assert_not_awaited()
        self.assertFalse(self.db.settings)

    async def test_receipts_survive_restart_and_audience_changes(self):
        self.bot.send_message.side_effect = [message(10,31), RuntimeError("blocked"), message(12,78)]
        self.bot.pin_chat_message.side_effect = [RuntimeError("pin"),True]
        await self.post(target="all", segment="buyers", text=TEXT, confirm="on", pin="1")
        row = await self.newest()
        self.assertEqual((row["sent"], row["failed"], row["pinned"], row["pin_failed"]), (2,1,1,1))
        self.db.all_user_ids.return_value = [999]
        self.ctx.broadcasts = self.manager = bc.Manager(self.db, self.bot)
        op = dict(bid=row["id"], revision="1", action="edit", text="<b>New</b>")
        await self.post("/manage", **op)
        self.bot.edit_message_text.assert_not_awaited()
        await self.post("/manage", **op, confirm="yes")
        self.assertEqual(self.bot.edit_message_text.await_args_list, [
            call(chat_id=10,message_id=31,text="<b>New</b>"),
            call(chat_id=12,message_id=78,text="<b>New</b>")])
        await self.post("/manage", bid=row["id"], action="delete", revision="1", confirm="yes")
        self.bot.delete_message.assert_not_awaited()
        await self.post("/manage", bid=row["id"], action="delete", revision="2", confirm="yes")
        self.assertEqual(self.bot.delete_message.await_args_list,
                         [call(chat_id=10,message_id=31),call(chat_id=12,message_id=78)])
        self.assertEqual((await self.newest())["deleted"], 2)
        self.db.all_user_ids.assert_awaited_once_with(segment="buyers")

    async def test_expiry_per_message_and_partial_retry(self):
        self.bot.send_message.side_effect = [message(10,3,date=NOW-timedelta(days=2)),message(11,4),message(12,8)]
        row = await self.manager.send(TEXT, "all", False, False)
        self.bot.delete_message.side_effect = [True, False, True]
        await self.manager.change(row, "delete")
        updated = await self.newest()
        self.assertEqual((updated["expired"],updated["deleted"],updated["failed"]), (1,1,1))
        await self.manager.change(updated, "delete")
        self.assertEqual(self.bot.delete_message.await_args_list, [
            call(chat_id=11,message_id=4),call(chat_id=12,message_id=8),call(chat_id=12,message_id=8)])
        with patch.object(bc.time, "time", return_value=NOW.timestamp()+bc.DELETE_WINDOW):
            with self.assertRaises(bc.InvalidAction):
                await self.manager.change(await self.newest(), "delete")

    async def test_recovery_records_only_matching_pins_and_rechecks_before_delete(self):
        pins = {10:message(10,7), 11:message(11,8,text="Different"),
                12:message(12,9,from_user=NS(id=44)), 13:message(13,10,date=NOW-timedelta(hours=1)),
                14:message(14,11,edit_date=NOW), 15:None, 16:message(16,12)}
        self.db.all_user_ids.return_value = list(pins)
        self.bot.get_chat.side_effect = lambda chat_id: NS(type="private",id=chat_id,pinned_message=pins[chat_id])
        await self.post("/recover", audit_id="1", text=TEXT)
        row = await self.newest()
        self.assertEqual(row["sent"],2)
        self.bot.delete_message.assert_not_awaited()
        self.bot.send_message.assert_not_awaited()
        pins[16] = message(16, 999)
        await self.post("/manage", action="edit", bid=row["id"], revision="1", confirm="yes", text="Change")
        self.bot.edit_message_text.assert_not_awaited()
        await self.post("/manage", action="delete", bid=row["id"], revision="1", confirm="yes")
        self.bot.delete_message.assert_awaited_once_with(chat_id=10,message_id=7)
        self.assertEqual((await self.newest())["failed"],1)

    async def test_unpinned_and_mismatched_recovery(self):
        await self.post("/recover", audit_id="1", text="unrelated")
        self.assertIn("does not match", self.manager.error)
        self.db.logs[1]["detail"] = "no pin"
        await self.post("/recover", audit_id="1", text="no pin")
        self.bot.get_chat.assert_not_awaited()
        self.db.logs[1]["detail"] = TEXT[:80] + " [pin]"
        await self.post("/recover", audit_id="1", text=bc.plain(TEXT))
        self.assertEqual((await self.newest())["sent"],3)

    async def test_group_topic_uses_numeric_id_and_keeps_other_messages_protected(self):
        self.bot.send_message.side_effect = [message(-10042, 33)]
        await self.manager.single(TEXT,"@news",True,True,thread=6)
        self.bot.send_message.assert_awaited_once_with(chat_id="@news",text=TEXT,message_thread_id=6)
        self.bot.pin_chat_message.assert_awaited_once_with(chat_id=-10042,message_id=33,disable_notification=False)
        bot = Bot("900:test")
        bot.session.middleware(group_cleanup.protect_group_messages)
        manager = bc.Manager(self.db,bot)
        with patch.object(bot.session, "make_request",AsyncMock(return_value=True)) as request:
            self.assertFalse(await bot.delete_message(-10042,123))
            await manager.change(await self.newest(),"delete")
            request.assert_awaited_once()
            self.assertEqual(request.await_args.args[1].message_id,33)

    async def test_history_render_and_html_escaping(self):
        await self.manager.single("<b>Hi &amp; welcome</b>", 10,False,False)
        page = await self.client.get(self.path,headers=self.headers)
        self.assertEqual(page.status,200)
        text = await page.text()
        for word in ("Broadcast history","Live preview","Edit broadcast","Delete for everyone",
                     "Scan pinned messages","&lt;b&gt;Hi &amp;amp; welcome&lt;/b&gt;"):
            self.assertIn(word,text)

    async def test_paging_and_retry_after(self):
        self.bot.send_message.side_effect = [TelegramRetryAfter(method=None,message="Wait",retry_after=2),
                                             message(10,3), message(11,5), message(12,6)]
        with patch.object(bc.asyncio, "sleep", AsyncMock()) as wait, patch.object(bc,"BATCH",2):
            row = await self.manager.send(TEXT,"all",False,False)
            self.assertEqual(row["pages"],2)
            wait.assert_any_await(3)
        with patch.object(bc.asyncio,"sleep",AsyncMock()):
            await self.manager.change(row,"delete")
        self.assertEqual(self.bot.delete_message.await_count,3)

    async def test_no_send_when_storage_unavailable_and_busy_guard_resets(self):
        self.db._req = AsyncMock(side_effect=RuntimeError("offline"))
        with patch.object(bc.asyncio,"sleep",AsyncMock()), self.assertLogs(bc.log,level="ERROR"):
            self.manager.start(self.ctx.bg,self.manager.send,TEXT,"all",False,False)
            with self.assertRaises(bc.InvalidAction):
                self.manager.start(self.ctx.bg,self.manager.send,TEXT,"all",False,False)
            await asyncio.gather(*list(self.ctx.bg))
        self.assertFalse(self.manager.busy)
        self.assertTrue(self.manager.error)
        self.bot.send_message.assert_not_awaited()

    async def test_chatgpt_correction_requires_private_admin_and_live_unique_own_stock(self):
        import main
        m = NS(answer=AsyncMock(), from_user=NS(id=55), chat=NS(type="private"))
        p = dict(name="Chat GPT business 1 Month Reedem Link", key="own_0123456789abcdef", stock=1)
        with (patch.object(main.C, "ADMIN_IDS", [56]), patch.object(main, "db", self.db),
              patch.object(main.stock, "catalog", AsyncMock()) as catalog):
            await main.cmd_fixchatgpt(m, self.manager)
            m.from_user.id = 56
            m.chat.type = "group"
            await main.cmd_fixchatgpt(m, self.manager)
            catalog.assert_not_awaited()
            m.answer.assert_not_awaited()
            m.chat.type = "private"
            for rows in ([dict(p, stock=0)], [dict(p, key="api")], [dict(p, name="ChatGPT Business 12M")],
                         [p, dict(p, key="own_9876543210abcdef")]):
                catalog.return_value = {item["key"]: item for item in rows}
                await main.cmd_fixchatgpt(m, self.manager)
                self.assertNotIn("reply_markup", m.answer.await_args.kwargs)
            self.db.all_user_ids.assert_not_awaited()

    async def test_chatgpt_correction_preview_and_receipts(self):
        from decimal import Decimal
        import main
        p = dict(name="Chat GPT business 1 Month Reedem Link", key="own_0123456789abcdef",
                 price=Decimal("3.00"), stock=1, max=1, own=True)
        logo = STORE_LOGO
        m = NS(answer=AsyncMock(), from_user=NS(id=55), chat=NS(type="private", id=55), edit_text=AsyncMock())
        m.answer.return_value = NS(entities=[NS(custom_emoji_id=logo)])
        cb = NS(bot=self.bot, from_user=m.from_user, message=m, answer=AsyncMock())
        with (patch.object(main.C, "ADMIN_IDS", [55]), patch.object(main, "db", self.db),
              patch.object(main, "_gpt_preview", {}), patch.dict(main.CE, on=True),
              patch.dict(main.BRANDS, {"chatgpt": logo}, clear=True),
              patch.object(main.stock, "catalog", AsyncMock(return_value={p["key"]: p}))):
            await main.cmd_fixchatgpt(m, self.manager)
            self.bot.send_message.assert_not_awaited()
            cb.data = m.answer.await_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data
            p["price"] += 1
            await main.cb_send_chatgpt(cb, self.manager)
            await asyncio.gather(*list(main._bg))
            self.bot.send_message.assert_not_awaited()
            m.answer.return_value.entities = []
            await main.cmd_fixchatgpt(m, self.manager)
            self.assertFalse(main._gpt_preview)
            m.answer.return_value.entities = [NS(custom_emoji_id=logo)]
            await main.cmd_fixchatgpt(m, self.manager)
            cb.data = m.answer.await_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data
            self.db.all_user_ids.return_value = [11, 13]  # opt-outs and new signups are excluded
            await asyncio.gather(main.cb_send_chatgpt(cb, self.manager), main.cb_send_chatgpt(cb, self.manager))
            await asyncio.gather(*list(main._bg))
            self.db.all_user_ids.assert_awaited_with(alerts_only=True)
            self.bot.send_message.assert_awaited_once()
            delivery = self.bot.send_message.await_args.kwargs
            self.assertEqual(delivery["chat_id"], 11)
            self.assertEqual(delivery["text"], m.answer.await_args_list[-2].args[0])
            self.assertIn(logo, delivery["text"])
            buy = delivery["reply_markup"].inline_keyboard[0][0]
            self.assertEqual((buy.callback_data, buy.icon_custom_emoji_id), ("p:" + p["key"], logo))
            self.bot.delete_message.assert_not_awaited()
            row = (await self.ctx.alerts.history())[0][0]
            self.assertTrue(row["done"])
            self.assertTrue(row["correction"])
            self.assertEqual(row["product_key"], p["key"])
            with self.assertRaises(bc.InvalidAction):
                await self.manager.change(row, "edit", "other")
            await self.ctx.alerts.change(row, "delete")
            self.bot.delete_message.assert_awaited_once_with(chat_id=11, message_id=211)

    def test_chatgpt_store_and_automatic_alert_logo(self):
        import main
        logo = STORE_LOGO
        other = "1234567890123456789"
        p = dict(name="Chat GPT business 1 Month Reedem Link", key="own_0123456789abcdef",
                 price=3, stock=1, max=1, own=True)
        with (patch.dict(main.CE, on=True), patch.dict(main.BRANDS,
              {"gpt":other, "chatgpt":logo, "crunchyroll":other, p["key"]:other}, clear=True)):
            self.assertIn(f'value="{logo}" data-glyph="🔹">ChatGPT', admin.compose_tools())
            self.assertEqual(main.brand_id(dict(name="Chat GPT Plus")), logo)
            self.assertEqual(main.brand_id(dict(name="Chat-GPT Plus")), logo)
            self.assertEqual(main.brand_id(dict(name="ChatGPT Plus", raw={"emoji_id":"9876543210123456789"})),
                             "9876543210123456789")
            for linear in (False, True):
                self.assertEqual(main.shop_item_btn(p, linear).icon_custom_emoji_id, logo)
            self.assertEqual(main.brand_btn("CHATGPT", [p]).icon_custom_emoji_id, logo)
            self.assertEqual(main.T.simpleicons_slug(p), "openai")
            for sid, extra in (("alert_new", {}), ("alert_stock", {"added":1, "total":1})):
                text, markup = main._alert_content(sid, p, **extra)
                self.assertIn(logo, text)
                self.assertEqual(markup.inline_keyboard[0][0].icon_custom_emoji_id, logo)
            self.assertEqual(main.brand_id(dict(name="Crunchyroll Mega Fan")), other)
            self.assertEqual(main.brand_id(dict(name="Chat GPT Plus 1 Month")), logo)
            self.assertEqual(main.brand_id(dict(name="ChatGPT Pro")), logo)
            self.assertEqual(main.brand_id(dict(name="ChatGPT Business 1M", raw={"emoji_id":other})), logo)
            main.CE["on"] = False
            self.assertIsNone(main.shop_item_btn(p, False).icon_custom_emoji_id)


    def test_chatgpt_without_original_logo_never_uses_stale_alias(self):
        import main
        with patch.dict(main.BRANDS, {"gpt":"111111111111", "crunchyroll":"111111111111"}, clear=True):
            self.assertIsNone(main.brand_id(dict(name="Chat GPT business 1 Month Reedem Link")))
            self.assertNotIn(">ChatGPT</option>", admin.compose_tools())
            main.BRANDS["chatgpt"] = main.BRANDS["crunchyroll"]
            self.assertIsNone(main.brand_id(dict(name="ChatGPT Business")))


class ProductAlertTests(AioHTTPTestCase):
    async def get_application(self):
        import main
        from decimal import Decimal
        app, self.ctx = app_with_mocks()
        self.main = main
        logos = patch.dict(main.BRANDS, {"chatgpt": STORE_LOGO}, clear=True)
        logos.start()
        self.addCleanup(logos.stop)
        self.db, self.bot, self.manager = self.ctx.db, self.ctx.bot, self.ctx.alerts
        self.path = admin.C.ADMIN_WEB_PATH + "/broadcast/alerts"
        token = admin.make_token()
        self.headers = {"Cookie":"adm="+token}
        self.csrf = admin.csrf_for(token)
        self.product = dict(key="public1", name="Chat GPT business 1 Month Reedem Link",
                            stock=3, max=3, price=Decimal("1.10"))
        self.ctx.get_products = AsyncMock(return_value={"public1": self.product})
        self.ctx.render_alert = main._render_resend
        return app

    async def send(self, sid="alert_new", **extra):
        with patch.object(self.main, "db", self.db):
            await self.main._broadcast_alert(self.bot, sid, self.product, **extra)
        self.db.all_user_ids.assert_awaited_with(alerts_only=True)
        return await self.newest()

    async def newest(self):
        return (await self.manager.history())[0][0]

    async def post(self, row, action, **changes):
        payload = dict(csrf=self.csrf, bid=row["id"], revision=str(row["revision"]), action=action, confirm="yes")
        response = await self.client.post(self.path, headers=self.headers, data={**payload, **changes},
                                          allow_redirects=False)
        self.assertEqual(response.status, 302)
        await asyncio.gather(*list(self.ctx.bg))
        return response.headers["Location"]

    async def page(self):
        response = await self.client.get(self.path, headers=self.headers)
        self.assertEqual(response.status, 200)
        return await response.text()

    async def test_alert_history_isolated_and_authenticated(self):
        self.assertEqual((await self.client.get(self.path, allow_redirects=False)).status, 302)
        self.assertEqual((await self.client.post(self.path, headers=self.headers, data={})).status, 403)
        self.assertIn("No recorded alerts", await self.page())
        row = await self.send()
        out = await self.page()
        for label in ("Product Alert History", "New in store", "3 delivered", "Edit alert",
                      "Delete for everyone", "Resend with updated logo", "brands.svg#openai"):
            self.assertIn(label, out)
        self.assertEqual((await self.ctx.broadcasts.history())[0], [])
        await self.post(row, "delete", confirm="no")
        await self.post(row, "delete", revision="5")
        with self.assertRaises(bc.InvalidAction):
            await self.ctx.broadcasts.load(row["id"], "1")
        self.bot.delete_message.assert_not_awaited()
        self.manager.active.add(row["id"])
        try:
            await self.post(row, "delete")
            self.bot.delete_message.assert_not_awaited()
        finally:
            self.manager.active.discard(row["id"])

    async def test_photo_and_text_edit_keep_buy_button_delete_saved_copies(self):
        from aiogram.exceptions import TelegramBadRequest
        self.bot.send_photo.side_effect = [message(10, 501, photo=[NS(file_id="cached")]),
                                           TelegramBadRequest(method=None, message="Invalid image")]
        with patch.object(self.main.T, "logo_src", return_value="original"):
            row = await self.send("alert_stock", added="2", total="3")
        self.assertEqual(self.bot.send_photo.await_args.kwargs["photo"], "cached")
        self.assertEqual(row["sent"], 3)
        self.assertTrue(row["has_photo"])
        await self.post(row, "edit", text="A"*1025)
        await self.post(row, "edit", text="<script>invalid</script>")
        self.bot.edit_message_caption.assert_not_awaited()
        self.db.all_user_ids.return_value = [998]
        await self.post(row, "edit", text="<b>Updated</b>")
        self.assertEqual(self.bot.edit_message_caption.await_args.kwargs["caption"], "<b>Updated</b>")
        self.assertEqual(self.bot.edit_message_text.await_count, 2)
        for op in (self.bot.edit_message_caption, self.bot.edit_message_text):
            kb = op.await_args.kwargs["reply_markup"].inline_keyboard
            self.assertEqual(kb[0][0].callback_data, "p:public1")
            self.assertEqual(kb[0][0].icon_custom_emoji_id, STORE_LOGO)
            self.assertEqual(kb[-1][0].callback_data, "alerts_off")
        await self.post(row, "delete")
        self.bot.delete_message.assert_not_awaited()
        await self.post(await self.newest(), "delete")
        self.assertEqual(self.bot.delete_message.await_args_list,
                         [call(chat_id=10, message_id=501), call(chat_id=11, message_id=211),
                          call(chat_id=12, message_id=212)])
        self.assertEqual((await self.newest())["deleted"], 3)
        self.assertNotIn("Delete for everyone", await self.page())
        self.assertIn("Resend with updated logo", await self.page())

    async def test_resend_after_delete_uses_current_logo_and_only_eligible_original_chats(self):
        self.product["name"] = "Sample product"
        self.bot.send_message.side_effect = [message(10, 99), RuntimeError("blocked"), message(12, 82)]
        with patch.dict(self.main.BRANDS, {"sample":"111111111111"}, clear=True):
            row = await self.send("alert_stock", added="2", total="3")
        self.assertEqual(row["sent"], 2)
        await self.post(row, "delete")
        source = await self.newest()
        self.bot.send_message = AsyncMock(return_value=message(12, 901))
        self.db.all_user_ids.return_value = [11, 12, 13]
        self.product["stock"] = 9
        with patch.dict(self.main.BRANDS, {"sample":"222222222222"}, clear=True):
            await self.post(source, "resend")
            await self.post(source, "resend")
        self.bot.send_message.assert_awaited_once()
        kw = self.bot.send_message.await_args.kwargs
        self.assertEqual(kw["chat_id"], 12)
        self.assertIn("222222222222", kw["text"])
        self.assertIn("Total available: <b>9</b>", kw["text"])
        self.assertNotIn("111111111111", kw["text"])
        self.assertEqual(kw["reply_markup"].inline_keyboard[0][0].icon_custom_emoji_id, "222222222222")
        child = await self.newest()
        self.assertEqual(child["parent"], row["id"])
        await self.post(child, "delete")
        self.bot.delete_message.assert_awaited_with(chat_id=12, message_id=901)

    async def test_sold_out_or_expired_or_changed_price_is_not_sent(self):
        row = await self.send("alert_price", old="3.00", new="2.00", drop=33)
        self.bot.send_message.reset_mock()
        await self.post(row, "resend")
        self.assertIn("sale price", self.manager.error)
        self.product["stock"] = 0
        await self.post(row, "resend")
        self.assertIn("sold out", self.manager.error)
        self.bot.send_message.assert_not_awaited()
        with patch.object(bc.time, "time", return_value=NOW.timestamp()+bc.DELETE_WINDOW):
            await self.post(row, "delete")
            self.assertIn("window has closed", await self.page())
        self.bot.delete_message.assert_not_awaited()

    async def test_private_product_resend_uses_private_catalog_and_live_logo(self):
        import stock
        key = "own_123456789abcdef0"
        self.product.update(key=key, own=True)
        row = await self.send("alert_restock")
        self.bot.send_message.reset_mock()
        self.db.all_user_ids.return_value = [10]
        with patch.object(stock, "catalog", AsyncMock(return_value={key:self.product})) as catalog:
            await self.post(row, "resend")
            catalog.assert_awaited_once_with(self.db, key)
        self.ctx.get_products.assert_not_awaited()
        self.bot.send_message.assert_awaited_once()
        kw = self.bot.send_message.await_args.kwargs
        self.assertIn(STORE_LOGO, kw["text"])
        self.assertEqual(kw["reply_markup"].inline_keyboard[0][0].callback_data, "p:"+key)

    async def test_no_guessing_on_storage_failure_or_ambiguous_photo_result(self):
        with patch.object(self.main.T, "logo_src", return_value="image"):
            self.bot.send_photo.side_effect = TimeoutError("unknown")
            row = await self.send()
        self.bot.send_message.assert_not_awaited()
        self.assertEqual((row["failed"], row["sent"]), (3,0))
        await self.post(row, "resend")
        self.bot.send_message.assert_not_awaited()
        self.db._req = AsyncMock(side_effect=RuntimeError("offline"))
        with patch.object(bc.asyncio, "sleep", AsyncMock()), self.assertRaises(RuntimeError):
            await self.send()
        self.bot.send_message.assert_not_awaited()
        self.assertFalse(self.manager.active)
