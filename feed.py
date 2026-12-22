"""Public group feed: the bot posts live activity into a Telegram group, in the same style as big reseller stores.

  * New Purchase!        (after every successful order, buyer name masked)
  * Wallet Topped Up!    (after every credited deposit, user id masked)
  * New member joined!   (when a brand-new user starts the bot)
  * Stock Added!         (when the supplier stock of a product goes up)
  * Hourly Stock Status  (full stock list, every hour)

Stock and welcome posts use the store's animated theme by default. Admins can override icons with /feedemoji.
Unmapped icons fall back to normal emoji. Settings live in the DB (settings key "feed_cfg").

Admin commands:  /setfeed  ·  /feed  ·  /feedemoji  ·  /feedtest
"""
import asyncio
import html
import json
import logging
import os
import re
import time
from contextlib import suppress
from decimal import ROUND_HALF_UP, Decimal
from types import SimpleNamespace

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramForbiddenError, TelegramRetryAfter
from aiogram.filters import Command, CommandObject
from aiogram.types import CallbackQuery, Message

import config as C
import theme as T
from theme import btn, kb

log = logging.getLogger("feed")
router = Router()

# ───────────────────────── emoji slots (premium emoji used in the posts) ─────────────────────────
# slot -> (plain fallback, label shown in /feedemoji). ORDER = order used when you send many emoji in one message.
SLOTS = {
    "cart": ("🛒", "New Purchase title icon"),
    "clock": ("⏰", "24h clock next to New Purchase"),
    "verified": ("✅", "Verified badge before the user"),
    "qty": ("🔢", "Qty icon"),
    "price": ("💲", "Price icon"),
    "bolt": ("⚡", "Delivered instantly icon"),
    "ok": ("✅", "Green tick after Delivered"),
    "gem": ("💎", "Wallet Topped Up title icon"),
    "bank": ("🏦", "'via method' icon"),
    "rocket": ("🚀", "Instant credit icon"),
    "welcome": ("⭐", "New member title icon"),
    "celebrate": ("🎉", "Welcome sign-off"),
    "community": ("👥", "Member count"),
    "summary": ("📊", "Stock status title"),
    "added": ("🎁", "Stock added / total available"),
    "drop": ("🔥", "Stock Added title"),
    "available": ("✅", "Available now"),
}

# Keep the original bulk order and accept the old command names. Separate keys
# let the new design take effect without deleting saved icons from the old feed.
LEGACY_SLOTS = {
    "party": "welcome", "bag": "celebrate", "member": "community",
    "chart": "summary", "box": "added", "restock": "drop",
}
ALERT_THEME = {
    "welcome": "star", "celebrate": "party", "community": "group",
    "summary": "list", "added": "gift", "drop": "fire", "available": "success",
}

CFG: dict = {
    "chat": None, "topic": None,
    "purchase": True, "topup": True, "join": True, "stock_add": True, "hourly": True,
    "min_add": 1,       # post "Stock Added" only when stock grew by at least this much
    "every_min": 60,    # stock status interval in minutes (60 = hourly, 180 = every 3 hours ...); "hourly" toggle turns it off
    "tz_min": 330,      # posts are aligned to the clock in this timezone (330 = India, UTC+5:30)
    "emoji": {},        # slot -> custom_emoji_id
}
TOGGLES = {"purchase": "Purchases", "topup": "Wallet top-ups", "join": "New members", "stock_add": "Stock added", "hourly": "Stock status"}
EVERY_PRESETS = [(30, "30m"), (60, "1h"), (120, "2h"), (180, "3h"), (360, "6h"), (720, "12h"), (1440, "24h")]


def every_label(m: int) -> str:
    m = int(m)
    return f"{m // 60}h" if m % 60 == 0 else f"{m}m"

ctx = SimpleNamespace(db=None, get_products=None, is_admin=lambda uid: False, notify_admins=None)
_q: asyncio.Queue | None = None
_me = {"u": None}
_last_err = {"t": 0.0}
_tasks: set = set()


# ───────────────────────── helpers ─────────────────────────
def esc(x) -> str:
    return html.escape(str(x), quote=False)


def _emoji_id(slot: str) -> str | None:
    override = (CFG["emoji"] or {}).get(slot)
    if override or slot not in ALERT_THEME or not CFG.get("use_alert_theme", True):
        return override
    return T.emoji_id(ALERT_THEME[slot])


def e(slot: str) -> str:
    """Premium emoji for a slot (plain emoji when not set / animated emoji is off)."""
    g = SLOTS[slot][0]
    cid = _emoji_id(slot)
    if cid and T.CE["on"]:
        T.FALLBACK.setdefault(cid, g)
        return f'<tg-emoji emoji-id="{cid}">{g}</tg-emoji>'
    return g


def mask_name(name) -> str:
    """'Aarav' -> 'A•••••v' (first + last letter only)."""
    ch = [c for c in str(name or "") if c.isalnum()]
    if not ch:
        return "U•••••r"
    if len(ch) == 1:
        return ch[0] + "•••"
    return ch[0] + "•" * (5 if len(ch) >= 7 else 3) + ch[-1]


def mask_id(uid) -> str:
    """123456789 -> '12***789'."""
    s = str(uid)
    return s if len(s) <= 5 else f"{s[:2]}***{s[-3:]}"


def usd(x) -> str:
    d = Decimal(str(x)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if d == 0 and Decimal(str(x)) > 0:
        return f"${Decimal(str(x)).normalize():f}"
    return f"${d:,.2f}"


def pname(p) -> str:
    raw = str(p.get("name") or p.get("key") or "")
    n = re.sub(r"[\s_]+", " ", raw).strip(" -|·")
    return n.title() if n and (n.islower() or "_" in raw) else n


def brand(p) -> str:
    return T.brand_tag(p) if p else ""


METHOD_LABEL = {"crypto": "Crypto (CCPayment)", "binancepay": "Binance Pay USDT", "razorpay": "UPI", "upi": "UPI"}


def _on(kind: str) -> bool:
    return bool(CFG.get("chat")) and bool(CFG.get(kind)) and _q is not None


def post(text: str, markup=None):
    if _q is None or not CFG.get("chat"):
        return
    try:
        _q.put_nowait((text, markup))
        return True
    except asyncio.QueueFull:
        log.warning("feed queue full, dropping a post")


def source_enabled():
    return _on("stock_add")


async def source_post(text, icon):
    if not source_enabled():
        return "off"
    username = _me["u"] or (await _bot().me()).username
    link = f"https://t.me/{username}?start=source"
    markup = kb([btn("View product", url=link, style="success", icon=icon)])
    return "queued" if post(text, markup) else "failed"


async def buy_button(p: dict):
    """Green 'Buy Now' url-button that opens the product inside the bot."""
    try:
        if not _me["u"]:
            _me["u"] = (await _bot().me()).username
    except Exception:
        return None
    bid = T.brand_id(p)
    return kb([btn("Buy Now", url=f"https://t.me/{_me['u']}?start=p_{T.pkh(p['key'])}", style="success", icon=bid or "shop")])


_BOT = {"b": None}


def _bot() -> Bot:
    return _BOT["b"]


# ───────────────────────── post builders ─────────────────────────
def t_purchase(buyer: str, p: dict, qty: int, amount) -> str:
    return (
        f"{e('cart')} <b>New Purchase!</b> {e('clock')}\n\n"
        f"{e('verified')} {esc(mask_name(buyer))}\n"
        f"{(brand(p) + ' ' + esc(pname(p))).strip()}\n"
        f"{e('qty')} Qty: {qty}\n"
        f"{e('price')} {usd(amount)}\n\n"
        f"{e('bolt')} <b>Delivered instantly</b> {e('ok')}"
    )


def t_topup(uid, amount, method: str) -> str:
    return (
        f"{e('gem')} <b>Wallet Topped Up!</b>\n\n"
        f"{e('verified')} {esc(mask_id(uid))} added <b>{usd(amount)}</b>\n"
        f"{e('bank')} via <b>{esc(METHOD_LABEL.get(method, method or 'Wallet'))}</b>\n\n"
        f"{e('rocket')} <b>Instant credit!</b>"
    )


def t_join(name: str, total) -> str:
    n = (name or "Someone").strip()[:24]
    return (
        f"{e('welcome')} <b>New member joined {esc(C.BOT_NAME)}!</b>\n\n"
        f"{esc(n)} just joined!\n"
        f"{e('community')} Members: {total:,}\n\n"
        f"Welcome to the family! {e('celebrate')}"
    )


def t_stock_one(p: dict, added: int) -> str:
    return (
        f"{e('drop')} <b>Stock Added!</b>\n\n"
        f"{(brand(p) + ' ' + esc(pname(p))).strip()}\n"
        f"{e('added')} +{added:,} added · <b>{p['stock']:,}</b> in stock\n\n"
        f"{e('available')} <b>Available now</b>"
    )


def t_stock_many(items: list) -> str:
    lines = "\n".join(f"{brand(p)} {esc(pname(p))}: +{a:,} (now {p['stock']:,})".strip() for p, a in items)
    return f"{e('drop')} <b>Stock Added!</b>\n\n<blockquote>{lines}</blockquote>\n\n{e('available')} <b>Available now</b>"


def t_hourly(prods: dict) -> list[str]:
    """Hourly Stock Status, one quoted block. Split in several messages only if it would pass Telegram's 4096 limit."""
    lines, total = [], 0
    for p in prods.values():
        s = max(int(p.get("stock", 0)), 0)
        total += s
        lines.append(f"{brand(p)} {esc(pname(p))}: {s:,} in stock".strip())
    head = f"{e('summary')} <b>{'Hourly Stock Status' if int(CFG.get('every_min', 60)) == 60 else 'Stock Status'}</b>"
    foot = f"{e('added')} <b>Total available:</b> {total:,}"
    chunks, cur, size = [], [], 0
    for ln in lines:
        vis = len(re.sub(r"<[^>]+>", "", ln)) + 1
        if cur and size + vis > 3400:
            chunks.append(cur)
            cur, size = [], 0
        cur.append(ln)
        size += vis
    chunks.append(cur)
    out = []
    for i, ch in enumerate(chunks):
        body = "\n".join(ch)
        txt = (head + "\n" if i == 0 else "") + body + (f"\n\n{foot}" if i == len(chunks) - 1 else "")
        out.append(f"<blockquote>{txt}</blockquote>")
    return out


# ───────────────────────── public hooks (called from main.py, never raise) ─────────────────────────
async def purchase(buyer_name: str, p: dict, qty: int, amount):
    try:
        if _on("purchase"):
            post(t_purchase(buyer_name, p, qty, amount), await buy_button(p))
    except Exception:
        log.exception("feed purchase")


async def topup(d: dict):
    try:
        if _on("topup"):
            post(t_topup(d["tg_id"], d["amount"], d.get("method") or ""))
    except Exception:
        log.exception("feed topup")


async def new_member(name: str):
    try:
        if _on("join"):
            try:
                total = int((await ctx.db.stats())["users"])
            except Exception:
                return
            post(t_join(name, total))
    except Exception:
        log.exception("feed join")


# ───────────────────────── sender (rate-limited queue) ─────────────────────────
async def _alert_admins(msg: str):
    if time.time() - _last_err["t"] < 3600 or not ctx.notify_admins:
        return
    _last_err["t"] = time.time()
    with suppress(Exception):
        await ctx.notify_admins(_bot(), msg)


async def _worker(bot: Bot):
    while True:
        text, mk = await _q.get()
        chat = CFG.get("chat")
        if not chat:
            continue
        for _ in range(3):
            try:
                await bot.send_message(chat, text, reply_markup=mk, message_thread_id=CFG.get("topic") or None, disable_notification=True)
                break
            except TelegramRetryAfter as ex:
                await asyncio.sleep(ex.retry_after + 1)
            except TelegramForbiddenError as ex:
                log.warning("feed: no access to group: %s", ex)
                await _alert_admins("<b>Group feed can't post</b>\nAdd the bot to the group as admin (permission: post messages), then run /feed → Send test.")
                break
            except Exception as ex:
                log.warning("feed post failed: %r", ex)
                await _alert_admins(f"<b>Group feed post failed</b>\n<code>{esc(str(ex)[:300])}</code>\nCheck the group id (/setfeed) and that the bot is an admin there.")
                break
        await asyncio.sleep(1.2)  # a group allows ~20 messages a minute


async def _load():
    raw = await ctx.db.get_setting("feed_cfg")
    if raw:
        with suppress(Exception):
            CFG.update(json.loads(raw))
    env = os.getenv("FEED_CHAT_ID", "").strip()
    if env and not CFG.get("chat"):
        with suppress(ValueError):
            CFG["chat"] = int(env)


async def _save():
    await ctx.db.set_setting("feed_cfg", json.dumps(CFG))


# ───────────────────────── background loops ─────────────────────────
async def post_hourly():
    prods = await ctx.get_products(force=True)
    if not prods:
        return
    for txt in t_hourly(prods):
        post(txt)


async def hourly_loop():
    """Posts the stock status every `every_min` minutes, aligned to the clock of `tz_min` (60 -> every full hour, 180 -> 12, 3, 6 ...)."""
    while True:
        off = int(CFG.get("tz_min", 330)) * 60
        step = max(10, int(CFG.get("every_min", 60))) * 60
        now = time.time()
        nxt = ((now + off) // step + 1) * step - off  # next slot on the clock
        # wake up in short naps so a changed interval / toggle applies without waiting for the old slot
        while time.time() < nxt - 2:
            await asyncio.sleep(min(30, max(1, nxt - time.time())))
            if max(10, int(CFG.get("every_min", 60))) * 60 != step:
                break
        else:
            if _on("hourly"):
                try:
                    await post_hourly()
                except Exception:
                    log.exception("stock status post")
            await asyncio.sleep(5)


async def stock_loop():
    """Compare supplier stock every 2 minutes; when it goes UP, post 'Stock Added!'."""
    await asyncio.sleep(45)
    while True:
        try:
            prods = await ctx.get_products()
            raw = await ctx.db.get_setting("feed_stock")
            try:
                old = json.loads(raw) if raw else None
            except ValueError:
                old = None
            # Private additions have their own alerts. Track just the supplier quantity here.
            cur = {k: max(int(p.get("_supplier", p)["stock"]), 0) for k, p in prods.items()
                   if "_supplier" in p or not p.get("own")}
            if old is None:  # first run only records the stock: no flood
                await ctx.db.set_setting("feed_stock", json.dumps(cur))
            else:
                events = []
                for k, s in cur.items():
                    before = int(old.get(k, 0))
                    if s - before >= max(1, int(CFG.get("min_add", 1))):
                        events.append((prods[k], s - before))
                if cur != old:
                    await ctx.db.set_setting("feed_stock", json.dumps(cur))  # saved before posting -> restart can't repeat a post
                if events and _on("stock_add"):
                    if len(events) <= 4:
                        for p, a in events:
                            post(t_stock_one(p, a), await buy_button(p))
                    else:
                        for i in range(0, len(events), 25):
                            post(t_stock_many(events[i:i + 25]))
        except Exception:
            log.exception("feed stock watcher")
        await asyncio.sleep(120)


async def start(bot: Bot, db, get_products, is_admin, notify_admins):
    """Call once at startup (inside the running event loop)."""
    global _q
    ctx.db, ctx.get_products, ctx.is_admin, ctx.notify_admins = db, get_products, is_admin, notify_admins
    _BOT["b"] = bot
    await _load()
    cfg_emoji = CFG.get("emoji") or {}
    CFG["emoji"] = {k: v for k, v in cfg_emoji.items() if k in SLOTS or k in LEGACY_SLOTS}
    _q = asyncio.Queue(maxsize=300)
    for coro in (_worker(bot), hourly_loop(), stock_loop()):
        t = asyncio.create_task(coro)
        _tasks.add(t)
        t.add_done_callback(_tasks.discard)
    log.info("group feed ready (chat=%s)", CFG.get("chat"))


# ───────────────────────── admin: /setfeed /feed /feedemoji /feedtest ─────────────────────────
def _admin(m: Message) -> bool:
    return bool(m.from_user) and ctx.is_admin(m.from_user.id)


@router.message(Command("setfeed"))
async def cmd_setfeed(m: Message, command: CommandObject):
    if not _admin(m):
        return
    arg = (command.args or "").strip()
    if m.chat.type in ("group", "supergroup"):
        chat, topic = m.chat.id, (m.message_thread_id if getattr(m, "is_topic_message", False) else None)
    elif re.fullmatch(r"-?\d{5,}", arg):
        chat, topic = int(arg), None
    else:
        return await m.answer("Send <code>/setfeed</code> inside your group (the bot must be admin there), or here as\n<code>/setfeed -1001234567890</code>")
    CFG["chat"], CFG["topic"] = chat, topic
    await _save()
    try:
        info = await _bot().get_chat(chat)
        title = esc(info.title or chat)
    except Exception as ex:
        title = f"<code>{chat}</code> (could not read the group: {esc(str(ex)[:120])})"
    await _bot().send_message(m.from_user.id, f"<b>Group feed connected</b>\n{title}\nTest it: /feed → Send test", disable_notification=True)


def _panel():
    on = lambda k: "On" if CFG.get(k) else "Off"  # noqa: E731
    chat = f"<code>{CFG['chat']}</code>" + (f" · topic <code>{CFG['topic']}</code>" if CFG.get("topic") else "") if CFG.get("chat") else "not set → send /setfeed in your group"
    set_n = sum(1 for s in SLOTS if _emoji_id(s))
    text = (
        "<b>Group feed</b>\n<blockquote>"
        f"Group  {chat}\n"
        + "\n".join(f"{lbl}  <b>{on(k)}</b>" for k, lbl in TOGGLES.items())
        + f"\nPremium emoji  <b>{set_n}/{len(SLOTS)}</b> set (/feedemoji)"
        f"\nStock status every  <b>{every_label(CFG.get('every_min', 60))}</b>"
        f"\nMin stock increase  <b>{CFG.get('min_add', 1)}</b>"
        "</blockquote>"
    )
    rows = []
    items = [btn(f"{lbl}: {on(k)}", f"fd:t:{k}", "success" if CFG.get(k) else None, icon="none") for k, lbl in TOGGLES.items()]
    rows += [items[i:i + 2] for i in range(0, len(items), 2)]
    cur = int(CFG.get("every_min", 60))
    ev = [btn(("• " if m == cur else "") + lbl, f"fd:e:{m}", "primary" if m == cur else None, icon="none") for m, lbl in EVERY_PRESETS]
    rows += [ev[:4], ev[4:]]
    rows.append([btn("Send test", "fd:test", "primary", icon="none"), btn("Post stock now", "fd:stock", icon="none")])
    rows.append([btn("‹ Admin", "adm", icon="none")])
    return text, kb(*rows)


@router.message(Command("feed"))
async def cmd_feed(m: Message):
    if not _admin(m) or m.chat.type != "private":
        return
    t, k = _panel()
    await m.answer(t, reply_markup=k)


@router.callback_query(F.data == "adm_feed")
async def cb_adm_feed(cb: CallbackQuery):
    if not ctx.is_admin(cb.from_user.id):
        return await cb.answer("Not allowed", show_alert=True)
    await cb.answer()
    t, k = _panel()
    with suppress(Exception):
        await cb.message.edit_text(t, reply_markup=k)


@router.callback_query(F.data.startswith("fd:"))
async def cb_feed(cb: CallbackQuery):
    if not ctx.is_admin(cb.from_user.id):
        return await cb.answer("Not allowed", show_alert=True)
    act = cb.data[3:]
    if act.startswith("t:") and act[2:] in TOGGLES:
        CFG[act[2:]] = not CFG.get(act[2:])
        await _save()
        await cb.answer()
    elif act.startswith("e:") and act[2:].isdigit():
        CFG["every_min"] = max(10, int(act[2:]))
        await _save()
        await cb.answer(f"Stock status every {every_label(CFG['every_min'])}")
    elif act == "test":
        if not CFG.get("chat"):
            return await cb.answer("Set the group first: send /setfeed inside it.", show_alert=True)
        await cb.answer("Sending test posts…")
        await send_samples(cb.from_user)
        return
    elif act == "stock":
        if not CFG.get("chat"):
            return await cb.answer("Set the group first: send /setfeed inside it.", show_alert=True)
        await cb.answer("Posting stock status…")
        await post_hourly()
        return
    else:
        return await cb.answer()
    t, k = _panel()
    with suppress(Exception):
        await cb.message.edit_text(t, reply_markup=k)


async def send_samples(u):
    """One sample of every post type, so you can check the look (names/ids shown here are the admin's own)."""
    prods = await ctx.get_products(force=True)
    p = next((x for x in prods.values() if x["stock"] > 0), None) or next(iter(prods.values()), None)
    if p:
        post(t_purchase(u.first_name or "Admin", p, 1, p["price"]), await buy_button(p))
    post(t_topup(u.id, Decimal("10"), "crypto"))
    post(t_join(u.first_name or "Admin", int((await ctx.db.stats())["users"])))
    if p:
        post(t_stock_one(p, 25), await buy_button(p))
    for txt in t_hourly(prods):
        post(txt)


@router.message(Command("feedevery"))
async def cmd_feedevery(m: Message, command: CommandObject):
    """/feedevery 3h  ·  /feedevery 90m  ·  /feedevery 3 (hours)  ·  /feedevery off  ·  /feedevery on"""
    if not _admin(m) or m.chat.type != "private":
        return
    a = (command.args or "").strip().lower().replace(" ", "")
    if a in ("off", "on"):
        CFG["hourly"] = a == "on"
        await _save()
        return await m.answer(f"Stock status posts are now <b>{'On' if CFG['hourly'] else 'Off'}</b>.")
    mt = re.fullmatch(r"(\d{1,4})(m|min|h|hr|hrs)?", a)
    if not mt:
        return await m.answer("Examples:\n<code>/feedevery 3h</code> every 3 hours\n<code>/feedevery 90m</code> every 90 minutes\n<code>/feedevery off</code> stop\n<code>/feedevery on</code> start again\n"
                              f"Now: <b>{every_label(CFG.get('every_min', 60))}</b> · {'On' if CFG.get('hourly') else 'Off'}")
    n = int(mt.group(1)) * (1 if (mt.group(2) or "h").startswith("m") else 60)
    if not 10 <= n <= 10080:
        return await m.answer("Choose between 10 minutes and 7 days.")
    CFG["every_min"], CFG["hourly"] = n, True
    await _save()
    await m.answer(f"Stock status will be posted every <b>{every_label(n)}</b> (On).")


@router.message(Command("feedtest"))
async def cmd_feedtest(m: Message):
    if not _admin(m) or m.chat.type != "private":
        return
    if not CFG.get("chat"):
        return await m.answer("Set the group first: send /setfeed inside it.")
    await send_samples(m.from_user)
    await m.answer("Test posts queued. Check the group.")


def _emoji_ids(m: Message) -> list[str]:
    return [en.custom_emoji_id for en in (m.entities or []) if en.type == "custom_emoji" and en.custom_emoji_id]


@router.message(Command("feedemoji"))
async def cmd_feedemoji(m: Message, command: CommandObject):
    if not _admin(m) or m.chat.type != "private":
        return
    arg = (command.args or "").strip()
    ids = _emoji_ids(m)
    em = CFG.setdefault("emoji", {})
    if arg.lower() == "reset":
        em.clear()
        CFG["use_alert_theme"] = False
        await _save()
        return await m.answer("Feed emoji reset to normal emoji.")
    if arg.lower() == "theme":
        for slot in ALERT_THEME:
            em.pop(slot, None)
        CFG["use_alert_theme"] = True
        await _save()
        return await m.answer("Stock and welcome posts now use the store theme.")
    first = arg.split(None, 1)[0].lower() if arg else ""
    first = LEGACY_SLOTS.get(first, first)
    if first in SLOTS and ids:  # /feedemoji cart <one premium emoji>
        em[first] = ids[0]
        await _save()
        return await m.answer(f"{SLOTS[first][1]} set: {e(first)}")
    if ids:  # many emoji in one message -> slots in order
        done = []
        for slot, cid in zip(SLOTS, ids):
            em[slot] = cid
            done.append(slot)
        await _save()
        miss = [s for s in SLOTS if not _emoji_id(s)]
        return await m.answer(f"<b>{len(done)} slot(s) set</b>: " + " ".join(e(s) for s in done)
                              + (f"\nStill plain: {', '.join(miss)}" if miss else "\nAll slots set. Check with /feedtest"))
    lines = [f"{i}. <code>{s}</code> {e(s)}  {esc(lbl)}" for i, (s, (_g, lbl)) in enumerate(SLOTS.items(), 1)]
    await m.answer(
        "<b>Feed premium emoji</b>\n" + "\n".join(lines) + "\n\n"
        f"<b>Set all at once:</b> send <code>/feedemoji</code> followed by {len(SLOTS)} premium emoji in the order above (one message).\n"
        "<b>Set one:</b> <code>/feedemoji cart 🛒</code> (use a premium emoji)\n"
        "Restore stock and welcome icons with <code>/feedemoji theme</code>\n"
        "<b>Reset:</b> <code>/feedemoji reset</code>\n"
        "Tip: you need Telegram Premium to send premium emoji, and the bot owner must have Premium for them to animate."
    )
