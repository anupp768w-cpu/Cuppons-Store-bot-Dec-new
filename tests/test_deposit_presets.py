"""Telegram amount selection with isolated FSM storage and no payment requests."""
import unittest
from decimal import Decimal
from unittest.mock import AsyncMock, Mock, patch

import demo  # configure the isolated test environment before importing main
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import CallbackQuery, Message


class DepositPresetTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        import main
        self.bot = main
        self.state = FSMContext(MemoryStorage(), StorageKey(bot_id=1, chat_id=701, user_id=701))
        self.cb = AsyncMock(spec=CallbackQuery)
        self.cb.answer = AsyncMock()
        self.cb.from_user = Mock(id=701)
        self.cb.message = Mock(chat=Mock(id=701), message_id=42, photo=None)
        self.msg = AsyncMock(spec=Message)
        self.msg.delete = AsyncMock()
        self.msg.from_user = self.cb.from_user
        self.msg.bot = Mock(delete_message=AsyncMock())
        self.enterContext(patch.multiple(main.C, MIN_DEPOSIT_INR=Decimal(10), MAX_DEPOSIT_INR=Decimal(10000),
                                        MIN_DEPOSIT_BINANCE=Decimal("0.01"), MAX_DEPOSIT_BINANCE=Decimal(20),
                                        BINANCE_PAY_ID="demo"))
        self.enterContext(patch.multiple(main, bp_enabled=lambda: True, rzp_enabled=lambda: True,
                                         pending_info=AsyncMock(return_value=None), show=AsyncMock(),
                                         start_rzp=AsyncMock(), edit_ref=AsyncMock(), _out=AsyncMock(),
                                         track=Mock(), spawn=Mock()))
        self.enterContext(patch.object(main.offer, "arm", Mock(return_value=None)))

    async def test_upi_layout_pending_order_and_qr(self):
        bot = self.bot
        bot.pending_info.return_value = {"short": Decimal("2.10")}
        await bot.cb_rz(self.cb, self.state, {})
        rows = bot.show.await_args.args[2].inline_keyboard
        self.assertIn("complete pending order", rows[0][0].text)
        self.assertEqual([[b.text for b in row] for row in rows[1:3]],
                         [["₹100", "₹250", "₹500"], ["₹1,000", "₹2,500", "₹5,000"]])
        self.assertEqual(rows[3][0].callback_data, "rzc")
        self.cb.data = rows[2][1].callback_data
        await bot.cb_rz_amount(self.cb, self.state)
        await bot.cb_rz_amount(self.cb, self.state)
        bot.start_rzp.assert_awaited_once_with(self.cb, 701, Decimal(2500))
        self.assertIsNone(await self.state.get_state())

    async def test_pending_order_shortcut_works_outside_preset_screen(self):
        self.cb.data = "rza:123"
        await self.bot.cb_rz_amount(self.cb, self.state)
        self.bot.start_rzp.assert_awaited_once_with(self.cb, 701, Decimal(123))

    async def test_upi_can_still_type_and_retry(self):
        bot = self.bot
        bot.C.MAX_DEPOSIT_INR = Decimal(500)
        await bot.cb_rz(self.cb, self.state, {})
        self.msg.text = "501"
        await bot.msg_rz_amount(self.msg, self.state)
        bot.start_rzp.assert_not_awaited()
        rows = bot.edit_ref.await_args.args[3].inline_keyboard
        self.assertEqual([b.text for row in rows for b in row if b.text.startswith("₹")], ["₹100", "₹250", "₹500"])
        self.msg.text = "₹200"
        await bot.msg_rz_amount(self.msg, self.state)
        bot.start_rzp.assert_awaited_once_with(self.msg, 701, Decimal(200))

    async def test_binance_amount_matches_typed_and_repeat_tap_is_ignored(self):
        bot = self.bot
        await bot.cb_bp(self.cb, self.state)
        rows = bot.show.await_args.args[2].inline_keyboard
        self.assertEqual([[b.text for b in row] for row in rows[:-1]], [["+$2", "+$5", "+$10"], ["+$20"]])
        self.assertEqual([row[0].style for row in rows[:2]], ["success", "primary"])
        self.cb.data = rows[1][0].callback_data
        await bot.cb_bp_amount(self.cb, self.state)
        await bot.cb_bp_amount(self.cb, self.state)
        bot._out.assert_awaited_once()
        _, ref, text, keyboard = bot._out.await_args.args
        self.assertEqual(ref, (701, 42, False))
        self.assertEqual(keyboard.inline_keyboard[1][0].callback_data, "bpo:20.00")
        await bot.cb_bp(self.cb, self.state)
        self.msg.text = "20 USDT"
        await bot.msg_bp_amount(self.msg, self.state)
        self.assertEqual(bot._out.await_args.args[1:], (ref, text, keyboard))

    async def test_binance_rechecks_limits_and_prompt(self):
        bot = self.bot
        bot.C.MIN_DEPOSIT_BINANCE = Decimal(5)
        await bot.cb_bp(self.cb, self.state)
        rows = bot.show.await_args.args[2].inline_keyboard
        self.assertEqual([b.text for b in rows[0]], ["+$5", "+$10"])
        bot.C.MAX_DEPOSIT_BINANCE = Decimal(10)
        for self.cb.data in ("bpa:2", "bpa:20", "bpa:9", "bpa:NaN"):
            await bot.cb_bp_amount(self.cb, self.state)
        self.cb.message.message_id = 21
        self.cb.data = "bpa:5"
        await bot.cb_bp_amount(self.cb, self.state)
        bot._out.assert_not_awaited()
        self.assertEqual(await self.state.get_state(), bot.BpAmtState.waiting.state)
