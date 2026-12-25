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
