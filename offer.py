"""Abandoned-deposit offer.

1. A user opens a payment screen (UPI QR / crypto checkout) and does NOT pay.
2. After `delay_min` minutes the bot sends ONE private message: "Deposit now and get <reward> free" with a Deposit Now button.
3. When that user's next deposit is credited (within `valid_h` hours, and at least `min_inr` rupees if set), the bot sends the
   REWARD message with the user's own coupon from the pool (every user gets a different one) and a Redeem button.
If the user pays before the timer ends, no offer is sent. Switching the offer OFF stops new offers at once (waiting timers are cleared);
users who already received an offer still get their reward until it expires (use "Cancel active offers" to stop that too).

Admin:  /offer (panel)  ·  /offeradd <coupons>  ·  Admin panel -> Deposit offer
Both messages are edited in Admin -> Customize bot -> Offers (text, premium emoji, button names, hide, banner photo).
Offer message placeholders: {reward} {name} {min} {hours}.  Reward message: {coupon} {reward} {name}.  Any {e_<slot>} emoji works.

Stored in the DB (settings keys offer_*), so restarts lose nothing.
"""
import asyncio
import html
import io
import json
import logging
import re
import time
from contextlib import suppress
from types import SimpleNamespace
from urllib.parse import quote

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramForbiddenError
from aiogram.filters import Command, CommandObject
from aiogram.types import CallbackQuery, Message

import config as C
import screens as S
import theme as T
from fmt import RATE
from theme import btn, kb

log = logging.getLogger("offer")
router = Router()
SID, SID_REWARD = "deposit_offer", "offer_reward"

CFG = {"on": False, "delay_min": 10, "valid_h": 24, "min_inr": 0, "reward": "Spotify Premium 3 Months", "link": "", "only_new": False}
COUPONS: list[str] = []
SENT: set[int] = set()          # users who already received the offer message (once per user)
PENDING: dict[int, float] = {}  # uid -> time to send the offer
OFFERED: dict[int, float] = {}  # uid -> offer expiry (waiting for the deposit)
REWARDED: set[int] = set()
OWED: list[int] = []            # qualified, but the coupon pool was empty: served as soon as coupons are added
_wait: dict[int, tuple] = {}  # admin id -> (what the next message means: "add" | "delay" | "reward" | "link", started_at)
WAIT_TTL = 600


def _kind(uid: int):
    w = _wait.get(uid)
    if w and time.time() - w[1] > WAIT_TTL:
        _wait.pop(uid, None)
        return None
    return w[0] if w else None
_lock = asyncio.Lock()
ctx = SimpleNamespace(db=None, is_admin=lambda uid: False, notify_admins=None)
_BOT = {"b": None}
_tasks: set = set()


def esc(x) -> str:
    return html.escape(str(x), quote=False)


# ───────────────────────── persistence ─────────────────────────
async def _save(*what):
    db = ctx.db
    if "cfg" in what:
        await db.set_setting("offer_cfg", json.dumps(CFG))
    if "coupons" in what:
        await db.set_setting("offer_coupons", json.dumps(COUPONS))
    if "sent" in what:
        await db.set_setting("offer_sent", json.dumps(sorted(SENT)))
    if "pending" in what:
        await db.set_setting("offer_pending", json.dumps({str(k): v for k, v in PENDING.items()}))
    if "offered" in what:
        await db.set_setting("offer_offered", json.dumps({str(k): v for k, v in OFFERED.items()}))
    if "rewarded" in what:
        await db.set_setting("offer_rewarded", json.dumps(sorted(REWARDED)))
    if "owed" in what:
        await db.set_setting("offer_owed", json.dumps(OWED))


async def _load():
    db = ctx.db
    for key, apply in (
        ("offer_cfg", lambda v: CFG.update(json.loads(v))),
        ("offer_coupons", lambda v: COUPONS.extend(x for x in json.loads(v) if isinstance(x, str))),
        ("offer_sent", lambda v: SENT.update(int(x) for x in json.loads(v))),
        ("offer_pending", lambda v: PENDING.update({int(k): float(t) for k, t in json.loads(v).items()})),
        ("offer_offered", lambda v: OFFERED.update({int(k): float(t) for k, t in json.loads(v).items()})),
        ("offer_rewarded", lambda v: REWARDED.update(int(x) for x in json.loads(v))),
        ("offer_owed", lambda v: OWED.extend(int(x) for x in json.loads(v))),
    ):
        try:
            raw = await db.get_setting(key)
            if raw:
                apply(raw)
        except Exception:
            log.exception("could not load %s", key)


# ───────────────────────── coupons ─────────────────────────
def parse_coupons(text: str) -> list[str]:
    """'a, b, c' or one per line (or both) -> ['a','b','c'] without empties or duplicates."""
    out, seen = [], set(COUPONS)
    for part in re.split(r"[,\n\r;]+", text or ""):
        c = part.strip().strip("\"'")
        if c and c not in seen and len(c) <= 300:
            seen.add(c)
            out.append(c)
    return out


async def add_coupons(items: list[str]) -> int:
    async with _lock:
        COUPONS.extend(items)
        await _save("coupons")
    return len(items)


# ───────────────────────── message ─────────────────────────
def _redeem_url(coupon: str) -> str | None:
    link = (CFG.get("link") or "").strip()
    if not link:
        return None
    return link.replace("{coupon}", quote(coupon, safe=""))


def brand_for_reward() -> tuple[str, str | None]:
    """(<tg-emoji> tag, custom_emoji_id) of the reward's brand logo, found the same way product logos are (keyword in the reward name,
    e.g. 'Spotify' in 'Spotify Premium 3 Months' -> the logo you set with /brand or Admin -> Logos). ('', None) when there is none."""
    r = str(CFG.get("reward") or "")
    p = {"key": r.lower().replace(" ", "_"), "name": r}
    return T.brand_tag(p), (T.brand_id(p) if T.CE["on"] else None)


def build_offer(name: str):
    """The 'Deposit now and get <reward> free' message + Deposit Now button."""
    mn = int(CFG.get("min_inr") or 0)
    text = S.render(SID, C.BOT_NAME, brand=brand_for_reward()[0], reward=esc(CFG["reward"]), name=esc(name or "there"),
                    min=(f"₹{mn:,}" if mn else "any amount"), hours=CFG["valid_h"], minutes=CFG["delay_min"])
    b = None
    if S.visible(SID, "deposit"):
        b = btn(S.label(SID, "deposit", reward=CFG["reward"]), "dep", "success", icon=S.icon_for(SID, "deposit") or "none")
    return text, kb([b])


def build_reward(coupon: str, name: str):
    """The reward message with the user's coupon + Redeem button."""
    tpl = S.current_text(SID_REWARD)
    text = S.render(SID_REWARD, C.BOT_NAME, brand=brand_for_reward()[0], coupon=f"<code>{esc(coupon)}</code>", reward=esc(CFG["reward"]), name=esc(name or "there"))
    if "{coupon}" not in tpl:  # the admin removed the placeholder: never lose the coupon
        text += f"\n\n<code>{esc(coupon)}</code>"
    url = _redeem_url(coupon)
    b = None
    if url and S.visible(SID_REWARD, "redeem"):
        slot = S.icon_for(SID_REWARD, "redeem")
        b = btn(S.label(SID_REWARD, "redeem", reward=CFG["reward"]), url=url, style="success", icon=(brand_for_reward()[1] or slot) if slot else "none")
    return text, kb([b])


async def _send(bot: Bot, uid: int, sid: str, text: str, mk):
    ph = S.photo(sid)
    if ph and len(re.sub(r"<[^>]+>", "", text)) <= 1000:
        try:
            return await bot.send_photo(uid, ph, caption=text, reply_markup=mk)
        except TelegramForbiddenError:
            raise
        except Exception as e:
            log.warning("offer photo failed (%r) -> text only", e)
    return await bot.send_message(uid, text, reply_markup=mk)


# ───────────────────────── hooks (called from main.py, never raise) ─────────────────────────
async def arm(uid: int):
    """User opened a payment screen: start the timer (offer is sent once per user)."""
    try:
        if not CFG["on"] or ctx.is_admin(uid) or uid in SENT or uid in PENDING or uid in OFFERED or not COUPONS:
            return
        PENDING[uid] = time.time() + int(CFG["delay_min"]) * 60
        await _save("pending")
    except Exception:
        log.exception("offer arm")


async def _deliver(bot: Bot, uid: int) -> bool:
    """Give this user a coupon. False = no coupon available / send failed (coupon goes back)."""
    async with _lock:
        if not COUPONS:
            return False
        coupon = COUPONS.pop(0)
        await _save("coupons")
    try:
        user = await ctx.db.get_user(uid) or {}
        text, mk = build_reward(coupon, user.get("first_name") or "")
        await _send(bot, uid, SID_REWARD, text, mk)
        return True
    except Exception as e:
        async with _lock:
            COUPONS.insert(0, coupon)
            await _save("coupons")
        log.warning("reward send failed for %s: %r", uid, e)
        return False


async def on_deposit(bot: Bot, d: dict):
    """A deposit was credited: stop the timer, and pay the reward if this user was offered one."""
    try:
        uid = int(d["tg_id"])
        if PENDING.pop(uid, None) is not None:
            await _save("pending")
        exp = OFFERED.get(uid)
        if exp is None or uid in REWARDED:
            return
        if exp < time.time():
            OFFERED.pop(uid, None)
            await _save("offered")
            return
        inr_amt = float(d["inr_amount"]) if d.get("inr_amount") else float(d["amount"]) * float(RATE["inr"])
        if inr_amt + 0.01 < float(CFG.get("min_inr") or 0):
            return  # too small: the offer stays open, a bigger deposit still qualifies
        OFFERED.pop(uid, None)
        REWARDED.add(uid)
        await _save("offered", "rewarded")
        if not await _deliver(bot, uid):
            OWED.append(uid)
            await _save("owed")
            if ctx.notify_admins:
                await ctx.notify_admins(bot, f"<b>Offer reward waiting</b>\nUser <code>{uid}</code> deposited but no coupon could be sent (pool empty or user blocked the bot).\n"
                                              "Add coupons in /offer: the reward is sent automatically.")
    except Exception:
        log.exception("offer on_deposit")


async def _tick(bot: Bot):
    now = time.time()
    # 1) rewards that were waiting for coupons
    while OWED and COUPONS:
        uid = OWED[0]
        if await _deliver(bot, uid):
            OWED.pop(0)
            await _save("owed")
        else:
            break
    # 2) expired offers
    gone = [u for u, t in OFFERED.items() if t < now]
    for u in gone:
        OFFERED.pop(u, None)
    if gone:
        await _save("offered")
    # 3) offers whose timer ended
    if not CFG["on"]:
        return
    due = [u for u, t in PENDING.items() if t <= now]
    if not due:
        return
    for uid in due:
        PENDING.pop(uid, None)
    await _save("pending")
    for uid in due:
        if uid in SENT or not CFG["on"]:
            continue
        try:
            if not COUPONS:
                log.info("offer: coupon pool is empty, offer not sent")
                break
            user = await ctx.db.get_user(uid) or {}
            if user.get("is_banned"):
                continue
            if CFG.get("only_new") and await ctx.db.has_credited_deposit(uid):
                continue  # already a paying customer: no free reward
            text, mk = build_offer(user.get("first_name") or "")
            await _send(bot, uid, SID, text, mk)
            SENT.add(uid)
            OFFERED[uid] = time.time() + int(CFG["valid_h"]) * 3600
            await _save("sent", "offered")
            log.info("offer sent to %s", uid)
        except TelegramForbiddenError:
            pass  # user blocked the bot
        except Exception:
            log.exception("offer tick for %s", uid)


async def _loop(bot: Bot):
    while True:
        await asyncio.sleep(20)
        try:
            await _tick(bot)
        except Exception:
            log.exception("offer loop")


async def start(bot: Bot, db, is_admin, notify_admins=None):
    ctx.db, ctx.is_admin, ctx.notify_admins = db, is_admin, notify_admins
    _BOT["b"] = bot
    await _load()
    t = asyncio.create_task(_loop(bot))
    _tasks.add(t)
    t.add_done_callback(_tasks.discard)
    log.info("deposit offer ready (%s, %s coupons, %s waiting, %s active)", "ON" if CFG["on"] else "off", len(COUPONS), len(PENDING), len(OFFERED))


# ───────────────────────── admin panel ─────────────────────────
def _panel():
    on = CFG["on"]
    link = esc(CFG["link"]) if CFG.get("link") else "not set (Redeem button hidden)"
    mn = int(CFG.get("min_inr") or 0)
    text = (
        "<b>Deposit offer</b>\n"
        "<i>Unpaid QR → offer with Deposit Now → reward after the deposit.</i>\n<blockquote>"
        f"Status  <b>{'ON' if on else 'OFF'}</b>\n"
        f"Send offer after  <b>{CFG['delay_min']} min</b>\n"
        f"Offer valid for  <b>{CFG['valid_h']} h</b>\n"
        f"Minimum deposit  <b>{('₹' + format(mn, ',')) if mn else 'any amount'}</b>\n"
        f"Reward  <b>{esc(CFG['reward'])}</b>\n"
        f"Redeem link  {link}\n"
        f"Only users who never deposited  <b>{'Yes' if CFG.get('only_new') else 'No'}</b>\n"
        f"Coupons left  <b>{len(COUPONS)}</b>\n"
        f"Offers sent  <b>{len(SENT)}</b> · waiting timer  <b>{len(PENDING)}</b> · open offers  <b>{len(OFFERED)}</b>\n"
        f"Rewards given  <b>{len(REWARDED)}</b>" + (f" · owed (no coupon)  <b>{len(OWED)}</b>" if OWED else "") + "</blockquote>"
        + ("\n<i>No coupons left: new offers are paused automatically.</i>" if on and not COUPONS else "")
    )
    cur = int(CFG["delay_min"])
    delays = [btn(("• " if m == cur else "") + f"{m}m", f"of:d:{m}", "primary" if m == cur else None, icon="none") for m in (5, 10, 15, 30, 60)]
    rows = [
        [btn(f"Offer: {'ON' if on else 'OFF'}", "of:t", "success" if on else "danger", icon="none")],
        delays,
        [btn("Custom delay", "of:w:delay", icon="none"), btn("Valid for (hours)", "of:w:valid", icon="none")],
        [btn("Min deposit ₹", "of:w:min", icon="none"), btn("Reward name", "of:w:reward", icon="none")],
        [btn("Redeem link", "of:w:link", icon="none"), btn(f"Only new: {'Yes' if CFG.get('only_new') else 'No'}", "of:new", icon="none")],
        [btn("Add coupons (bulk)", "of:w:add", "primary", icon="none"), btn("Clear coupons", "of:clr", "danger", icon="none")],
        [btn("Edit offer message", f"czs:{SID}", "primary", icon="none"), btn("Edit reward message", f"czs:{SID_REWARD}", "primary", icon="none")],
        [btn("Send test to me", "of:test", icon="none"), btn("Cancel active offers", "of:cao", icon="none")],
        [btn("Send offer to EVERYONE (1 click)", "of:all", "success", icon="none")],
        [btn("‹ Admin", "adm", icon="none")],
    ]
    return text, kb(*rows)


async def _refresh(cb: CallbackQuery):
    t, k = _panel()
    with suppress(Exception):
        await cb.message.edit_text(t, reply_markup=k)


def _admin_m(m: Message) -> bool:
    return bool(m.from_user) and ctx.is_admin(m.from_user.id) and m.chat.type == "private"


@router.message(Command("offer"))
async def cmd_offer(m: Message):
    if not _admin_m(m):
        return
    _wait.pop(m.from_user.id, None)
    t, k = _panel()
    await m.answer(t, reply_markup=k)


@router.callback_query(F.data == "adm_offer")
async def cb_adm_offer(cb: CallbackQuery):
    if not ctx.is_admin(cb.from_user.id):
        return await cb.answer("Not allowed", show_alert=True)
    _wait.pop(cb.from_user.id, None)
    await cb.answer()
    await _refresh(cb)


PROMPTS = {
    "add": "Send your coupons now. Separate them with a comma <code>,</code> or put one per line. You can also upload a <b>.txt</b> file.\nSend as many messages as you like, then /done.",
    "delay": "Send the delay in minutes (for example <code>10</code> or <code>45</code>). Allowed: 1 minute to 24 hours.",
    "reward": "Send the reward name (for example <code>Spotify Premium 3 Months</code>). It fills <code>{reward}</code> in the message.",
    "valid": "Send how many hours the offer stays valid after it is sent (for example <code>24</code>). Allowed: 1 to 720.",
    "min": "Send the minimum deposit in rupees that earns the reward (for example <code>50</code>). Send <code>0</code> for any amount.",
    "link": "Send the Redeem link (starts with https://). You may use <code>{coupon}</code> inside it, for example <code>https://www.spotify.com/redeem?code={coupon}</code>.\nSend <code>-</code> to remove the link: the Redeem button is then hidden.",
}


@router.callback_query(F.data.startswith("of:"))
async def cb_offer(cb: CallbackQuery):
    if not ctx.is_admin(cb.from_user.id):
        return await cb.answer("Not allowed", show_alert=True)
    act, uid = cb.data[3:], cb.from_user.id
    if act == "t":
        CFG["on"] = not CFG["on"]
        if not CFG["on"]:
            PENDING.clear()  # OFF = no new offer is sent any more, including to users whose timer is still running
            await _save("pending")
        await _save("cfg")
        await cb.answer("Offer " + ("ON" if CFG["on"] else "OFF: no new offers. Use 'Cancel active offers' to also stop pending rewards"), show_alert=not CFG["on"])
    elif act.startswith("d:") and act[2:].isdigit():
        CFG["delay_min"] = max(1, min(1440, int(act[2:])))
        await _save("cfg")
        await cb.answer(f"Send after {CFG['delay_min']} min")
    elif act == "new":
        CFG["only_new"] = not CFG.get("only_new")
        await _save("cfg")
        await cb.answer()
    elif act.startswith("w:") and act[2:] in PROMPTS:
        _wait[uid] = (act[2:], time.time())
        await cb.answer()
        return await cb.message.answer(PROMPTS[act[2:]] + "\n\n<i>/cancel to stop</i>")
    elif act == "clr":
        await cb.answer()
        return await cb.message.answer(f"Delete all <b>{len(COUPONS)}</b> unused coupons?",
                                       reply_markup=kb([btn("Yes, delete", "of:clr2", "danger", icon="none"), btn("No", "of:no", icon="none")]))
    elif act == "clr2":
        async with _lock:
            COUPONS.clear()
            await _save("coupons")
        await cb.answer("Coupons deleted")
        with suppress(Exception):
            await cb.message.delete()
        return
    elif act == "no":
        await cb.answer()
        with suppress(Exception):
            await cb.message.delete()
        return
    elif act == "cao":
        OFFERED.clear()
        await _save("offered")
        await cb.answer("Active offers cancelled")
    elif act == "rs":
        SENT.clear()
        REWARDED.clear()
        await _save("sent", "rewarded")
        await cb.answer("Everyone can get the offer again")
    elif act in ("all", "all2"):  # v30: ONE click, no confirmation step
        if _bc["running"]:
            return await cb.answer("A send to everyone is already running. Wait for its report.", show_alert=True)
        n = len(await ctx.db.all_user_ids())
        await cb.answer(f"Sending to up to {n} users… a report will arrive here when it finishes.", show_alert=True)
        spawn_bc(cb.bot, uid)
        return
    elif act == "test":
        await cb.answer("Sending test…")
        try:
            nm = cb.from_user.first_name or ""
            t1, k1 = build_offer(nm)
            await _send(cb.bot, uid, SID, t1, k1)
            t2, k2 = build_reward("TEST-COUPON-1234", nm)
            await _send(cb.bot, uid, SID_REWARD, t2, k2)
        except Exception as e:
            await cb.message.answer(f"Test failed: <code>{esc(str(e)[:300])}</code>")
        return
    else:
        return await cb.answer()
    await _refresh(cb)


_bc = {"running": False}


def spawn_bc(bot: Bot, admin_id: int):
    t = asyncio.create_task(_send_all(bot, admin_id))
    _tasks.add(t)
    t.add_done_callback(_tasks.discard)


async def _send_all(bot: Bot, admin_id: int):
    """One click: send the offer to every user. Skips only: banned users, users whose earlier offer is still open, and (if 'Only new' is Yes) users who already deposited."""
    _bc["running"] = True
    sent = open_ = paid = blocked = failed = 0
    try:
        users = await ctx.db.users_basic()
        depositors = await ctx.db.credited_user_ids() if CFG.get("only_new") else set()
        now = time.time()
        for u in users:
            uid = int(u["tg_id"])
            if ctx.is_admin(uid) and uid != admin_id:
                continue
            if OFFERED.get(uid, 0) > now:
                open_ += 1
                continue
            if uid in depositors:
                paid += 1
                continue
            try:
                text, mk = build_offer(u.get("first_name") or "")
                await _send(bot, uid, SID, text, mk)
                SENT.add(uid)
                REWARDED.discard(uid)  # a fresh offer can earn a fresh reward
                PENDING.pop(uid, None)
                OFFERED[uid] = time.time() + int(CFG["valid_h"]) * 3600
                sent += 1
                if sent % 25 == 0:
                    await _save("sent", "offered", "pending", "rewarded")
            except TelegramForbiddenError:
                blocked += 1
            except Exception as e:
                if getattr(e, "retry_after", None):
                    await asyncio.sleep(int(e.retry_after) + 1)
                failed += 1
                log.warning("offer-all to %s failed: %r", uid, e)
            await asyncio.sleep(0.05)
        await _save("sent", "offered", "pending", "rewarded")
    except Exception:
        log.exception("offer send-all")
    finally:
        _bc["running"] = False
    extra = ""
    if paid:
        extra += f"\nSkipped <b>{paid}</b> users who already deposited (turn 'Only new' to No to include them)."
    if open_:
        extra += f"\nSkipped <b>{open_}</b> users whose earlier offer is still open."
    if not COUPONS:
        extra += "\n<b>Coupon pool is empty</b>: users who deposit will get their coupon once you add coupons."
    with suppress(Exception):
        await bot.send_message(admin_id, f"<b>Offer sent to everyone</b>\nDelivered <b>{sent}</b> · blocked bot <b>{blocked}</b> · failed <b>{failed}</b>{extra}\nOffers open now <b>{len(OFFERED)}</b> · coupons left <b>{len(COUPONS)}</b>")


def _waiting(m: Message) -> bool:
    return bool(m.from_user) and m.chat.type == "private" and _kind(m.from_user.id) is not None


def _waiting_text(m: Message) -> bool:
    """Waiting for input AND the message is not a command (commands such as /start keep working)."""
    return _waiting(m) and bool(m.text) and not m.text.startswith("/")


@router.message(Command("cancel"), _waiting)
async def cmd_cancel(m: Message):
    _wait.pop(m.from_user.id, None)
    await m.answer("Cancelled.")


@router.message(Command("done"), _waiting)
async def cmd_done(m: Message):
    _wait.pop(m.from_user.id, None)
    t, k = _panel()
    await m.answer(t, reply_markup=k)


@router.message(Command("offeradd"))
async def cmd_offeradd(m: Message, command: CommandObject):
    if not _admin_m(m):
        return
    items = parse_coupons(command.args or "")
    if not items:
        return await m.answer("Usage: <code>/offeradd CODE1, CODE2, CODE3</code> (or one per line). Or use /offer → Add coupons.")
    n = await add_coupons(items)
    await m.answer(f"Added <b>{n}</b> coupon(s). Total left: <b>{len(COUPONS)}</b>")


@router.message(F.document, _waiting)
async def msg_offer_file(m: Message):
    if _kind(m.from_user.id) != "add":
        return
    d = m.document
    if (d.file_size or 0) > 2_000_000:
        return await m.answer("File too big (max 2 MB).")
    buf = io.BytesIO()
    await m.bot.download(d, destination=buf)
    items = parse_coupons(buf.getvalue().decode("utf-8", "ignore"))
    n = await add_coupons(items)
    await m.answer(f"Added <b>{n}</b> coupon(s) from the file. Total left: <b>{len(COUPONS)}</b>\nSend more or /done.")


@router.message(F.text, _waiting_text)
async def msg_offer_input(m: Message):
    kind, txt = _kind(m.from_user.id), (m.text or "").strip()
    if kind == "add":
        total = len([x for x in re.split(r"[,\n\r;]+", txt) if x.strip()])
        n = await add_coupons(parse_coupons(txt))
        skipped = f" (skipped {total - n} duplicate)" if n < total else ""
        return await m.answer(f"Added <b>{n}</b> coupon(s){skipped}. Total left: <b>{len(COUPONS)}</b>\nSend more or /done.")
    if kind == "delay":
        mt = re.fullmatch(r"(\d{1,4})\s*(m|min|h|hr)?", txt.lower())
        if not mt:
            return await m.answer("Send a number like <code>10</code>, or <code>2h</code>.")
        n = int(mt.group(1)) * (60 if (mt.group(2) or "m").startswith("h") else 1)
        if not 1 <= n <= 1440:
            return await m.answer("Allowed: 1 minute to 24 hours.")
        CFG["delay_min"] = n
    elif kind == "valid":
        if not txt.isdigit() or not 1 <= int(txt) <= 720:
            return await m.answer("Send a number of hours between 1 and 720.")
        CFG["valid_h"] = int(txt)
    elif kind == "min":
        if not txt.isdigit() or int(txt) > 100000:
            return await m.answer("Send a whole number of rupees, or <code>0</code> for any amount.")
        CFG["min_inr"] = int(txt)
    elif kind == "reward":
        if not 2 <= len(txt) <= 60:
            return await m.answer("Keep it between 2 and 60 characters.")
        CFG["reward"] = txt
    elif kind == "link":
        if txt == "-":
            CFG["link"] = ""
        elif re.match(r"^(https?://|tg://)\S+$", txt):
            CFG["link"] = txt
        else:
            return await m.answer("The link must start with https:// . Send <code>-</code> to remove it.")
    _wait.pop(m.from_user.id, None)
    await _save("cfg")
    t, k = _panel()
    await m.answer("Saved.\n\n" + t, reply_markup=k)
