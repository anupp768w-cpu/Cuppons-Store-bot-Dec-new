"""Telegram membership tests use only local responses and mock wallets."""
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch, call

from aiogram.exceptions import TelegramBadRequest
from aiogram.types import CallbackQuery, Message
from telethon import types, errors

import demo
import main
import membership

GROUP = -1001234567890
GUEST = 456
LEFT = SimpleNamespace(status="left")
ADMIN = SimpleNamespace(status="administrator")
MEMBER = SimpleNamespace(status="member")
MUTED = SimpleNamespace(status="restricted", is_member=True)


class JoinChecks(IsolatedAsyncioTestCase):
    def setUp(self):
        self.bot = AsyncMock()
        self.bot.id = 901
        self.bot.get_chat.return_value = SimpleNamespace(title="Current group", username="currentgroup")
        self.bot.get_chat_member_count.return_value = 839
        self.db = AsyncMock()
        self.db._req.return_value = 0
        self.row = dict(tg_id=GUEST, invite_alias="AA2345", invite_owner=123,
                        balance=0, total_spent=0, captcha_ok=True)
        msg = Message(message_id=78, date=1, chat={"id":GUEST, "type":"private"}, text="Community access")
        self.cb = CallbackQuery(id="test", chat_instance="test", data="joinchk", message=msg,
                                from_user={"id":GUEST,"is_bot":False,"first_name":"Test"}).as_(self.bot)
        self.enterContext(patch.multiple(main, db=self.db, FJ_OK={}, FJ_EXTRA=[],
                                         JOIN_INFO={"chat":None,"ts":0}, join_chat=lambda: GROUP,
                                         invites_ready=lambda: True))
        self.enterContext(patch.object(main.C, "JOIN_LINK", "https://t.me/oldgroup"))
        self.enterContext(patch.object(main.asyncio, "sleep", AsyncMock()))
        self.second = self.enterContext(patch.object(membership, "second_check", AsyncMock(return_value=None)))

    async def tap(self):
        await main.invite_gate(self.cb, self.cb.from_user, self.row)

    async def test_recent_join_propagates_after_first_lookup(self):
        self.bot.get_chat_member.side_effect = [LEFT, MUTED]
        await self.tap()
        self.assertEqual(self.bot.get_chat_member.await_args_list, [call(GROUP,GUEST)] * 2)
        self.db._req.assert_awaited_once_with("POST", "/rpc/verify_invite", body={
            "p_uid":GUEST, "p_owner":123, "p_chats":[str(GROUP)]})
        self.assertIn("Membership confirmed", self.bot.send_message.await_args.args[1])
        self.second.assert_not_awaited()

    async def test_right_chat_and_user_after_stale_bot_response(self):
        self.bot.get_chat_member.return_value = LEFT
        self.second.return_value = True
        await self.tap()
        self.second.assert_awaited_once_with(self.bot, GROUP, GUEST)
        self.db._req.assert_awaited_once()
        self.assertIn(GUEST, main.FJ_OK)

    async def test_secondary_confirmation_does_not_skip_other_chats(self):
        main.FJ_EXTRA.append(dict(chat="@channel", link="https://t.me/channel", label="Join Channel"))
        self.bot.get_chat_member.side_effect = [LEFT, LEFT, LEFT, LEFT, ADMIN]
        self.second.side_effect = [True, None]
        await self.tap()
        self.db._req.assert_not_awaited()
        keyboard = self.bot.edit_message_text.await_args.kwargs["reply_markup"].inline_keyboard
        self.assertEqual([b.url for row in keyboard for b in row if b.url], ["https://t.me/channel"])

    async def test_real_nonmember_not_awarded_and_prompt_not_duplicated(self):
        self.bot.get_chat_member.side_effect = [LEFT, LEFT, ADMIN] * 2
        await self.tap()
        await self.tap()
        self.db._req.assert_not_awaited()
        self.bot.send_message.assert_not_awaited()
        panel = self.bot.edit_message_text.await_args.kwargs
        self.assertEqual(panel["message_id"], 78)
        self.assertEqual(panel["reply_markup"].inline_keyboard[0][0].url, "https://t.me/currentgroup")
        self.assertNotIn(GUEST, main.FJ_OK)

    async def test_missing_permissions_are_not_treated_as_nonmembership(self):
        self.bot.get_chat_member.side_effect = [LEFT, LEFT, MEMBER]
        with self.assertLogs(main.log, level="ERROR"):
            await self.tap()
        self.db._req.assert_not_awaited()
        self.assertIn("temporarily unavailable", self.bot.edit_message_text.await_args.args[0])

    async def test_lookup_error_is_retried_not_assumed_to_be_a_leave(self):
        self.bot.get_chat_member.side_effect = [
            TelegramBadRequest(method=None, message="Bad Request: user not found"), MEMBER]
        self.assertTrue(await main.is_member(self.bot, GUEST, confirm=True))

    async def test_kicked_and_restricted_nonmembers_are_blocked(self):
        for value in (SimpleNamespace(status="kicked"), SimpleNamespace(status="restricted", is_member=False)):
            self.bot.get_chat_member.return_value = value
            self.assertFalse(await main.is_member(self.bot, GUEST, confirm=True))
        self.second.assert_not_awaited()

    async def test_no_cross_group_cache(self):
        self.assertEqual((await main.join_info(self.bot))[0], "https://t.me/currentgroup")
        self.bot.get_chat.return_value = SimpleNamespace(title="New", username="newgroup")
        with patch.object(main, "join_chat", return_value=GROUP-1):
            self.assertEqual((await main.join_info(self.bot))[0], "https://t.me/newgroup")
            self.assertEqual((await main.join_info(self.bot))[0], "https://t.me/newgroup")  # cached

    async def test_initial_prompt_and_old_button_use_checked_group(self):
        self.bot.get_chat_member.side_effect = [LEFT, LEFT, LEFT, ADMIN]
        with patch.object(main.C, "FORCE_JOIN", True), patch.object(main, "show", AsyncMock()) as show:
            await main.force_join_gate(self.cb, self.cb.from_user, self.row)
            keyboard = show.await_args.args[2].inline_keyboard
            self.assertEqual(keyboard[0][0].url, "https://t.me/currentgroup")
            await main.cb_join_check(self.cb, self.row)
        panel = self.bot.edit_message_text.await_args.kwargs
        self.assertEqual(panel["message_id"], 78)
        self.assertEqual(panel["reply_markup"].inline_keyboard[0][0].url, "https://t.me/currentgroup")
        self.assertNotIn(GUEST, main.FJ_OK)

    async def test_retry_in_russian_only_shows_remaining_channel(self):
        main.FJ_EXTRA.append(dict(chat="@news", link="https://t.me/news", label="News"))
        self.bot.get_chat_member.side_effect = [MUTED, LEFT, LEFT, ADMIN]
        token = main.S.LANG.set("ru")
        try:
            with patch.object(main.C, "FORCE_JOIN", True):
                await main.cb_join_check(self.cb, self.row)
        finally:
            main.S.LANG.reset(token)
        panel = self.bot.edit_message_text.await_args
        self.assertIn("Проверьте ссылки", panel.args[0])
        keyboard = panel.kwargs["reply_markup"].inline_keyboard
        self.assertEqual([b.url for row in keyboard for b in row if b.url], ["https://t.me/news"])
        self.assertEqual(keyboard[-1][0].callback_data, "joinchk")
        self.assertNotIn(GUEST, main.FJ_OK)

    async def test_recent_muted_join_opens_store(self):
        self.bot.get_chat_member.side_effect = [SimpleNamespace(status="restricted", is_member=False), MUTED]
        with patch.object(main.C, "FORCE_JOIN", True), patch.object(main, "show", AsyncMock()), \
                patch.object(main, "spawn", side_effect=lambda coro: coro.close()), \
                patch.object(main, "home_view", return_value=("Store", None)), \
                patch.object(Message, "answer", AsyncMock()) as answer:
            await main.cb_join_check(self.cb, self.row)
        answer.assert_awaited_once_with("Store", reply_markup=None)
        self.assertIn(GUEST, main.FJ_OK)

    async def test_reminder_uses_private_fallback_without_requiring_extra_chats(self):
        main.FJ_EXTRA.append(dict(chat="@news", link="https://t.me/news", label="News"))
        self.bot.get_chat.return_value = SimpleNamespace(title="Private")
        self.db.get_setting.return_value = None
        self.bot.get_chat_member.side_effect = [LEFT, LEFT, ADMIN]
        with patch.object(main.C, "FORCE_JOIN", False):
            await main.cb_join_check(self.cb, self.row)
        panel = self.bot.edit_message_text.await_args.kwargs
        self.assertEqual(panel["reply_markup"].inline_keyboard[0][0].url, main.C.JOIN_LINK)

    def test_join_buttons_use_premium_diamond(self):
        with patch.dict(main.T.EMO, diamond="123456", group="987654"), patch.dict(main.CE, on=True):
            for sid in ("force_join", "join_reminder", "join_welcome"):
                button = main.sb(sid, "join", url="https://t.me/currentgroup")
                self.assertEqual(button.icon_custom_emoji_id, "123456")
                self.assertEqual(button.text, "Join Group")

    async def test_pending_referrals_do_not_receive_the_welcome_nudge(self):
        await main.DB.join_pending(self.db)
        self.assertEqual(self.db._req.await_args.kwargs["params"]["or"],
                         "(invite_owner.is.null,verified_at.not.is.null)")

    async def test_no_revoke_on_stale_left(self):
        self.bot.get_chat_member.side_effect = [LEFT, ADMIN]
        self.second.return_value = True
        with patch.object(main, "revoke_guest", AsyncMock()) as revoke:
            await main.check_guest(self.bot, GUEST, [str(GROUP)])
            revoke.assert_not_awaited()


class TelegramFallback(IsolatedAsyncioTestCase):
    async def test_public_chat_secondary_lookup_uses_resolved_id(self):
        bot = AsyncMock()
        bot.get_chat.return_value = SimpleNamespace(id=GROUP)
        with patch.object(membership, "_lookup", AsyncMock(return_value=True)) as lookup, \
                patch.object(membership, "_retry_at", 0), \
                patch.dict(membership.os.environ, API_ID="101", API_HASH="dummy"):
            self.assertTrue(await membership.second_check(bot, "@news", GUEST))
            lookup.assert_awaited_once_with(bot, 1234567890, GUEST, "101", "dummy")

    async def test_only_current_target_participant_counts(self):
        client = AsyncMock()
        now = datetime.now(timezone.utc)
        with patch.object(membership, "_client", client), patch.object(membership, "_retry_at", 0), \
                patch.dict(membership.os.environ, API_ID="101", API_HASH="dummy"):
            for person, expected in [
                (types.ChannelParticipant(GUEST, now), True),
                (types.ChannelParticipant(42, now), False),
                (types.ChannelParticipantLeft(types.PeerUser(GUEST)), False),
                (types.ChannelParticipantBanned(types.PeerUser(GUEST), 123, now,
                    types.ChatBannedRights(until_date=None, send_messages=True)), True),
                (types.ChannelParticipantBanned(types.PeerUser(GUEST), 123, now,
                    types.ChatBannedRights(until_date=None, view_messages=True)), False),
            ]:
                client.return_value = SimpleNamespace(participant=person)
                self.assertIs(await membership.second_check(None, GROUP, GUEST), expected)
                req = client.await_args.args[0]
                self.assertEqual((req.channel.channel_id, req.participant.user_id), (1234567890, GUEST))
            client.side_effect = errors.UserNotParticipantError(None)
            self.assertFalse(await membership.second_check(None, GROUP, GUEST))
