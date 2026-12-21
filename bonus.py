"""Deposit bonus (v31).

Admin sets tiers (e.g. deposit Rs10 -> Rs1 extra, Rs100 -> Rs10 extra); the highest tier the deposit reaches is used.
A user gets the bonus ONLY after the admin sends them the offer (Admin -> Deposit bonus -> Send to everyone), and ONLY on their
NEXT deposit that reaches a tier. After that one bonus they get nothing more until the admin sends the offer again.
The bonus is added to the normal wallet balance in the same step as the deposit, so it can be used for purchases.
Stored in the DB (settings keys `deposit_bonus`, `deposit_bonus_elig`), so restarts lose nothing.
"""
import asyncio
import json
import logging
import re
import time
from contextlib import suppress
from decimal import ROUND_DOWN, Decimal

from aiogram import F, Router
from aiogram.exceptions import TelegramForbiddenError
from aiogram.filters import Command, CommandObject
from aiogram.types import CallbackQuery, Message

import config as C
import screens as S
from fmt import RATE, inr, money
from theme import E, btn, kb

log = logging.getLogger("bonus")
router = Router()
KEY = "deposit_bonus"
KEY_ELIG = "deposit_bonus_elig"
ELIG: set[int] = set()  # users who received the offer and have not used their bonus yet
CFG = {"on": False, "tiers": []}  # tiers: [[min_inr, value, is_percent], ...] sorted by min_inr


async def load(db):
    raw = await db.get_setting(KEY)
    if raw:
        d = json.loads(raw)
        CFG["on"] = bool(d.get("on"))
        CFG["tiers"] = [[Decimal(str(a)), Decimal(str(b)), bool(c)] for a, b, c in d.get("tiers", [])]
    el = await db.get_setting(KEY_ELIG)
    ELIG.clear()
    if el:
        ELIG.update(int(x) for x in json.loads(el))


async def _save(db):
    await db.set_setting(KEY, json.dumps({"on": CFG["on"], "tiers": [[str(a), str(b), c] for a, b, c in CFG["tiers"]]}))


def parse_tiers(text: str) -> list:
    out = {}
    for part in text.replace(",", " ").split():
        a, b = part.split(":")
        pct = b.endswith("%")
        lo, val = Decimal(a.lstrip("₹")), Decimal(b.rstrip("%").lstrip("₹"))
        if lo <= 0 or val <= 0 or (pct and val > 100):
            raise ValueError(part)
        out[lo] = [lo, val, pct]
    if not out:
        raise ValueError("empty")
    return [out[k] for k in sorted(out)]


def tier_for(inr_amt: Decimal):
    best = None
    for t in CFG["tiers"]:
        if inr_amt + Decimal("0.01") >= t[0]:
            best = t
    return best


def bonus_usd(inr_amt: Decimal) -> Decimal:
    """Bonus in USDT for a deposit of `inr_amt` rupees (0 when the bonus is off / no tier reached)."""
    if not CFG["on"]:
        return Decimal(0)
    t = tier_for(Decimal(inr_amt))
    if not t:
        return Decimal(0)
    b_inr = Decimal(inr_amt) * t[1] / 100 if t[2] else t[1]
    return (b_inr / RATE["inr"]).quantize(Decimal("0.0001"), rounding=ROUND_DOWN)


def deposit_inr(d: dict) -> Decimal:
    return Decimal(str(d["inr_amount"])) if d.get("inr_amount") else Decimal(str(d["amount"])) * RATE["inr"]


def _label(t) -> str:
    return _plain(t)


def promo_text(uid: int) -> str:
    """Block for the Add Funds screen. Only users who were sent the offer (and have not used it yet) see it."""
    if not CFG["on"] or not CFG["tiers"] or int(uid) not in ELIG:
        return ""
    return "\n\n" + offer_body()


_wait: dict[int, float] = {}  # admin id -> time they pressed "Add tier"
_bc = {"running": False}
_tasks: set = set()
PROMPT = ("Send one tier: <b>deposit ₹</b> then <b>bonus</b>.\n"
          "<code>10 5</code> = deposit ₹10 or more, get ₹5 extra\n"
          "<code>100 15%</code> = deposit ₹100 or more, get 15% extra\n\n<i>/cancel to stop</i>")


def _parse_one(txt: str):
    m = re.fullmatch(r"₹?\s*(\d+(?:\.\d+)?)\s*[: ,>-]+\s*₹?\s*(\d+(?:\.\d+)?)\s*(%?)", txt.strip())
    if not m:
        raise ValueError
    lo, val, pct = Decimal(m.group(1)), Decimal(m.group(2)), bool(m.group(3))
    if lo <= 0 or val <= 0 or (pct and val > 100):
        raise ValueError
    return [lo, val, pct]


def panel():
    on = CFG["on"]
    body = "\n".join(_label(t) for t in CFG["tiers"]) or "No tiers yet. Tap <b>Add tier</b>."
    text = ("<b>Deposit bonus</b>\n<i>Users get the bonus only after you send them the offer, and only on their next deposit (one time). "
            "Send the offer again to give another bonus.</i>\n"
            f"<blockquote>Status  <b>{'ON' if on else 'OFF'}</b>\n{body}\n\nWaiting to use bonus  <b>{len(ELIG)}</b> users</blockquote>"
            "\nTap a tier to remove it. The highest tier a deposit reaches is used.")
    rows = [[btn(f"Bonus: {'ON' if on else 'OFF'}", "bn:t", "success" if on else "danger", icon="none")]]
    for i, t in enumerate(CFG["tiers"]):
        rows.append([btn("✖ " + _label(t), f"bn:d:{i}", icon="none")])
    rows.append([btn("Add tier", "bn:add", "primary", icon="none"), btn("Clear all", "bn:clr", "danger", icon="none")])
    rows.append([btn("Send bonus offer to EVERYONE (1 click)", "bn:all", "success", icon="none")])
    rows.append([btn("Edit message / emoji / buttons / photo", f"czs:{SID}", "primary", icon="none")])
    rows.append([btn("Send test to me", "bn:test", icon="none")])
    rows.append([btn("‹ Admin", "adm", icon="none")])
    return text, kb(*rows)


SID = "bonus_offer"


def _n(d: Decimal) -> str:
    return f"{d.quantize(Decimal('0.01')).normalize():f}"


def _amt(t):
    lo = t[0]
    b = lo * t[1] / 100 if t[2] else t[1]
    return lo, b, lo + b


def _plain(t) -> str:
    lo, b, tot = _amt(t)
    return f"₹{_n(lo)} + ₹{_n(b)} = ₹{_n(tot)}"


def _tier_txt(t) -> str:
    """'<wallet> ₹50  +  <gift> ₹5  =  <money> ₹55' with PREMIUM (animated) emoji when the slots wallet / gift / money are mapped
    (Admin -> Emoji theme); plain emoji otherwise."""
    lo, b, tot = _amt(t)
    return f"{E('wallet')} <b>₹{_n(lo)}</b>  +  {E('gift')} <b>₹{_n(b)}</b>  =  {E('money')} <b>₹{_n(tot)}</b>"


def offer_body(name: str = "") -> str:
    """The bonus message. Fully editable: Admin -> Customize bot -> Deposit bonus message (text, emoji, button, photo)."""
    return S.render(SID, C.BOT_NAME, bonus="  |  ".join(_plain(t) for t in CFG["tiers"]),
                    tiers="\n".join(_tier_txt(t) for t in CFG["tiers"]), name=name or "there")


def offer_message(name: str = ""):
    b = None
    if S.visible(SID, "deposit"):
        b = btn(S.label(SID, "deposit"), "dep", "success", icon=S.icon_for(SID, "deposit") or "none")
    return offer_body(name), kb([b])


async def _send(bot, uid: int, text: str, mk):
    ph = S.photo(SID)
    if ph and len(re.sub(r"<[^>]+>", "", text)) <= 1000:
        try:
            return await bot.send_photo(uid, ph, caption=text, reply_markup=mk)
        except TelegramForbiddenError:
            raise
        except Exception as e:
            log.warning("bonus photo failed (%r) -> text only", e)
    return await bot.send_message(uid, text, reply_markup=mk)


async def _send_all(bot, admin_id: int, db):
    _bc["running"] = True
    ok = blocked = failed = 0
    try:
        for u in await db.users_basic(alerts_only=True):
            try:
                text, mk = offer_message(u.get("first_name") or "")
                await _send(bot, int(u["tg_id"]), text, mk)
                await db._req("POST", "/rpc/store_offer_bonus", body={"p_uid": u["tg_id"]})
                ELIG.add(int(u["tg_id"]))
                ok += 1
            except TelegramForbiddenError:
                blocked += 1
            except Exception as e:
                if getattr(e, "retry_after", None):
                    await asyncio.sleep(int(e.retry_after) + 1)
                failed += 1
            await asyncio.sleep(0.05)
    except Exception:
        log.exception("bonus send-all")
    finally:
        _bc["running"] = False
    with suppress(Exception):
        await bot.send_message(admin_id, f"<b>Bonus offer sent</b>\nDelivered <b>{ok}</b> (these users get the bonus on their next deposit) · blocked bot <b>{blocked}</b> · failed <b>{failed}</b>")


def make_router(is_admin, db):
    async def _refresh(cb: CallbackQuery):
        t, k = panel()
        with suppress(Exception):
            await cb.message.edit_text(t, reply_markup=k)

    def _adm_msg(m: Message) -> bool:
        return bool(m.from_user) and is_admin(m.from_user.id) and m.chat.type == "private"

    def _waiting(m: Message) -> bool:
        w = _wait.get(m.from_user.id) if m.from_user else None
        if w and time.time() - w > 600:
            _wait.pop(m.from_user.id, None)
            return False
        return bool(w) and m.chat.type == "private"

    @router.callback_query(F.data == "adm_bonus")
    async def cb_open(cb: CallbackQuery):
        if not is_admin(cb.from_user.id):
            return await cb.answer("Not allowed", show_alert=True)
        _wait.pop(cb.from_user.id, None)
        await cb.answer()
        await _refresh(cb)

    @router.callback_query(F.data.startswith("bn:"))
    async def cb_bn(cb: CallbackQuery):
        if not is_admin(cb.from_user.id):
            return await cb.answer("Not allowed", show_alert=True)
        act, uid = cb.data[3:], cb.from_user.id
        if act == "t":
            if not CFG["on"] and not CFG["tiers"]:
                return await cb.answer("Add a tier first", show_alert=True)
            CFG["on"] = not CFG["on"]
            await _save(db)
            await cb.answer("Bonus " + ("ON" if CFG["on"] else "OFF"))
        elif act.startswith("d:") and act[2:].isdigit():
            i = int(act[2:])
            if i < len(CFG["tiers"]):
                CFG["tiers"].pop(i)
                if not CFG["tiers"]:
                    CFG["on"] = False
                await _save(db)
            await cb.answer("Removed")
        elif act == "clr":
            CFG["tiers"], CFG["on"] = [], False
            await _save(db)
            await cb.answer("All tiers removed")
        elif act == "add":
            _wait[uid] = time.time()
            await cb.answer()
            return await cb.message.answer(PROMPT)
        elif act == "all":
            if not CFG["tiers"]:
                return await cb.answer("Add a tier first", show_alert=True)
            if _bc["running"]:
                return await cb.answer("A send is already running. Wait for its report.", show_alert=True)
            n = len(await db.all_user_ids(alerts_only=True))
            await cb.answer(f"Sending to {n} users… a report will arrive when it finishes.", show_alert=True)
            t = asyncio.create_task(_send_all(cb.bot, uid, db))
            _tasks.add(t)
            t.add_done_callback(_tasks.discard)
            return
        elif act == "test":
            if not CFG["tiers"]:
                return await cb.answer("Add a tier first", show_alert=True)
            await cb.answer("Sent")
            t_, k_ = offer_message(cb.from_user.first_name or "")
            return await _send(cb.bot, uid, t_, k_)
        else:
            return await cb.answer()
        await _refresh(cb)

    @router.message(Command("cancel"), _waiting)
    async def cmd_cancel(m: Message):
        _wait.pop(m.from_user.id, None)
        await m.answer("Cancelled.")

    @router.message(F.text, _waiting)
    async def msg_tier(m: Message):
        if (m.text or "").startswith("/"):
            return
        try:
            t = _parse_one(m.text)
        except Exception:
            return await m.answer("Not understood. Send like <code>10 5</code> or <code>100 15%</code>\n/cancel to stop")
        _wait.pop(m.from_user.id, None)
        CFG["tiers"] = sorted([x for x in CFG["tiers"] if x[0] != t[0]] + [t], key=lambda x: x[0])
        CFG["on"] = True
        await _save(db)
        await db.audit(f"bot:{m.from_user.id}", "bonus_tier", "", m.text[:60])
        pt, pk = panel()
        await m.answer("Saved. Bonus is ON.\n\n" + pt, reply_markup=pk)

    @router.message(Command("bonus"))
    async def cmd_bonus(m: Message):
        if not _adm_msg(m):
            return
        pt, pk = panel()
        await m.answer(pt, reply_markup=pk)

    @router.message(Command("bonusset"))
    async def cmd_bonusset(m: Message, command: CommandObject):
        if not _adm_msg(m):
            return
        try:
            CFG["tiers"] = parse_tiers(command.args or "")
        except Exception:
            return await m.answer("Easier: open /bonus and use the buttons.")
        CFG["on"] = True
        await _save(db)
        pt, pk = panel()
        await m.answer("Saved.\n\n" + pt, reply_markup=pk)
    return router
