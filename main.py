import asyncio
import hashlib
import hmac
import html
import json
import logging
import random
import re
import time
import uuid
from urllib.parse import urlencode
from collections import Counter, defaultdict
from contextlib import suppress
from datetime import datetime, timedelta, timezone
from decimal import ROUND_DOWN, ROUND_UP, Decimal
from types import SimpleNamespace

from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import BufferedInputFile, CallbackQuery, ErrorEvent, InlineKeyboardMarkup, Message, WebAppInfo
from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application
from aiohttp import web
import payment_qr

import config as C
import stock
import source_sale
import supplier_pricing as pricing
import invites
import gemini
from aiogram.types import InlineKeyboardButton, ChatMemberUpdated
import stock_admin
import bonus
import broadcasts
from product_alerts import ProductAlerts
import feed
import group_cleanup
import membership
import offer
import resellerapi as RA
import website as WEB
import screens as S
import theme as T
import webadmin
from cupponhub import delivery, uncertain, APIError, APIUncertain, CupponAPI
from db import DB, DBError, SEGMENT_LABELS
from fmt import credit_usdt, inr_only, RATE, both, inr, money, rs, usdt
from binancepay import BinancePay, BinancePayError
from ccpay import CCPay, CCPayError
from cryptopay import CryptoPay, payment_link
from ccpay import verify_webhook as cc_verify_webhook
from rzp import Razorpay, RazorpayError, verify_webhook  # noqa: F401
from i18n_tr import LANGS, TR as TR_ALL
from theme import BRANDS, CE, EMO, LOGO_FILES, E, brand_id, brand_tag, btn, cid, kb, nav, nice, pkh, short

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("bot")

S.set_emoji_hook(E)


def _nav_label(key: str):
    return S.label("nav", key), S.icon_is_on("nav", key)


T.set_nav_hook(_nav_label)


def sb(sid: str, key: str, cb=None, style=None, url=None, copy=None, pre: str = "", icon=None, **vars):
    """Editable button: label, visibility and icon come from the Customize settings. Hidden -> None (kb() drops it)."""
    if not S.visible(sid, key):
        return None
    slot = icon if icon is not None else S.icon_for(sid, key)
    return btn(pre + S.label(sid, key, **vars), cb, style, url=url, copy=copy, icon=slot or "none")
db = DB(C.SUPABASE_URL, C.SUPABASE_KEY)
api = CupponAPI(C.CUPPON_API_KEY, C.CUPPON_API_BASE)
ccpay = CCPay(C.CCPAYMENT_APP_ID, C.CCPAYMENT_APP_SECRET) if (C.CCPAYMENT_APP_ID and C.CCPAYMENT_APP_SECRET) else None
cryptopay: CryptoPay | None = None
bpay = (BinancePay(C.BINANCE_API_KEY, C.BINANCE_API_SECRET, C.BINANCE_API_BASE)
        if (C.BINANCE_API_KEY and C.BINANCE_API_SECRET and C.BINANCE_PAY_ID) else None)
rzp = Razorpay(C.RAZORPAY_KEY_ID, C.RAZORPAY_KEY_SECRET) if (C.RAZORPAY_KEY_ID and C.RAZORPAY_KEY_SECRET) else None
BG: set = set()  # keeps background watcher tasks alive
USER_LANG: dict[int, str] = {}   # uid -> language code (fallback when the users.lang column does not exist yet)
ALERTS_OFF: dict[int, bool] = {}  # uid -> alerts muted (filled by the middleware on every update)
_lang_warn = {"t": 0.0}
MARKUPS: dict[str, Decimal] = {}
HOWTO: dict[str, str] = {}  # product key -> "how to use" text (HTML), persisted in settings "howto"
CATCFG: dict = {"hidden": [], "rename": {}}  # shop category buttons: hidden names + display names (persisted in settings "cat_cfg")


def cat_label(c: str) -> str:
    return CATCFG["rename"].get(c) or c
router = Router()
locks: dict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
SIX = Decimal("0.000001")
PAGE = 8  # products / rows per page


# ───────────────────────── helpers ─────────────────────────
def markup(d: Decimal, key: str | None = None) -> Decimal:
    if stock.local(key):
        return Decimal(d)
    pct = MARKUPS.get(key, C.MARKUP_PERCENT) if key else C.MARKUP_PERCENT
    return (Decimal(d) * (1 + pct / 100)).quantize(SIX, rounding=ROUND_UP)


async def load_markups():
    try:
        fresh = await db.get_markups()
        MARKUPS.clear()
        MARKUPS.update(fresh)
        try:
            await pricing.load(db)
        except Exception:
            log.exception("Could not load fixed supplier prices")
        r = await db.get_setting("inr_per_usd")
        if r:
            RATE["inr"] = Decimal(r)
        else:
            # SQL uses the admin rate first and the deployment's configured rate otherwise.
            with suppress(Exception):
                await db.set_setting("invite_default_rate", C.INR_PER_USD)
        xp = await db.get_setting("extra_packs")
        if xp:
            for n_, t_ in json.loads(xp).items():
                if n_ not in T.THEME_PACKS:
                    T.THEME_PACKS.append(n_)
                T.PACK_LABEL[n_] = t_
        em = await db.get_setting("emoji_slots")
        if em:
            EMO.clear()
            EMO.update(json.loads(em))
        cc = await db.get_setting("cat_cfg")
        if cc:
            d_ = json.loads(cc)
            CATCFG["hidden"] = list(d_.get("hidden", []))
            CATCFG["rename"] = dict(d_.get("rename", {}))
        ht = await db.get_setting("howto")
        HOWTO.clear()
        if ht:
            HOWTO.update(json.loads(ht))
        bm = await db.get_setting("brand_map")
        if bm:
            BRANDS.clear()
            BRANDS.update(json.loads(bm))
        lf = await db.get_setting("logo_files")
        if lf:
            LOGO_FILES.clear()
            LOGO_FILES.update(json.loads(lf))
        CE["on"] = (await db.get_setting("emoji_on")) != "0"
        fx_ = await db.get_setting("fj_extra")
        FJ_EXTRA.clear()
        if fx_:
            FJ_EXTRA.extend(json.loads(fx_))
        await bonus.load(db)
        await S.load(db)
        rt = await db.get_setting("runtime")
        if rt:
            RT.clear()
            RT.update(json.loads(rt))
            C.apply_runtime(RT)
    except Exception:
        log.exception("could not load settings")


def esc(x) -> str:
    return html.escape(str(x))


async def save_emoji():
    await db.set_setting("emoji_slots", json.dumps(EMO, ensure_ascii=False))
    await db.set_setting("emoji_on", "1" if CE["on"] else "0")


async def save_brands():
    await db.set_setting("brand_map", json.dumps(BRANDS, ensure_ascii=False))


async def save_logos():
    await db.set_setting("logo_files", json.dumps(LOGO_FILES, ensure_ascii=False))


# Telegram message effects (animated, private chats only, new messages only)
FX_PARTY, FX_FIRE, FX_LIKE, FX_HEART = "5046509860389126442", "5104841245755180586", "5107584321108051014", "5044134455711629726"


async def send_fx(bot: Bot, chat_id: int, text: str, effect: str = FX_PARTY, **kw):
    """v29: animations removed. Sends a normal message (the `effect` argument is ignored)."""
    return await bot.send_message(chat_id, text, **kw)


async def celebrate(bot: Bot, chat_id: int, slot: str = "party", ttl: float = 6):
    """v29: disabled. It used to send a big animated emoji; now it does nothing."""
    return
    try:
        msg = await bot.send_message(chat_id, E(slot), disable_notification=True)
    except Exception:
        return

    async def _rm():
        await asyncio.sleep(ttl)
        with suppress(Exception):
            await msg.delete()
    spawn(_rm())


# ───────────────────────── message rendering (one message, edited in place) ─────────────────────────
KEEP = object()  # show(..., photo=KEEP): edit whatever is on screen (text or photo caption) without replacing it


async def edit_ref(bot: Bot, ref, text, mk=None):
    """Edit a message we only know by (chat_id, message_id, is_photo). Falls back to a new message."""
    chat_id, mid, is_photo = ref
    try:
        if is_photo:
            await bot.edit_message_caption(chat_id=chat_id, message_id=mid, caption=text, reply_markup=mk)
        else:
            await bot.edit_message_text(text, chat_id=chat_id, message_id=mid, reply_markup=mk)
        return
    except TelegramBadRequest as e:
        if "not modified" in str(e).lower():
            return
        log.warning("edit failed (%s) -> sending a new message", e)
    await bot.send_message(chat_id, text, reply_markup=mk)


async def _send_photo(msg: Message, photo, caption, mk):
    try:
        return await msg.answer_photo(photo, caption=caption, reply_markup=mk)
    except Exception as e:
        log.warning("photo send failed: %r", e)
        return None


async def show(ev, text, mk=None, photo=None):
    """Navigation primitive.
    photo=None  -> a text screen (if a photo card is on screen it is replaced: Telegram can't edit photo->text)
    photo=KEEP  -> edit in place (caption if it is a photo, text otherwise)
    photo=<src> -> a photo card (replaces a text screen; the old message is removed after the new one is sent)"""
    if not isinstance(ev, CallbackQuery):
        if photo not in (None, KEEP):
            if await _send_photo(ev, photo, text, mk):
                return
        await ev.answer(text, reply_markup=mk)
        return
    msg = ev.message
    is_photo = bool(msg.photo)
    if photo is KEEP:
        await edit_ref(ev.bot, (msg.chat.id, msg.message_id, is_photo), text, mk)
        return
    if photo is not None:
        if await _send_photo(msg, photo, text, mk):
            with suppress(Exception):
                await msg.delete()
            return
        photo = None  # photo failed -> plain text screen
    if is_photo:
        await msg.answer(text, reply_markup=mk)
        with suppress(Exception):
            await msg.delete()
        return
    await edit_ref(ev.bot, (msg.chat.id, msg.message_id, False), text, mk)


async def ask(cb: CallbackQuery, state: FSMContext, st, text: str, cancel_cb: str, *, markup=None, **data):
    """Prompt for typed input *in the same message*. The reply is deleted and the prompt edited (no spam)."""
    await state.set_state(st)
    await state.update_data(ref=(cb.message.chat.id, cb.message.message_id, bool(cb.message.photo)),
                            prompt=text, cancel=cancel_cb, prompt_markup=markup, **data)
    await show(cb, text, markup or kb([btn("Cancel", cancel_cb, "danger")]), KEEP)


async def retry_prompt(m: Message, state: FSMContext, err: str):
    d = await state.get_data()
    with suppress(Exception):
        await m.delete()
    if d.get("ref"):
        markup = d.get("prompt_markup") or kb([btn("Cancel", d.get("cancel", "home"), "danger")])
        await edit_ref(m.bot, d["ref"], f"{E('warning')} {err}\n{d.get('prompt', '')}", markup)
    else:
        await m.answer(err)


async def answer_in(m: Message, state: FSMContext, text: str, mk=None, clear: bool = True):
    """Delete the user's typed reply and render the result into the prompt message."""
    d = await state.get_data()
    if clear:
        await state.clear()
    with suppress(Exception):
        await m.delete()
    if d.get("ref"):
        await edit_ref(m.bot, d["ref"], text, mk)
    else:
        await m.answer(text, reply_markup=mk)


@router.message(Command("cancel"))
async def cmd_cancel(m: Message, state: FSMContext):
    """Stops any typed-input prompt (amount, order id, search ...)."""
    d = await state.get_data()
    had = await state.get_state()
    await state.clear()
    with suppress(Exception):
        await m.delete()
    text = f"{E('check')} <b>Cancelled</b>\nNothing was changed."
    if had and d.get("ref"):
        await edit_ref(m.bot, d["ref"], text, kb(nav("wallet")))
    else:
        await m.answer(text, reply_markup=kb(nav("wallet")))


def is_admin(uid) -> bool:
    return uid in C.ADMIN_IDS


async def notify_admins(bot: Bot, text: str):
    for a in C.ADMIN_IDS:
        try:
            await bot.send_message(a, text)
        except Exception:
            pass


def support_btn(text="Support", style=None, icon="support"):
    if C.SUPPORT_USERNAME:
        return btn(text, url=f"https://t.me/{C.SUPPORT_USERNAME}", style=style, icon=icon)
    return btn(text, "noop", style=style, icon=icon)


def ssupport(sid: str, key: str, style=None):
    """Support button that follows the Customize settings (label / hide / icon)."""
    if not S.visible(sid, key):
        return None
    return support_btn(S.label(sid, key), style, icon=S.icon_for(sid, key) or "none")


# ───────────────────────── product cache + catalog helpers ─────────────────────────
_cache = {"ts": 0.0, "data": {}, "busy": False}


async def _refresh_products():
    if _cache["busy"]:
        return
    _cache["busy"] = True
    try:
        lst = await api.products()
        _cache["data"] = {p["key"]: p for p in lst if not stock.local(p["key"])}
        _cache["ts"] = time.time()
    except Exception:
        log.exception("background product refresh failed")
    finally:
        _cache["busy"] = False


async def get_products(force=False) -> dict:
    """Supplier cache contains no private listings. Refresh our inventory on every read."""
    try:
        own = await stock.catalog(db)
    except Exception:
        if force or not C.CUPPON_API_KEY:
            raise
        log.warning("Own inventory temporarily unavailable")
        own = {}
    if not C.CUPPON_API_KEY:
        return own
    if own and not force and not _cache["data"]:
        if time.time() - _cache["ts"] >= 20:
            _cache["ts"] = time.time()
            task = spawn(_refresh_products())
            await asyncio.wait({task}, timeout=1.5)
        return stock.merge(_cache["data"], own)
    try:
        supplied = await _supplier_products(force)
    except Exception:
        if not own:
            raise
        if force:
            # Keep cached public links to available local stock usable during a supplier outage.
            offline = {k: dict(v, stock=0) for k, v in _cache["data"].items()}
            return {k: v for k, v in stock.merge(offline, own).items() if stock.local(stock.source(v)["key"])}
        supplied = _cache["data"]
    return stock.merge(supplied, own)


async def _supplier_products(force=False) -> dict:
    """Fast path: a fresh (<20 s) cache is returned at once. An older cache is ALSO returned at once (the user never waits for the
    supplier API) while one background refresh updates it. Only the very first call, or force=True (purchase / admin), waits."""
    age = time.time() - _cache["ts"]
    if not force and _cache["data"]:
        if age >= 20:
            spawn(_refresh_products())
        return _cache["data"]
    lst = await api.products()
    _cache["data"] = {p["key"]: p for p in lst if not stock.local(p["key"])}
    _cache["ts"] = time.time()
    return _cache["data"]


def unit_price(p) -> Decimal:
    return pricing.total(p, 1, markup)


_SKIP_WORDS = {"api", "the", "new", "premium", "pro", "buy", "get"}


def _brand_name(members: list) -> str:
    """Button name for products that share a brand: first meaningful word of the shortest product name ('Gemini Pro 1 Year' -> 'Gemini')."""
    base = nice(min(members, key=lambda x: len(str(x["name"])))["name"])
    words = [w for w in re.split(r"[\s\-|·:+]+", base) if w]
    pick = next((w for w in words if w.lower() not in _SKIP_WORDS and not w.isdigit()), words[0] if words else base)
    return pick[:24]


def groups(prods: dict) -> dict[str, list]:
    """Brand buttons (like CupponHub): the supplier's category name as-is; products without one are grouped by brand
    (logo keyword / first word of the name) when 2 or more share it. Single products stay normal product buttons."""
    g: dict[str, list] = defaultdict(list)
    rest: dict[str, list] = defaultdict(list)
    for p in prods.values():
        c = T.raw_category(p)
        if c:
            g[c].append(p)
        else:
            rest[_family(p)].append(p)
    for members in rest.values():
        if len(members) >= 2:
            g[_brand_name(members)].extend(members)
    for lst in g.values():
        lst.sort(key=lambda x: (x["stock"] <= 0, x["name"].lower()))
    return dict(sorted(g.items(), key=lambda kv: kv[0].lower()))


def qty_limit(p):
    return max(0, min(p["stock"], p["max"]))


def find_by_hash(prods: dict, h: str):
    return next((p for p in prods.values()
                 if pkh(p["key"]) == h or any(pkh(k) == h for k in p.get("_aliases", ()))), None)


_clean_warn = {"t": 0.0}


# ───────────────────────── middleware ─────────────────────────
class UserMW(BaseMiddleware):
    async def __call__(self, handler, event, data):
        t0 = time.perf_counter()
        try:
            return await self._run(handler, event, data)
        finally:
            dt = time.perf_counter() - t0
            if dt > 1.5:  # shows in Render -> Logs which tap is slow
                what = getattr(event, "data", None) or getattr(event, "content_type", None)
                log.warning("SLOW %.1fs · %s · %r", dt, type(event).__name__, what)

    async def _run(self, handler, event, data):
        u = data.get("event_from_user")
        S.LANG.set("en")
        if isinstance(event, Message) and event.chat.type != "private":
            if event.chat.type in ("group", "supergroup") and event.chat.id == join_chat() and C.CLEAN_GROUP_JOINS:
                if event.chat.type == "supergroup":
                    group_cleanup.schedule(event, db, spawn, lambda: C.CLEAN_GROUP_JOINS and join_chat() == event.chat.id)
                try:
                    await group_cleanup.clean_live(event)
                except Exception as ex:
                    if time.time() - _clean_warn["t"] > 3600:
                        _clean_warn["t"] = time.time()
                        log.warning("group clean failed (make the bot admin with Delete messages): %s", ex)
            # the bot now lives in your feed group: ignore group chatter, except an admin's /setfeed
            if u and is_admin(u.id) and (event.text or "").startswith("/setfeed"):
                return await handler(event, data)
            return
        if u and not u.is_bot:
            try:
                text = (event.text or "") if isinstance(event, Message) else ""
                code = invites.start_code(text)
                if code and not is_admin(u.id):
                    if not invites_ready() or C.INVITE_REWARD < Decimal("0.000001"):
                        await event.answer("Invite verification is temporarily unavailable. Please try again later.")
                        return
                    await invites.register(db, u, code)
                row = await db.upsert_user(u.id, u.username, u.first_name)
            except Exception:
                log.exception("db upsert failed")
                if isinstance(event, CallbackQuery):
                    await event.answer("Service busy, try again.", show_alert=True)
                return
            if row.get("is_banned") and not is_admin(u.id):
                if isinstance(event, CallbackQuery):
                    await event.answer("Your account is restricted.", show_alert=True)
                else:
                    await event.answer(S.render("banned", C.BOT_NAME))
                return
            if C.MAINTENANCE and not is_admin(u.id):
                if isinstance(event, CallbackQuery):
                    await event.answer("Under maintenance. Please try again soon.", show_alert=True)
                else:
                    await event.answer(S.render("maintenance", C.BOT_NAME))
                return
            if data.get("raw_state") == stock_admin.Input.waiting.state and (
                isinstance(event, CallbackQuery) or (isinstance(event, Message) and (event.text or "").startswith("/"))
            ):
                await data["state"].clear()
            data["dbuser"] = row
            # Admin signup alerts stay immediate. The CAPTCHA endpoint announces referred users.
            if not is_admin(u.id) and u.id not in _announced and _is_new(row):
                _announced.add(u.id)
                spawn(notify_new_user(event.bot, u, code or ""))
                if not row.get("invite_owner") and not row.get("captcha_ok"):
                    spawn(feed.new_member(u.first_name or u.username or "Someone"))
            lg = row.get("lang") or USER_LANG.get(u.id) or "en"
            S.LANG.set(lg if lg in TR_ALL else "en")
            ALERTS_OFF[u.id] = bool(row.get("alerts_off"))
            if row.get("invite_owner") and not row.get("verified_at") and not is_admin(u.id):
                return await invite_gate(event, u, row)
            if C.FORCE_JOIN and not is_admin(u.id) and not (isinstance(event, CallbackQuery) and event.data == "joinchk"):
                if await force_join_gate(event, u, row):
                    return
        return await handler(event, data)


# ───────────────────────── languages ─────────────────────────
I18N = {
    "en": {
        "welcome": "Welcome to", "balance": "Balance", "buy": "Buy Vouchers", "wallet": "Wallet",
        "support": "Support", "refer": "Refer & Earn", "orders": "My Orders", "all_products": "All Products",
        "live_stock": "Live stock", "grid": "Grid", "linear": "Linear", "view": "view",
        "choose": "Choose a category or product below.", "search": "Search Products", "main_menu": "Main Menu",
        "no_products": "No products available right now.",
    },
}


def tr(user, key: str) -> str:
    return I18N["en"][key]


# ───────────────────────── 1. home ─────────────────────────
def home_view(user: dict, tg_user):
    text = S.render("home", C.BOT_NAME, name=esc(tg_user.first_name or "there"),
                    balance=both(user["balance"], up=False), spent=both(user["total_spent"]))
    shopping = [sb("home", "shop", "shop", "primary")]
    site = WEB.site_url()
    if WEB.enabled() and site.startswith("https://"):
        shopping.append(sb("home", "website", style="success", url=site + "/"))
    rows = [
        shopping,
        [sb("home", "wallet", "wallet"), sb("home", "orders", "ord:0")],
        [sb("home", "refer", "ref"), ssupport("home", "support")],
    ]
    rows.append([sb("home", "language", "lang")] + ([sb("home", "api", "apiu")] if RA.enabled() else []))
    if is_admin(tg_user.id):
        rows.append([sb("home", "admin", "adm")])
    return text, kb(*rows)


_bg: set = set()
_announced: set[int] = set()


def spawn(coro):
    t = asyncio.create_task(coro)
    _bg.add(t)
    t.add_done_callback(_bg.discard)
    return t


# ───────────────────────── v53: funnel tracking + pending purchase ─────────────────────────
def track(uid, event, source=None, product_key=None, amount=None, meta=None):
    spawn(db.log_event(uid, event, source=source, product_key=product_key, amount=amount, meta=meta))


async def remember_pending(uid, p, qty):
    """User tried to buy but balance was short: remember it so deposit can resume the purchase."""
    with suppress(Exception):
        await db.set_pending(uid, p["key"], qty)


async def pending_info(user: dict, balance=None):
    """{p, qty, total, short} for the remembered purchase, or None (missing / expired / unavailable)."""
    key = (user or {}).get("pending_product_key")
    if not key:
        return None
    at = (user or {}).get("pending_at")
    if at:
        try:
            when = datetime.fromisoformat(str(at).replace("Z", "+00:00"))
            if when.tzinfo is None:
                when = when.replace(tzinfo=timezone.utc)
            if datetime.now(timezone.utc) - when > timedelta(days=7):
                return None
        except Exception:
            pass
    qty = int((user or {}).get("pending_qty") or 1)
    try:
        p = await stock.lookup(db, get_products, key, force=False)
    except Exception:
        return None
    if not p or p["stock"] <= 0 or qty < 1 or qty > qty_limit(p):
        return None
    total = pricing.total(p, qty, markup)
    bal = Decimal(str(balance if balance is not None else user.get("balance") or 0))
    return {"p": p, "qty": qty, "total": total, "short": max(Decimal(0), total - bal)}


def exact_topup_inr(short_usd: Decimal) -> Decimal:
    """Smallest whole-rupee UPI top-up that covers the shortfall (within deposit limits)."""
    amt = (short_usd * RATE["inr"]).quantize(Decimal("1"), rounding=ROUND_UP)
    return max(C.MIN_DEPOSIT_INR, min(C.MAX_DEPOSIT_INR, amt))


def _is_new(row: dict) -> bool:
    """Row was created just now. 120 s window + abs() so a slow DB / Render cold start / small clock skew does not hide new users."""
    try:
        ca = datetime.fromisoformat(str(row["created_at"]).replace("Z", "+00:00"))
        if ca.tzinfo is None:
            ca = ca.replace(tzinfo=timezone.utc)
        return abs((datetime.now(timezone.utc) - ca).total_seconds()) < 120
    except Exception:
        log.exception("new-user check failed")
        return False


async def notify_new_user(bot: Bot, u, ref: str):
    try:
        total = (await db.stats())["users"]
    except Exception:
        total = "?"
    text = (
        f"<b>New user</b>  #{total}\n"
        f"{esc(u.full_name)}" + (f"  @{esc(u.username)}" if u.username else "") + "\n"
        f"ID  <code>{u.id}</code>" + ("  ·  Premium" if getattr(u, "is_premium", False) else "")
        + (f"\nReferred by  <code>{esc(ref)}</code>" if ref else "")
    )
    for a in C.ADMIN_IDS:
        with suppress(Exception):
            await bot.send_message(a, text, reply_markup=kb([btn("Open", f"au:{u.id}", "primary"), btn("Ban", f"aub:{u.id}", "danger")]))


@router.message(CommandStart())
async def cmd_start(m: Message, command: CommandObject, dbuser: dict, state: FSMContext):
    await state.clear()
    arg = (command.args or "").strip()
    if re.fullmatch(r"wl_[0-9a-f]{24}", arg):  # v48: "Continue with Telegram" on the website -> ask the user to confirm
        tok = arg[3:]
        mode = WEB.tg_peek(tok)
        if not mode:
            return await m.answer("This sign-in link has expired. Go back to the website and tap Continue with Telegram again.")
        what = "connect this Telegram account to your website account" if mode == "link" else "sign in to the website with this Telegram account"
        return await m.answer(f"Did you just ask to {what}?\n\nOnly confirm if you started this on the website yourself.",
                              reply_markup=kb([btn("Yes, it's me", f"wl:ok:{tok}", "success"), btn("Cancel", f"wl:no:{tok}", "danger")]))
    if arg == "stopalerts":  # "Stop Alerts" button under a group post
        with suppress(Exception):
            await db.set_alerts_off(m.from_user.id, True)
            return await m.answer(S.render("alerts_stopped", C.BOT_NAME, name=esc(m.from_user.first_name or "")),
                                  reply_markup=kb([sb("alerts_stopped", "on", "alerts_on_m", "success")], nav()))
    src = arg[4:] if arg.startswith("src_") and re.fullmatch(r"[A-Za-z0-9_-]{1,32}", arg[4:]) else None
    if src:  # v53: t.me/<bot>?start=src_<groupcode> — first-touch traffic attribution
        with suppress(Exception):
            await db.set_source(m.from_user.id, src)
        if not dbuser.get("source"):
            dbuser["source"] = src
    track(m.from_user.id, "start", source=src or dbuser.get("source"),
          meta={"arg": arg[:40]} if arg else None)
    if arg == "gemini_reward":
        return await referral_view(m, dbuser)
    if arg == "source":
        item = await source_sale.load(db)
        if item["published"]:
            return await show(m, *source_view(item, m.from_user.id))
        return await m.answer("This offer is no longer available.", reply_markup=kb(nav("shop")))
    if arg.startswith("p_") and re.fullmatch(r"[0-9a-f]{8}", arg[2:]):  # "Buy Now" button from the group feed -> open that product
        with suppress(Exception):
            p = find_by_hash(await get_products(), arg[2:])
            if p and p["stock"] > 0:
                pt, pk = product_screen(p, 1, m.from_user.id)
                return await show(m, pt, pk, T.logo_src(p))
    t, k = home_view(dbuser, m.from_user)
    ph = S.photo("home")
    if ph and await _send_photo(m, ph, t, k):
        return
    if C.WELCOME_FX:
        await send_fx(m.bot, m.chat.id, t, FX_PARTY, reply_markup=k)
    else:
        await m.answer(t, reply_markup=k)


@router.callback_query(F.data.startswith("wl:"))
async def cb_web_login(cb: CallbackQuery):
    parts = (cb.data or "").split(":")
    ok = len(parts) == 3 and parts[1] == "ok"
    done = len(parts) == 3 and WEB.tg_decide(parts[2], cb.from_user, ok)
    await cb.answer()
    txt = ("Done. Go back to the website, you are signed in." if ok else "Cancelled. Nothing was changed.") if done else "This sign-in link has expired. Start again from the website."
    with suppress(Exception):
        await cb.message.edit_text(txt, reply_markup=None)


@router.callback_query(F.data == "home")
async def cb_home(cb: CallbackQuery, dbuser: dict, state: FSMContext):
    await state.clear()
    await cb.answer()
    t, k = home_view(dbuser, cb.from_user)
    await show(cb, t, k, S.photo("home"))


@router.callback_query(F.data == "noop")
async def cb_noop(cb: CallbackQuery):
    await cb.answer()


@router.callback_query(F.data == "oos")
async def cb_oos(cb: CallbackQuery):
    await cb.answer("Sold out right now.", show_alert=True)


# ───────────────────────── 10. wallet ─────────────────────────
@router.callback_query(F.data == "wallet")
async def cb_wallet(cb: CallbackQuery, dbuser: dict, state: FSMContext):
    await state.clear()
    await cb.answer()
    bal = Decimal(str(dbuser["balance"]))
    text = S.render("wallet", C.BOT_NAME, balance=both(bal, up=False), usdt=usdt(bal),
                    inr="₹" + inr((bal * RATE["inr"]).quantize(Decimal("0.01"), rounding=ROUND_DOWN)),
                    referral=usdt(Decimal(str(dbuser.get("referral_earned") or 0))),
                    reward_balance=credit_usdt(dbuser.get("bonus_credit") or 0), spent=both(dbuser["total_spent"]),
                    rate=f"1 USDT = ₹{RATE['inr'].normalize():f}", id=cb.from_user.id)
    await show(cb, text, kb(
        [sb("wallet", "add", "dep", "success")],
        [sb("wallet", "orders", "ord:0", "primary")],
        [sb("wallet", "redeem", "redeem")],
        [sb("wallet", "shop", "shop", "success")],
        [sb("wallet", "back", "home")]), S.photo("wallet"))


# ───────────────────────── 2-3. catalog → category ─────────────────────────
async def _products_or_error(cb: CallbackQuery, key=None, *, allow_empty=False):
    try:
        if stock.local(key):
            return await stock.catalog(db, key)
        return await get_products()
    except Exception:
        log.exception("products failed")
        if allow_empty:
            return {}
        await show(cb, S.render("store_unavailable", C.BOT_NAME), kb([sb("store_unavailable", "retry", "shop", "primary")], nav()))
        return None


VIEW: dict[int, str] = {}  # uid -> "grid" | "linear"   (memory only, default grid)
LAST: dict[int, tuple[str, int]] = {}  # uid -> (category, page) so Back returns to the same spot
GRID_N, LIST_N = 12, 8


def _family(p: dict) -> str:
    """Brand family of a product: its logo, else the first word of the name ('API Claude - 10M Token' -> 'claude')."""
    bid = brand_id(p)
    if bid:
        return f"b{bid}"
    words = re.findall(r"[a-z0-9]+", nice(p["name"]).lower())
    words = [w for w in words if w != "api"] or words or ["~"]
    return words[0]


def mix_order(prods) -> list:
    """'All products' order: in stock first, and mixed across brands. Round 1 = one product of every brand (A-Z), then round 2,
    so no single brand (e.g. 6 x API Claude) can fill the front page. Sold-out products go last."""
    def az(x):
        return x["name"].lower()
    live = sorted((p for p in prods if p["stock"] > 0), key=az)
    fams: dict[str, list] = {}
    for p in live:
        fams.setdefault(_family(p), []).append(p)
    fl = sorted(fams.values(), key=lambda f: az(f[0]))
    out = [f[r] for r in range(max((len(f) for f in fl), default=0)) for f in fl if len(f) > r]
    return out + sorted((p for p in prods if p["stock"] <= 0), key=az)


def shop_item_btn(p: dict, linear: bool):
    """Green = in stock, red = sold out. Label: 'Name (stock)'. Linear view also shows the rupee price."""
    bid = brand_id(p) if CE["on"] else None
    name = short(p["name"], 34 if linear else 22)
    if p["stock"] > 0:
        label = f"{name} · {usdt(unit_price(p))} ({p['stock']:,})" if linear else f"{name} ({p['stock']:,})"
        return btn(label, f"p:{p['key']}", "success", icon=bid or "shop")
    return btn(f"{name} · Sold out" if linear else f"{name} (0)", "oos", "danger", icon=bid or "warning")


ALL_GRID, ALL_LIST = 60, 30  # entries per page on the main shop screen (Telegram allows 100 buttons per message)


def brand_btn(c: str, members: list):
    bid = None
    if CE["on"]:
        # 1) the category's own name ("Spotify" -> Spotify logo), 2) a logo that MORE THAN HALF of its products share, else no logo
        # (a wrong logo is worse than none: one stray product used to put another brand's logo on the whole category)
        bid = brand_id({"name": c, "key": c})
        if not bid:
            votes = Counter(b for b in (brand_id(p) for p in members) if b)
            if votes:
                top, cnt = votes.most_common(1)[0]
                bid = top if cnt * 2 > len(members) else None
    return btn(cat_label(c), f"sh:{cid(c)}:0", "primary", icon=bid or "none")


@router.message(Command("sourcezip"))
async def cmd_sourcezip(m: Message, state: FSMContext):
    if m.chat.type != "private" or not is_admin(m.from_user.id):
        return
    await state.clear()
    if not m.document:
        return await m.answer("Attach your ZIP as a document and put /sourcezip in its caption. "
                              "Uploading replaces the current listing with a draft.")
    try:
        item = await source_sale.attach(db, m.document)
    except source_sale.ListingError as exc:
        return await m.answer(esc(str(exc)))
    await db.audit(str(m.from_user.id), "source_upload", item["edition"], item["filename"])
    await m.answer(f"<b>ZIP saved as a draft</b>\n{esc(item['filename'])}\n\n"
                   "Open Web Admin → Source Code to edit the price and terms, then publish.")


def source_icon(item):
    # Prefer the chosen animated icon and use another premium slot on older themes.
    chosen = item.get("icon", "diamond")
    if CE["on"]:
        return next((slot for slot in (chosen, "diamond", "rocket", "star", "fire", "shop")
                     if T.emoji_id(slot)), chosen)
    return chosen


def source_terms(text):
    # Only expand known emoji. Keep all other administrator text escaped.
    bullets = {"✦": "star", "📜": "lock", "📦": "gift", "✨": "star", "⭐": "star",
               "🚀": "rocket", "💎": "diamond", "✅": "success", "⚡": "bolt", "🔥": "fire"}
    def render(match):
        slot = match[1] or bullets.get(match[2])
        return E(slot) if slot in T.SLOTS else match[0]
    return re.sub(r"\{e_([a-z]+)\}|^([✦📜📦✨⭐🚀💎✅⚡🔥])\ufe0f?", render, esc(text), flags=re.M)


def source_view(item, uid):
    token = source_sale.confirmation(item, uid, C.BOT_TOKEN)
    price = Decimal(item["price"])
    text = (f"{E(source_icon(item))} <b>{esc(item['title'])}</b>\n"
            f"{E('tag')} <b>{both(price)}</b>\n{E('bolt')} Instant ZIP delivery\n\n"
            f"{E('lock')} <b>Terms of Service</b>\n{source_terms(item['terms'])}\n\n"
            "By tapping Agree &amp; Pay you accept these terms. Payment comes from your wallet.")
    return text, kb([btn(f"Agree & Pay · {usdt(price)}", "sourcepay:" + token, "success", icon="pay")],
                    [btn("Add Funds", "dep", icon="wallet")], nav("shop"))


@router.callback_query(F.data == "source")
async def cb_source(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    item = await source_sale.load(db)
    if not item["published"]:
        return await cb.answer("This offer is no longer available.", show_alert=True)
    await cb.answer()
    await show(cb, *source_view(item, cb.from_user.id))


async def announce_source(bot, item):
    """Run only on a new publication or an explicit first announcement."""
    sent, group, failed = 0, "off", 0
    try:
        if not await source_sale.notice_active(db, item):
            return
        icon = source_icon(item)
        text = (f"{E('rocket')} <b>New in store</b>\n\n"
                f"{E(icon)} <b>{esc(item['title'])}</b>\n"
                f"{E('tag')} {both(Decimal(item['price']))}\n"
                f"{E('bolt')} Instant ZIP delivery after payment.")
        try:
            group = await feed.source_post(text, icon)
        except Exception:
            group = "failed"
            log.exception("Source announcement could not be queued for the group")
        if not C.ALERT_NEW:
            return
        markup = kb([btn("View product", "source", "success", icon=icon)], [stop_btn("alert_new")])
        for i, uid in enumerate(await db.all_user_ids(alerts_only=True)):
            if i % 20 == 0 and (not C.ALERT_NEW or not await source_sale.notice_active(db, item)):
                break
            try:
                try:
                    await bot.send_message(uid, text, reply_markup=markup)
                except TelegramRetryAfter as ex:
                    await asyncio.sleep(ex.retry_after + 1)
                    if not await source_sale.notice_active(db, item):
                        break
                    await bot.send_message(uid, text, reply_markup=markup)
                sent += 1
            except TelegramForbiddenError:
                failed += 1
            except Exception:
                failed += 1
                log.exception("Source alert failed for user %s", uid)
            await asyncio.sleep(0.05)
    except Exception:
        failed += 1
        log.exception("Source announcement interrupted")
    finally:
        await source_sale.finish_notice(db, item, sent, group, failed)


async def send_source(cb, order):
    uid = cb.from_user.id
    try:
        file_id = await source_sale.purchased_file(db, order, uid)
        await cb.bot.send_document(uid, file_id, caption=f"<b>{esc(order['product_name'])}</b>\n"
                                   f"Order <code>{esc(order['order_id'])}</code>")
    except Exception:
        log.exception("Source delivery failed for %s", order["order_id"])
        await cb.bot.send_message(uid, "Download could not be sent. Retry from My Orders or contact support "
                                       f"with order <code>{esc(order['order_id'])}</code>.")


@router.callback_query(F.data.startswith("sourcepay:"))
async def cb_sourcepay(cb: CallbackQuery):
    await cb.answer()
    uid = cb.from_user.id
    try:
        order, changed = await source_sale.checkout(db, uid, cb.data.split(":", 1)[1], C.BOT_TOKEN)
    except source_sale.ListingError as exc:
        return await show(cb, esc(str(exc)), kb([btn("Add Funds", "dep")], nav("shop")))
    except Exception:
        log.exception("Source checkout unconfirmed for user %s", uid)
        return await show(cb, "We could not confirm payment. Check My Orders before trying again.",
                          kb([btn("My Orders", "ord:0")], nav("shop")))
    if changed:
        track(uid, "order_completed", product_key=order["product_key"], amount=order["charged"],
              meta={"qty": 1, "order_id": order["order_id"]})
    await send_source(cb, order)
    title = "Purchase complete" if changed else "Already purchased · No new charge"
    await show(cb, f"<b>{title}</b>\n{esc(order['product_name'])}\n"
                   f"Paid {both(Decimal(str(order['charged'])))}\nDownload again anytime from My Orders.",
               kb([btn("My Orders", "ord:0")], nav("shop")))


async def shop_screen(cb: CallbackQuery, user: dict, cat: str = "all", page: int = 0):
    uid = cb.from_user.id
    listing = None
    if cat == "all":
        try:
            listing = await source_sale.load(db)
        except Exception:
            log.warning("Source listing temporarily unavailable")
    visible = bool(listing and listing["published"])
    prods = await _products_or_error(cb, allow_empty=visible)
    if prods is None:
        return
    if not prods and not visible:
        await show(cb, S.render("shop_empty", C.BOT_NAME), kb(nav()))
        return
    g = groups(prods)
    name = next((c for c in g if cid(c) == cat), None) if cat != "all" else None
    if cat != "all" and name is None:
        cat = "all"
    linear = VIEW.get(uid, "grid") == "linear"
    if name:  # one brand: all of its products
        title, lst = cat_label(name), g[name]
        per = LIST_N if linear else GRID_N
    else:  # main screen: brand buttons (blue) first, then products that belong to no brand (green / red)
        title = tr(user, "all_products")
        shown = [c for c in g if c not in CATCFG["hidden"]]
        in_brand = {p["key"] for c in shown for p in g[c]}
        singles = sorted((p for p in prods.values() if p["key"] not in in_brand), key=lambda x: (x["stock"] <= 0, x["name"].lower()))
        lst = [("b", c) for c in shown] + [("p", p) for p in singles]
        per = ALL_LIST if linear else ALL_GRID
    total = max(1, (len(lst) + per - 1) // per)
    page = max(0, min(page, total - 1))
    LAST[uid] = (cat, page)
    rows = []
    items = []
    for it in lst[page * per : (page + 1) * per]:
        if isinstance(it, tuple):
            items.append(brand_btn(it[1], g[it[1]]) if it[0] == "b" else shop_item_btn(it[1], linear))
        else:
            items.append(shop_item_btn(it, linear))
    rows += [[b] for b in items] if linear else [items[i : i + 2] for i in range(0, len(items), 2)]
    if visible and page == total - 1:
        rows.append([btn(listing["title"], "source", "primary", icon=source_icon(listing))])
    if total > 1:
        pr = []
        if page > 0:
            pr.append(btn(f"‹ {page}", f"sh:{cat}:{page-1}", "primary", icon="none"))
        pr.append(btn(f"{page+1}/{total}", "noop", "primary", icon="none"))
        if page < total - 1:
            pr.append(btn(f"{page+2} ›", f"sh:{cat}:{page+1}", "primary", icon="none"))
        rows.append(pr)
    rows.append([
        sb("shop", "grid", f"sv:grid:{cat}:{page}", "primary" if not linear else None, pre="✓ " if not linear else ""),
        sb("shop", "linear", f"sv:linear:{cat}:{page}", "primary" if linear else None, pre="✓ " if linear else ""),
    ])
    rows.append([sb("shop", "search", "ss")])
    if name:
        rows.append([sb("shop", "all", "sh:all:0")])
    rows.append([sb("shop", "menu", "home")])
    view = S.label("shop", "linear" if linear else "grid")
    count = len(lst) if name else len(prods) + int(visible)
    await show(cb, S.render("shop", C.BOT_NAME, title=esc(title), view=view, count=count), kb(*rows), S.photo("shop"))


@router.callback_query(F.data == "shop")
async def cb_shop(cb: CallbackQuery, state: FSMContext, dbuser: dict):
    await state.clear()
    await cb.answer()
    await shop_screen(cb, dbuser, "all", 0)


@router.callback_query(F.data.startswith("sh:"))
async def cb_sh(cb: CallbackQuery, dbuser: dict):
    await cb.answer()
    _, cat, pg = cb.data.split(":")
    await shop_screen(cb, dbuser, cat, int(pg))


@router.callback_query(F.data.startswith("c:"))  # old v7 category buttons still on screen
async def cb_category(cb: CallbackQuery, dbuser: dict):
    await cb.answer()
    _, h, pg = cb.data.split(":")
    await shop_screen(cb, dbuser, h, int(pg))


@router.callback_query(F.data.startswith("sv:"))
async def cb_view(cb: CallbackQuery, dbuser: dict):
    await cb.answer()
    _, mode, cat, pg = cb.data.split(":")
    VIEW[cb.from_user.id] = "linear" if mode == "linear" else "grid"
    await shop_screen(cb, dbuser, cat, 0 if cat == "all" else int(pg))


class SearchState(StatesGroup):
    waiting = State()


@router.callback_query(F.data == "ss")
async def cb_search(cb: CallbackQuery, state: FSMContext):
    await cb.answer()
    await ask(cb, state, SearchState.waiting, S.render("search_ask", C.BOT_NAME), "shop")


@router.message(SearchState.waiting)
async def msg_search(m: Message, state: FSMContext, dbuser: dict):
    q = (m.text or "").strip().lower()
    if len(q) < 2:
        return await retry_prompt(m, state, "Type at least 2 letters.")
    try:
        prods = await get_products()
    except Exception:
        return await answer_in(m, state, S.render("store_unavailable", C.BOT_NAME), kb(nav("shop")))
    words = q.split()
    hits = [p for p in prods.values() if all(w in f"{p['name']} {p['key']}".lower().replace("_", " ") for w in words)]
    hits.sort(key=lambda x: (x["stock"] <= 0, x["name"].lower()))
    sid = "search_results" if hits else "search_none"
    text = S.render(sid, C.BOT_NAME, q=esc(q), n=len(hits), more=(" · showing 15" if len(hits) > 15 else ""))
    rows = [[shop_item_btn(p, True)] for p in hits[:15]]
    rows.append([sb(sid, "search", "ss", "primary")])
    rows.append([sb(sid, "shop", "shop"), sb(sid, "menu", "home")])
    await answer_in(m, state, text, kb(*rows))


def tidy(t: str) -> str:
    """Removes the stray space left when {brand} (logo) is empty."""
    return t.replace("\n ", "\n").replace("<blockquote> ", "<blockquote>").strip()


def product_back(prods: dict, p, uid: int | None = None) -> str:
    cat, pg = LAST.get(uid, ("all", 0))
    return f"sh:{cat}:{pg}"


# ───────────────────────── 4. product (quantity row lives on this page) ─────────────────────────
QTY_CHIPS = (1, 5, 10, 20, 30, 50, 100)


def quantity_selector_max(p):
    """Keep the original Telegram selector while private stock is fulfilled first."""
    return max(1, int(p.get("_supplier", p)["max"]))


def product_screen(p: dict, n: int, uid: int):
    key = p["key"]
    mx = quantity_selector_max(p)
    up = f"{inr_only(unit_price(p))} / {usdt(unit_price(p))}"
    starts = [x for x in (1, 20, 50, 100) if x <= mx] or [1]
    ends = [(starts[i + 1] - 1) if i + 1 < len(starts) else mx for i in range(len(starts))]
    tiers = "\n".join(f"{a}–{e}: {up}" if e != a else f"{a}: {up}" for a, e in zip(starts, ends))
    text = S.render("product", C.BOT_NAME, brand=brand_tag(p), name=esc(nice(p["name"])), tiers=tiers, price=rs(unit_price(p)), usdt=usdt(unit_price(p)),
                    stock=f"{p['stock']:,}", max=mx, qty=1, total=rs(unit_price(p)))

    def nb(label, cbd, style="primary"):
        return btn(label, cbd, style, icon="none")

    chips = [q for q in QTY_CHIPS if q <= mx]
    if mx not in chips:
        chips.append(mx)  # last chip = the per-order maximum
    chips = [nb(str(q), f"q:{key}:{q}") for q in chips]
    rows = [chips[i:i + 4] for i in range(0, len(chips), 4)]
    rows.append([sb("product", "custom", f"pcq:{key}", "success")])
    off = ALERTS_OFF.get(uid, False)
    rows.append([sb("product", "alerts_on", f"pal:{key}", "primary") if off else sb("product", "alerts_off", f"pal:{key}", "danger")])
    if HOWTO.get(key):  # guide / terms the admin wrote for this product
        rows.append([sb("product", "howto", f"hu:{key}:1")])
    rows.append(nav(product_back({}, p, uid))[:1])  # just "Back", like the reference
    return tidy(text), kb(*rows)


async def render_product(cb: CallbackQuery, p: dict, uid: int, n: int = 1):
    t, k = product_screen(p, n, uid)
    src = T.logo_src(p)
    # already on this product's photo card -> just edit the caption in place
    photo = KEEP if (src and cb.message.photo) else src
    await show(cb, t, k, photo)


@router.callback_query(F.data.startswith("p:"))
async def cb_product(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    key = cb.data[2:]
    prods = await _products_or_error(cb, key)
    if prods is None:
        return
    p = prods.get(key)
    if not p:
        await cb.answer()
        await show(cb, S.render("unavailable", C.BOT_NAME), kb(nav("shop")))
        return
    if p["stock"] <= 0:
        return await cb.answer("Sold out right now.", show_alert=True)
    await cb.answer()
    track(cb.from_user.id, "product_view", product_key=key)
    await render_product(cb, p, cb.from_user.id)


@router.callback_query(F.data.startswith(("pq:", "qs:", "cq:")))  # qs:/cq: = buttons on older messages
async def cb_product_qty(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    key, n = cb.data.split(":", 1)[1].rsplit(":", 1)
    prods = await _products_or_error(cb, key)
    if prods is None:
        return
    p = prods.get(key)
    if not p or p["stock"] <= 0:
        return await cb.answer("Unavailable", show_alert=True)
    await cb.answer()
    await render_product(cb, p, cb.from_user.id, int(n) if n.isdigit() else 1)


class PqState(StatesGroup):
    value = State()


@router.callback_query(F.data.startswith("pcq:"))
async def cb_custom_qty(cb: CallbackQuery, state: FSMContext):
    key = cb.data[4:]
    prods = await _products_or_error(cb, key)
    if prods is None:
        return
    p = prods.get(key)
    if not p or p["stock"] <= 0:
        return await cb.answer("Unavailable", show_alert=True)
    await cb.answer()
    await ask(cb, state, PqState.value, tidy(S.render("qty_ask", C.BOT_NAME, name=esc(nice(p["name"])), max=quantity_selector_max(p))), f"p:{key}", key=key)


@router.message(PqState.value)
async def msg_custom_qty(m: Message, state: FSMContext, dbuser: dict):
    key = (await state.get_data()).get("key")
    p = await stock.lookup(db, get_products, key, force=False)
    if not p or p["stock"] <= 0:
        return await answer_in(m, state, S.render("unavailable", C.BOT_NAME), kb(nav("shop")))
    v = (m.text or "").strip()
    if not v.isdigit() or int(v) < 1:
        return await retry_prompt(m, state, "Send a number, for example 12.")
    if int(v) > p["stock"]:
        return await retry_prompt(m, state, _plain(S.render("qty_over", C.BOT_NAME, n=f"{p['stock']:,}")))
    if int(v) > p["max"]:
        return await retry_prompt(m, state, _plain(S.render("qty_max", C.BOT_NAME, n=p["max"])))
    if Decimal(str(dbuser.get("balance") or 0)) < pricing.total(p, int(v), markup):
        await remember_pending(m.from_user.id, p, int(v))
    t, k = await order_review(dbuser, p, int(v))
    await answer_in(m, state, t, k)


@router.callback_query(F.data.startswith("pal:"))
async def cb_product_alerts(cb: CallbackQuery):
    """Start / Stop Alerts button on the product page (the same switch as the Stop Alerts button under alerts)."""
    key = cb.data[4:]
    uid = cb.from_user.id
    off = not ALERTS_OFF.get(uid, False)
    try:
        await db.set_alerts_off(uid, off)
    except Exception:
        log.exception("alerts toggle")
        return await cb.answer("Please try again.", show_alert=True)
    ALERTS_OFF[uid] = off
    await cb.answer(S.label("alerts_stopped", "on") if not off else S.label("alerts_resumed", "off"))
    p = await stock.lookup(db, get_products, key, force=False)
    if p and p["stock"] > 0:
        await render_product(cb, p, uid)


# ───────────────────────── language ─────────────────────────
def lang_view(uid: int):
    cur = S.LANG.get()
    items = [btn(("✓ " if code == cur else "") + name, f"lang:{code}", "primary" if code == cur else None, icon="none") for code, name in LANGS]
    rows = [items[i:i + 2] for i in range(0, len(items), 2)]
    rows.append(nav())
    return tidy(S.render("language", C.BOT_NAME)), kb(*rows)


@router.callback_query(F.data == "lang")
async def cb_lang(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    await cb.answer()
    t, k = lang_view(cb.from_user.id)
    await show(cb, t, k)


@router.callback_query(F.data.startswith("lang:"))
async def cb_lang_set(cb: CallbackQuery, dbuser: dict, state: FSMContext):
    await state.clear()
    code = cb.data[5:]
    if code not in {c for c, _n in LANGS}:
        return await cb.answer()
    uid = cb.from_user.id
    USER_LANG[uid] = code
    S.LANG.set(code)
    try:
        await db.update_user(uid, {"lang": code})
    except Exception as ex:  # the users.lang column is missing: the choice still works until the bot restarts
        log.warning("saving language failed: %r", ex)
        if time.time() - _lang_warn["t"] > 3600:
            _lang_warn["t"] = time.time()
            with suppress(Exception):
                await notify_admins(cb.bot, "<b>Language is not saved permanently</b>\nRun this once in Supabase SQL editor:\n<code>alter table public.users add column if not exists lang text;</code>")
    await cb.answer(dict(LANGS)[code])
    t, k = home_view(dbuser, cb.from_user)
    await show(cb, t, k, S.photo("home"))


# ───────────────────────── 6. confirm (receipt) ─────────────────────────
# Short opaque callbacks fit Telegram's 64-byte limit. A restart expires open quotes.
_quotes = {}


def checkout_terms(p: dict) -> str:
    """Show store descriptions as plain text alongside any formatted admin guide."""
    source = stock.source(p)
    guide = HOWTO.get(source["key"]) or HOWTO.get(p["key"]) or ""
    desc = ((source.get("raw") or {}).get("description") or "").strip() if source.get("own") else ""
    if not desc or desc == _plain(guide):
        return guide
    return esc(desc) + ("\n\n" + guide if guide else "")


def quote_button(uid, p, qty, total):
    now = time.monotonic()
    while _quotes:
        oldest = next(iter(_quotes))
        if len(_quotes) < 20000 and _quotes[oldest][0] > now:
            break
        del _quotes[oldest]
    token = uuid.uuid4().hex
    _quotes[token] = (now + 600, uid, p["key"], qty, total, checkout_terms(p))
    return "buy:" + token


async def order_review(user, p, qty):
    # Keep the original confirmation layout while projecting the correct wallet balance.
    used = Decimal(0)
    if user.get("bonus_credit") and "invite_short" in user and not checkout_terms(p):
        try:
            quote = await db._req("POST", "/rpc/invite_credit_quote", body={
                "p_uid": user["tg_id"], "p_charge": pricing.total(p, qty, markup), "p_key": stock.source(p)["key"]})
            used = Decimal(str(quote["credit"]))
        except Exception:
            log.warning("Referral estimate temporarily unavailable")
    return confirm_view(user, p, qty, used)


def confirm_view(user: dict, p: dict, qty: int, used=Decimal(0)):
    if checkout_terms(p):
        return terms_view(p, qty, user["tg_id"])
    est = pricing.total(p, qty, markup)
    bal = Decimal(user["balance"])
    back = nav(f"pq:{p['key']}:{qty}")
    v = dict(brand=brand_tag(p), name=esc(nice(p["name"])), qty=qty, total=both(est), balance=rs(bal, up=False))
    if bal >= est:
        text = S.render("confirm", C.BOT_NAME, after=rs(bal - est + used, up=False), **v)
        k = kb([sb("confirm", "pay", quote_button(user["tg_id"], p, qty, est), "success", total=usdt(est))], back)
    else:
        text = S.render("confirm_short", C.BOT_NAME, short=rs(est - bal), **v)
        k = kb([sb("confirm_short", "add", "dep", "primary")], back)
    return text.replace("\n ", "\n").replace("<blockquote> ", "<blockquote>").strip(), k


@router.callback_query(F.data.startswith("q:"))
async def cb_qty(cb: CallbackQuery, dbuser: dict, state: FSMContext):
    await state.clear()
    key, qty = cb.data[2:].rsplit(":", 1)
    p = await stock.lookup(db, get_products, key, force=False)  # cached: no supplier call on a tap. The Confirm / Pay step re-checks the live stock.
    qty = int(qty)
    if p and p["stock"] > 0 and qty >= 1 and qty > p["stock"]:  # picked more than is in stock: popup, the page stays as it is
        return await cb.answer(_plain(S.render("qty_over", C.BOT_NAME, n=f"{p['stock']:,}"))[:190], show_alert=True)
    if p and p["stock"] > 0 and qty > p["max"]:
        return await cb.answer(_plain(S.render("qty_max", C.BOT_NAME, n=p["max"]))[:190], show_alert=True)
    await cb.answer()
    if not p or qty < 1 or qty > qty_limit(p):
        await show(cb, S.render("stock_changed", C.BOT_NAME), kb([sb("stock_changed", "shop", "shop", "primary")], nav()), KEEP)
        return
    if Decimal(str(dbuser.get("balance") or 0)) < pricing.total(p, qty, markup):
        await remember_pending(cb.from_user.id, p, qty)
    t, k = await order_review(dbuser, p, qty)
    await show(cb, t, k, KEEP)


RULE = "━━━━━━━━━━━━━━━"


def terms_view(p: dict, qty: int, uid: int):
    """Terms of Service screen shown after the quantity is chosen and before paying."""
    key = p["key"]
    est = pricing.total(p, qty, markup)
    text = (f"\U0001F4CB <b>Terms of Service</b>\n\n{RULE}\n{checkout_terms(p)}\n{RULE}\n\n"
            f"<blockquote>{brand_tag(p)} {esc(nice(p['name']))} × {qty}\nTotal  <b>{both(est)}</b></blockquote>\n"
            "Tap <b>I Agree — Pay Now</b> to confirm.")
    k = kb([btn("I Agree — Pay Now", quote_button(uid, p, qty, est), "success", icon="check")], nav(f"pq:{key}:{qty}"))
    return text.replace("\n ", "\n").replace("<blockquote> ", "<blockquote>").strip(), k


@router.callback_query(F.data.startswith("hu:"))
async def cb_howto_user(cb: CallbackQuery):
    key, n = cb.data[3:].rsplit(":", 1)
    g = HOWTO.get(key)
    if not g:
        return await cb.answer("No guide for this product.", show_alert=True)
    await cb.answer()
    await show(cb, f"\U0001F4D6 <b>How to Use</b>\n\n{g}", kb(nav(f"pq:{key}:{n}")), KEEP)


# ───────────────────────── 7-9. purchase → success → delivery ─────────────────────────
def _item_text(i) -> str:
    if isinstance(i, dict):
        return "\n".join(f"{k}: {v}" for k, v in i.items())
    t = str(i).strip()
    if "|" in t and "\n" not in t and "http" not in t.split("|")[0]:
        t = "\n".join(x.strip() for x in t.split("|"))  # a|b|c -> one field per line
    return t


def items_block(items, raw=False) -> str:
    """Numbered, one tap-to-copy <code> span per item."""
    items = items if raw else [_item_text(i) for i in items]
    return "\n".join(f"<b>{n}</b>\n<code>{esc(t)}</code>" for n, t in enumerate(items, 1))


def items_file(order_id: str, items, raw=False) -> BufferedInputFile:
    body = "\n\n".join(f"#{n}\n{i if raw else _item_text(i)}" for n, i in enumerate(items, 1))
    return BufferedInputFile(body.encode(), filename=f"{order_id}.txt")


async def send_howto(bot: Bot, uid: int, key: str | None):
    """Send the admin a preview of the saved guide."""
    text = HOWTO.get(key or "")
    if not text:
        return
    try:
        await bot.send_message(uid, f"\U0001F4D6 <b>How to use</b>\n\n{text}", disable_web_page_preview=True)
    except Exception:
        log.exception("howto send failed for %s", key)


async def delivery_terms(key: str | None) -> str:
    """Read the current checkout text, including descriptions of paused products."""
    if not stock.local(key):
        return HOWTO.get(key) or ""
    rows = await stock.listings(db, key, admin=True)
    return checkout_terms({"key": key, "own": True, "raw": rows[0] if rows else {}})


async def deliver(bot: Bot, uid: int, order_id: str, name: str, items: list, fx: bool = True,
                  key: str | None = None, terms: str | None = None):
    if terms is None:
        try:
            terms = await delivery_terms(key)
        except Exception:
            # A failed lookup must never prevent item delivery. Allow a retry via Details.
            log.exception("Could not check delivery terms for %s", key)
    markup = kb([btn("Details", f"od:{order_id}", icon="none")]) if terms != "" else None
    raw = stock.local(key)
    block = items_block(items, raw)
    n = len(items)
    head = S.render("delivered", C.BOT_NAME, name=f"{brand_tag(order_product(None, name))} {esc(nice(name))}".strip(), qty=(f" × {n}" if n > 1 else ""), order_id=order_id)
    # Preserve the file cutoff since <code></code> adds two characters per item over <pre></pre>.
    if n <= 10 and len(block) + len(head) - 2 * n < 3600:
        text = f"{head}\n\n{block}"
        if fx and C.WELCOME_FX:
            await send_fx(bot, uid, text, FX_PARTY, reply_markup=markup)
        else:
            await bot.send_message(uid, text, reply_markup=markup)
    else:
        await bot.send_document(uid, items_file(order_id, items, raw), caption=head, reply_markup=markup)


API_ERR_TEXT = {
    404: "This product is no longer available.",
    409: "Stock changed while ordering. Please try again.",
    422: "Invalid quantity.",
    429: "We're very busy right now. Please try again in a moment.",
    503: "Store is paused for maintenance. Please try again later.",
}


@router.callback_query(F.data.startswith("buy:"))
async def cb_buy(cb: CallbackQuery, dbuser: dict):
    uid = cb.from_user.id
    token = cb.data[4:]
    quote = _quotes.get(token)
    if not quote or quote[1] != uid or quote[0] <= time.monotonic():
        return await cb.answer("Quote expired or already submitted. Check My Orders before buying again.", show_alert=True)
    _, _, key, qty, quoted, terms = quote
    lock = locks[uid]
    if lock.locked():
        await cb.answer("Your previous order is still processing.", show_alert=True)
        return
    def back_to_shop(sid):
        return kb([sb(sid, "shop", "shop", "primary")], nav())

    async with lock:
        await cb.answer()
        try:
            p = await stock.lookup(db, get_products, key)
        except Exception:
            await show(cb, S.render("store_unavailable_buy", C.BOT_NAME), back_to_shop("store_unavailable_buy"), KEEP)
            return
        if not p or qty < 1 or qty > qty_limit(p):
            await show(cb, S.render("stock_changed", C.BOT_NAME), back_to_shop("stock_changed"), KEEP)
            return

        source_key = stock.source(p)["key"]
        fixed = key in pricing.FIXED
        held = pricing.total(p, qty, markup)
        if held != quoted or held <= 0 or terms != checkout_terms(p):
            _quotes.pop(token, None)
            return await show(cb, "Price or terms changed. Review the product before paying.",
                              kb([btn("Review product", f"pq:{key}:{qty}")], nav()), KEEP)
        if _quotes.pop(token, None) is None:
            return
        order_id = f"CH{datetime.now(timezone.utc):%y%m%d}{uuid.uuid4().hex[:12].upper()}"
        idem = "bot-" + token
        try:
            if stock.local(source_key):
                settled = await stock.buy(db, uid, p, qty, order_id, idem)
                if not settled["changed"]:
                    return await show(cb, "Already submitted. Check My Orders.", kb(nav("ord:0")), KEEP)
                row = settled["order"]
                items, cost, charged = row["items"], Decimal(str(row["cost_usdt"])), Decimal(str(row["charged"]))
            else:
                reserved = await db.reserve(uid, order_id, idem, p, qty, held)
                if not reserved["created"]:
                    return await show(cb, "Already submitted. Check My Orders.", kb(nav("ord:0")), KEEP)
        except DBError as e:
            if "insufficient_balance" in str(e):
                await remember_pending(uid, p, qty)
                await show(cb, S.render("insufficient", C.BOT_NAME), kb([sb("insufficient", "add", "dep", "primary")], nav()), KEEP)
                return
            if "stock_changed" in str(e) or "price_changed" in str(e):
                return await show(cb, "Stock or price changed. Review the product.", back_to_shop("stock_changed"), KEEP)
            log.warning("Order reservation could not be confirmed")
            return await show(cb, "Could not confirm reservation. Check My Orders.", kb(nav("ord:0")), KEEP)
        except Exception:
            log.exception("reservation uncertain")
            return await show(cb, "Check My Orders before retrying.", kb(nav("ord:0")), KEEP)

        if not stock.local(source_key):
            async def review(reason):
                with suppress(Exception):
                    await db.settle(order_id, "review", error=reason)
                await notify_admins(cb.bot, f"Check order {order_id} for {uid} with supplier before settling. Ref: {idem}")
                await show(cb, S.render("order_verifying", C.BOT_NAME, order_id=order_id),
                           kb([ssupport("order_verifying", "support")], nav()), KEEP)

            with suppress(Exception):
                await show(cb, S.render("order_processing", C.BOT_NAME), None, KEEP)
            try:
                o, items, cost = delivery(await api.purchase(key, qty, idem), qty)
                charged = held if fixed else min(markup(cost, key), held)
            except APIError as e:
                if uncertain(e.status):
                    return await review(f"Supplier HTTP {e.status}")
                try:
                    await db.settle(order_id, "failed", error=f"{e.status}:{e.code}")
                except Exception:
                    return await review("Refund not confirmed")
                if e.status in (401, 402, 0):
                    await notify_admins(cb.bot, f"Supplier HTTP {e.status}, order {order_id} refunded.")
                msg = API_ERR_TEXT.get(e.status, "Product is temporarily unavailable.")
                await show(cb, S.render("order_failed", C.BOT_NAME, reason=esc(msg)), back_to_shop("order_failed"), KEEP)
                return
            except Exception:
                return await review("Unconfirmed or incomplete supplier response")

            try:
                settled = await db.settle(order_id, "completed", items=items, cost=cost,
                                          charge=charged, supplier=o.get("order_id"))
            except Exception:
                return await review("Settlement unconfirmed")
            if not settled["changed"]:
                return await show(cb, "Order completed. Open My Orders.", kb(nav("ord:0")), KEEP)
        new_bal = Decimal(str(settled["balance"]))

        charged = Decimal(str(settled["order"]["charged"]))
        with suppress(Exception):
            await db.clear_pending(uid)
        track(uid, "order_completed", product_key=key, amount=charged, meta={"qty": qty, "order_id": order_id})
        summary = tidy(S.render("order_complete", C.BOT_NAME, brand=brand_tag(p), name=esc(nice(p["name"])), qty=qty, paid=both(charged),
                                balance=(rs(new_bal, up=False) if new_bal is not None else "—"), order_id=order_id))
        await show(
            cb,
            summary,
            kb([sb("order_complete", "more", "shop", "primary")], [sb("order_complete", "details", f"o:{order_id}"), sb("order_complete", "home", "home")]),
            KEEP,
        )
        spawn(celebrate(cb.bot, uid, "party"))  # big animated premium emoji, gone after a few seconds
        spawn(feed.purchase(cb.from_user.first_name or cb.from_user.username or "User", p, qty, charged))  # group feed: "New Purchase!"
        try:
            await deliver(cb.bot, uid, order_id, p["name"], items, key=source_key, terms=terms)
        except Exception:
            log.exception("deliver failed")
            await cb.bot.send_message(uid, f"{E('warning')} Delivery message failed. Open Orders to get your items.")


# ───────────────────────── 13-14. orders ─────────────────────────
STATUS_SLOT = {"completed": "success", "pending": "loading", "review": "warning", "failed": "warning"}


def order_product(key, name) -> dict:
    """Product dict for brand/logo lookup: the cached live catalog entry (has supplier icon fields), else key + name."""
    return _cache["data"].get(key) or {"key": key or "", "name": name or ""}


@router.callback_query(F.data.startswith("ord:"))
async def cb_orders(cb: CallbackQuery):
    await cb.answer()
    page = int(cb.data[4:])
    rows = await db.list_orders(cb.from_user.id, PAGE // 2 + 1, page * (PAGE // 2))
    size = PAGE // 2
    has_next = len(rows) > size
    rows = rows[:size]
    if not rows and page == 0:
        await show(cb, S.render("orders_empty", C.BOT_NAME), kb([sb("orders_empty", "shop", "shop", "primary")], nav()))
        return
    k = []
    for r in rows:
        paid = r["charged"] if r["charged"] is not None else r["held"]
        label = f"{short(r['product_name'], 20)} × {r['quantity']} · {usdt(paid or 0)}"
        if r["status"] != "completed":
            label += f" · {r['status'].title()}"
        bid = brand_id(order_product(r.get("product_key"), r["product_name"])) if CE["on"] else None
        k.append([btn(label, f"o:{r['order_id']}", icon=bid or STATUS_SLOT.get(r["status"], "orders"))])
    pr = []
    if page > 0:
        pr.append(sb("orders", "prev", f"ord:{page-1}"))
    if has_next:
        pr.append(sb("orders", "next", f"ord:{page+1}"))
    k.append(pr)
    k.append(nav())
    await show(cb, S.render("orders", C.BOT_NAME, page=page + 1), kb(*k))


async def _own_order(cb: CallbackQuery, order_id: str):
    o = await db.get_order(order_id)
    if not o or o["tg_id"] != cb.from_user.id:
        await cb.answer("Order not found", show_alert=True)
        return None
    return o


@router.callback_query(F.data.startswith("o:"))
async def cb_order(cb: CallbackQuery):
    o = await _own_order(cb, cb.data[2:])
    if not o:
        return
    await cb.answer()
    paid = o["charged"] if o["charged"] is not None else o["held"]
    try:
        when = datetime.fromisoformat(str(o["created_at"]).replace("Z", "+00:00")).strftime("%d %b %Y, %H:%M UTC")
    except Exception:
        when = str(o["created_at"])[:16]
    text = S.render("order", C.BOT_NAME, order_id=o["order_id"], product=f"{brand_tag(order_product(o.get('product_key'), o['product_name']))} {esc(nice(o['product_name']))}".strip(), qty=o["quantity"],
                    paid_label="Paid" if o["status"] == "completed" else "Amount", paid=both(paid or 0),
                    status=f"{E(STATUS_SLOT.get(o['status'], 'orders'))} {o['status'].title()}", when=when)
    rows = []
    if o["status"] == "completed" and o.get("items"):
        if source_sale.is_source(o):
            rows.append([btn("Download ZIP", f"of:{o['order_id']}", "primary")])
        else:
            rows.append([sb("order", "items", f"of:{o['order_id']}", "primary")])
    if o["status"] == "review":
        rows.append([ssupport("order", "support")])
    rows.append(nav("ord:0"))
    await show(cb, text, kb(*rows))


@router.callback_query(F.data.startswith("od:"))
async def cb_delivery_details(cb: CallbackQuery):
    order = await _own_order(cb, cb.data[3:])
    if not order:
        return
    if order["status"] != "completed":
        return await cb.answer("No details available.", show_alert=True)
    try:
        terms = await delivery_terms(order.get("product_key"))
    except Exception:
        log.exception("Could not load details for order %s", order["order_id"])
        return await cb.answer("Could not load details. Please try again.", show_alert=True)
    if not terms:
        return await cb.answer("No details available.", show_alert=True)
    await cb.answer()
    await cb.bot.send_message(cb.from_user.id, f"\U0001F4CB <b>Terms of Service</b>\n\n{terms}",
                              disable_web_page_preview=True)


@router.callback_query(F.data.startswith("of:"))
async def cb_order_file(cb: CallbackQuery):
    o = await _own_order(cb, cb.data[3:])
    if not o:
        return
    if source_sale.is_source(o):
        if o["status"] != "completed":
            return await cb.answer("This order is not complete.", show_alert=True)
        await cb.answer("Sending ZIP")
        return await send_source(cb, o)
    if not o.get("items"):
        await cb.answer("No items available.", show_alert=True)
        return
    await cb.answer("Sending items")
    await deliver(cb.bot, cb.from_user.id, o["order_id"], o["product_name"], o["items"], fx=False, key=o.get("product_key"))


# ───────────────────────── 15. referral ─────────────────────────
@router.callback_query(F.data == "ref")
async def cb_ref(cb: CallbackQuery, dbuser: dict):
    await cb.answer()
    return await referral_view(cb, dbuser)


async def referral_view(event, dbuser):
    code = dbuser.get("invite_code")
    if not code or not invites_ready():
        return await show(event, "Invitations are temporarily unavailable.", kb(nav()))
    me = await event.bot.me()
    owner = event.from_user.id
    stats = await db._req("POST", "/rpc/invite_stats", body={"p_owner": owner})
    payload = stats.get("short_code") or dbuser.get("invite_alias") or "ref_" + code
    link = f"https://t.me/{me.username}?start={payload}"
    result = await gemini.check(event.bot, db, owner, deliver)
    rows = []
    if result["state"] != "off":
        text = gemini.panel(result, stats, dbuser["bonus_credit"], link)
        caption = "Join our store and invite 15 verified friends to earn Gemini Plus 12M free!"
        if result.get("order_id"):
            rows.append([btn("View my gift", "o:"+result["order_id"], "success", icon="gemini")])
    else:
        text = invites.program_text(stats, dbuser["bonus_credit"], link)
        caption = "Join our store with my invite"
    share = "https://t.me/share/url?" + urlencode({"url": link, "text": caption})
    return await show(event, text, kb([btn("Share invite", url=share, style="primary", icon="share")],
                      [btn("Copy link", copy=link), btn("My wallet", "wallet")], *rows, nav()))


# ───────────────────────── 11. add funds ─────────────────────────
class DepState(StatesGroup):
    waiting = State()


def deposits_enabled() -> bool:
    return bool(ccpay and C.BASE_URL)


@router.callback_query(F.data == "resume_buy")
async def cb_resume_buy(cb: CallbackQuery, dbuser: dict, state: FSMContext):
    """v53: back to the remembered purchase after a deposit (price/stock re-checked here)."""
    await state.clear()
    await cb.answer()
    fresh = await db.get_user(cb.from_user.id) or dbuser
    info = await pending_info(fresh)
    if not info:
        with suppress(Exception):
            await db.clear_pending(cb.from_user.id)
        return await show(cb, S.render("unavailable", C.BOT_NAME), kb(nav("shop")))
    if info["short"] > 0:
        return await cb_dep(cb, state, fresh)
    t, k = await order_review(fresh, info["p"], info["qty"])
    await show(cb, t, k, KEEP)


@router.callback_query(F.data == "dep")
async def cb_dep(cb: CallbackQuery, state: FSMContext, dbuser: dict):
    await state.clear()
    with suppress(Exception):
        await cb.answer()
    rows = []
    pending_txt = ""
    info = await pending_info(dbuser)
    if info and info["short"] <= 0:
        rows.append([btn(f"Complete order · {esc(nice(info['p']['name']))[:28]}", "resume_buy", "success", icon="check")])
    elif info and rzp_enabled():
        exact = exact_topup_inr(info["short"])
        pending_txt = (f"\n\n<blockquote>Pending order: <b>{esc(nice(info['p']['name']))}</b> × {info['qty']}\n"
                       f"Total {both(info['total'])} · still needed <b>{both(info['short'])}</b></blockquote>")
        rows.append([btn(f"UPI ₹{exact:,.0f} · complete this order", f"rza:{exact}", "success", icon="none")])
    if rzp_enabled():
        rows.append([sb("deposit_menu", "upi", "rz", "primary", icon="none")])
    if bp_enabled():
        rows.append([sb("deposit_menu", "binance", "bp", "primary" if not rows else None)])
    if cryptopay and cryptopay.ready:
        rows.append([sb("deposit_menu", "cryptobot", "cryptobot", "primary" if not rows else None)])
    if deposits_enabled():
        rows.append([sb("deposit_menu", "crypto", "depc", "primary" if not rows else None, icon="pay")])
    if not rows:
        await show(cb, S.render("deposit_manual", C.BOT_NAME, info=C.DEPOSIT_INFO, id=cb.from_user.id),
                   kb([ssupport("deposit_manual", "support", "primary")], nav("wallet")))
        return
    rows.append(nav("wallet"))
    await show(cb, S.render("deposit_menu", C.BOT_NAME) + pending_txt + bonus.promo_text(cb.from_user.id), kb(*rows))


class CryptoBotAmount(StatesGroup):
    waiting = State()


@router.callback_query(F.data == "cryptobot")
async def cb_cryptobot(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    if not cryptopay or not cryptopay.ready:
        return await cb.answer("CryptoBot is currently unavailable.", show_alert=True)
    await cb.answer()
    await ask(cb, state, CryptoBotAmount.waiting,
              f"{E('pay')} <b>CryptoBot · USDT</b>\n\n"
              f"Enter an amount from <b>{C.MIN_DEPOSIT}</b> to <b>{C.MAX_DEPOSIT}</b> USDT.\n"
              "Your wallet will update automatically after payment.\n\nSend /cancel to stop.", "dep")


@router.message(CryptoBotAmount.waiting)
async def msg_cryptobot_amount(m: Message, state: FSMContext):
    uid = m.from_user.id
    async with locks[uid]:
        if await state.get_state() != CryptoBotAmount.waiting.state:
            return
        try:
            invoice = await WEB.crypto_invoice(cryptopay, uid, m.text or "")
        except WEB.WErr as exc:
            if exc.status == 422:
                return await retry_prompt(m, state, exc.message)
            return await answer_in(m, state, exc.message, kb(nav("dep")))
        ref = invoice["ref"]
        await answer_in(m, state,
                        f"<b>CryptoBot · {esc(invoice['usd'])} USDT</b>\n\n"
                        "Pay this invoice within 30 minutes. Your wallet will update automatically.\n"
                        f"Reference  <code>{ref}</code>",
                        kb([btn("Pay with CryptoBot", url=invoice["url"], style="success", icon="cryptobot")],
                           [btn("Payment status", f"dc:{ref}", icon="check")], nav("wallet")))


@router.callback_query(F.data == "depc")
async def cb_dep_crypto(cb: CallbackQuery, state: FSMContext):
    """CCPayment · USDT -> ask the amount (typed)."""
    await state.clear()
    await cb.answer()
    if not deposits_enabled():
        return
    await ask(cb, state, DepState.waiting,
              f"{E('pay')} <b>CCPayment Wallet Top-up</b>\n\n"
              f"Send the USDT amount from <b>{money(C.MIN_DEPOSIT)}</b> to <b>{money(C.MAX_DEPOSIT)}</b>.\n"
              f"Example: <code>25.5</code>\n\nSend /cancel to stop.", "dep")


@router.message(DepState.waiting)
async def msg_dep_amount(m: Message, state: FSMContext):
    try:
        amt = Decimal((m.text or "").strip().lstrip("$").replace(",", ""))
    except Exception:
        amt = None
    if amt is None or not amt.is_finite() or not (C.MIN_DEPOSIT <= amt <= C.MAX_DEPOSIT):
        return await retry_prompt(m, state, f"Send a number from {money(C.MIN_DEPOSIT)} to {money(C.MAX_DEPOSIT)}")
    d = await state.get_data()
    await state.clear()
    with suppress(Exception):
        await m.delete()
    await start_deposit(m, m.from_user.id, amt.quantize(Decimal("0.01"), rounding=ROUND_DOWN), ref=d.get("ref"))


async def _out(ev, ref, text, mk):
    if ref:
        await edit_ref(ev.bot, ref, text, mk)
    else:
        await show(ev, text, mk)


# ───────────────────────── CCPayment (V2) hosted USDT checkout ─────────────────────────
def cc_ref() -> str:
    return f"WCC-{datetime.now(timezone.utc):%Y%m%d}-D{uuid.uuid4().int % 10**9:09d}"


def cc_local(ts: int) -> str:
    try:
        from zoneinfo import ZoneInfo
        tz = ZoneInfo(C.DISPLAY_TZ)
    except Exception:
        tz = timezone.utc
    return datetime.fromtimestamp(ts, tz).strftime("%Y-%m-%d  %H:%M:%S")


def cc_notify_url() -> str:
    return (C.BASE_URL + "/ipn/ccpayment") if C.CCPAYMENT_USE_NOTIFY_URL else ""


async def start_deposit(ev, uid: int, amount: Decimal, ref=None):
    """createInvoiceUrl priced in USDT -> 'Pay with CCPayment' card (Open Secure Checkout / I've Paid / Back to Wallet)."""
    back = kb([btn("Back to Wallet", "wallet", icon="back")])
    pref = cc_ref()
    exp_ts = int(time.time() + C.CRYPTO_ORDER_MIN * 60)
    bot_url = ""
    with suppress(Exception):
        bot_url = f"https://t.me/{(await ev.bot.me()).username}"
    try:
        url = await ccpay.create_invoice(amount, pref, f"{C.BOT_NAME} wallet top-up", exp_ts,
                                         return_url=bot_url, close_url=bot_url, notify_url=cc_notify_url())
        track(uid, "deposit_started", amount=amount, meta={"method": "crypto", "ref": pref})
        await db.create_deposit({"payment_ref": pref, "tg_id": uid, "amount": amount, "status": "waiting", "method": "crypto",
                                 "invoice_id": "cc:inv", "invoice_url": url,
                                 "expires_at": datetime.fromtimestamp(exp_ts, timezone.utc).isoformat()})
    except Exception as e:
        log.exception("ccpayment invoice failed")
        await notify_admins(ev.bot, f"{E('warning')} <b>CCPayment invoice failed</b>\nUser <code>{uid}</code> · {money(amount)} USDT\n"
                                    f"<code>{esc(type(e).__name__)}: {esc(str(e)[:400])}</code>")
        return await _out(ev, ref, f"{E('warning')} <b>Couldn't create the payment</b>\nPlease try again later.", back)
    await _out(
        ev, ref,
        f"{E('pay')} <b>Pay with CCPayment</b>\n\n"
        f"<blockquote>Wallet top-up: <code>{pref}</code>\n"
        f"Amount: <b>{amount.quantize(Decimal('0.000001'))} USDT</b>\n"
        f"Expires: {cc_local(exp_ts)}</blockquote>\n\n"
        f"Open the secure hosted checkout. After payment, tap <b>Check Payment</b>. "
        f"The bot credits only after verifying the invoice directly with CCPayment.",
        kb([btn("Open Secure Checkout", url=url, style="success", icon="pay")],
           [btn("I've Paid — Check Payment", f"dc:{pref}", "primary", icon="check")],
           [btn("Back to Wallet", "wallet", icon="back")]),
    )
    spawn(cc_watch(ev.bot, pref))
    spawn(offer.arm(uid))  # abandoned-deposit offer timer


DEP_STATUS = {
    "creating": "Creating", "waiting": "Waiting for payment", "confirming": "Confirming on blockchain",
    "confirmed": "Confirmed, finalizing", "sending": "Finalizing", "finished": "Completed",
    "partially_paid": "Partially paid, contact support", "failed": "Failed", "cancelled": "Cancelled", "expired": "Expired", "refunded": "Refunded",
}


async def _payment_alert(cb: CallbackQuery, text: str):
    # A slow provider can outlast Telegram's callback window.
    try:
        await cb.answer(text, show_alert=True)
    except TelegramBadRequest as exc:
        if "query is too old" not in str(exc).lower() and "query id is invalid" not in str(exc).lower():
            raise
        await cb.bot.send_message(cb.from_user.id, text)


def _payment_notice(d):
    if d["credited"]:
        return "Payment received. Your wallet has been credited."
    status = d["status"]
    if status in ("waiting", "creating"):
        return "Payment not confirmed yet. If you've already paid, please wait a few seconds and check again. Do not pay twice."
    if status in ("confirming", "confirmed", "sending", "finished"):
        return "Payment is being processed. Please wait for confirmation and do not pay again."
    if status == "partially_paid":
        return "Partial payment received. Please contact support before paying again."
    if status in ("expired", "cancelled", "failed", "refunded"):
        return f"Payment status: {DEP_STATUS[status]}. If you paid, please contact support."
    return "Payment status unavailable. Please check again shortly."


@router.callback_query(F.data.startswith("dc:"))
async def cb_dep_check(cb: CallbackQuery, dbuser: dict):
    try:
        d = await db.get_deposit(cb.data[3:])
        if not d or d["tg_id"] != cb.from_user.id:
            return await _payment_alert(cb, "Not found")
        if d.get("method", "crypto") == "crypto" and not d["credited"] and ccpay:
            await cc_settle(cb.bot, d["payment_ref"])
            d = await db.get_deposit(d["payment_ref"]) or d
            dbuser = await db.get_user(cb.from_user.id) or dbuser
        elif d.get("method") == "cryptobot" and d["status"] == "waiting" and not d["credited"]:
            if cryptopay and cryptopay.ready:
                cryptopay.wake.set()
    except Exception as exc:
        log.warning("Payment status check failed (%s)", type(exc).__name__)
        return await _payment_alert(cb, "Could not check payment right now. Please try again shortly. Do not pay twice.")
    if (d.get("method", "crypto") == "crypto" and d["status"] == "waiting" and d.get("expires_at")
            and datetime.fromisoformat(str(d["expires_at"]).replace("Z", "+00:00")).timestamp() < time.time()):
        d["status"] = "expired"  # unpaid when the order timed out (a late payment within 7 days is still credited)
        with suppress(Exception):
            await db.update_deposit(d["payment_ref"], {"status": "expired"})
    # An unchanged invoice cannot be edited again. Respond explicitly on every tap.
    await _payment_alert(cb, _payment_notice(d))
    rows = []
    if d.get("method") == "cryptobot" and d["status"] == "waiting" and not d["credited"]:
        if payment_link(d.get("invoice_url")) and d.get("expires_at") and (
                datetime.fromisoformat(str(d["expires_at"]).replace("Z", "+00:00")) > datetime.now(timezone.utc)):
            rows.append([btn("Pay with CryptoBot", url=d["invoice_url"], style="success", icon="cryptobot")])
    if d["status"] in ("waiting", "confirming", "partially_paid") and d.get("invoice_url") and d.get("method", "crypto") == "crypto":
        rows.append([btn("Open Secure Checkout", url=d["invoice_url"], style="success", icon="pay")])
    rows.append([btn("I've Paid — Check Payment", f"dc:{d['payment_ref']}", "primary", icon="check")])
    rows.append([btn("Back to Wallet", "wallet", icon="back")])
    paid = f"₹{inr(d['inr_amount'])} → " if d.get("inr_amount") else ""
    await show(
        cb,
        f"<b>Deposit</b>  <code>{d['payment_ref']}</code>\n{paid}{both(d['amount'])}\n"
        f"Status  <b>{DEP_STATUS.get(d['status'], d['status'])}</b>\nBalance  {both(dbuser['balance'], up=False)}",
        kb(*rows),
    )


METHOD_NAME = {"razorpay": "Razorpay UPI", "upi": "UPI (manual)", "crypto": "Crypto (CCPayment)", "cryptobot": "CryptoBot",
               "binancepay": "Binance Pay", "binancechain": "Binance on-chain (old)"}


async def notify_deposit(bot: Bot, d: dict, ref: str, new_balance):
    """Tell every admin about a successful deposit: who, how much, which method and payment id."""
    try:
        u = await db.get_user(d["tg_id"]) or {}
    except Exception:
        u = {}
    who = esc(u.get("first_name") or "User") + (f"  @{esc(u['username'])}" if u.get("username") else "")
    amount = f"{money(d['amount'])} USDT  ·  ₹{inr(d['inr_amount'])}" if d.get("inr_amount") else f"{money(d['amount'])} USDT"
    text = (
        f"{E('money')} <b>New deposit received</b>\n\n"
        f"User  {who}\nUser ID  <code>{d['tg_id']}</code>\n"
        f"Amount  <b>{amount}</b>\n"
        f"Method  {METHOD_NAME.get(d.get('method'), esc(d.get('method') or 'n/a'))}\n"
        + (f"Payment ID  <code>{esc(d['utr'])}</code>\n" if d.get("utr") else "")
        + f"Reference  <code>{ref}</code>\n"
        f"New balance  <b>{both(new_balance, up=False)}</b>"
    )
    for a in C.ADMIN_IDS:
        with suppress(Exception):
            await bot.send_message(a, text, reply_markup=kb([btn("Open user", f"au:{d['tg_id']}", "primary")]))


web_credit_lock = asyncio.Lock()


async def credit_deposit(bot: Bot, ref: str, extra: dict | None = None):
    async with web_credit_lock:
        d = await db.get_deposit(ref)
        if not d or d["credited"]:
            return
        candidate = bonus.bonus_usd(bonus.deposit_inr(d))
        result = await db._req("POST", "/rpc/store_credit_deposit", body={
            "p_ref": ref, "p_utr": (extra or {}).get("utr"), "p_bonus": candidate, "p_uid": d["tg_id"]})
        if not result:
            return
        d, nb = result["deposit"], Decimal(str(result["balance"]))
        bon = Decimal(str(result["bonus"]))
        if bon:
            bonus.ELIG.discard(d["tg_id"])
    await deposit_receipt(bot, d, ref, nb, bon)


async def deposit_receipt(bot, d, ref, nb, bon):
    if bon > 0:
        spawn(db.audit(f"user:{d['tg_id']}", "deposit_bonus", ref, f"+${money(bon)}"))
    added = f"{money(d['amount'])} USDT (₹{inr(d['inr_amount'])})" if d.get("inr_amount") else both(d["amount"])
    if bon > 0:
        added += f"\n{E('gift')} Bonus  <b>+{both(bon)}</b>"
    track(d["tg_id"], "deposit_credited", amount=Decimal(str(d["amount"])),
          meta={"method": d.get("method"), "ref": ref})
    if d["tg_id"] < 0:  # Email-only wallets have no Telegram chat.
        await notify_deposit(bot, d, ref, nb)
        spawn(feed.topup(d))
        return
    try:
        fresh = await db.get_user(d["tg_id"]) or {}
        info = await pending_info(fresh, balance=nb)
        text = S.render("payment_received", C.BOT_NAME, added=added, balance=both(nb, up=False))
        if info and info["short"] <= 0:
            text += f"\n\nYour pending order is ready: <b>{esc(nice(info['p']['name']))}</b> × {info['qty']} · {both(info['total'])}"
            mk = kb([btn("Complete order", "resume_buy", "success", icon="check")],
                    [sb("payment_received", "shop", "shop", "primary")], nav())
        elif info:
            text += f"\n\nStill needed for <b>{esc(nice(info['p']['name']))}</b>: <b>{both(info['short'])}</b>"
            mk = kb([btn("Add more funds", "dep", "success", icon="money")],
                    [sb("payment_received", "shop", "shop", "primary")], nav())
        else:
            mk = kb([sb("payment_received", "shop", "shop", "primary")], nav())
        await send_fx(bot, d["tg_id"], text, FX_PARTY, reply_markup=mk)
    except Exception:
        pass
    spawn(celebrate(bot, d["tg_id"], "money"))
    await notify_deposit(bot, d, ref, nb)
    spawn(offer.on_deposit(bot, d))  # abandoned-deposit offer: stop timer / pay the reward
    spawn(feed.topup(d))  # group feed: "Wallet Topped Up!"


CC_TOLERANCE = Decimal("0.99")  # accept payments that are up to 1% short (rate drift / rounding)


def cc_mode(d: dict) -> str | None:
    """'addr' (coin picked in Telegram), 'inv' (hosted checkout) or None (an old non-CCPayment deposit)."""
    inv = str(d.get("invoice_id") or "")
    if inv.startswith("cc:addr:"):
        return "addr"
    if inv == "cc:inv" or not inv:  # empty = invoices made by older versions of the bot
        return "inv"
    return None


async def cc_paid(d: dict) -> tuple[Decimal, list, bool, list]:
    """(USD paid with status Success and not risky, their recordIds, anything still Processing, risky payments)."""
    ref, need = d["payment_ref"], Decimal(str(d["amount"]))
    paid, rec_ids, processing, risky = Decimal(0), [], False, []
    if cc_mode(d) == "addr":
        info = await ccpay.order_info(ref)
        to_pay = Decimal(str(info.get("amountToPay") or 0))
        for p in info.get("paidList") or []:
            st = p.get("status")
            if st == "Success" and p.get("isFlaggedAsRisky"):
                risky.append(p)
            elif st == "Success":
                amt = Decimal(str(p.get("amount") or 0))
                rate = Decimal(str(p.get("rate") or 0))  # paid USD value = coin amount × rate
                paid += amt * rate if rate > 0 else (need * amt / to_pay if to_pay > 0 else Decimal(0))
                rec_ids.append(str(p.get("recordId") or ""))
            elif st == "Processing":
                processing = True
    else:
        info = await ccpay.invoice_info(ref)
        for p in info.get("paidList") or []:
            st = p.get("status")
            if st == "Success" and p.get("isFlaggedAsRisky"):
                risky.append(p)
            elif st == "Success":
                paid += Decimal(str(p.get("paidValue") or 0))  # already in USD (the invoice is priced in USD)
                rec_ids.append(str(p.get("recordId") or ""))
            elif st == "Processing":
                processing = True
    return paid, rec_ids, processing, risky


CC_RISK_SEEN: set = set()


async def cc_settle(bot: Bot, ref: str):
    """Ask CCPayment what was REALLY paid for this order and credit the wallet once. Safe to call any number of times."""
    d = await db.get_deposit(ref)
    if not d or d.get("method", "crypto") != "crypto" or d["credited"] or not ccpay or not cc_mode(d):
        return d
    need = Decimal(str(d["amount"]))
    paid, rec_ids, processing, risky = await cc_paid(d)
    if risky and ref not in CC_RISK_SEEN:
        CC_RISK_SEEN.add(ref)  # CCPayment holds risky payments: never credit them automatically
        await notify_admins(bot, f"{E('warning')} <b>Risky crypto payment</b> {ref}\nUser <code>{d['tg_id']}</code>. CCPayment flagged it, so it was NOT credited. "
                                 f"Check CCPayment Dashboard → Transaction → Risky Transaction, then /addbal if OK.")
    if paid >= need * CC_TOLERANCE:
        final = need if paid <= need * Decimal("1.01") else paid.quantize(Decimal("0.01"), rounding=ROUND_DOWN)  # overpaid >1% -> credit what was really paid
        if final != need:
            await db.update_deposit(ref, {"amount": str(final)})
        await credit_deposit(bot, ref, {"utr": ",".join(sorted(rec_ids))[:250]})
    elif paid > 0:
        if d["status"] != "partially_paid":
            await db.update_deposit(ref, {"status": "partially_paid"})
            await notify_admins(bot, f"{E('warning')} <b>Partial crypto payment</b> {ref}\nUser <code>{d['tg_id']}</code> expected ${money(need)}, received about ${money(paid)}.\nResolve with /addbal.")
            with suppress(Exception):
                await bot.send_message(d["tg_id"], f"{E('warning')} <b>Partial payment</b>\nOnly part of <code>{ref}</code> was received. Please contact support.", reply_markup=kb([support_btn()]))
    elif processing and d["status"] in ("waiting", "expired", "cancelled"):
        await db.update_deposit(ref, {"status": "confirming"})
    return d


async def cc_watch(bot: Bot, ref: str):
    """Poll CCPayment every 30 s until the order expires (+20 min), so a missed webhook never blocks a deposit."""
    end = time.time() + C.CRYPTO_ORDER_MIN * 60 + 20 * 60
    while time.time() < end:
        await asyncio.sleep(30)
        try:
            d = await db.get_deposit(ref)
            if not d or d["credited"]:
                return
            await cc_settle(bot, ref)
        except Exception:
            log.warning("cc_watch %s", ref, exc_info=True)


async def cc_reconcile(bot: Bot):
    """Scheduled reconciliation (CCPayment docs 6.1/6.2): every 15 min re-check uncredited crypto orders of the last
    8 days - CCPayment still accepts payments for 7 days after an order expires."""
    await asyncio.sleep(60)
    while True:
        try:
            since = (datetime.now(timezone.utc) - timedelta(days=8)).isoformat()
            for r in await db.pending_crypto(since):
                with suppress(Exception):
                    await cc_settle(bot, r["payment_ref"])
                await asyncio.sleep(1)  # stay far below CCPayment's rate limit
        except Exception:
            log.warning("cc_reconcile failed", exc_info=True)
        await asyncio.sleep(15 * 60)


async def cc_webhook(request: web.Request):
    """CCPayment webhook. Verify the signature -> re-check with the API -> credit -> answer 'Success' (text/plain)."""
    bot: Bot = request.app["bot"]
    raw = await request.read()
    if not cc_verify_webhook(raw, request.headers, C.CCPAYMENT_APP_ID, C.CCPAYMENT_APP_SECRET):
        log.warning("CCPayment webhook with bad signature rejected")
        return web.Response(status=401, text="bad signature")
    try:
        payload = json.loads(raw)
    except ValueError:
        return web.Response(status=400, text="bad json")
    msg = payload.get("msg") or {}
    kind = payload.get("type")
    if kind == "ApiDeposit" and msg.get("orderId"):
        try:
            await cc_settle(bot, str(msg["orderId"]))
        except Exception:
            log.exception("CCPayment webhook processing failed")
            return web.Response(status=500, text="retry")  # CCPayment retries up to 6 times
    elif kind not in ("ApiDeposit",) and "riskAt" in (msg or payload):
        await notify_admins(bot, f"{E('warning')} <b>CCPayment flagged a deposit address as risky</b>\n<code>{esc(json.dumps(msg or payload)[:300])}</code>")
    return web.Response(text="Success", content_type="text/plain", charset="utf-8")


@router.message(Command("ccdebug"))
async def cmd_ccdebug(m: Message):
    """Admin: is CCPayment reachable, which coins are live, where must the webhook point."""
    if not is_admin(m.from_user.id):
        return
    if not ccpay:
        return await m.answer("CCPayment is not configured (CCPAYMENT_APP_ID / CCPAYMENT_APP_SECRET).")
    try:
        usdt = await ccpay.usdt_coin_id()
        coins = await ccpay.coin_list()
    except Exception as e:
        return await m.answer(f"{E('warning')} <b>CCPayment request failed</b>\n<code>{esc(str(e)[:400])}</code>\n"
                              f"Check APP ID / Secret and the IP whitelist in Dashboard → Developer.")
    names = ", ".join(sorted({str(c.get("symbol")) for c in coins})) or "none"
    await m.answer(f"{E('success')} <b>CCPayment OK</b>\nUSDT coinId: <code>{usdt}</code>\n"
                   f"Tokens enabled for your business ({len(coins)}): {esc(names)}\n"
                   f"Limits: {money(C.MIN_DEPOSIT)}–{money(C.MAX_DEPOSIT)} USDT · checkout valid {C.CRYPTO_ORDER_MIN} min\n\n"
                   f"Webhook URL (Dashboard → Developer):\n<code>{esc(C.BASE_URL)}/ipn/ccpayment</code>")


@router.message(Command("ccrescan"))
async def cmd_ccrescan(m: Message, command: CommandObject):
    """Admin: a customer paid on-chain but nothing arrived -> ask CCPayment to rescan the TxID."""
    if not is_admin(m.from_user.id) or not ccpay:
        return
    a = (command.args or "").split()
    if len(a) not in (3, 4):
        return await m.answer("Usage: <code>/ccrescan &lt;chain&gt; &lt;to_address&gt; &lt;txid&gt; [memo]</code>\nExample: <code>/ccrescan TRX TXyz... 9f3a...</code>")
    try:
        desc = await ccpay.rescan(a[0].upper(), a[1], a[2], a[3] if len(a) == 4 else "")
    except Exception as e:
        return await m.answer(f"Failed: <code>{esc(str(e)[:300])}</code>")
    await m.answer(f"{E('success')} {esc(desc or 'Rescan requested.')}")


# ───────────────────────── Binance Pay (user submits the Order ID, verified against your Binance Pay history) ─────────────────────────
class BpState(StatesGroup):
    waiting = State()


class BpAmtState(StatesGroup):
    waiting = State()


BP_TRIES: dict[int, list[float]] = defaultdict(list)  # uid -> recent attempt times (brute-force guard)
BP_LOCK = asyncio.Lock()  # verify + credit one Order ID at a time


def bp_enabled() -> bool:
    return bpay is not None and bool(C.BINANCE_PAY_ID)


def bp_same(a: str, b: str) -> bool:
    """Order IDs match exactly, or by their long digit string (the app and the API may show different prefixes)."""
    a, b = a.strip().upper(), b.strip().upper()
    if a == b:
        return True
    da, dx = re.sub(r"\D", "", a), re.sub(r"\D", "", b)
    return len(da) >= 12 and da == dx


BP_STAT: dict = {"err": "", "alert_ts": 0.0}


def bp_hint(err: str) -> str:
    e = err.lower()
    if "451" in e:
        return "Binance blocks this server's country. Redeploy the bot in a Singapore / Frankfurt region (or set BINANCE_API_BASE to a relay)."
    if "2015" in e or "invalid api-key" in e or "permissions" in e:
        return "API key / IP problem. In Binance → API Management: enable 'Enable Reading' and remove the IP restriction (Render IPs change)."
    if "1021" in e or "timestamp" in e:
        return "Server clock is off. Retry; if it persists contact the host."
    if "1022" in e or "signature" in e:
        return "Wrong BINANCE_API_SECRET."
    if "429" in e or "418" in e or "rate" in e:
        return "Binance rate limit. Wait a minute and retry."
    return "Check /bpdebug."


async def bp_alert(bot: Bot, e: Exception):
    """Tell the admins WHY Binance could not be checked (throttled to once per 10 minutes)."""
    BP_STAT["err"] = str(e)[:300]
    if time.time() - BP_STAT["alert_ts"] > 600:
        BP_STAT["alert_ts"] = time.time()
        with suppress(Exception):
            await notify_admins(bot, f"{E('warning')} <b>Binance Pay check failed</b>\n<code>{esc(BP_STAT['err'])}</code>\n{bp_hint(BP_STAT['err'])}")


UPI_PRESETS = (100, 250, 500, 1000, 2500, 5000)
BINANCE_PRESETS = (2, 5, 10, 20)


def deposit_amount_rows(amounts, prefix, symbol, minimum, maximum):
    rows = []
    for offset, style in ((0, "success"), (3, "primary")):
        row = [btn(f"{symbol}{amount:,}", f"{prefix}:{amount}", style, icon="none")
               for amount in amounts[offset:offset + 3] if minimum <= amount <= maximum]
        if row:
            rows.append(row)
    return rows


@router.callback_query(F.data == "bp")
async def cb_bp(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    await cb.answer()
    if not bp_enabled():
        return
    rows = deposit_amount_rows(BINANCE_PRESETS, "bpa", "+$", C.MIN_DEPOSIT_BINANCE, C.MAX_DEPOSIT_BINANCE)
    await ask(cb, state, BpAmtState.waiting,
              S.render("binance_amount", C.BOT_NAME, min=money(C.MIN_DEPOSIT_BINANCE), max=money(C.MAX_DEPOSIT_BINANCE)),
              "dep", markup=kb(*rows, [btn("Cancel", "dep", "danger")]))


@router.callback_query(F.data.startswith("bpa:"))
async def cb_bp_amount(cb: CallbackQuery, state: FSMContext):
    await cb.answer()
    amount = next((n for n in BINANCE_PRESETS if cb.data == f"bpa:{n}"), None)
    if not bp_enabled() or amount is None or not C.MIN_DEPOSIT_BINANCE <= amount <= C.MAX_DEPOSIT_BINANCE:
        return
    await _show_bp_payment(cb, state, Decimal(amount))


@router.message(BpAmtState.waiting)
async def msg_bp_amount(m: Message, state: FSMContext):
    try:
        base = Decimal((m.text or "").strip().replace(",", ".").lstrip("$").replace("USDT", "").strip())
    except Exception:
        base = None
    bad = f"Send a number from {money(C.MIN_DEPOSIT_BINANCE)} to {money(C.MAX_DEPOSIT_BINANCE)}."
    if base is None or not base.is_finite():
        return await retry_prompt(m, state, bad)
    base = base.quantize(SIX, rounding=ROUND_DOWN)
    if not (C.MIN_DEPOSIT_BINANCE <= base <= C.MAX_DEPOSIT_BINANCE):
        return await retry_prompt(m, state, bad)
    await _show_bp_payment(m, state, base)


async def _take_amount_prompt(event, state: FSMContext, waiting):
    """Only the current amount prompt can be consumed, once per selection."""
    async with locks[event.from_user.id]:
        if await state.get_state() != waiting.state:
            return None
        ref = (await state.get_data()).get("ref")
        if not ref:
            return None
        if isinstance(event, CallbackQuery) and tuple(ref[:2]) != (event.message.chat.id, event.message.message_id):
            return None
        await state.clear()
        return ref


async def _show_bp_payment(event, state: FSMContext, base: Decimal):
    uid = event.from_user.id
    ref = await _take_amount_prompt(event, state, BpAmtState.waiting)
    if not ref:
        return
    if isinstance(event, Message):
        with suppress(Exception):
            await event.delete()
    amt_s = money(base)
    text = S.render("binance_pay", C.BOT_NAME, payid=esc(C.BINANCE_PAY_ID), amount=amt_s)
    mk = kb([sb("binance_pay", "copy", copy=C.BINANCE_PAY_ID)],
            [sb("binance_pay", "submit", f"bpo:{amt_s}", "success")],
            [sb("binance_pay", "back", "dep")])
    await _out(event, ref, text, mk)
    track(uid, "deposit_started", amount=base, meta={"method": "binancepay"})
    spawn(offer.arm(uid))


@router.callback_query(F.data.startswith("bpo"))
async def cb_bp_order(cb: CallbackQuery, state: FSMContext):
    await cb.answer()
    if not bp_enabled():
        return
    expect = cb.data.split(":", 1)[1] if ":" in cb.data else ""
    await ask(cb, state, BpState.waiting,
              "Send your Binance Pay <b>Order ID</b>\n<i>Pay → History → open the payment → copy the Order ID</i>", "dep", expect=expect)


async def bp_redeem(bot: Bot, uid: int, raw: str, expect: Decimal | None = None) -> tuple[str, str]:
    """Returns (status, text): 'ok' | 'retry' (let the user type again) | 'stop'."""
    oid = re.sub(r"\s+", "", raw or "")
    if not re.fullmatch(r"[A-Za-z0-9_\-]{8,64}", oid):
        return "retry", "That doesn't look like an Order ID. Copy it from the payment details."
    now = time.time()
    tries = [t for t in BP_TRIES[uid] if now - t < 600]
    if len(tries) >= 6:
        BP_TRIES[uid] = tries
        return "stop", f"{E('warning')} <b>Too many attempts</b>\nPlease wait 10 minutes or contact support."
    tries.append(now)
    BP_TRIES[uid] = tries

    async with BP_LOCK:
        if await db.get_deposit_by_utr(oid):
            return "stop", f"{E('warning')} <b>This Order ID was already used.</b>"
        try:
            txs = await bpay.incoming(int((now - C.BINANCE_ORDER_LOOKBACK_MIN * 60) * 1000), C.BINANCE_PAY_ASSETS)
        except Exception as e:
            log.exception("binance order lookup failed")
            await bp_alert(bot, e)
            return "retry", "Couldn't check with Binance right now. Try again in a minute."
        t = next((x for x in txs if any(bp_same(i, oid) for i in x.get("ids") or [x["id"]])), None)
        if not t:
            # Not in the normal window: look further back so the user (and you) learn the real reason instead of a vague "not found".
            older = None
            with suppress(Exception):
                wide = await bpay.incoming(int((now - 7 * 86400) * 1000), C.BINANCE_PAY_ASSETS)
                older = next((x for x in wide if any(bp_same(i, oid) for i in x.get("ids") or [x["id"]])), None)
                if not older:
                    txs = wide
            if older:
                await notify_admins(bot, f"{E('warning')} <b>Binance Pay: payment older than {C.BINANCE_ORDER_LOOKBACK_MIN} min</b>\nUser <code>{uid}</code> sent Order ID <code>{esc(oid)}</code>.\n"
                                         f"Found: {older['amount'].normalize():f} {older['asset']} · Tx <code>{esc(older['id'])}</code>\nCredit manually if OK: /addbal {uid} amount")
                return "stop", (f"{E('warning')} <b>This payment is older than {C.BINANCE_ORDER_LOOKBACK_MIN} minutes</b>\n"
                                "We found it, but it needs a manual check. Support has been notified, please contact support with your Order ID.")
            seen = "\n".join(f"<code>{esc(x['id'])}</code> · {x['amount'].normalize():f} {x['asset']} · {x['kind']}" for x in txs[:5]) or "none"
            await notify_admins(bot, f"{E('warning')} <b>Binance Pay: Order ID not found</b>\nUser <code>{uid}</code> sent <code>{esc(oid)}</code>.\n"
                                     f"Incoming transfers Binance returned (latest 5):\n{seen}\nIf the user really paid: /addbal {uid} amount")
            return "retry", (f"Order ID not found. Make sure you sent <b>USDT</b> to Pay ID <code>{esc(C.BINANCE_PAY_ID)}</code> "
                             f"in the last {C.BINANCE_ORDER_LOOKBACK_MIN} min. Binance can take a minute to show it, so send the ID again shortly.")
        if await db.get_deposit_by_utr(t["id"]):
            return "stop", f"{E('warning')} <b>This Order ID was already used.</b>"
        amt = t["amount"].quantize(SIX, rounding=ROUND_DOWN)
        if not (C.MIN_DEPOSIT_BINANCE <= amt <= C.MAX_DEPOSIT_BINANCE):
            await notify_admins(bot, f"{E('warning')} <b>Binance Pay out of range</b>\nUser <code>{uid}</code> sent {amt.normalize():f} {t['asset']} "
                                     f"(allowed ${money(C.MIN_DEPOSIT_BINANCE)}–${money(C.MAX_DEPOSIT_BINANCE)}).\nTx <code>{esc(t['id'])}</code>\nCredit manually if OK: /addbal {uid} amount")
            return "stop", (f"{E('warning')} <b>Amount not accepted</b>\nYou sent {money(amt)} USDT. Allowed: {money(C.MIN_DEPOSIT_BINANCE)} to {money(C.MAX_DEPOSIT_BINANCE)} USDT.\n"
                            "Please contact support with your Order ID.")
        ref = f"DP{datetime.now(timezone.utc):%y%m%d}{uuid.uuid4().hex[:10].upper()}"
        try:
            await db.create_deposit({"payment_ref": ref, "tg_id": uid, "method": "binancepay", "status": "confirming", "amount": amt})
            await credit_deposit(bot, ref, {"utr": t["id"]})  # utr's unique index = one Binance payment can only ever credit once
        except Exception as e:
            with suppress(Exception):
                await db._req("PATCH", "/deposits", params={"payment_ref": f"eq.{ref}", "credited": "eq.false"}, body={"status": "failed"})
            if "23505" in str(e):
                return "stop", f"{E('warning')} <b>This Order ID was already used.</b>"
            log.exception("binance credit failed")
            return "retry", "Couldn't add the balance right now. Send the Order ID again in a minute."
    note = ""
    if expect is not None and abs(amt - expect) > Decimal("0.000001"):
        note = f"\n<i>You entered {money(expect)} USDT, but {money(amt)} USDT was received, so {money(amt)} USDT was added.</i>"
    return "ok", f"{E('money')} <b>Payment verified</b>\n{money(amt)} USDT added to your wallet.{note}"


@router.message(BpState.waiting)
async def msg_bp_order(m: Message, state: FSMContext):
    d = await state.get_data()
    try:
        expect = Decimal(str(d.get("expect") or "")) if d.get("expect") else None
    except Exception:
        expect = None
    status, text = await bp_redeem(m.bot, m.from_user.id, m.text or "", expect)
    if status == "retry":
        return await retry_prompt(m, state, text)
    await answer_in(m, state, text, kb(nav("wallet")))


@router.message(Command("bpdebug"))
async def cmd_bpdebug(m: Message):
    """Admin: what the bot can see in your Binance Pay history + status of waiting deposits."""
    if not is_admin(m.from_user.id):
        return
    if not bp_enabled():
        return await m.answer("Binance Pay is not configured (BINANCE_API_KEY / BINANCE_API_SECRET / BINANCE_PAY_ID).")
    try:
        raw = await bpay.history_all(int((time.time() - 7 * 86400) * 1000), max_pages=1)
        txs = await bpay.incoming(int((time.time() - 7 * 86400) * 1000), C.BINANCE_PAY_ASSETS)
    except Exception as e:
        return await m.answer(f"{E('warning')} <b>Binance request failed</b>\n<code>{esc(str(e)[:400])}</code>\n{bp_hint(str(e))}")
    lines = "\n".join(f"<code>{esc(' | '.join(x['ids']))}</code> · {x['amount'].normalize():f} {x['asset']} · {x['kind']} · "
                      f"{datetime.fromtimestamp(x['ts'] / 1000, timezone.utc):%d %b %H:%M} UTC" for x in txs[:10]) or "none"
    types = ", ".join(sorted({f"{r.get('orderType')}" for r in raw})) or "none"
    keys = ", ".join(sorted(raw[0].keys())) if raw else "n/a"
    await m.answer(f"<b>Binance Pay (last 7 days)</b>\nTransfers returned: <b>{len(raw)}</b> · incoming {', '.join(sorted(C.BINANCE_PAY_ASSETS))}: <b>{len(txs)}</b>\n"
                   f"Order types seen: {esc(types)}\nFields: <code>{esc(keys)}</code>\n\n"
                   f"<b>Latest incoming</b>\n{lines}\n\nCompare these IDs with the Order ID your customer copied."
                   + (f"\nLast failed check: <code>{esc(BP_STAT['err'])}</code>" if BP_STAT['err'] else ""))


@router.message(Command("bpmark"))
async def cmd_bpmark(m: Message, command: CommandObject):
    """Admin: after crediting a Binance Pay payment by hand (/addbal), mark its Order ID as used so it can't be submitted again."""
    if not is_admin(m.from_user.id):
        return
    a = (command.args or "").split()
    if len(a) != 3 or not a[1].isdigit():
        return await m.answer("Usage: <code>/bpmark &lt;order_id&gt; &lt;user_id&gt; &lt;amount&gt;</code>\nOnly records the Order ID as used. It does NOT change the balance.")
    try:
        amt = Decimal(a[2])
        txs = await bpay.incoming(int((time.time() - 7 * 86400) * 1000), C.BINANCE_PAY_ASSETS)
    except Exception as e:
        return await m.answer(f"Failed: <code>{esc(str(e)[:300])}</code>")
    t = next((x for x in txs if any(bp_same(i, a[0]) for i in x["ids"])), None)
    if not t:
        return await m.answer("That Order ID is not in the last 7 days of Binance Pay history. Check /bpdebug.")
    if await db.get_deposit_by_utr(t["id"]):
        return await m.answer("Already recorded as used.")
    ref = f"DP{datetime.now(timezone.utc):%y%m%d}{uuid.uuid4().hex[:10].upper()}"
    await db.create_deposit({"payment_ref": ref, "tg_id": int(a[1]), "method": "binancepay", "status": "finished", "amount": amt,
                             "credited": True, "credited_at": datetime.now(timezone.utc).isoformat(), "utr": t["id"]})
    await m.answer(f"{E('success')} Order ID marked as used ({amt.normalize():f} USDT for <code>{a[1]}</code>). It can no longer be credited again.")


# ───────────────────────── self-hosted UPI gateway ─────────────────────────
class UpiState(StatesGroup):
    waiting = State()


def upi_enabled() -> bool:
    return False  # manual UPI removed - Razorpay is the only UPI method


def make_plain_qr(data: str) -> BufferedInputFile:
    """Only the black-on-white QR (with a proper quiet zone). No card, no logos, no text."""
    return BufferedInputFile(payment_qr.telegram_png(payment_qr.png(data.encode())), filename="UPI-QR.png")


def inr_amount_view(title: str, pick: str, custom: str):
    opts = [a for a in (10, 50, 100, 250, 500, 1000) if C.MIN_DEPOSIT_INR <= a <= C.MAX_DEPOSIT_INR]
    rows = [[btn(f"₹{a}", f"{pick}:{a}") for a in opts[i : i + 3]] for i in range(0, len(opts), 3)]
    rows.append([btn("Custom amount", custom)])
    rows.append(nav("dep"))
    text = (
        f"<b>Add Funds · {title}</b>\n"
        "Select an amount, or choose a custom amount.\n\n"
        f"Minimum  ₹{C.MIN_DEPOSIT_INR:,.0f}\nMaximum  ₹{C.MAX_DEPOSIT_INR:,.0f}\n"
        f"Exchange rate  1 USDT = ₹{RATE['inr'].normalize():f}"
    )
    return text, kb(*rows)


@router.callback_query(F.data == "upi")
async def cb_upi(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    await cb.answer()
    if not upi_enabled():
        return
    t, k = inr_amount_view("UPI", "ua", "uac")
    await show(cb, t, k)


@router.callback_query(F.data == "uac")
async def cb_upi_custom(cb: CallbackQuery, state: FSMContext):
    await cb.answer()
    await ask(cb, state, UpiState.waiting, S.render("custom_amount", C.BOT_NAME, min=f"{C.MIN_DEPOSIT_INR:,.0f}", max=f"{C.MAX_DEPOSIT_INR:,.0f}", rate=f"{RATE['inr'].normalize():f}"), "dep")


async def _inr_typed(m: Message, state: FSMContext):
    t = (m.text or "").strip().lstrip("₹").strip()
    if not t.isdigit() or not (C.MIN_DEPOSIT_INR <= int(t) <= C.MAX_DEPOSIT_INR):
        await retry_prompt(m, state, f"Send a whole number from {C.MIN_DEPOSIT_INR:,.0f} to {C.MAX_DEPOSIT_INR:,.0f}.")
        return None
    d = await state.get_data()
    await state.clear()
    with suppress(Exception):
        await m.delete()
    if d.get("ref"):  # the amount prompt is replaced by the QR card
        with suppress(Exception):
            await m.bot.delete_message(d["ref"][0], d["ref"][1])
    return Decimal(t)


@router.message(UpiState.waiting)
async def msg_upi_amount(m: Message, state: FSMContext):
    amt = await _inr_typed(m, state)
    if amt is not None:
        await start_upi(m, m.from_user.id, amt)


@router.callback_query(F.data.startswith("ua:"))
async def cb_upi_amount(cb: CallbackQuery):
    await cb.answer()
    amt = Decimal(cb.data[3:])
    if upi_enabled() and C.MIN_DEPOSIT_INR <= amt <= C.MAX_DEPOSIT_INR:
        await start_upi(cb, cb.from_user.id, amt)


async def start_upi(ev, uid: int, base: Decimal):
    await db.expire_upi()
    ref = f"DP{datetime.now(timezone.utc):%y%m%d}{uuid.uuid4().hex[:10].upper()}"
    expires = datetime.now(timezone.utc).timestamp() + C.UPI_EXPIRY_MIN * 60
    amount_inr = None
    for _ in range(40):  # find a free exact amount (₹base.00 – ₹base.99)
        cand = base + Decimal(random.randint(0, 99)) / 100
        try:
            await db.create_deposit(
                {
                    "payment_ref": ref, "tg_id": uid, "method": "upi", "status": "waiting",
                    "inr_amount": cand, "amount": (cand / RATE["inr"]).quantize(SIX),
                    "expires_at": datetime.fromtimestamp(expires, timezone.utc).isoformat(),
                }
            )
            amount_inr = cand
            break
        except DBError as e:
            if "23505" not in str(e):
                raise
    if amount_inr is None:
        await show(ev, f"{E('warning')} <b>Too many pending payments</b>\nPlease try again in a few minutes.", kb(nav("dep")))
        return
    usd = (amount_inr / RATE["inr"]).quantize(Decimal("0.0001"))
    link = f"upi://pay?pa={C.UPI_ID}&pn={C.UPI_PAYEE_NAME.replace(' ', '%20')}&am={amount_inr}&cu=INR&tn={ref}"
    caption = (
        f"<b>Pay exactly ₹{inr(amount_inr)}</b> · {C.UPI_EXPIRY_MIN} min\n"
        f"Wallet credit: {money(usd)} USDT\n"
        f"Ref: <code>{ref}</code>"
    )
    mk = kb([btn("Check payment", f"dc:{ref}", "primary")], [btn("Cancel", f"dx:{ref}", "danger"), btn("Home", "home", icon="home")])
    if isinstance(ev, CallbackQuery):
        await show(ev, caption, mk, make_plain_qr(link))
    else:
        await ev.answer_photo(make_plain_qr(link), caption=caption, reply_markup=mk)
    spawn(offer.arm(uid))  # abandoned-deposit offer timer


@router.callback_query(F.data.startswith("dx:"))
async def cb_dep_cancel(cb: CallbackQuery):
    d = await db.get_deposit(cb.data[3:])
    if not d or d["tg_id"] != cb.from_user.id:
        return await cb.answer("Not found", show_alert=True)
    if d["credited"]:
        return await cb.answer("Already completed.", show_alert=True)
    if d.get("method") == "razorpay" and rzp:
        try:
            if await rzp_verify(cb.bot, d["payment_ref"], d):
                return await cb.answer("Payment received. Balance added.", show_alert=True)
            if d.get("invoice_id"):
                await rzp.close_qr(d["invoice_id"])
                if await rzp_verify(cb.bot, d["payment_ref"]):
                    return await cb.answer("Payment received. Balance added.", show_alert=True)
        except Exception:
            return await cb.answer("Could not confirm cancellation. Check payment status before retrying.", show_alert=True)
    await db.cancel_deposit(d["payment_ref"])
    await cb.answer("Cancelled")
    await show(cb, S.render("payment_cancelled", C.BOT_NAME), kb([sb("payment_cancelled", "add", "dep", "primary")], nav()))


async def upi_webhook(request: web.Request):
    """Called by YOUR trusted credit-confirmation source (bank API / virtual-account notifier).
    Body JSON: {"amount": "250.37", "utr": "412345678901", "note": "optional"}
    Header:    X-Signature = HMAC-SHA256(raw_body, UPI_WEBHOOK_SECRET) as hex"""
    bot: Bot = request.app["bot"]
    raw = await request.read()
    sig = request.headers.get("X-Signature", "").strip().lower()
    good = hmac.new(C.UPI_WEBHOOK_SECRET.encode(), raw, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(good, sig):
        log.warning("UPI webhook bad signature")
        return web.Response(status=401, text="bad signature")
    try:
        p = json.loads(raw)
        amt = Decimal(str(p["amount"])).quantize(Decimal("0.01"))
        utr = str(p["utr"]).strip()
        assert utr
    except Exception:
        return web.Response(status=400, text="bad payload")

    d = None
    m = re.search(r"DP\d{6}[A-F0-9]{10}", str(p.get("note", "")))
    if m:
        cand = await db.get_deposit(m.group(0))
        if cand and cand["method"] == "upi" and not cand["credited"] and Decimal(str(cand["inr_amount"])) == amt:
            d = cand
    if d is None:
        rows = await db.find_upi(amt)
        d = rows[0] if rows else None

    def late(dep) -> bool:
        exp = datetime.fromisoformat(str(dep["expires_at"]).replace("Z", "+00:00"))
        return (datetime.now(timezone.utc) - exp).total_seconds() > 600  # 10 min grace

    if d is None or late(d):
        await notify_admins(bot, f"<b>Unmatched UPI credit</b>\n₹{inr(amt)} • UTR <code>{esc(utr)}</code>\nKoi pending deposit match nahi hua. Agar user ne pay kiya hai: /addbal id amount")
        return web.Response(text="unmatched")
    try:
        await credit_deposit(bot, d["payment_ref"], {"utr": utr})
    except DBError as e:
        if "23505" in str(e):
            return web.Response(text="duplicate utr")
        log.exception("upi credit failed")
        return web.Response(status=500, text="retry")
    except Exception:
        log.exception("upi credit failed")
        return web.Response(status=500, text="retry")
    return web.Response(text="ok")


@router.message(Command("confirmupi"))
async def cmd_confirmupi(m: Message, command: CommandObject):
    """Manual fallback: /confirmupi <deposit_ref> <utr>"""
    if not is_admin(m.from_user.id):
        return
    parts = (command.args or "").split()
    if len(parts) != 2:
        return await m.answer("Usage: /confirmupi &lt;deposit_ref&gt; &lt;utr&gt;")
    d = await db.get_deposit(parts[0])
    if not d or d["method"] != "upi" or d["credited"]:
        return await m.answer("Not found or already credited.")
    try:
        await credit_deposit(m.bot, parts[0], {"utr": parts[1]})
        await m.answer("Credited.")
    except Exception as e:
        await m.answer(f"Failed: {esc(e)}")


@router.message(Command("setrate"))
async def cmd_setrate(m: Message, command: CommandObject):
    if not is_admin(m.from_user.id):
        return
    try:
        r = Decimal((command.args or "").strip())
        assert r > 0
    except Exception:
        return await m.answer(f"Usage: /setrate &lt;inr_per_usd&gt;\nCurrent: ₹{RATE['inr'].normalize():f}")
    await db.set_setting("inr_per_usd", r)
    RATE["inr"] = r
    await m.answer(f"Rate set: ₹{r.normalize():f} = $1")


# ───────────────────────── Razorpay UPI QR (auto-verified) ─────────────────────────
class RzState(StatesGroup):
    waiting = State()


def rzp_enabled() -> bool:
    return rzp is not None


async def rzp_verify(bot: Bot, ref: str, d: dict | None = None) -> bool:
    """Ask Razorpay directly whether this QR got a captured payment of the exact amount. Credits once."""
    d = d or await db.get_deposit(ref)
    if not d or d.get("method") != "razorpay":
        return False
    if d["credited"]:
        return True
    if not d.get("invoice_id"):
        return False
    paise = int((Decimal(str(d["inr_amount"])) * 100).to_integral_value())
    for pay in await rzp.qr_payments(d["invoice_id"]):
        if pay.get("status") == "captured" and int(pay.get("amount", 0)) == paise:
            await credit_deposit(bot, ref, {"utr": pay["id"]})
            return True
    return False


async def reconcile_store(bot):
    """Recover lost workers without guessing whether an interrupted purchase succeeded."""
    cursor = ""
    while True:
        try:
            cutoff = datetime.now(timezone.utc) - timedelta(minutes=15)
            rows = await db._req("PATCH", "/orders", params={
                "or": "(order_id.like.CH*,order_id.like.AP*)", "status": "eq.pending",
                "created_at": "lt." + cutoff.isoformat(), "select": "order_id"},
                body={"status": "review", "error": "Checkout interrupted"},
                prefer="return=representation")
            if rows:
                await notify_admins(bot, f"{len(rows)} interrupted orders moved to Review. Verify supplier first.")
        except Exception:
            log.exception("Order recovery failed")
        if rzp:
            try:
                since = datetime.now(timezone.utc) - timedelta(hours=24)
                rows = await db._req("GET", "/deposits", params={
                    "method": "eq.razorpay", "credited": "eq.false", "invoice_id": "not.is.null",
                    "status": "in.(waiting,expired,cancelled)", "created_at": "gte." + since.isoformat(),
                    **({"payment_ref": "gt." + cursor} if cursor else {}),
                    "order": "payment_ref", "limit": 30,
                    "select": "payment_ref,invoice_id,inr_amount,method,credited"})
                for d in rows:
                    cursor = d["payment_ref"]
                    try:
                        await rzp_verify(bot, cursor, d)
                    except Exception:
                        log.warning("Payment recheck failed for %s", cursor)
                    await asyncio.sleep(0.25)
                if len(rows) < 30:
                    cursor = ""
                await db.expire_upi()
            except Exception:
                log.exception("QR recovery failed")
        await asyncio.sleep(120)


async def rzp_watch(bot: Bot, ref: str, chat_id: int, msg_id: int, until: float):
    """Polls Razorpay every few seconds while the QR is live → instant auto-credit, no webhook needed."""
    paid = False
    while time.time() < until + 90:
        await asyncio.sleep(4)
        try:
            d = await db.get_deposit(ref)
            if not d or d["status"] == "cancelled":
                return
            if await rzp_verify(bot, ref, d):
                paid = True
                break
        except Exception:
            log.warning("rzp watch hiccup for %s", ref, exc_info=True)
    with suppress(Exception):
        await bot.delete_message(chat_id, msg_id)
    if not paid:
        with suppress(Exception):
            await db.expire_upi()
        with suppress(Exception):
            await bot.send_message(
                chat_id,
                S.render("qr_expired", C.BOT_NAME),
                reply_markup=kb([sb("qr_expired", "add", "dep", "primary")], nav()),
            )


@router.callback_query(F.data == "rz")
async def cb_rz(cb: CallbackQuery, state: FSMContext, dbuser: dict):
    await state.clear()
    await cb.answer()
    if not rzp_enabled():
        return
    rows = []
    info = await pending_info(dbuser)
    if info and info["short"] > 0:
        exact = exact_topup_inr(info["short"])
        rows.append([btn(f"₹{exact:,.0f} · complete pending order", f"rza:{exact}", "success", icon="none")])
    rows.extend(deposit_amount_rows(UPI_PRESETS, "rzq", "₹", C.MIN_DEPOSIT_INR, C.MAX_DEPOSIT_INR))
    rows.append([btn("Custom amount", "rzc", icon="none")])
    rows.append(nav("dep"))
    await ask(cb, state, RzState.waiting,
              f"{E('pay')} <b>Add funds · UPI</b>\n\nChoose an amount or type it in INR. Your wallet is credited automatically "
              f"after payment (1 USDT = ₹{RATE['inr'].normalize():f}).", "dep", markup=kb(*rows))


@router.callback_query(F.data == "rzc")
async def cb_rz_custom(cb: CallbackQuery, state: FSMContext):
    await cb.answer()
    await ask(cb, state, RzState.waiting, S.render("custom_amount", C.BOT_NAME, min=f"{C.MIN_DEPOSIT_INR:,.0f}", max=f"{C.MAX_DEPOSIT_INR:,.0f}", rate=f"{RATE['inr'].normalize():f}"), "dep")


@router.message(RzState.waiting)
async def msg_rz_amount(m: Message, state: FSMContext):
    amt = await _inr_typed(m, state)
    if amt is not None:
        await start_rzp(m, m.from_user.id, amt)


@router.callback_query(F.data.startswith(("rza:", "rzq:")))
async def cb_rz_amount(cb: CallbackQuery, state: FSMContext):
    await cb.answer()
    try:
        amt = Decimal(cb.data[4:])
    except ArithmeticError:
        return
    if not rzp_enabled() or not amt.is_finite() or not C.MIN_DEPOSIT_INR <= amt <= C.MAX_DEPOSIT_INR:
        return
    if cb.data.startswith("rzq:"):
        if amt not in UPI_PRESETS or not await _take_amount_prompt(cb, state, RzState.waiting):
            return
    elif await state.get_state() == RzState.waiting.state:
        # The pending-order shortcut is also available outside the amount prompt.
        await state.clear()
    await start_rzp(cb, cb.from_user.id, amt)


async def start_rzp(ev, uid: int, inr_amt: Decimal):
    loader = None
    load_txt = S.render("upi_loading", C.BOT_NAME)
    if isinstance(ev, CallbackQuery):
        await show(ev, load_txt, None, KEEP)
    else:
        loader = await ev.answer(load_txt)
    await db.expire_upi()
    ref = f"DP{datetime.now(timezone.utc):%y%m%d}{uuid.uuid4().hex[:10].upper()}"
    usd = (inr_amt / RATE["inr"]).quantize(SIX)
    expires = time.time() + C.RAZORPAY_EXPIRY_MIN * 60
    track(uid, "deposit_started", amount=usd, meta={"method": "razorpay", "ref": ref, "inr": str(inr_amt)})
    await db.create_deposit(
        {
            "payment_ref": ref, "tg_id": uid, "method": "razorpay", "status": "creating",
            "inr_amount": inr_amt, "amount": usd,
            "expires_at": datetime.fromtimestamp(expires, timezone.utc).isoformat(),
        }
    )
    try:
        qr = await rzp.create_qr(inr_amt, ref, C.BOT_NAME, f"Wallet top-up {uid}", expires, {"tg_id": str(uid)})
    except Exception:
        log.exception("razorpay QR failed")
        await db.update_deposit(ref, {"status": "failed"})
        if loader:
            with suppress(Exception):
                await loader.delete()
        await show(ev, S.render("upi_error", C.BOT_NAME), kb(nav("dep")))
        return
    try:
        raw = await payment_qr.razorpay_png(qr, inr_amt)
        photo = BufferedInputFile(payment_qr.telegram_png(raw), filename="UPI-QR.png")
        await db.update_deposit(ref, {"status": "waiting", "invoice_id": qr["id"], "invoice_url": payment_qr.image_uri(raw)})
    except Exception:
        log.exception("could not build QR card")
        with suppress(Exception):
            await rzp.close_qr(qr["id"])
        await db.update_deposit(ref, {"status": "failed"})
        if loader:
            with suppress(Exception):
                await loader.delete()
        await show(ev, S.render("upi_error", C.BOT_NAME), kb(nav("dep")))
        return

    caption = S.render("upi_qr", C.BOT_NAME, amount=inr(inr_amt), credit=money(usd), minutes=C.RAZORPAY_EXPIRY_MIN, ref=ref)
    mk = kb([sb("upi_qr", "check", f"rv:{ref}", "primary")], [sb("upi_qr", "cancel", f"dx:{ref}", "danger"), sb("upi_qr", "home", "home")])
    if isinstance(ev, CallbackQuery):
        with suppress(Exception):
            await ev.message.delete()
        chat = ev.message
    else:
        chat = ev
    sent = await chat.answer_photo(photo, caption=caption, reply_markup=mk)
    if loader:
        with suppress(Exception):
            await loader.delete()
    task = asyncio.create_task(rzp_watch(ev.bot, ref, sent.chat.id, sent.message_id, expires))
    BG.add(task)
    task.add_done_callback(BG.discard)
    spawn(offer.arm(uid))  # abandoned-deposit offer timer


@router.callback_query(F.data.startswith("rv:"))
async def cb_rz_check(cb: CallbackQuery):
    d = await db.get_deposit(cb.data[3:])
    if not d or d["tg_id"] != cb.from_user.id:
        return await cb.answer("Not found", show_alert=True)
    if d["credited"]:
        return await cb.answer("Payment received. Balance already added.", show_alert=True)
    if d["status"] in ("cancelled", "expired", "failed"):
        return await cb.answer("This QR is no longer active. Create a new one.", show_alert=True)
    try:
        ok = await rzp_verify(cb.bot, d["payment_ref"], d)
    except Exception:
        log.exception("manual verify failed")
        return await cb.answer("Couldn't check right now. Try again in a few seconds.", show_alert=True)
    if ok:
        await cb.answer("Payment received")
        with suppress(Exception):
            await cb.message.delete()
    else:
        await cb.answer("Not received yet. It is detected automatically, usually within seconds.", show_alert=True)


async def rzp_webhook(request: web.Request):
    """Razorpay → qr_code.credited. We never trust the payload amount: it only triggers a server-side re-check via the API."""
    bot: Bot = request.app["bot"]
    raw = await request.read()
    if not verify_webhook(raw, request.headers.get("X-Razorpay-Signature", ""), C.RAZORPAY_WEBHOOK_SECRET):
        log.warning("Razorpay webhook bad signature")
        return web.Response(status=401, text="bad signature")
    try:
        p = json.loads(raw)
        if p.get("event") != "qr_code.credited":
            return web.Response(text="ignored")
        qr_id = p["payload"]["qr_code"]["entity"]["id"]
    except Exception:
        return web.Response(status=400, text="bad payload")
    d = await db.get_deposit_by_invoice(qr_id)
    if not d:
        return web.Response(text="unknown qr")
    try:
        ok = await rzp_verify(bot, d["payment_ref"], d)
        if not ok:
            await asyncio.sleep(2)
            ok = await rzp_verify(bot, d["payment_ref"])
    except Exception:
        log.exception("rzp webhook processing failed")
        return web.Response(status=500, text="retry")
    if not ok:
        return web.Response(status=500, text="retry")  # Razorpay will retry
    return web.Response(text="ok")


# ───────────────────────── 16. admin panel ─────────────────────────
ADMIN_HELP = (
    "<b>Commands</b>\n"
    "/stock · Manage products and direct delivery\n"
    "/addbal &lt;id&gt; &lt;amount&gt; · /deduct &lt;id&gt; &lt;amount&gt;\n"
    "/user &lt;id&gt; · /ban &lt;id&gt; · /unban &lt;id&gt;\n"
    "/setmarkup &lt;product_key&gt; &lt;percent&gt; · /delmarkup &lt;key&gt; · /markups\n"
    "/sethowto &lt;product_key&gt; &lt;text&gt; · /delhowto &lt;key&gt; · /howtos (guide available via Details after purchase)\n"
    "/bonus (deposit bonus panel with buttons)\n/setrate &lt;inr_per_usd&gt; · /confirmupi &lt;ref&gt; &lt;utr&gt; · /ccdebug (CCPayment status) · /ccrescan (lost crypto deposit) · /bpdebug (Binance Pay history) · /forcejoin (channels: /fjadd /fjname /fjdel) · /bpmark &lt;order_id&gt; &lt;user_id&gt; &lt;amt&gt; (mark manually credited)\n"
    "/apiban &lt;id&gt; · /apiunban &lt;id&gt; · /apirevoke &lt;id&gt; · /apistats (reseller API)\n"
    "/broadcast &lt;html text&gt; · /broadcast segment:&lt;key&gt; &lt;text&gt;\n"
    "/sources (traffic source report: users, depositors, buyers, revenue)\n\n"
    "<b>Emoji</b> (slots: " + ", ".join(T.SLOTS) + ")\n"
    "/emojipack &lt;link&gt; [apply|replace] · /emojitheme · /emojiauto &lt;links…&gt;\n"
    "/emojiadd &lt;premium emoji…&gt; · /emojilist · /emojidel &lt;slot|emoji&gt;\n"
    "/emojioff · /emojion · /emojireset\n\n"
    "<b>Logos</b>\n"
    "/brand &lt;word&gt; &lt;logo&gt; … · /brandall · /brandpack &lt;link&gt; [word word:N …]\n"
    "/brands · /branddel &lt;word&gt; · /rawproduct"
)


class AdmState(StatesGroup):
    find = State()
    amount = State()
    bcast = State()
    rate = State()
    catname = State()
    howto = State()


class LogoState(StatesGroup):
    photo = State()
    emoji = State()  # armed while a product's logo screen is open: a premium emoji (or photo) sent in chat becomes the logo


async def _guard(cb: CallbackQuery) -> bool:
    if not is_admin(cb.from_user.id):
        await cb.answer("Not allowed", show_alert=True)
        return False
    return True


async def admin_view():
    try:
        st = await db.stats()
        profit = Decimal(str(st["revenue"])) - Decimal(str(st["cost"]))
        rev = int(st["review"])
        line = (f"Users  <b>{st['users']}</b>\nOrders  <b>{st['orders']}</b>  ·  Under review  <b>{rev}</b>\n"
                f"Revenue  <b>{rs(st['revenue'])}</b>\nProfit  <b>{rs(profit)}</b>")
    except Exception:
        line, rev = "Stats unavailable", 0
    flags = ("\n<i>Maintenance mode is ON</i>" if C.MAINTENANCE else "")
    n = lambda t, c, st=None, **kw: btn(t, c, st, icon="none", **kw)  # admin menu: clean text buttons, no icon noise
    rows = [
        [n("Dashboard", "adm_stats", "primary"), n("Users", "adm_users:0")],
        [n("Find user", "adm_find"), n(f"Review queue · {rev}" if rev else "Review queue", "adm_rev", "danger" if rev else None)],
        [n("Customize bot", "adm_cz", "primary"), n("Settings", "adm_set")],
        [n("Promo codes", "adm_pr"), n("Broadcast", "adm_bc")],
        [n("Exchange rate", "adm_rate"), n("Emoji theme", "adm_theme")],
        [n("Group feed", "adm_feed"), n("Deposit offer", "adm_offer")],
        [n(f"Referral bonus · {credit_usdt(C.INVITE_REWARD)}", "refadm:home", "primary")],
        [n("Deposit bonus", "adm_bonus"), n(f"Force join: {'On' if C.FORCE_JOIN else 'Off'}", "adm_fj", "success" if C.FORCE_JOIN else None)],
        [n("Logos", "adm_logos"), n("Categories", "adm_cats")],
        [n("My products · Stock", "inv:list:0", "primary")],
        [n("Supplier", "adm_api"), n("Refresh catalog", "adm_cache")],
        [n("How-to guides", "adm_ht:0"), n(f"Animated emoji: {'On' if CE['on'] else 'Off'}", "adm_ce")],
    ]
    if C.ADMIN_WEB_PASSWORD and C.BASE_URL:
        rows.append([n("Web admin panel", None, "primary", url=C.BASE_URL + C.ADMIN_WEB_PATH), n("Commands", "adm_help")])
    else:
        rows.append([n("Commands", "adm_help")])
    rows.append(nav())
    return f"{E('admin')} <b>Admin panel</b>\n{esc(C.BOT_NAME)}\n\n<blockquote>{line}</blockquote>{flags}", kb(*rows)


@router.callback_query(F.data == "adm")
async def cb_adm(cb: CallbackQuery, state: FSMContext):
    if not await _guard(cb):
        return
    await state.clear()
    await cb.answer()
    t, k = await admin_view()
    await show(cb, t, k)


@router.callback_query(F.data == "adm_stats")
async def cb_adm_stats(cb: CallbackQuery):
    if not await _guard(cb):
        return
    await cb.answer()
    s_ = await db.stats()
    profit = Decimal(str(s_["revenue"])) - Decimal(str(s_["cost"]))
    text = (
        f"{E('orders')} <b>Dashboard</b>\n\n"
        f"<blockquote>Users  <b>{s_['users']}</b>\n"
        f"Orders  <b>{s_['orders']}</b>  ·  Under review  <b>{s_['review']}</b></blockquote>\n"
        f"<blockquote>Revenue  <b>${money(s_['revenue'])}</b>\n"
        f"Profit  <b>${money(profit)}</b>\n"
        f"Supplier cost  ${money(s_['cost'])}\n"
        f"Referral bonus per invite  {credit_usdt(C.INVITE_REWARD)}</blockquote>\n"
        f"<blockquote>Wallet balances  ${money(s_['balances'])}\n"
        f"Total deposits  ${money(s_['deposits'])}</blockquote>"
    )
    await show(cb, text, kb([btn("Refresh", "adm_stats", "primary", icon="none")], nav("adm")))


@router.callback_query(F.data == "adm_api")
async def cb_adm_api(cb: CallbackQuery):
    if not await _guard(cb):
        return
    try:
        if not C.CUPPON_API_KEY:
            return await cb.answer("Supplier disabled. My products are managed separately.", show_alert=True)
        bal = await api.balance()
        await cb.answer()
        await show(cb, f"{E('pay')} <b>Supplier</b>\n<blockquote>Balance  <b>${money(bal)}</b> USDT</blockquote>", kb([btn("Refresh", "adm_api", "primary", icon="none")], nav("adm")))
    except Exception as e:
        await cb.answer(f"API error: {e}", show_alert=True)


@router.callback_query(F.data == "adm_cache")
async def cb_adm_cache(cb: CallbackQuery):
    if not await _guard(cb):
        return
    n = len(await get_products(force=True))
    await cb.answer(f"Catalog refreshed ({n} products)", show_alert=True)


@router.callback_query(F.data == "adm_help")
async def cb_adm_help(cb: CallbackQuery):
    if not await _guard(cb):
        return
    await cb.answer()
    await show(cb, ADMIN_HELP, kb(nav("adm")))


@router.callback_query(F.data == "adm_ce")
async def cb_adm_ce(cb: CallbackQuery):
    if not await _guard(cb):
        return
    CE["on"] = not CE["on"]
    if CE["on"]:
        CE["fail"] = 0
    await save_emoji()
    await cb.answer("Animated emoji " + ("on" if CE["on"] else "off"))
    t, k = await admin_view()
    await show(cb, t, k)


# ── users
@router.callback_query(F.data.startswith("adm_users:"))
async def cb_adm_users(cb: CallbackQuery):
    if not await _guard(cb):
        return
    await cb.answer()
    page = int(cb.data.split(":")[1])
    rows_ = await db.recent_users(PAGE + 1, page * PAGE)
    more = len(rows_) > PAGE
    rows_ = rows_[:PAGE]
    rows = [
        [btn(f"{'Banned · ' if u['is_banned'] else ''}{short(u['first_name'] or u['username'] or u['tg_id'], 20)} · ${money(u['balance'])}", f"au:{u['tg_id']}")]
        for u in rows_
    ]
    pr = []
    if page > 0:
        pr.append(btn("‹ Prev", f"adm_users:{page-1}"))
    if more:
        pr.append(btn("Next ›", f"adm_users:{page+1}"))
    if pr:
        rows.append(pr)
    rows.append(nav("adm"))
    await show(cb, f"<b>Users</b>\nNewest first · page {page+1}", kb(*rows))


def user_card(u: dict):
    text = (
        f"{E('refer')} <b>{esc(u['first_name'] or '-')}</b>" + (f"  @{esc(u['username'])}" if u.get("username") else "") + "\n\n"
        f"<blockquote>User ID  <code>{u['tg_id']}</code>\n"
        f"Joined  {str(u['created_at'])[:10]}\n"
        f"Status  <b>{'Banned' if u['is_banned'] else 'Active'}</b></blockquote>\n"
        f"<blockquote>Balance  <b>${money(u['balance'])}</b>\n"
        f"Total spent  ${money(u['total_spent'])}\n"
        f"Referral credit  {credit_usdt(u.get('bonus_credit', 0))}</blockquote>"
    )
    i = u["tg_id"]
    k = kb(
        [btn("Add balance", f"aua:{i}", "primary", icon="none"), btn("Deduct", f"aud:{i}", icon="none")],
        [btn("Unban", f"aub:{i}", "primary", icon="none") if u["is_banned"] else btn("Ban", f"aub:{i}", "danger", icon="none"), btn("Orders", f"auo:{i}", icon="none")],
        nav("adm_users:0"),
    )
    return text, k


@router.callback_query(F.data.startswith("au:"))
async def cb_au(cb: CallbackQuery, state: FSMContext):
    if not await _guard(cb):
        return
    await state.clear()
    await cb.answer()
    u = await db.get_user(int(cb.data.split(":")[1]))
    if not u:
        return await show(cb, "User not found.", kb(nav("adm")))
    t, k = user_card(u)
    await show(cb, t, k)


@router.callback_query(F.data.startswith("aub:"))
async def cb_aub(cb: CallbackQuery):
    if not await _guard(cb):
        return
    uid = int(cb.data.split(":")[1])
    u = await db.get_user(uid)
    if not u:
        return await cb.answer("User not found", show_alert=True)
    await db.update_user(uid, {"is_banned": not u["is_banned"]})
    await cb.answer("Banned" if not u["is_banned"] else "Unbanned")
    u = await db.get_user(uid)
    t, k = user_card(u)
    await show(cb, t, k)


@router.callback_query(F.data.startswith("auo:"))
async def cb_auo(cb: CallbackQuery):
    if not await _guard(cb):
        return
    await cb.answer()
    uid = int(cb.data.split(":")[1])
    rows_ = await db.list_orders(uid, 10, 0)
    body = "\n".join(
        f"{E(STATUS_SLOT.get(r['status'], 'orders'))} {esc(short(r['product_name'], 24))} × {r['quantity']} · ${money(r['charged'] or r['held'] or 0)} · <code>{r['order_id'][-6:]}</code>"
        for r in rows_
    ) or "No orders."
    await show(cb, f"<b>Orders</b>  <code>{uid}</code>\n{body}", kb(nav(f"au:{uid}")))


@router.callback_query(F.data.startswith("aua:") | F.data.startswith("aud:"))
async def cb_au_amount(cb: CallbackQuery, state: FSMContext):
    if not await _guard(cb):
        return
    await cb.answer()
    kind, uid = cb.data.split(":")
    await ask(cb, state, AdmState.amount, f"{'Add to' if kind == 'aua' else 'Deduct from'} <code>{uid}</code>\nSend the amount in USD.", f"au:{uid}",
              uid=int(uid), sign=1 if kind == "aua" else -1)


def _parse_amount(s: str) -> Decimal | None:
    try:
        d = Decimal(s)
        return d if d > 0 else None
    except Exception:
        return None


@router.message(AdmState.amount)
async def msg_au_amount(m: Message, state: FSMContext):
    if not is_admin(m.from_user.id):
        return
    amt = _parse_amount((m.text or "").strip())
    if amt is None:
        return await retry_prompt(m, state, "Valid positive number bhejo")
    data = await state.get_data()
    uid, sign = data["uid"], data["sign"]
    try:
        nb = await db.adjust_balance(uid, amt * sign)
    except DBError as e:
        return await answer_in(m, state, f"{E('warning')} {esc(e)}", kb(nav(f"au:{uid}")))
    spawn(db.audit(f"bot:{m.from_user.id}", "balance_add" if sign > 0 else "balance_deduct", uid, f"${money(amt)}"))
    if sign > 0:
        with suppress(Exception):
            await m.bot.send_message(uid, S.render("wallet_credited", C.BOT_NAME, added=both(amt), balance=both(nb, up=False)), reply_markup=kb([sb("wallet_credited", "shop", "shop", "primary")]))
    u = await db.get_user(uid)
    t, k = user_card(u)
    await answer_in(m, state, f"{E('success')} {'+' if sign > 0 else '−'}${money(amt)}\n{t}", k)


@router.callback_query(F.data == "adm_find")
async def cb_adm_find(cb: CallbackQuery, state: FSMContext):
    if not await _guard(cb):
        return
    await cb.answer()
    await ask(cb, state, AdmState.find, "Find user\nID ya @username bhejo", "adm")


@router.message(AdmState.find)
async def msg_adm_find(m: Message, state: FSMContext):
    if not is_admin(m.from_user.id):
        return
    u = await db.find_user(m.text or "")
    if not u:
        return await retry_prompt(m, state, "Not found. Dusra ID / @username try karo")
    t, k = user_card(u)
    await answer_in(m, state, t, k)


# ── review queue
@router.callback_query(F.data == "adm_rev")
@router.callback_query(F.data.startswith("adm_rev:"))
async def cb_adm_rev(cb: CallbackQuery):
    if not await _guard(cb):
        return
    await cb.answer()
    page = int(cb.data.partition(":")[2] or 0)
    rows_ = await db.orders_by_status("review", PAGE+1, page*PAGE)
    rows = [[btn(f"{r['order_id']} · {short(r['product_name'], 14)} · ${money(r['held'] or 0)}",
                 f"au:{r['tg_id']}", icon="warning")] for r in rows_[:PAGE]]
    links = []
    if page:
        links.append(btn("Previous", f"adm_rev:{page-1}"))
    links.append(btn("Refresh", f"adm_rev:{page}"))
    if len(rows_) > PAGE:
        links.append(btn("Next", f"adm_rev:{page+1}"))
    title = "Tap an order to open its user." if rows else "No more orders on this page."
    await show(cb, f"<b>Review queue · Page {page+1}</b>\n{title}", kb(*rows, links, nav("adm")))


# ── broadcast (segment picker + preview)
@router.callback_query(F.data == "adm_bc")
async def cb_adm_bc(cb: CallbackQuery, state: FSMContext):
    if not await _guard(cb):
        return
    await cb.answer()
    try:
        counts = await db.segment_counts()
    except Exception:
        counts = {}
    rows = [[btn(f"{label} · {counts.get(key, '?')}", f"adm_bc_seg:{key}",
                 "primary" if key == "all" else None, icon="none")]
            for key, label in SEGMENT_LABELS.items()]
    rows.append(nav("adm"))
    await show(cb, "<b>Broadcast</b>\nKisko bhejna hai? Segment chuno.", kb(*rows))


@router.callback_query(F.data.startswith("adm_bc_seg:"))
async def cb_adm_bc_seg(cb: CallbackQuery, state: FSMContext):
    if not await _guard(cb):
        return
    segment = cb.data.split(":", 1)[1]
    if segment not in SEGMENT_LABELS:
        segment = "all"
    await cb.answer()
    await ask(cb, state, AdmState.bcast,
              f"Broadcast · <b>{SEGMENT_LABELS[segment]}</b>\nMessage bhejo (formatting rahegi)",
              "adm", segment=segment)


@router.message(AdmState.bcast)
async def msg_adm_bc(m: Message, state: FSMContext):
    if not is_admin(m.from_user.id):
        return
    txt = m.html_text or ""
    if not txt.strip():
        return await retry_prompt(m, state, "Text bhejo")
    segment = (await state.get_data()).get("segment") or "all"
    await state.update_data(text=txt, segment=segment)
    ids = await db.all_user_ids(segment=segment)
    await answer_in(m, state, f"<b>Preview</b> · {SEGMENT_LABELS.get(segment, segment)}\n\n{txt}", kb(
        [btn(f"Send to {len(ids)} users", "adm_bc_go", "success")],
        [btn("Cancel", "adm", "danger")],
    ), clear=False)


async def _run_broadcast(bot: Bot, admin_id: int, txt: str, segment: str = "all"):
    ids = await db.all_user_ids(segment=segment)
    ok = fail = 0
    for uid in ids:
        try:
            await bot.send_message(uid, txt)
            ok += 1
        except Exception:
            fail += 1
        await asyncio.sleep(0.05)
    with suppress(Exception):
        await bot.send_message(admin_id, f"<b>Broadcast done</b> · {SEGMENT_LABELS.get(segment, segment)}\nDelivered  <b>{ok}</b> · Failed  {fail}", reply_markup=kb(nav("adm")))
    spawn(db.audit(f"bot:{admin_id}", "broadcast_done", segment, f"{ok} sent, {fail} failed"))


@router.callback_query(F.data == "adm_bc_go")
async def cb_adm_bc_go(cb: CallbackQuery, state: FSMContext):
    if not await _guard(cb):
        return
    data = await state.get_data()
    await state.clear()
    if not data.get("text"):
        return await cb.answer("Nothing to send", show_alert=True)
    await cb.answer("Sending")
    spawn(_run_broadcast(cb.bot, cb.from_user.id, data["text"], data.get("segment") or "all"))
    await show(cb, f"{E('success')} <b>Broadcast started</b>\nYou will receive a delivery report when it finishes.", kb(nav("adm")))


# ── shop categories: show / hide / rename
async def save_cats():
    await db.set_setting("cat_cfg", json.dumps(CATCFG, ensure_ascii=False))


async def cats_view(note: str = ""):
    try:
        g = groups(await get_products())
    except Exception:
        g = {}
    rows = []
    for c, lst in g.items():
        h, hid = cid(c), c in CATCFG["hidden"]
        rows.append([btn(f"{'Hidden' if hid else 'Shown'} · {short(cat_label(c), 18)} ({len(lst)})", f"cg:t:{h}", "danger" if hid else "success", icon="none"),
                     btn("Rename", f"cg:r:{h}", icon="none")])
    rows.append([btn("Show all", "cg:all", icon="none")])
    rows.append(nav("adm"))
    text = ((f"{note}\n\n" if note else "") + "<b>Categories</b>\nTap a category to show or hide its button on the shop screen. "
            "Rename changes only the button name.\n\n<blockquote>Products of a hidden category stay in the full list and in search.</blockquote>"
            + ("" if g else "\n\nNo products loaded right now."))
    return text, kb(*rows)


@router.callback_query(F.data == "adm_cats")
async def cb_adm_cats(cb: CallbackQuery, state: FSMContext):
    if not await _guard(cb):
        return
    await state.clear()
    await cb.answer()
    t, k = await cats_view()
    await show(cb, t, k)


@router.callback_query(F.data.startswith("cg:"))
async def cb_cg(cb: CallbackQuery, state: FSMContext):
    if not await _guard(cb):
        return
    parts = cb.data.split(":")
    act = parts[1]
    if act == "all":
        CATCFG["hidden"] = []
        await save_cats()
        await cb.answer("All categories shown")
        t, k = await cats_view()
        return await show(cb, t, k)
    try:
        g = groups(await get_products())
    except Exception:
        return await cb.answer("Catalog not available", show_alert=True)
    c = next((x for x in g if cid(x) == parts[2]), None)
    if c is None:
        return await cb.answer("Category not found", show_alert=True)
    if act == "t":
        if c in CATCFG["hidden"]:
            CATCFG["hidden"].remove(c)
        else:
            CATCFG["hidden"].append(c)
        await save_cats()
        await cb.answer("Hidden" if c in CATCFG["hidden"] else "Shown")
        t, k = await cats_view()
        return await show(cb, t, k)
    await cb.answer()
    await ask(cb, state, AdmState.catname,
              f"<b>Rename category</b>\nCurrent  <b>{esc(cat_label(c))}</b>\nSend the new name (max 24 characters). Send <code>-</code> to reset.", "adm_cats", cat=c)


@router.message(AdmState.catname)
async def msg_cat_name(m: Message, state: FSMContext):
    if not is_admin(m.from_user.id):
        return
    c = (await state.get_data()).get("cat")
    name = (m.text or "").strip()
    if not c or not name:
        return await retry_prompt(m, state, "Please send a name as text.")
    if name == "-":
        CATCFG["rename"].pop(c, None)
    elif len(name) > 24:
        return await retry_prompt(m, state, "Max 24 characters.")
    else:
        CATCFG["rename"][c] = name
    await save_cats()
    t, k = await cats_view(f"{E('success')} <b>Saved</b>")
    await answer_in(m, state, t, k)


def entities_html(text: str, entities) -> tuple[str, int]:
    """Telegram message text + entities -> (safe Telegram-HTML, number of premium emoji).
    Own converter instead of Message.html_text: it never raises on odd offsets and keeps overlapping formatting
    (italic + premium emoji + underline ...) properly nested."""
    u = (text or "").encode("utf-16-le")
    n = len(u) // 2
    ents = []
    for e in entities or []:
        s, ln = int(e.offset), int(e.length)
        if ln <= 0 or s < 0 or s >= n:
            continue
        t = e.type
        if t == "bold": tag = "<b>", "</b>"
        elif t == "italic": tag = "<i>", "</i>"
        elif t == "underline": tag = "<u>", "</u>"
        elif t == "strikethrough": tag = "<s>", "</s>"
        elif t == "spoiler": tag = "<tg-spoiler>", "</tg-spoiler>"
        elif t == "code": tag = "<code>", "</code>"
        elif t == "blockquote": tag = "<blockquote>", "</blockquote>"
        elif t == "expandable_blockquote": tag = "<blockquote expandable>", "</blockquote>"
        elif t == "text_link" and getattr(e, "url", None): tag = f'<a href="{html.escape(e.url, quote=True)}">', "</a>"
        elif t == "custom_emoji" and getattr(e, "custom_emoji_id", None): tag = f'<tg-emoji emoji-id="{e.custom_emoji_id}">', "</tg-emoji>"
        else:
            continue
        ents.append((s, min(s + ln, n), tag, t))
    cuts = sorted({0, n, *[x[0] for x in ents], *[x[1] for x in ents]})
    out, stack = [], []
    for a, b in zip(cuts, cuts[1:]):
        want = sorted((x for x in ents if x[0] <= a and x[1] >= b), key=lambda x: (x[3] == "custom_emoji", x[0], -x[1]))
        i = 0
        while i < len(stack) and i < len(want) and stack[i] is want[i]:
            i += 1
        while len(stack) > i:
            out.append(stack.pop()[2][1])
        for x in want[i:]:
            out.append(x[2][0])
            stack.append(x)
        out.append(html.escape(u[a * 2:b * 2].decode("utf-16-le", "replace"), quote=False))
    while stack:
        out.append(stack.pop()[2][1])
    return "".join(out), sum(1 for x in ents if x[3] == "custom_emoji")


# ── per-product "how to use" guides (admin panel buttons)
def _hid(key: str) -> str:
    return hashlib.sha1(key.encode()).hexdigest()[:10]  # short id for callback_data (product keys can be long)


async def _ht_catalog() -> dict[str, dict]:
    try:
        prods = dict(await get_products())
    except Exception:
        prods = {}
    for k in HOWTO:  # keep guides of products that left the catalog reachable
        prods.setdefault(k, {"key": k, "name": k, "stock": 0})
    return prods


async def howto_list_view(page: int = 0, note: str = ""):
    prods = await _ht_catalog()
    items = sorted(prods.values(), key=lambda p: (p["key"] not in HOWTO, nice(p["name"]).lower()))  # products with a guide first
    size = 8
    chunk = items[page * size:(page + 1) * size]
    rows = [[btn(f"{'✓ ' if p['key'] in HOWTO else ''}{short(p['name'], 30)}", f"ht:o:{_hid(p['key'])}", "success" if p["key"] in HOWTO else None, icon="none")] for p in chunk]
    pg = []
    if page > 0:
        pg.append(btn("‹ Prev", f"adm_ht:{page - 1}", icon="none"))
    if (page + 1) * size < len(items):
        pg.append(btn("Next ›", f"adm_ht:{page + 1}", icon="none"))
    if pg:
        rows.append(pg)
    rows.append(nav("adm"))
    text = ((f"{note}\n\n" if note else "") + f"\U0001F4D6 <b>How-to guides</b>\nPick a product to add or edit its guide. Buyers see it as <b>How to Use</b> on the product page, as <b>Terms of Service</b> before paying, and under <b>Details</b> on the delivery message. Premium emoji are kept.\n"
            f"<blockquote>✓ = guide set  ·  {len(HOWTO)} of {len(prods)} products</blockquote>"
            + ("" if prods else "\n\nNo products loaded right now."))
    return text, kb(*rows)


async def _ht_key(hid: str) -> str | None:
    return next((k for k in await _ht_catalog() if _hid(k) == hid), None)


def howto_item_view(key: str, p: dict | None, note: str = ""):
    g = HOWTO.get(key)
    name = esc(nice((p or {}).get("name") or key))
    body = g if g else "<i>No guide yet.</i>"
    text = ((f"{note}\n\n" if note else "") + f"\U0001F4D6 <b>{name}</b>\n<code>{esc(key)}</code>\n\n{body}")
    rows = [[btn("Edit guide" if g else "Add guide", f"ht:e:{_hid(key)}", "primary", icon="none")]]
    if g:
        rows.append([btn("Send me a preview", f"ht:p:{_hid(key)}", icon="none"), btn("Remove", f"ht:d:{_hid(key)}", "danger", icon="none")])
    rows.append(nav("adm_ht:0"))
    return text, kb(*rows)


@router.callback_query(F.data.startswith("adm_ht:"))
async def cb_adm_ht(cb: CallbackQuery, state: FSMContext):
    if not await _guard(cb):
        return
    await state.clear()
    await cb.answer()
    t, k = await howto_list_view(int(cb.data.split(":")[1]))
    await show(cb, t, k)


@router.callback_query(F.data.startswith("ht:"))
async def cb_ht(cb: CallbackQuery, state: FSMContext):
    if not await _guard(cb):
        return
    _, act, hid = cb.data.split(":")
    key = await _ht_key(hid)
    if not key:
        return await cb.answer("Product not found. Refresh the catalog and try again.", show_alert=True)
    p = (await _ht_catalog()).get(key)
    await state.clear()
    if act == "o":
        await cb.answer()
        t, k = howto_item_view(key, p)
        return await show(cb, t, k)
    if act == "e":
        await cb.answer()
        return await ask(cb, state, AdmState.howto,
                         f"\U0001F4D6 <b>{esc(nice((p or {}).get('name') or key))}</b>\nSend the guide text. Several lines are fine, and Telegram "
                         "<b>bold</b>, <i>italic</i> and links work.\nPremium (custom) emoji are kept.", f"ht:o:{hid}", key=key, hid=hid)
    if act == "p":
        await cb.answer("Preview sent")
        return await send_howto(cb.bot, cb.from_user.id, key)
    if act == "d":
        HOWTO.pop(key, None)
        await _save_howto()
        await cb.answer("Guide removed")
        t, k = howto_item_view(key, p, f"{E('success')} <b>Removed</b>")
        return await show(cb, t, k)


@router.message(AdmState.howto)
async def msg_ht(m: Message, state: FSMContext):
    if not is_admin(m.from_user.id):
        return
    d = await state.get_data()
    key = d.get("key")
    try:
        text, n_emoji = entities_html(m.text or "", m.entities)
        text = text.strip()
        if not key or not text:
            return await retry_prompt(m, state, "Please send the guide as text.")
        if len(text) > 3200:
            return await retry_prompt(m, state, "Too long. Keep it under 3200 characters.")
        try:  # send + delete: catches broken formatting here, never on a customer's screen
            t_ = await m.bot.send_message(m.chat.id, f"\U0001F4D6 <b>How to use</b>\n\n{text}", disable_web_page_preview=True)
            with suppress(Exception):
                await t_.delete()
        except Exception:
            return await retry_prompt(m, state, "That text has broken formatting. Send it again.")
        HOWTO[key] = text
        await _save_howto()
        emo = (f"{n_emoji} premium emoji kept." if n_emoji else
               "No premium emoji found in your message, so plain emoji are used. Send the guide from a Telegram Premium account to keep them.")
        t, k = howto_item_view(key, (await _ht_catalog()).get(key), f"{E('success')} <b>Saved</b>. Shown on the product page, before payment and under <b>Details</b> on the delivery message.\n{emo}")
        await answer_in(m, state, t, k)
    except Exception as e:
        log.exception("howto save failed")
        await retry_prompt(m, state, f"Could not save: {esc(str(e)[:120])}")


# ── rate
@router.callback_query(F.data == "adm_rate")
async def cb_adm_rate(cb: CallbackQuery, state: FSMContext):
    if not await _guard(cb):
        return
    await cb.answer()
    await ask(cb, state, AdmState.rate, f"Rate\nCurrent ₹{RATE['inr'].normalize():f} = $1\nNaya INR per USD bhejo", "adm")


@router.message(AdmState.rate)
async def msg_adm_rate(m: Message, state: FSMContext):
    if not is_admin(m.from_user.id):
        return
    r = _parse_amount((m.text or "").strip())
    if r is None:
        return await retry_prompt(m, state, "Please send a valid number.")
    await db.set_setting("inr_per_usd", r)
    RATE["inr"] = r
    await answer_in(m, state, f"{E('success')} <b>Rate set</b>\n₹{r.normalize():f} = $1", kb(nav("adm")))


# ── balance / user / ban / broadcast commands (unchanged behaviour)
async def _balance_cmd(m: Message, command: CommandObject, sign: int):
    if not is_admin(m.from_user.id):
        return
    parts = (command.args or "").split(None, 2)
    amt = _parse_amount(parts[1]) if len(parts) >= 2 else None
    if len(parts) < 2 or not parts[0].lstrip("-").isdigit() or amt is None:
        return await m.answer(f"Usage: /{'addbal' if sign > 0 else 'deduct'} &lt;user_id&gt; &lt;amount&gt; [reason]")
    uid = int(parts[0])
    reason = (parts[2].strip()[:120] if len(parts) > 2 else "")
    try:
        nb = await db.adjust_balance(uid, amt * sign)
    except DBError as e:
        return await m.answer(f"{esc(e)}")
    spawn(db.audit(f"bot:{m.from_user.id}", "balance_add" if sign > 0 else "balance_deduct", uid, f"${money(amt)}" + (f" · {reason}" if reason else "")))
    await m.answer(f"Done. New balance of <code>{uid}</code>: <b>${money(nb)}</b>")
    if sign > 0:
        with suppress(Exception):
            await m.bot.send_message(uid, S.render("wallet_credited", C.BOT_NAME, added=both(amt), balance=both(nb, up=False)) + (f"\nReason  <b>{esc(reason)}</b>" if reason else ""), reply_markup=kb([sb("wallet_credited", "shop", "shop", "primary")]))


@router.message(Command("addbal"))
async def cmd_addbal(m: Message, command: CommandObject):
    await _balance_cmd(m, command, +1)


@router.message(Command("deduct"))
async def cmd_deduct(m: Message, command: CommandObject):
    await _balance_cmd(m, command, -1)


@router.message(Command("user"))
async def cmd_user(m: Message, command: CommandObject):
    if not is_admin(m.from_user.id) or not (command.args or "").strip().isdigit():
        return
    u = await db.get_user(int(command.args.strip()))
    if not u:
        return await m.answer("User not found.")
    t, k = user_card(u)
    await m.answer(t, reply_markup=k)


@router.message(Command("ban"))
@router.message(Command("unban"))
async def cmd_ban(m: Message, command: CommandObject):
    if not is_admin(m.from_user.id) or not (command.args or "").strip().isdigit():
        return
    ban = command.command == "ban"
    await db.update_user(int(command.args.strip()), {"is_banned": ban})
    await m.answer("Banned." if ban else "Unbanned.")


@router.message(Command("sources"))
async def cmd_sources(m: Message):
    if not is_admin(m.from_user.id):
        return
    try:
        rows = await db.source_stats()
    except Exception as e:
        return await m.answer(f"Source stats unavailable (run the v53 block in schema.sql first): <code>{esc(str(e)[:200])}</code>")
    if not rows:
        return await m.answer("No users yet.")
    lines = ["<b>Traffic sources</b>", "<i>Link format: t.me/&lt;bot&gt;?start=src_&lt;groupcode&gt;</i>", ""]
    for r in rows[:25]:
        conv = (100 * r["buyers"] / r["users"]) if r["users"] else 0
        lines.append(f"<b>{esc(r['source'])}</b> · {r['users']} users · {r['depositors']} deposited · "
                      f"{r['buyers']} buyers ({conv:.1f}%) · {r['orders']} orders · revenue {both(r['revenue'])}")
    await m.answer("\n".join(lines))


@router.message(Command("broadcast"))
async def cmd_broadcast(m: Message, command: CommandObject):
    if not is_admin(m.from_user.id) or not command.args:
        return
    segment, text = "all", command.args
    first, _, rest = command.args.partition(" ")
    if first.startswith("segment:") and first[8:] in SEGMENT_LABELS and rest.strip():
        segment, text = first[8:], rest.strip()
    ids = await db.all_user_ids(segment=segment)
    await m.answer(f"Sending to {len(ids)} users ({SEGMENT_LABELS[segment]})…")
    ok = fail = 0
    for uid in ids:
        try:
            await m.bot.send_message(uid, text)
            ok += 1
        except Exception:
            fail += 1
        await asyncio.sleep(0.05)
    await m.answer(f"Sent: {ok} · Failed: {fail}")


_last_err = {"t": 0.0}


async def on_error(event: ErrorEvent, bot: Bot):
    log.error("unhandled error", exc_info=event.exception)
    upd = event.update
    with suppress(Exception):
        if upd.callback_query:
            await upd.callback_query.answer("Something went wrong. Please try again.", show_alert=True)
        elif upd.message:
            await upd.message.answer("Something went wrong. Please try again.")
    if time.time() - _last_err["t"] > 60:
        _last_err["t"] = time.time()
        for a in C.ADMIN_IDS:
            with suppress(Exception):
                await bot.send_message(a, f"<b>Error</b>\n<code>{esc(type(event.exception).__name__)}: {esc(str(event.exception)[:300])}</code>")
    return True


router.errors.register(on_error)


# ───────────────────────── 17. emoji picker (admin) ─────────────────────────
PACK_CACHE: dict[str, list[tuple[str, str]]] = {}


async def get_pack(bot: Bot, name: str) -> list[tuple[str, str]]:
    """[(custom_emoji_id, plain_emoji)] for a custom-emoji pack (cached)."""
    if name not in PACK_CACHE:
        st = await bot.get_sticker_set(name)
        PACK_CACHE[name] = [(s.custom_emoji_id, s.emoji or "🔹") for s in st.stickers if s.custom_emoji_id]
    return PACK_CACHE[name]


async def picker_view(bot: Bot, title: str, packs: list[str], pi: int, page: int, view_cb: str, pick_cb: str, back_cb: str, hint: str = ""):
    pi = max(0, min(pi, len(packs) - 1))
    try:
        items = await get_pack(bot, packs[pi])
    except Exception as e:
        items = []
        log.warning("pack %s failed: %s", packs[pi], e)
    per = 8
    total = max(1, (len(items) + per - 1) // per)
    page = max(0, min(page, total - 1))
    chunk = items[page * per : (page + 1) * per]
    prev = "   ".join(f'{i+1} <tg-emoji emoji-id="{c}">{g}</tg-emoji>' for i, (c, g) in enumerate(chunk)) or "Pack not available."
    for c, g in chunk:
        T.FALLBACK[c] = g
    text = (f"<b>{title}</b>\n{T.PACK_LABEL.get(packs[pi], packs[pi])} · page {page+1}/{total}\n\n<blockquote>{prev}</blockquote>"
            + (f"\n\n{hint}" if hint else ""))
    tabs = [btn(("• " if i == pi else "") + T.PACK_LABEL.get(n, n), f"{view_cb}:{i}:0", icon="none") for i, n in enumerate(packs)]
    rows = [tabs[i : i + 3] for i in range(0, len(tabs), 3)]
    nums = [btn(str(i + 1), f"{pick_cb}:{pi}:{page*per+i}", icon=c) for i, (c, _) in enumerate(chunk)]
    rows += [nums[i : i + 4] for i in range(0, len(nums), 4)]
    pr = []
    if page > 0:
        pr.append(btn("Previous", f"{view_cb}:{pi}:{page-1}", icon="none"))
    if page < total - 1:
        pr.append(btn("Next", f"{view_cb}:{pi}:{page+1}", icon="none"))
    if pr:
        rows.append(pr)
    rows.append(nav(back_cb))
    return text, kb(*rows)


class EmojiSend(StatesGroup):
    slot = State()   # waiting for ONE premium emoji (or a pack link) for the chosen slot
    referral = State()
    bulk = State()   # waiting for a message with many premium emoji, assigned to the slots in order


def _custom_ids(m: Message) -> list[tuple[str, str]]:
    """[(custom_emoji_id, plain emoji)] of every premium emoji in the message, in order."""
    out = []
    text = m.text or m.caption or ""
    for e in (m.entities or m.caption_entities or []):
        if e.type == "custom_emoji" and e.custom_emoji_id:
            out.append((e.custom_emoji_id, (e.extract_from(text) or "🔹").strip() or "🔹"))
    st = getattr(m, "sticker", None)
    if st and getattr(st, "custom_emoji_id", None):
        out.append((st.custom_emoji_id, st.emoji or "🔹"))
    return out


def _pack_link(m: Message) -> str:
    mm = re.search(r"(?:addemoji|addstickers)/([A-Za-z0-9_]+)", m.text or "")
    return mm.group(1) if mm else ""


def _is_emoji_msg(m: Message) -> bool:
    return bool(_custom_ids(m) or _pack_link(m))


def slots_view(note: str = ""):
    mapped = sum(1 for s in T.SLOTS if s in EMO)
    cells = [f"{T.SLOT_LABEL[s]} {E(s)}".strip() for s in T.SLOTS]
    lines = ["  ·  ".join(cells[i : i + 3]) for i in range(0, len(cells), 3)]
    text = (
        (f"{note}\n\n" if note else "")
        + f"<b>Emoji theme</b>\nMapped {mapped}/{len(T.SLOTS)} · Animated {'on' if CE['on'] else 'off'}\n\n"
        + "<blockquote>" + "\n".join(lines) + "</blockquote>\n\n"
        + "Tap a slot to change it. To use <b>any</b> premium emoji, open a slot and send the emoji here, or use <b>Send emojis</b> to fill many slots in one message."
    )
    btns = [btn(T.SLOT_LABEL[s], f"es:{s}", icon=s) for s in T.SLOTS]
    rows = [[btn("Referral emojis", "reficons", "primary", icon="none")]]
    rows.extend(btns[i : i + 3] for i in range(0, len(btns), 3))
    rows.append([btn("Send emojis (bulk)", "ebulk", "primary", icon="none")])
    rows.append([btn("Auto-fill all", "eauto", "success", icon="none"), btn("Reset", "ereset", icon="none")])
    rows.append(nav("adm"))
    return text, kb(*rows)


@router.callback_query(F.data == "adm_theme")
async def cb_adm_theme(cb: CallbackQuery, state: FSMContext):
    if not await _guard(cb):
        return
    await state.clear()
    await cb.answer()
    t, k = slots_view()
    await show(cb, t, k)


def referral_icons_view(note=""):
    preview = "\n".join(f"{invites.page_emoji(s)} {esc(label)}" for s, label in invites.PAGE_LABELS.items())
    text = ("<b>Referral emojis</b>\nChoose a line to change its emoji. "
            "Only the Refer &amp; Earn message will change.\n\n"
            f"<blockquote>{preview}</blockquote>")
    if note:
        text += f"\n\n{esc(note)}"
    if not CE["on"]:
        text += "\n\nAnimated emojis are off. Your selections will be saved."
    buttons = [btn(label, f"reficon:{s}:0:0", icon="none") for s, label in invites.PAGE_LABELS.items()]
    rows = [buttons[i:i+2] for i in range(0, len(buttons), 2)]
    return text, kb(*rows, [btn("Emoji theme", "adm_theme", icon="none"),
                            btn("Referral settings", "refadm:home", icon="none")])


@router.callback_query(F.data == "reficons")
async def cb_referral_icons(cb: CallbackQuery, state: FSMContext):
    if not await _guard(cb):
        return
    await state.clear()
    await cb.answer()
    await show(cb, *referral_icons_view())


@router.callback_query(F.data.startswith("reficon:") | F.data.startswith("refpick:"))
async def cb_referral_icon(cb: CallbackQuery, state: FSMContext):
    if not await _guard(cb):
        return
    match = re.fullmatch(r"(reficon|refpick):([a-z]+):([0-9]{1,5}):([0-9]{1,6})", cb.data)
    if not match or match[2] not in invites.PAGE_LABELS or int(match[3]) >= len(T.THEME_PACKS):
        return await cb.answer("Not available", show_alert=True)
    slot, pi, index = match[2], int(match[3]), int(match[4])
    label = invites.PAGE_LABELS[slot]
    if match[1] == "refpick":
        items = await get_pack(cb.bot, T.THEME_PACKS[pi])
        if index >= len(items):
            return await cb.answer("Not available", show_alert=True)
        await invites.set_page_emoji(db, slot, items[index][0])
        await state.clear()
        await cb.answer("Referral emoji saved")
        return await show(cb, *referral_icons_view(f"{label} updated."))

    await cb.answer()
    hint = "Pick a number or send a premium emoji here. Only the referral message will change."
    await state.set_state(EmojiSend.referral)
    await state.update_data(ref_slot=slot, ref=(cb.message.chat.id, cb.message.message_id, bool(cb.message.photo)),
                            prompt=hint, cancel="reficons")
    view = await picker_view(cb.bot, f"Referral · {esc(label)}", T.THEME_PACKS, pi, index,
                             f"reficon:{slot}", f"refpick:{slot}", "reficons", hint)
    await show(cb, *view)


@router.message(EmojiSend.referral, ~F.text.startswith("/"))
async def msg_referral_icon(m: Message, state: FSMContext):
    if not is_admin(m.from_user.id):
        return
    slot = (await state.get_data()).get("ref_slot")
    if slot not in invites.PAGE_LABELS:
        return await state.clear()
    ids = _custom_ids(m)
    if len(ids) != 1:
        return await retry_prompt(m, state, "Please send one Telegram premium emoji.")
    await invites.set_page_emoji(db, slot, ids[0][0])
    await answer_in(m, state, *referral_icons_view(f"{invites.PAGE_LABELS[slot]} updated."))


SLOT_HINT = "Send <b>any premium emoji</b> in this chat to use it for this slot, or send an emoji pack link to add that pack here."


@router.callback_query(F.data.startswith("es:") | F.data.startswith("ep:"))
async def cb_slot_picker(cb: CallbackQuery, state: FSMContext):
    if not await _guard(cb):
        return
    await cb.answer()
    parts = cb.data.split(":")
    slot = parts[1]
    if slot not in T.SLOTS:
        return
    pi, page = (int(parts[2]), int(parts[3])) if len(parts) == 4 else (0, 0)
    await state.set_state(EmojiSend.slot)
    await state.update_data(slot=slot, pi=pi, page=page, ref=(cb.message.chat.id, cb.message.message_id, bool(cb.message.photo)),
                            prompt=SLOT_HINT, cancel="adm_theme")
    t, k = await picker_view(cb.bot, f"{T.SLOT_LABEL[slot]} icon", T.THEME_PACKS, pi, page, f"ep:{slot}", f"epk:{slot}", "adm_theme", SLOT_HINT)
    await show(cb, t, k)


@router.message(EmojiSend.slot, F.func(_is_emoji_msg))
async def msg_slot_emoji(m: Message, state: FSMContext):
    if not is_admin(m.from_user.id):
        return
    d = await state.get_data()
    slot = d.get("slot")
    ids = _custom_ids(m)
    if ids and slot in T.SLOTS:
        cid_, glyph = ids[0]
        EMO[slot] = cid_
        T.FALLBACK[cid_] = T.GLYPH.get(slot, glyph)
        CE["on"], CE["fail"] = True, 0
        await save_emoji()
        spawn(db.audit(f"bot:{m.from_user.id}", "emoji_slot", slot, cid_))
        t, k = slots_view(f"{E('success')} <b>{T.SLOT_LABEL[slot]}</b> updated")
        return await answer_in(m, state, t, k)
    name = _pack_link(m)
    try:
        st = await m.bot.get_sticker_set(name)
        if not [x for x in st.stickers if x.custom_emoji_id]:
            raise ValueError("not an emoji pack")
    except Exception:
        return await retry_prompt(m, state, "That link is not a custom emoji pack.")
    PACK_CACHE.pop(name, None)
    if name not in T.THEME_PACKS:
        T.THEME_PACKS.append(name)
    T.PACK_LABEL[name] = (st.title or name)[:18]
    await db.set_setting("extra_packs", json.dumps({n: T.PACK_LABEL.get(n, n) for n in T.THEME_PACKS if n not in T.DEFAULT_PACKS}, ensure_ascii=False))
    pi = T.THEME_PACKS.index(name)
    t, k = await picker_view(m.bot, f"{T.SLOT_LABEL[slot]} icon", T.THEME_PACKS, pi, 0, f"ep:{slot}", f"epk:{slot}", "adm_theme", SLOT_HINT)
    with suppress(Exception):
        await m.delete()
    if d.get("ref"):
        await edit_ref(m.bot, d["ref"], t, k)
    await state.update_data(pi=pi, page=0)


@router.callback_query(F.data.startswith("epk:"))
async def cb_slot_pick(cb: CallbackQuery, state: FSMContext):
    if not await _guard(cb):
        return
    _, slot, pi, idx = cb.data.split(":")
    items = await get_pack(cb.bot, T.THEME_PACKS[int(pi)])
    if slot not in T.SLOTS or not (0 <= int(idx) < len(items)):
        return await cb.answer("Not available", show_alert=True)
    EMO[slot] = items[int(idx)][0]
    CE["on"], CE["fail"] = True, 0
    await save_emoji()
    await state.clear()
    await cb.answer(f"{T.SLOT_LABEL[slot]} saved")
    t, k = slots_view(f"{E('success')} <b>{T.SLOT_LABEL[slot]}</b> updated")
    await show(cb, t, k)


@router.callback_query(F.data == "ebulk")
async def cb_ebulk(cb: CallbackQuery, state: FSMContext):
    if not await _guard(cb):
        return
    await cb.answer()
    order = "\n".join(f"{i+1}. {T.SLOT_LABEL[s]}" for i, s in enumerate(T.SLOTS))
    text = (f"<b>Send emojis</b>\nSend <b>one message</b> with premium emoji. They fill the slots in this order. "
            f"Send fewer to fill only the first ones.\n\n<blockquote>{order}</blockquote>")
    await state.set_state(EmojiSend.bulk)
    await state.update_data(ref=(cb.message.chat.id, cb.message.message_id, bool(cb.message.photo)), prompt=text, cancel="adm_theme")
    await show(cb, text, kb([btn("Cancel", "adm_theme", "danger", icon="none")]), KEEP)


@router.message(EmojiSend.bulk, F.func(lambda m: bool(_custom_ids(m))))
async def msg_bulk_emoji(m: Message, state: FSMContext):
    if not is_admin(m.from_user.id):
        return
    ids = _custom_ids(m)[: len(T.SLOTS)]
    for slot, (cid_, glyph) in zip(T.SLOTS, ids):
        EMO[slot] = cid_
        T.FALLBACK[cid_] = T.GLYPH.get(slot, glyph)
    CE["on"], CE["fail"] = True, 0
    await save_emoji()
    spawn(db.audit(f"bot:{m.from_user.id}", "emoji_bulk", str(len(ids))))
    t, k = slots_view(f"{E('success')} <b>{len(ids)}</b> slot(s) updated")
    await answer_in(m, state, t, k)


@router.callback_query(F.data == "eauto")
async def cb_eauto(cb: CallbackQuery):
    if not await _guard(cb):
        return
    await cb.answer("Applying")
    final, _ = await apply_default_theme(cb.bot)
    await cb.answer(f"Filled {len(final)}/{len(T.SLOTS)} slots", show_alert=True)
    t, k = slots_view()
    await show(cb, t, k)


@router.callback_query(F.data == "ereset")
async def cb_ereset(cb: CallbackQuery):
    if not await _guard(cb):
        return
    EMO.clear()
    await save_emoji()
    await cb.answer("Cleared")
    t, k = slots_view()
    await show(cb, t, k)


# ───────────────────────── 18. logos (admin) ─────────────────────────
@router.callback_query(F.data == "adm_logos")
async def cb_adm_logos(cb: CallbackQuery):
    if not await _guard(cb):
        return
    await cb.answer()
    try:
        prods = await get_products()
    except Exception:
        prods = {}
    miss = [p for p in prods.values() if not brand_id(p) and not T.logo_src(p)]
    text = (f"{E('shop')} <b>Product logos</b>\n\n<blockquote>Matched  <b>{len(prods) - len(miss)}</b>\nMissing  <b>{len(miss)}</b>\n"
            f"Animated keywords  {len(BRANDS)}\nPhoto logos  {len(LOGO_FILES)}</blockquote>")
    await show(cb, text, kb(
        [btn("Auto-match all", "lgauto", "success")],
        [btn(f"Missing · {len(miss)}", "lgm:0")],
        [btn("All products", "lga:0")],
        nav("adm"),
    ))


@router.callback_query(F.data == "lgauto")
async def cb_lgauto(cb: CallbackQuery):
    if not await _guard(cb):
        return
    await cb.answer("Applying")
    total, _ = await apply_brand_presets(cb.bot)
    await cb.answer(f"Saved {total} logos", show_alert=True)
    await cb_adm_logos(cb)


@router.callback_query(F.data.startswith("lgm:") | F.data.startswith("lga:"))
async def cb_lg_list(cb: CallbackQuery):
    if not await _guard(cb):
        return
    await cb.answer()
    kind, pg = cb.data.split(":")
    pg = int(pg)
    prods = await get_products()
    lst = sorted(prods.values(), key=lambda p: p["name"].lower())
    if kind == "lgm":
        lst = [p for p in lst if not brand_id(p) and not T.logo_src(p)]
    total = max(1, (len(lst) + PAGE - 1) // PAGE)
    pg = max(0, min(pg, total - 1))
    rows = [[btn(short(p["name"], 30), f"lgp:{pkh(p['key'])}", icon=brand_id(p))] for p in lst[pg * PAGE : (pg + 1) * PAGE]]
    pr = []
    if pg > 0:
        pr.append(btn("‹ Prev", f"{kind}:{pg-1}"))
    if pg < total - 1:
        pr.append(btn("Next ›", f"{kind}:{pg+1}"))
    if pr:
        rows.append(pr)
    rows.append(nav("adm_logos"))
    await show(cb, f"<b>{'Missing logos' if kind == 'lgm' else 'All products'}</b>\n{len(lst)} products · page {pg+1}/{total}", kb(*rows))


async def _lg_arm(cb: CallbackQuery, state: FSMContext, p: dict):
    """From now on a premium emoji / photo the admin sends in the chat is saved as this product's logo."""
    await state.set_state(LogoState.emoji)
    await state.update_data(ref=(cb.message.chat.id, cb.message.message_id, bool(cb.message.photo)), key=p["key"], h=pkh(p["key"]),
                            prompt=None, cancel=f"lgp:{pkh(p['key'])}")


@router.callback_query(F.data.startswith("lgp:"))
async def cb_lg_product(cb: CallbackQuery, state: FSMContext):
    if not await _guard(cb):
        return
    await state.clear()
    await cb.answer()
    prods = await get_products()
    p = find_by_hash(prods, cb.data[4:])
    if not p:
        return await cb.answer("Product not found", show_alert=True)
    await _lg_product_view(cb, p)
    await _lg_arm(cb, state, p)


@router.callback_query(F.data.startswith("lgc:"))
async def cb_lg_choose(cb: CallbackQuery, state: FSMContext):
    if not await _guard(cb):
        return
    await cb.answer()
    _, h, pi, page = cb.data.split(":")
    p = find_by_hash(await get_products(), h)
    if not p:
        return await cb.answer("Product not found", show_alert=True)
    t, k = await picker_view(cb.bot, f"Logo · {esc(short(p['name'], 22))}", T.LOGO_PACKS, int(pi), int(page), f"lgc:{h}", f"lgk:{h}", f"lgp:{h}")
    await show(cb, t + "\n\n<i>Or send any premium emoji in this chat and it becomes the logo.</i>", k)
    await _lg_arm(cb, state, p)


@router.callback_query(F.data.startswith("lgk:"))
async def cb_lg_pick(cb: CallbackQuery):
    if not await _guard(cb):
        return
    _, h, pi, idx = cb.data.split(":")
    p = find_by_hash(await get_products(), h)
    items = await get_pack(cb.bot, T.LOGO_PACKS[int(pi)])
    if not p or not (0 <= int(idx) < len(items)):
        return await cb.answer("Not available", show_alert=True)
    BRANDS[str(p["key"]).lower()] = items[int(idx)][0]
    CE["on"] = True
    await save_brands()
    await cb.answer("Logo saved")
    await _lg_product_view(cb, p)


def _lg_view(p: dict, note: str = ""):
    h = pkh(p["key"])
    text = ((f"{note}\n\n" if note else "") + (
        f"{brand_tag(p)} <b>{esc(nice(p['name']))}</b>\n"
        f"Animated logo  {'set' if brand_id(p) else 'none'}\n"
        f"Photo card  {'set' if T.logo_src(p) else 'none'}\n\n"
        "<i>Tip: send a premium emoji (or a photo) in this chat and it is saved as the logo.</i>")).strip()
    return text, kb(
        [btn("Choose emoji", f"lgc:{h}:0:0", "primary")],
        [btn("Upload photo", f"lgu:{h}")],
        [btn("Remove logo", f"lgdel:{h}", "danger")],
        nav("lgm:0"),
    )


async def _lg_product_view(cb: CallbackQuery, p: dict):
    t, k = _lg_view(p)
    await show(cb, t, k)


@router.message(LogoState.emoji, ~F.text.startswith("/"))  # commands still work while a logo screen is open
async def msg_lg_emoji(m: Message, state: FSMContext):
    """A premium emoji / custom-emoji sticker / photo sent in chat -> the open product's logo."""
    if not is_admin(m.from_user.id):
        return
    d = await state.get_data()
    key = d.get("key")
    p = await stock.lookup(db, get_products, key, force=False) if key else None
    if not p:
        return await state.clear()
    eid = next((e.custom_emoji_id for e in (m.entities or []) if e.type == "custom_emoji" and e.custom_emoji_id), None)
    if not eid and m.sticker and m.sticker.custom_emoji_id:
        eid = m.sticker.custom_emoji_id
    if eid:
        BRANDS[str(key).lower()] = eid
        CE["on"] = True
        await save_brands()
        t, k = _lg_view(p, f"{E('success')} <b>Logo saved from your emoji</b>")
    elif m.photo:
        LOGO_FILES[str(key)] = m.photo[-1].file_id
        await save_logos()
        t, k = _lg_view(p, f"{E('success')} <b>Photo saved</b>")
    else:
        with suppress(Exception):
            await m.delete()
        return await m.answer("Send a premium emoji (or a photo). Plain text is not a logo.")
    await answer_in(m, state, t, k)
    await _lg_arm_msg(m, state, p, d.get("ref"))


async def _lg_arm_msg(m: Message, state: FSMContext, p: dict, ref):
    """Stay armed after a save so the next emoji can replace it."""
    await state.set_state(LogoState.emoji)
    await state.update_data(ref=ref, key=p["key"], h=pkh(p["key"]), prompt=None, cancel=f"lgp:{pkh(p['key'])}")


@router.callback_query(F.data.startswith("lgdel:"))
async def cb_lg_del(cb: CallbackQuery):
    if not await _guard(cb):
        return
    p = find_by_hash(await get_products(), cb.data[6:])
    if not p:
        return await cb.answer("Product not found", show_alert=True)
    k = str(p["key"])
    BRANDS.pop(k.lower(), None)
    LOGO_FILES.pop(k, None)
    await save_brands()
    await save_logos()
    await cb.answer("Removed")
    await _lg_product_view(cb, p)


@router.callback_query(F.data.startswith("lgu:"))
async def cb_lg_upload(cb: CallbackQuery, state: FSMContext):
    if not await _guard(cb):
        return
    await cb.answer()
    h = cb.data[4:]
    p = find_by_hash(await get_products(), h)
    if not p:
        return await cb.answer("Product not found", show_alert=True)
    await ask(cb, state, LogoState.photo, f"<b>{esc(nice(p['name']))}</b>\nSend a photo. A square logo works best.", f"lgp:{h}", key=p["key"], h=h)


@router.message(LogoState.photo, F.photo)
async def msg_lg_photo(m: Message, state: FSMContext):
    if not is_admin(m.from_user.id):
        return
    d = await state.get_data()
    LOGO_FILES[str(d["key"])] = m.photo[-1].file_id  # file_id works for every user of this bot, survives Render restarts via DB
    await save_logos()
    p = (await get_products()).get(d["key"])
    h = d["h"]
    text = f"{E('success')} <b>Photo saved</b>\n{esc(nice(p['name'])) if p else ''}"
    await answer_in(m, state, text, kb([btn("Product", f"lgp:{h}", "primary")], nav("lgm:0")))


@router.message(LogoState.photo)
async def msg_lg_notphoto(m: Message, state: FSMContext):
    if is_admin(m.from_user.id):
        await retry_prompt(m, state, "Photo bhejo (text nahi)")


# ───────────────────────── emoji commands (kept; now slot-based) ─────────────────────────
async def build_ui_map(bot: Bot, pack: str):
    """Returns (title, {slot: custom_id}, dup_count, via) for one emoji pack. 'via' = slot -> substitute glyph used."""
    st = await bot.get_sticker_set(pack)
    cust = [sk for sk in st.stickers if sk.custom_emoji_id and sk.emoji]
    cands: dict[str, list[str]] = defaultdict(list)
    for sk in cust:
        cands[T.base(sk.emoji)].append(sk.custom_emoji_id)
    if not cust:
        return st.title, None, 0, {}
    if len(cust) >= 20 and len(cands) <= max(2, len(cust) // 20):
        return st.title, "logo", 0, {}
    out, via = {}, {}
    for slot in T.SLOTS:
        for i, g in enumerate(T.SLOT_MATCH[slot]):
            if T.base(g) in cands:
                out[slot] = cands[T.base(g)][0]
                if i:
                    via[slot] = T.base(g)
                break
    used = {T.base(g) for s in out for g in T.SLOT_MATCH[s]}
    dups = sum(len(v) - 1 for k, v in cands.items() if k in used)
    return st.title, out, dups, via


def _pack_name(arg: str) -> str:
    mm = re.search(r"(?:addemoji|addstickers)/([A-Za-z0-9_]+)", arg)
    return mm.group(1) if mm else arg


@router.message(Command("emojipack"))
async def cmd_emojipack(m: Message, command: CommandObject):
    """/emojipack <link>        -> PREVIEW (nothing saved)
       /emojipack <link> apply  -> fill the slots that are still empty
       /emojipack <link> replace -> overwrite every matching slot"""
    if not is_admin(m.from_user.id):
        return
    arg = (command.args or "").split()
    if not arg:
        return await m.answer(
            "Usage:\n<code>/emojipack &lt;pack link&gt;</code> — preview only\n"
            "<code>/emojipack &lt;pack link&gt; apply</code> — fill empty slots\n"
            "<code>/emojipack &lt;pack link&gt; replace</code> — overwrite matching slots\n"
            "<code>/emojiauto &lt;link1&gt; &lt;link2&gt; …</code> — best match across packs"
        )
    try:
        title, mp, dups, via = await build_ui_map(m.bot, _pack_name(arg[0]))
    except Exception as e:
        return await m.answer(f"Pack not found: {esc(e)}")
    if mp is None:
        return await m.answer("That is not a custom <b>emoji</b> pack. Open the emoji keyboard, tap a pack, share its link.")
    if mp == "logo":
        return await m.answer(f"<b>{esc(title)}</b> is a logo/icon pack. Use /brandpack for product logos.")
    if not mp:
        return await m.answer("This pack has none of the emoji the bot uses. Try another pack.")
    mode = arg[1].lower() if len(arg) > 1 else "preview"
    add = {}
    if mode in ("apply", "replace"):
        add = {k: v for k, v in mp.items() if mode == "replace" or k not in EMO}
        EMO.update(add)
        CE["on"], CE["fail"] = True, 0
        await save_emoji()
    pairs = "\n".join(
        f'<code>{s}</code> → <tg-emoji emoji-id="{c}">{T.GLYPH[s]}</tg-emoji>' + (f"  <i>(≈ {via[s]})</i>" if s in via else "")
        for s, c in mp.items()
    )
    miss = [s for s in T.SLOTS if s not in mp and s not in EMO]
    head = f"<b>{esc(title)}</b> saved ({len(add)} updated)" if mode in ("apply", "replace") else f"<b>{esc(title)}</b> — preview (not saved)"
    tail = ("\n\nSave: <code>/emojipack link apply</code>" if mode == "preview" else "") + (
        f"\n\nStill plain: {', '.join(miss)}" if miss else "\n\nEvery slot is covered."
    )
    await m.answer(f"{head}\nMatched <b>{len(mp)}/{len(T.SLOTS)}</b> · duplicates ignored: {dups}\n\n{pairs}{tail}")


async def apply_default_theme(bot: Bot, only_missing: bool = False):
    maps, notes = {}, []
    for name in T.THEME_PACKS:
        try:
            title, mp, _, _ = await build_ui_map(bot, name)
        except Exception as e:
            notes.append(f"{name}: {esc(e)}")
            continue
        if isinstance(mp, dict) and mp:
            maps[name] = mp
            notes.append(f"{esc(title)}: {len(mp)}")
        else:
            notes.append(f"{esc(title)}: skipped (logo pack)")
    final = {}
    for slot in T.SLOTS:
        if only_missing and EMO.get(slot):
            continue  # keep what the admin already chose
        for n in T.THEME_PREF.get(slot, []) + T.THEME_PACKS:
            if n in maps and slot in maps[n]:
                final[slot] = maps[n][slot]
                break
    if final:
        if not only_missing:
            EMO.clear()
        EMO.update(final)
        CE["on"], CE["fail"] = True, 0
        await save_emoji()
    return final, notes


@router.message(Command("emojitheme"))
async def cmd_emojitheme(m: Message):
    """One tap: Finance + News + Effect + VariousAnimations9 + TON + Taj + ZeroX packs → best match for every slot."""
    if not is_admin(m.from_user.id):
        return
    await m.answer("Theme laga raha hu…")
    final, notes = await apply_default_theme(m.bot)
    miss = [s for s in T.SLOTS if s not in final]
    await m.answer(
        f"Animated: <b>{len(final)}/{len(T.SLOTS)}</b>\n" + "\n".join(notes)
        + (f"\n\nStill plain: {', '.join(miss)}" if miss else "\n\nAll covered.")
        + "\n\nChange any slot: Admin → Emoji theme"
    )


@router.message(Command("emojiauto"))
async def cmd_emojiauto(m: Message, command: CommandObject):
    """/emojiauto <link1> <link2> … -> for every slot, take the first pack that has it (or a close match)."""
    if not is_admin(m.from_user.id):
        return
    links = (command.args or "").split()
    if not links:
        return await m.answer("Usage: <code>/emojiauto &lt;pack link 1&gt; &lt;pack link 2&gt; …</code>\nPacks earlier in the list win.")
    final: dict[str, str] = {}
    notes = []
    for ln in links:
        try:
            title, mp, _, _ = await build_ui_map(m.bot, _pack_name(ln))
        except Exception as e:
            notes.append(f"{esc(ln)}: {esc(e)}")
            continue
        if not isinstance(mp, dict) or not mp:
            notes.append(f"{esc(title)}: skipped (logo pack or no matches)")
            continue
        n = 0
        for k, v in mp.items():
            if k not in final:
                final[k] = v
                n += 1
        notes.append(f"{esc(title)}: {n} slots")
    if not final:
        return await m.answer("Nothing matched.\n" + "\n".join(notes))
    EMO.clear()
    EMO.update(final)
    CE["on"], CE["fail"] = True, 0
    await save_emoji()
    miss = [s for s in T.SLOTS if s not in EMO]
    await m.answer(
        f"Animated: <b>{len(T.SLOTS) - len(miss)}/{len(T.SLOTS)}</b>\n" + "\n".join(notes)
        + (f"\n\nStill plain: {', '.join(miss)}" if miss else "\n\nEverything is animated.")
    )


@router.message(Command("emojiadd"))
async def cmd_emojiadd(m: Message):
    """/emojiadd <premium emoji…> : each premium emoji fills the slot whose plain emoji it is (💰 → wallet, 🛍 → shop …)."""
    if not is_admin(m.from_user.id):
        return
    found = {}
    for ent in m.entities or []:
        if ent.type == "custom_emoji" and ent.custom_emoji_id:
            g = T.base(ent.extract_from(m.text or ""))
            for slot in T.SLOTS:
                if g in [T.base(x) for x in T.SLOT_MATCH[slot]]:
                    found[slot] = ent.custom_emoji_id
                    break
    if not found:
        return await m.answer("Usage: /emojiadd followed by premium emoji, e.g. <code>/emojiadd</code> + premium 🛍 💰 ✅\nOr pick visually: Admin → Emoji theme.")
    EMO.update(found)
    CE["on"], CE["fail"] = True, 0
    await save_emoji()
    await m.answer(f"Saved {len(found)} slots: {', '.join(found)}")


@router.message(Command("emojioff"))
async def cmd_emojioff(m: Message):
    if is_admin(m.from_user.id):
        CE["on"] = False
        await save_emoji()
        await m.answer("Animated emoji: off")


@router.message(Command("emojion"))
async def cmd_emojion(m: Message):
    if is_admin(m.from_user.id):
        CE["on"], CE["fail"] = True, 0
        await save_emoji()
        await m.answer(f"Animated emoji: on ({len(EMO)} slots mapped)")


@router.message(Command("emojireset"))
async def cmd_emojireset(m: Message):
    if is_admin(m.from_user.id):
        EMO.clear()
        await save_emoji()
        await m.answer("Emoji map cleared.")


@router.message(Command("emojilist"))
async def cmd_emojilist(m: Message):
    if not is_admin(m.from_user.id):
        return
    if not EMO:
        return await m.answer("No animated emoji set. Use Admin → Emoji theme or /emojitheme")
    lines = [f'<code>{s}</code> → <tg-emoji emoji-id="{EMO[s]}">{T.GLYPH[s]}</tg-emoji>' if s in EMO else f"<code>{s}</code> → plain" for s in T.SLOTS]
    await m.answer("<b>Emoji slots</b>\n" + "\n".join(lines) + "\n\nRemove one: <code>/emojidel shop</code>")


@router.message(Command("emojidel"))
async def cmd_emojidel(m: Message, command: CommandObject):
    if not is_admin(m.from_user.id):
        return
    txt = (command.args or "").lower()
    gone = []
    for s in list(EMO):
        if s in txt.split() or any(g in txt for g in [T.GLYPH[s], *T.SLOT_MATCH[s]]):
            EMO.pop(s)
            gone.append(s)
    if not gone:
        return await m.answer("Usage: /emojidel shop wallet (slot names)")
    await save_emoji()
    await m.answer(f"Removed: {', '.join(gone)}")


# ───────────────────────── brand logo commands (kept) ─────────────────────────
def _u16(text: str, a: int, b: int) -> str:
    return text.encode("utf-16-le")[a * 2 : b * 2].decode("utf-16-le", "ignore")


@router.message(Command("brand"))
async def cmd_brand(m: Message):
    """/brand telegram <logo> instagram <logo> chatgpt <logo> …  (logo = premium emoji from any pack)"""
    if not is_admin(m.from_user.id):
        return
    text = m.text or ""
    ents = sorted((e for e in (m.entities or []) if e.type == "custom_emoji" and e.custom_emoji_id), key=lambda e: e.offset)
    prev, added = len("/brand".encode("utf-16-le")) // 2, {}
    for e in ents:
        word = _u16(text, prev, e.offset).split()
        prev = e.offset + e.length
        if word:
            kw = re.sub(r"[^\w+.-]", "", word[-1].lower())
            if kw:
                added[kw] = e.custom_emoji_id
    if not added:
        return await m.answer(
            "Usage: <code>/brand telegram</code> + Telegram logo emoji, then more pairs in the same message:\n"
            "<code>/brand telegram [logo] instagram [logo] chatgpt [logo]</code>\n\n"
            "Keyword = any word in the product name. Easier: Admin → Logos."
        )
    BRANDS.update(added)
    CE["on"] = True
    await save_brands()
    await m.answer(f"Logos saved: <b>{', '.join(added)}</b>")


def parse_brandpack(tokens: list[str], n: int) -> tuple[dict[str, int], list[str]]:
    """tokens after the pack link → ({keyword: 1-based index}, [problems]).
    'telegram instagram' = pack emoji #1, #2 in order. 'chatgpt:7' = emoji #7 (next plain keyword continues from #8)."""
    out: dict[str, int] = {}
    bad: list[str] = []
    nxt = 1
    for tok in tokens:
        kw, _, num = tok.partition(":")
        kw = re.sub(r"[^\w+.-]", "", kw.lower())
        if not kw:
            continue
        if num:
            if not num.isdigit():
                bad.append(f"{tok} (number galat)")
                continue
            nxt = int(num)
        if not 1 <= nxt <= n:
            bad.append(f"{kw} (pack me #{nxt} nahi hai, total {n})")
            nxt += 1
            continue
        out[kw] = nxt
        nxt += 1
    return out, bad


@router.message(Command("brandpack"))
async def cmd_brandpack(m: Message, command: CommandObject):
    """/brandpack <pack link>                      → numbered preview of the pack
       /brandpack <pack link> telegram instagram … → keywords get emoji #1, #2 … in pack order
       /brandpack <pack link> telegram instagram:5 chatgpt → 'word:N' picks emoji #N explicitly"""
    if not is_admin(m.from_user.id):
        return
    arg = (command.args or "").split()
    if not arg:
        return await m.answer(
            "Usage:\n<code>/brandpack &lt;pack link&gt;</code> — numbered preview\n"
            "<code>/brandpack &lt;pack link&gt; telegram instagram chatgpt</code> — emoji #1, #2, #3 in order\n"
            "<code>/brandpack &lt;pack link&gt; telegram instagram:5 chatgpt</code> — <code>word:N</code> picks emoji #N, next words continue from N+1"
        )
    name = _pack_name(arg[0])
    try:
        st = await m.bot.get_sticker_set(name)
    except Exception as e:
        return await m.answer(f"Pack not found: {esc(e)}")
    cust = [sk for sk in st.stickers if sk.custom_emoji_id]
    if not cust:
        return await m.answer("That is not a custom <b>emoji</b> pack.")

    if len(arg) == 1:  # preview mode
        await m.answer(f"<b>{esc(st.title)}</b> — {len(cust)} emoji. Number = index for <code>word:N</code>.")
        for i in range(0, len(cust), 25):
            chunk = cust[i : i + 25]
            rich = "  ".join(f'{i + j + 1}.<tg-emoji emoji-id="{sk.custom_emoji_id}">{sk.emoji or "🔹"}</tg-emoji>' for j, sk in enumerate(chunk))
            plain = "  ".join(f"{i + j + 1}.{sk.emoji or '🔹'}" for j, sk in enumerate(chunk))
            try:
                await m.answer(rich)
            except Exception:
                await m.answer(plain)
        return await m.answer(
            "Ab mapping bhejo:\n"
            f"<code>/brandpack {esc(arg[0])} telegram instagram chatgpt</code>\n"
            "(pack ke order me #1, #2, #3). Beech se chunna ho to <code>chatgpt:7</code>."
        )

    mapping, bad = parse_brandpack(arg[1:], len(cust))
    if not mapping:
        return await m.answer("Koi valid keyword nahi mila.\n" + "\n".join(bad))
    BRANDS.update({kw: cust[i - 1].custom_emoji_id for kw, i in mapping.items()})
    CE["on"] = True
    await save_brands()
    await m.answer(
        f"<b>{len(mapping)}</b> logos saved from <b>{esc(st.title)}</b>:\n"
        + ", ".join(f"{k}→#{i}" for k, i in mapping.items())
        + ("\n\nSkipped: " + ", ".join(esc(b) for b in bad) if bad else "")
        + "\n\nCheck: /brands"
    )


# One-tap preset: the mappings below were read off the two packs' /brandpack previews.
BRAND_PRESETS = {'ApplicationEmoji': {'booking': 1, 'bilibili': 3, 'discord': 5, 'facebook': 6, 'instagram': 11, 'kakaotalk': 12, 'messenger': 17, 'odnoklassniki': 19, 'qq': 21, 'quora': 22, 'reddit': 23, 'signal': 24, 'skype': 25, 'snapchat': 26, 'telegram': 27, 'threads': 28, 'tiktok': 29, 'tinder': 30, 'tumblr': 32, 'twitch': 33, 'viber': 34, 'vimeo': 35, 'vk': 36, 'wechat': 38, 'weibo': 39, 'whatsapp': 41, 'twitter': 42, 'xiaohongshu': 43, 'youtube': 44, 'zoom': 47, 'apple': 49, 'disney': 50, 'hulu': 51, 'imdb': 52, 'netflix': 56, 'shazam': 63, 'soundcloud': 64, 'spotify': 65, 'behance': 68, 'dribbble': 71, 'flickr': 72, 'github': 74, 'gitlab': 75, 'linkedin': 77, 'pinterest': 80, 'upwork': 81, 'bitcoin': 82, 'ethereum': 83, 'tether': 85, 'mastercard': 86, 'paypal': 88, 'airbnb': 89, 'evernote': 90, 'notion': 92, 'slack': 93, 'wikipedia': 95, 'animate': 97, 'audition': 98, 'photoshop': 99, 'illustrator': 100, 'indesign': 101, 'premiere': 102, 'davinci': 103, 'capcut': 104, 'figma': 108, 'sketch': 109, 'blender': 112, 'unreal': 117, 'chatgpt': 118, 'office': 119, 'midjourney': 120, 'chrome': 122, 'firefox': 124, 'opera': 125, 'safari': 126, 'dropbox': 130, 'gmail': 132, 'java': 137, 'javascript': 138, 'python': 139, 'sublime': 141, 'windows': 145, 'playstation': 146, 'xbox': 147, 'steam': 148}, 'streaming_emojis': {'hbo': 1, 'prime': 3, 'pluto': 5, 'telecine': 10, 'globoplay': 13, 'claro': 19, 'dazn': 25, 'star+': 26, 'starz': 30, 'crunchyroll': 31, 'looke': 34, 'paramount': 36, 'plex': 47, 'discovery': 50, 'oldflix': 53, 'kodi': 69, 'tunein': 74, 'deezer': 82, 'filmbox': 85, 'tidal': 93}}
BRAND_REMOVE = ["amazon"]  # would beat "prime" on Prime Video (longer keyword wins)


BRAND_ALIASES = {"gpt": "chatgpt", "openai": "chatgpt", "insta": "instagram", "yt": "youtube", "primevideo": "prime",
                 "prime video": "prime", "ig": "instagram", "tg": "telegram", "x.com": "twitter", "disney+": "disney"}


async def apply_brand_presets(bot: Bot):
    """Maps every built-in logo (both emoji packs) + aliases. Returns (total, notes)."""
    total, notes = 0, []
    for pack, mp in BRAND_PRESETS.items():
        try:
            st = await bot.get_sticker_set(pack)
        except Exception as e:
            notes.append(f"{pack}: {esc(e)}")
            continue
        cust = [sk for sk in st.stickers if sk.custom_emoji_id]
        ok = 0
        for kw, i in mp.items():
            if 1 <= i <= len(cust):
                BRANDS[kw] = cust[i - 1].custom_emoji_id
                ok += 1
        total += ok
        notes.append(f"{esc(st.title)}: {ok}/{len(mp)}")
    for al, kw in BRAND_ALIASES.items():
        if kw in BRANDS:
            BRANDS.setdefault(al, BRANDS[kw])
    for kw in BRAND_REMOVE:
        BRANDS.pop(kw, None)
    if total:
        CE["on"] = True
        await save_brands()
    return total, notes


@router.message(Command("brandall"))
async def cmd_brandall(m: Message):
    """/brandall → re-applies every built-in logo mapping (also runs automatically on first start)."""
    if not is_admin(m.from_user.id):
        return
    await m.answer("Logos laga raha hu…")
    total, notes = await apply_brand_presets(m.bot)
    await m.answer(f"<b>{total}</b> logos saved.\n" + "\n".join(notes) + "\n\nCheck: /brands")


@router.message(Command("brands"))
async def cmd_brands(m: Message):
    if not is_admin(m.from_user.id):
        return
    try:
        prods = await get_products(force=True)
    except Exception:
        prods = {}
    lines = [f"{brand_tag(p) if brand_id(p) else '▫️'} {esc(nice(p['name']))}" for p in prods.values()]
    await m.answer(
        f"<b>Logos</b>: {len(BRANDS)} keywords ({', '.join(BRANDS) or 'none'})\n\n"
        + ("\n".join(lines[:60]) if lines else "No products.")
        + "\n\n▫️ = no logo yet. Add: Admin → Logos, or /brand keyword + logo. Remove: /branddel keyword"
    )


@router.message(Command("branddel"))
async def cmd_branddel(m: Message, command: CommandObject):
    if not is_admin(m.from_user.id):
        return
    kws = [k.lower() for k in (command.args or "").split()]
    gone = [k for k in kws if BRANDS.pop(k, None)]
    if not gone:
        return await m.answer("Usage: /branddel keyword")
    await save_brands()
    await m.answer(f"Removed: {', '.join(gone)}")


@router.message(Command("rawproduct"))
async def cmd_rawproduct(m: Message):
    """Shows what the supplier API actually sends for one product (icon/logo/category fields)."""
    if not is_admin(m.from_user.id):
        return
    prods = await get_products(force=True)
    if not prods:
        return await m.answer("No products.")
    p = next(iter(prods.values()))
    await m.answer("<pre>" + esc(json.dumps(p.get("raw"), indent=1, ensure_ascii=False, default=str)[:3000]) + "</pre>")


# ───────────────────────── per-product "how to use" guide (admin) ─────────────────────────
async def _save_howto():
    await db.set_setting("howto", json.dumps(HOWTO, ensure_ascii=False))


@router.message(Command("sethowto"))
async def cmd_sethowto(m: Message, command: CommandObject):
    """/sethowto <product_key> <guide...>  (several lines and Telegram bold/italic/links are fine)."""
    if not is_admin(m.from_user.id):
        return
    html_, n_emoji = entities_html(m.text or "", m.entities)
    body = re.sub(r"^/sethowto(@\w+)?\s+", "", html_, count=1)
    parts = body.split(None, 1)
    if len(parts) < 2:
        return await m.answer("Usage: <code>/sethowto &lt;product_key&gt; &lt;guide text&gt;</code>\n"
                              "Write the guide on several lines if you like; bold/italic/links work.\n"
                              "Find product keys with /markups. Example:\n<code>/sethowto crunchyroll_1m 1. Open the link in Chrome\n2. Log in with a fresh account</code>")
    key, text = parts[0], parts[1].strip()
    if len(text) > 3200:
        return await m.answer("Too long. Keep it under 3200 characters.")
    try:  # send it to the admin first: broken formatting is caught here, not on a customer's screen
        await m.answer(f"\U0001F4D6 <b>How to use</b>\n\n{text}", disable_web_page_preview=True)
    except Exception as e:
        return await m.answer(f"{E('warning')} The text has broken formatting, nothing was saved.\n<code>{esc(str(e)[:200])}</code>")
    HOWTO[key] = text
    await _save_howto()
    known = key in _cache["data"] or stock.local(key)
    await m.answer(f"{E('success')} Saved for <code>{esc(key)}</code>. Buyers see it on the product page (How to Use), before paying (Terms of Service) and under <b>Details</b> on the delivery message (above is the preview). Premium emoji kept: {n_emoji}."
                   + ("" if known else "\n<i>Note: this key is not in the current catalog. Check it with /markups.</i>"))


@router.message(Command("delhowto"))
async def cmd_delhowto(m: Message, command: CommandObject):
    if not is_admin(m.from_user.id) or not command.args:
        return
    key = command.args.strip()
    if HOWTO.pop(key, None) is None:
        return await m.answer("No guide was set for that key.")
    await _save_howto()
    await m.answer(f"Removed the guide for <code>{esc(key)}</code>.")


@router.message(Command("howtos"))
async def cmd_howtos(m: Message):
    if not is_admin(m.from_user.id):
        return
    if not HOWTO:
        return await m.answer("No guides yet. Add one with /sethowto &lt;product_key&gt; &lt;text&gt;.")
    lines = [f"• <code>{esc(k)}</code> · {len(v)} chars" for k, v in HOWTO.items()]
    await m.answer("<b>How-to guides</b>\n" + "\n".join(lines) + "\n\nPreview: /howto &lt;key&gt; · Remove: /delhowto &lt;key&gt;")


@router.message(Command("howto"))
async def cmd_howto_preview(m: Message, command: CommandObject):
    if not is_admin(m.from_user.id) or not command.args:
        return
    t = HOWTO.get(command.args.strip())
    await m.answer(f"\U0001F4D6 <b>How to use</b>\n\n{t}" if t else "No guide for that key.", disable_web_page_preview=True)


# ───────────────────────── per-product markup (admin) ─────────────────────────
@router.message(Command("setmarkup"))
async def cmd_setmarkup(m: Message, command: CommandObject):
    if not is_admin(m.from_user.id):
        return
    parts = (command.args or "").split()
    try:
        pct = Decimal(parts[1])
        assert len(parts) == 2 and pct >= 0
    except Exception:
        return await m.answer("Usage: /setmarkup &lt;product_key&gt; &lt;percent&gt;\nExample: /setmarkup gemini_link 35")
    if stock.local(parts[0]):
        return await m.answer("Set the fixed selling price in /stock.")
    await pricing.save(db, MARKUPS, parts[0], "percent", pct)
    await m.answer(f"Markup for <code>{esc(parts[0])}</code> = <b>{pct.normalize():f}%</b>")


@router.message(Command("delmarkup"))
async def cmd_delmarkup(m: Message, command: CommandObject):
    if not is_admin(m.from_user.id) or not command.args:
        return
    await pricing.save(db, MARKUPS, command.args.strip(), "reset")
    await m.answer(f"Reset to default ({C.MARKUP_PERCENT.normalize():f}%).")


@router.message(Command("markups"))
async def cmd_markups(m: Message):
    if not is_admin(m.from_user.id):
        return
    lines = [f"Default: <b>{C.MARKUP_PERCENT.normalize():f}%</b>"]
    try:
        prods = await get_products()
        lines += [f"• <code>{esc(k)}</code> ({esc(nice(p['name']))}): <b>{pricing.label(k, MARKUPS, C.MARKUP_PERCENT)}</b>" for k, p in prods.items() if not stock.local(k)]
    except Exception:
        lines += [f"• <code>{esc(k)}</code>: <b>{pricing.label(k, MARKUPS, C.MARKUP_PERCENT)}</b>" for k in MARKUPS.keys() | pricing.FIXED.keys()]
    await m.answer("<b>Markups</b>\n" + "\n".join(lines))


# ───────────────────────── automatic alerts: restock / price drop / new product ─────────────────────────
# No buttons for users. The bot watches the catalog and messages everyone; the admin switches each type on/off
# (Admin -> Settings, or the web panel). Last-known stock/price is kept in the DB so a restart never re-sends.
ALERT_EVERY = 180            # seconds between checks
ALERT_COOLDOWN = 6 * 3600    # same product + same alert type at most once per 6 h
ALERT_MIN_DROP = Decimal("3")  # % - smaller price changes are ignored
ALERT_MAX_PER_CYCLE = 15     # safety: a supplier glitch can't blast dozens of messages


def stop_btn(sid: str):
    """'Stop Alerts' (red) - callback, so one tap mutes the user's alerts without leaving the chat."""
    return sb(sid, "stop", "alerts_off", "danger")


def _alert_content(sid: str, p: dict, **extra):
    text = tidy(S.render(sid, C.BOT_NAME, brand=brand_tag(p), name=esc(nice(p["name"])), price=rs(unit_price(p)),
                         stock=f"{p['stock']:,}", max=qty_limit(p), **extra))
    if sid == "alert_stock":  # like CupponHub: green "Buy <product>" with the product logo, red "Stop Alerts"
        mk = kb([sb(sid, "buy", f"p:{p['key']}", "success", icon=(brand_id(p) or None), name=short(nice(p["name"]), 40),
                    price=rs(unit_price(p)), total=f"{p['stock']:,}")],
                [stop_btn(sid)])
    else:
        logo = T.CHATGPT_LOGO if T.chatgpt_brand(p) and S.icon_is_on(sid, "buy") else None
        mk = kb([sb(sid, "buy", f"p:{p['key']}", "primary", icon=logo)],
                [sb(sid, "shop", "shop")] if sid != "alert_restock" else None,  # restock alert: only the Buy button
                [stop_btn(sid)])
    return text, mk


def _render_resend(sid, product, **extra):
    # The old discount only applies at the original sale price.
    if sid == "alert_price" and extra.get("new") != rs(unit_price(product)):
        raise broadcasts.InvalidAction("The sale price has changed. This price drop is no longer current.")
    return _alert_content(sid, product, **extra)


async def _broadcast_alert(bot: Bot, sid: str, p: dict, **extra) -> int:
    text, mk = _alert_content(sid, p, **extra)
    ids = await db.all_user_ids(alerts_only=True)
    if not ids:
        return 0
    row = await ProductAlerts(db, bot).publish(sid, p, extra, text, mk, ids)
    return row["sent"]


# The original automatic alert did not record Telegram message IDs. Only offer
# a new, explicitly confirmed delivery, never a best-guess deletion.
_gpt_preview = {}


async def _gpt_listing():
    own = await stock.catalog(db)
    matches = [p for p in own.values() if stock.local(p["key"]) and p["stock"] > 0
               and re.fullmatch(r"chat ?gpt business 1 ?m(?:onth)?(?: (?:redeem|reedem) link)?",
                                re.sub(r"[\s_-]+", " ", p["name"]).strip(), re.I)]
    return matches[0] if len(matches) == 1 else None


@router.message(Command("fixchatgpt"))
async def cmd_fixchatgpt(m: Message, broadcast_manager: broadcasts.Manager):
    if m.chat.type != "private" or not is_admin(m.from_user.id):
        return
    if broadcast_manager.busy:
        return await m.answer("Another broadcast is in progress. Try again after it finishes.")
    uid = m.from_user.id
    _gpt_preview.pop(uid, None)
    p = await _gpt_listing()
    if not p:
        return await m.answer("Need exactly one active ChatGPT Business 1 Month listing in My Products with stock.")
    text, markup = _alert_content("alert_new", p)
    if T.CHATGPT_LOGO not in text or not T.CE["on"]:
        return await m.answer("Check premium emojis and the {brand} field in the new product alert template.")
    audience = set(await db.all_user_ids(alerts_only=True))
    if not audience:
        return await m.answer("Nobody currently has product alerts enabled.")
    preview = await m.answer(text, reply_markup=markup.model_copy(deep=True))
    if not any(e.custom_emoji_id == T.CHATGPT_LOGO for e in preview.entities or []):
        return await m.answer("Telegram did not show the ChatGPT emoji. No alert sent.")
    token = uuid.uuid4().hex
    _gpt_preview[uid] = (token, time.monotonic() + 300, p["key"], text, markup, audience)
    await m.answer(
        f"<b>Preview above</b> · My Products · <code>{esc(p['key'])}</code>\n"
        "The old alert can't be deleted without its message IDs. This is a separate message "
        "for current alert subscribers. Some may see both. Confirm within 5 minutes.",
        reply_markup=kb([btn(f"Send to up to {len(audience):,} subscribers", "gptsend:" + token, "primary")]))


@router.callback_query(F.data.startswith("gptsend:"))
async def cb_send_chatgpt(cb: CallbackQuery, broadcast_manager: broadcasts.Manager):
    if not await _guard(cb) or not cb.message or cb.message.chat.type != "private":
        return
    uid = cb.from_user.id
    pending = _gpt_preview.get(uid)
    if (cb.message.chat.id != uid or not pending or pending[0] != cb.data.removeprefix("gptsend:")
            or pending[1] <= time.monotonic()):
        return await cb.answer("Inactive preview. Use /fixchatgpt to review again.", show_alert=True)
    if broadcast_manager.busy:
        return await cb.answer("Another broadcast is in progress.", show_alert=True)
    # Consume before yielding so repeated taps or concurrent admins cannot send twice.
    _gpt_preview.clear()
    broadcast_manager.start(_bg, _deliver_gpt_alert, cb.message, broadcast_manager, pending)
    await cb.answer()


async def _deliver_gpt_alert(message: Message, manager: broadcasts.Manager, pending):
    _, _, key, text, markup, audience = pending
    try:
        p = await _gpt_listing()
        if not p or p["key"] != key or _alert_content("alert_new", p) != (text, markup):
            return await message.edit_text("The listing or alert changed. Review again with /fixchatgpt.")
        ids = [u for u in await db.all_user_ids(alerts_only=True) if u in audience]
        await message.edit_text(f"Sending the corrected alert to {len(ids):,} subscribers…")
        row = await ProductAlerts(db, manager.bot).publish("alert_new", p, {}, text, markup, ids, correction=True)
    except Exception:
        log.exception("Corrected product alert stopped")
        return await message.edit_text("Delivery interrupted. Check Web Admin → Product Alert History before retrying.")
    await message.edit_text(f"Corrected alert · {row['sent']:,} sent · {row['failed']:,} failed.\n"
                            "The earlier alert was not deleted.")


async def run_alerts(bot: Bot):
    prods = await get_products()
    raw = await db.get_setting("alert_state")
    first = not raw  # very first run only records the catalog - nobody gets a flood
    try:
        st = json.loads(raw) if raw else {}
    except ValueError:
        st, first = {}, True
    now, events, changed = time.time(), [], first
    for key, p in prods.items():
        if stock.local(key):
            continue
        if "_supplier" in p:
            # The private stock queue handles this listing. Remember the supplier
            # baseline so switching back cannot trigger a second launch alert.
            api_product = p["_supplier"]
            current = {"s": int(api_product["stock"] > 0), "p": str(unit_price(api_product)),
                       "n": int(api_product["stock"])}
            previous = st.get(key, {})
            if any(previous.get(k) != v for k, v in current.items()):
                st[key] = {**previous, **current}
                changed = True
            continue
        price, in_stock = unit_price(p), 1 if p["stock"] > 0 else 0
        cur = st.get(key)
        if cur is None:
            st[key] = {"s": in_stock, "p": str(price), "n": int(p["stock"])}
            changed = True
            if not first and in_stock and not p.get("_aliases"):
                events.append(("alert_new", p, {}))
            continue
        # v27 "Stock Alert!": stock went UP by >= min (reference count "n" only moves up when an alert is sent or
        # when stock falls, so small additions made during the cooldown add up into one alert)
        stock_now = int(p["stock"])
        if "n" not in cur:
            cur["n"], changed = stock_now, True
        elif stock_now < cur["n"] or not C.ALERT_STOCK:
            if cur["n"] != stock_now:
                cur["n"], changed = stock_now, True  # sales lower the reference; alerts off -> no backlog when switched on
        sent_stock = False
        if C.ALERT_STOCK and stock_now - cur["n"] >= max(1, int(C.ALERT_STOCK_MIN)):
            cool = float(C.ALERT_STOCK_COOLDOWN) * 60
            if cur["s"] == 0 or now - cur.get("ts", 0) >= cool:  # a sold-out product coming back skips the cooldown
                events.append(("alert_stock", p, {"added": f"{stock_now - cur['n']:,}", "total": f"{stock_now:,}"}))
                cur["n"], cur["ts"], changed, sent_stock = stock_now, now, True, True
        if cur["s"] == 0 and in_stock and now - cur.get("tr", 0) > ALERT_COOLDOWN:
            if not sent_stock:  # the Stock Alert already tells users it is back
                events.append(("alert_restock", p, {}))
            cur["tr"] = now
        if cur["s"] != in_stock:
            cur["s"] = in_stock
            changed = True
        try:
            ref = Decimal(cur["p"])
        except Exception:
            ref = price
        if price > ref or ref <= 0:
            cur["p"], changed = str(price), True
        elif price < ref:
            drop = (ref - price) / ref * 100
            if drop >= ALERT_MIN_DROP:  # small drifts keep adding up until they pass the threshold
                if in_stock and now - cur.get("tp", 0) > ALERT_COOLDOWN:
                    events.append(("alert_price", p, {"old": rs(ref), "new": rs(price), "drop": int(drop)}))
                    cur["tp"] = now
                cur["p"], changed = str(price), True
    if changed:
        await db.set_setting("alert_state", json.dumps(st))  # saved before sending -> a crash can't cause duplicates
    on = {"alert_restock": C.ALERT_RESTOCK, "alert_price": C.ALERT_PRICE, "alert_new": C.ALERT_NEW, "alert_stock": C.ALERT_STOCK}
    events = [e for e in events if on[e[0]]][:ALERT_MAX_PER_CYCLE]
    for sid, p, extra in events:
        n = await _broadcast_alert(bot, sid, p, **extra)
        log.info("alert %s %s -> %s users", sid, p["key"], n)


async def alert_watch(bot: Bot):
    await asyncio.sleep(30)
    while True:
        try:
            await run_alerts(bot)
        except Exception:
            log.exception("alert watcher")
        await asyncio.sleep(ALERT_EVERY)



# ───────────────────────── v27: Stop Alerts / Turn Alerts On ─────────────────────────
def _plain(t: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", t or "")).strip()


async def _alerts_set(uid: int, off: bool) -> bool:
    try:
        await db.set_alerts_off(uid, off)
        return True
    except DBError:
        log.exception("alerts toggle failed (did you run the v27 block of schema.sql?)")
        return False


def _swap_markup(mk: InlineKeyboardMarkup | None, old_cb: str, new_btn) -> InlineKeyboardMarkup | None:
    """Same keyboard, but the button with callback `old_cb` is replaced (so Buy stays and only Stop <-> Turn on changes)."""
    if not mk:
        return None
    rows = [[new_btn if b.callback_data == old_cb else b for b in row] for row in mk.inline_keyboard]
    return InlineKeyboardMarkup(inline_keyboard=rows)


@router.callback_query(F.data == "alerts_off")
async def cb_alerts_off(cb: CallbackQuery):
    """Under any alert DM: mutes the user's alerts. The Buy button stays; Stop turns into 'Turn Alerts On'."""
    if not await _alerts_set(cb.from_user.id, True):
        return await cb.answer("Please try again in a moment.", show_alert=True)
    on_btn = btn(S.label("alerts_stopped", "on"), "alerts_on", "success", icon=S.icon_for("alerts_stopped", "on") or "none")
    with suppress(Exception):
        await cb.message.edit_reply_markup(reply_markup=_swap_markup(cb.message.reply_markup, "alerts_off", on_btn))
    await cb.answer(_plain(S.render("alerts_stopped", C.BOT_NAME, name=""))[:190], show_alert=True)


@router.callback_query(F.data == "alerts_on")
async def cb_alerts_on(cb: CallbackQuery):
    if not await _alerts_set(cb.from_user.id, False):
        return await cb.answer("Please try again in a moment.", show_alert=True)
    stop = btn(S.label("alert_stock", "stop"), "alerts_off", "danger", icon=S.icon_for("alert_stock", "stop") or "none")
    with suppress(Exception):
        await cb.message.edit_reply_markup(reply_markup=_swap_markup(cb.message.reply_markup, "alerts_on", stop))
    await cb.answer(_plain(S.render("alerts_resumed", C.BOT_NAME, name=""))[:190], show_alert=True)


@router.callback_query(F.data == "alerts_on_m")
async def cb_alerts_on_msg(cb: CallbackQuery):
    """'Turn Alerts On' on the confirmation message itself (opened from the group's Stop Alerts button or /stopalerts)."""
    if not await _alerts_set(cb.from_user.id, False):
        return await cb.answer("Please try again in a moment.", show_alert=True)
    await cb.answer()
    await show(cb, S.render("alerts_resumed", C.BOT_NAME, name=esc(cb.from_user.first_name or "")),
               kb([sb("alerts_resumed", "off", "alerts_off_m")], nav()))


@router.callback_query(F.data == "alerts_off_m")
async def cb_alerts_off_msg(cb: CallbackQuery):
    if not await _alerts_set(cb.from_user.id, True):
        return await cb.answer("Please try again in a moment.", show_alert=True)
    await cb.answer()
    await show(cb, S.render("alerts_stopped", C.BOT_NAME, name=esc(cb.from_user.first_name or "")),
               kb([sb("alerts_stopped", "on", "alerts_on_m", "success")], nav()))


@router.message(Command("stopalerts"))
async def cmd_stopalerts(m: Message):
    if m.chat.type == "private" and await _alerts_set(m.from_user.id, True):
        await m.answer(S.render("alerts_stopped", C.BOT_NAME, name=esc(m.from_user.first_name or "")),
                       reply_markup=kb([sb("alerts_stopped", "on", "alerts_on_m", "success")], nav()))


@router.message(Command("startalerts"))
async def cmd_startalerts(m: Message):
    if m.chat.type == "private" and await _alerts_set(m.from_user.id, False):
        await m.answer(S.render("alerts_resumed", C.BOT_NAME, name=esc(m.from_user.first_name or "")),
                       reply_markup=kb([sb("alerts_resumed", "off", "alerts_off_m")], nav()))


# ───────────────────────── v27: join-the-group messages ─────────────────────────
# New user: message ~1 min after the first /start (JOIN_DELAY). Existing users who never joined: one reminder.
# Everything is checked against the real group membership (feed group, /setfeed), nobody inside gets a message.
# A background worker does it (not a timer per user), so a restart can never lose or repeat a message.
JOIN_INFO = {"chat": None, "ts": 0.0, "link": "", "title": "", "members": ""}
_join_err = {"t": 0.0}


def join_chat():
    return feed.CFG.get("chat")


def admin_group_targets() -> list[tuple[str, object, int | None]]:
    """(label, chat id, topic id) of the groups/channels the web admin can broadcast to."""
    out: list[tuple[str, object, int | None]] = []
    if join_chat():
        out.append(("Main group (feed group)", join_chat(), feed.CFG.get("topic")))
    for e_ in FJ_EXTRA:
        out.append((str(e_.get("label") or e_["chat"]), e_["chat"], None))
    return out


async def join_info(bot: Bot, force: bool = False) -> tuple[str, str, str]:
    """(invite link, group title, member count text). Cached 10 min; the link is created once and saved."""
    chat = join_chat()
    if not chat:
        return C.JOIN_LINK, "", ""
    now = time.time()
    # Every Join button must lead to the same chat as getChatMember.

    same = JOIN_INFO["chat"] == chat
    if same and not force and JOIN_INFO["ts"] and now - JOIN_INFO["ts"] < 600:
        return JOIN_INFO["link"] or C.JOIN_LINK, JOIN_INFO["title"], JOIN_INFO["members"]
    title, link, members = "", "", ""
    try:
        info = await bot.get_chat(chat)
        title = info.title or title
        link = (f"https://t.me/{info.username}" if getattr(info, "username", None) else "") or getattr(info, "invite_link", "") or link
        if not link:
            link = (await db.get_setting(f"join_link_auto_{chat}")) or ""
        if not link and not C.JOIN_LINK:  # private group: create ONE extra invite link (the group's own link is not revoked)
            link = (await bot.create_chat_invite_link(chat, name=f"{C.BOT_NAME} bot")).invite_link
            await db.set_setting(f"join_link_auto_{chat}", link)
        with suppress(Exception):
            members = f"{await bot.get_chat_member_count(chat):,}"
    except Exception as ex:
        log.warning("join_info failed: %r", ex)
        if same:
            return JOIN_INFO["link"] or C.JOIN_LINK, JOIN_INFO["title"], JOIN_INFO["members"]
        return link or C.JOIN_LINK, title, members
    JOIN_INFO.update(chat=chat, ts=now, link=link, title=title, members=members)
    return link or C.JOIN_LINK, title, members


async def is_member(bot: Bot, uid: int, chat=None, *, confirm=False) -> bool:
    target = fj_chat_id(chat if chat is not None else join_chat())
    # A just-completed join can take a moment to appear in getChatMember.
    for attempt in range(2 if confirm else 1):
        try:
            cm = await bot.get_chat_member(target, uid)
        except TelegramBadRequest as ex:
            low = str(ex).lower()
            if "user not found" not in low and "participant_id_invalid" not in low:
                raise
            cm = None
        if cm is not None:
            if cm.status in ("creator", "administrator", "member"):
                return True
            if cm.status == "restricted":
                # Muted members can join before Telegram updates is_member.
                if cm.is_member or not confirm or attempt:
                    return bool(cm.is_member)
            elif cm.status == "kicked":
                return False
            elif cm.status != "left":
                raise RuntimeError("Unknown Telegram membership status")
        if not confirm:
            return False
        if not attempt:
            await asyncio.sleep(1)
    # An independent, live Telegram result can resolve a stale 'left' response.
    verified = await membership.second_check(bot, target, uid)
    if verified is not None:
        return verified
    own = await bot.get_chat_member(target, bot.id)
    if own.status not in ("creator", "administrator"):
        raise RuntimeError(f"Bot needs admin access to verify membership in {target}")
    if cm is None:
        raise RuntimeError("Telegram could not resolve the participant")
    return False


FJ_OK: dict[int, float] = {}  # uid -> until when the membership check is trusted (seconds epoch)
FJ_TTL = 300
FJ_EXTRA: list[dict] = []  # extra channels / groups: {"chat": "@name" | -100123, "label": "Join Channel", "link": "https://t.me/..."}  (settings "fj_extra")


async def save_fj():
    await db.set_setting("fj_extra", json.dumps(FJ_EXTRA, ensure_ascii=False))


def fj_chat_id(x):
    x = str(x).strip()
    return int(x) if re.fullmatch(r"-?\d+", x) else x


async def fj_link(bot: Bot, e: dict) -> str:
    """Invite link of an extra chat: the one you typed, else t.me/username, else one auto-created invite link (saved)."""
    if e.get("link"):
        return e["link"]
    chat = fj_chat_id(e["chat"])
    info = await bot.get_chat(chat)
    link = f"https://t.me/{info.username}" if getattr(info, "username", None) else (getattr(info, "invite_link", "") or "")
    if not link:
        link = (await bot.create_chat_invite_link(chat, name=f"{C.BOT_NAME} bot")).invite_link
    e["link"] = link
    await save_fj()
    return link


async def fj_missing(bot: Bot, uid: int, strict=False, *, confirm=False, main_only=False) -> list[dict]:
    """Every required chat the user has NOT joined: [{"label", "link", "main": bool}]. A chat that cannot be checked is skipped (fail open)."""
    out = []
    if strict and not (join_chat() or FJ_EXTRA):
        raise RuntimeError("No required chats")
    if join_chat():
        try:
            if not await is_member(bot, uid, confirm=confirm):
                link, _t, _m = await join_info(bot)
                if strict and not link:
                    raise RuntimeError("No group invite link")
                if link:
                    out.append({"label": None, "link": link, "main": True})
        except Exception as ex:
            if strict or confirm:
                raise
            await _fj_warn(bot, "main group", ex)
    if main_only:
        return out
    for e in list(FJ_EXTRA):
        try:
            if not await is_member(bot, uid, fj_chat_id(e["chat"]), confirm=confirm):
                out.append({"label": e.get("label") or "Join Channel", "link": await fj_link(bot, e), "main": False})
        except Exception as ex:
            if strict or confirm:
                raise
            await _fj_warn(bot, str(e.get("chat")), ex)
    return out


async def _fj_warn(bot: Bot, what: str, ex):
    log.warning("force join check failed (%s): %r", what, ex)
    if time.time() - _join_err["t"] > 3600:
        _join_err["t"] = time.time()
        with suppress(Exception):
            await notify_admins(bot, f"<b>Force join can't check {esc(what)}</b>\n<code>{esc(str(ex)[:200])}</code>\nThat chat is skipped (users are let in). Make the bot an <b>admin</b> there.")


def fj_markup(missing: list[dict]):
    rows = []
    for m_ in missing:
        if m_["main"]:
            rows.append([sb("force_join", "join", None, "primary", url=m_["link"])])
        else:
            rows.append([btn(m_["label"], None, "primary", url=m_["link"], icon="diamond")])
    rows.append([sb("force_join", "check", "joinchk")])
    return kb(*rows)


def invites_ready():
    return C.telegram_base_url().startswith("https://") and bool(join_chat() or FJ_EXTRA)


def required_chats():
    return [fj_chat_id(chat) for _, chat, _ in admin_group_targets() if chat]


def has_left(member):
    return member.status in ("left", "kicked") or (
        member.status == "restricted" and not member.is_member)


async def revoke_guest(bot, uid, when, chat):
    result = await db._req("POST", "/rpc/revoke_invite",
                           body={"p_guest": uid, "p_left_at": when.isoformat(), "p_chat": str(chat).lower()})
    if result and result["unused"]:
        with suppress(Exception):
            await bot.send_message(result["owner"],
                "<b>Referral balance updated</b>\n\nA friend left a required chat. "
                f"We removed <b>{invites.amount(result['unused'])}</b> of unused credit from that invite. "
                "Past purchases are unchanged.", reply_markup=kb([btn("View rewards", "ref")]))


@router.chat_member()
async def referral_membership(change: ChatMemberUpdated):
    if not has_left(change.new_chat_member) or has_left(change.old_chat_member):
        return
    handles = {str(change.chat.id)}
    if change.chat.username:
        handles.add("@" + change.chat.username.lower())
    chat = next((key for key in required_chats() if str(key).lower() in handles), None)
    if chat is None:
        return
    uid = change.new_chat_member.user.id
    FJ_OK.pop(uid, None)
    await revoke_guest(change.bot, uid, change.date, chat)


async def check_guest(bot, uid, enrolled=None):
    for chat in required_chats():
        if enrolled is not None and str(chat).lower() not in enrolled:
            continue
        member = await bot.get_chat_member(chat, uid)
        if has_left(member):
            # Telegram only guarantees accurate third-party lookups for chat admins.
            own = await bot.get_chat_member(chat, bot.id)
            if own.status not in ("creator", "administrator") or chat not in required_chats():
                continue
            if member.status == "left" and await membership.second_check(bot, chat, uid):
                continue
            FJ_OK.pop(uid, None)
            await revoke_guest(bot, uid, datetime.now(timezone.utc), chat)
            return
        await asyncio.sleep(.3)


async def watch_invites(bot):
    """Reconcile missed Telegram updates. Errors never count as a departure."""
    cursor = 0
    while True:
        try:
            if not required_chats() or await db.get_setting("invite_product") is None:
                await asyncio.sleep(60)
                continue
            guests = await db._req("GET", "/invite_awards", params={
                "select": "guest,required_chats", "revoked_at": "is.null", "guest": f"gt.{cursor}",
                "order": "guest.asc", "limit": 100})
            for entry in guests:
                cursor = entry["guest"]
                try:
                    if entry["required_chats"] is None:
                        # V62 has no record of which chats were required at approval.
                        # Only reconcile confirmed memberships, never assume a new chat was required.
                        enrolled = [str(chat).lower() for chat in required_chats()
                                    if await is_member(bot, cursor, chat)]
                        await db._req("PATCH", "/invite_awards",
                                      params={"guest": f"eq.{cursor}", "required_chats": "is.null"},
                                      body={"required_chats": enrolled})
                    else:
                        await check_guest(bot, cursor, entry["required_chats"])
                except TelegramRetryAfter as exc:
                    await asyncio.sleep(exc.retry_after + 1)
                except Exception:
                    log.warning("Could not recheck membership. Keeping invite active.")
                await asyncio.sleep(.5)
            if len(guests)<100:
                cursor = 0
                await asyncio.sleep(900)
        except Exception:
            log.warning("Referral reconciliation paused. Check V63 migration and database access.")
            await asyncio.sleep(300)


async def invite_captcha_passed(bot, uid, name):
    # Only the successful conditional CAPTCHA update reaches this callback.
    # Retrying a membership check must not announce this user again.
    if not is_admin(uid):
        spawn(feed.new_member(name))
    await invite_join_prompt(bot, uid)


async def invite_join_prompt(bot, uid):
    try:
        missing = await fj_missing(bot, uid, strict=True)
    except Exception:
        log.exception("Invite membership lookup failed")
        return await bot.send_message(uid, "Membership check unavailable. Please retry in a moment.",
                                      reply_markup=kb([btn("Retry verification", "joinchk")]))
    await bot.send_message(uid,
        "<b>02 / 02   ·   Community access</b>\n\n"
        "✓ Security check complete\n" +
        ("Join each community below, then confirm your membership." if missing else
         "Your memberships are ready. Tap below to finish verification."),
        reply_markup=fj_markup(missing))


async def notify_invite_reward(bot, owner, reward):
    result = await gemini.check(bot, db, owner, deliver)
    status = gemini.progress(result) if result["state"] in ("progress", "waiting") else ""
    extra = f"\n\n{E('gemini')} <b>Gemini Plus 12M</b>\n{status}" if status else ""
    with suppress(Exception):
        await bot.send_message(owner, f"<b>✓ Invite verified</b>\n\n+ <b>{invites.amount(reward)}</b> in referral credit{extra}",
                               reply_markup=kb([btn("View rewards", "ref")]))


async def invite_gate(event, u, row):
    bot = event.bot
    callback = isinstance(event, CallbackQuery)
    if callback:
        await event.answer()
    if not invites_ready():
        await bot.send_message(u.id, "Invite verification is temporarily unavailable. Try /start later.")
        return
    if not row.get("captcha_ok"):
        launch = InlineKeyboardButton(text="Open security check", web_app=WebAppInfo(url=C.telegram_base_url()+"/invite/verify"))
        await bot.send_message(u.id,
            f"<b>{esc(C.BOT_NAME)}   ·   Welcome</b>\n\n"
            "<b>01 / 02   ·   Security check</b>\n"
            "Open the Mini App and enter the six characters. Then return here to join our community.\n\n"
            "<i>We never ask for your Telegram password or login code.</i>",
            reply_markup=kb([launch], [btn("Continue", "joinchk")]))
        return
    if not callback or event.data != "joinchk":
        return await invite_join_prompt(bot, u.id)
    async def retry_panel(text, markup):
        # Keep one actionable prompt even when the user checks several times.
        if isinstance(event.message, Message) and event.message.chat.id == u.id:
            return await edit_ref(bot, (u.id, event.message.message_id, bool(event.message.photo)), text, markup)
        await bot.send_message(u.id, text, reply_markup=markup)

    try:
        chats = [str(chat).lower() for chat in required_chats()]
        missing = await fj_missing(bot, u.id, strict=True, confirm=True)
        if not chats or chats != [str(chat).lower() for chat in required_chats()]:
            return await invite_join_prompt(bot, u.id)
        if missing:
            return await retry_panel(
                "<b>Membership not confirmed yet</b>\n\n"
                "Open the chats below with the same Telegram account you used here. "
                "If your join request is pending, wait for approval. Then tap <b>I've Joined</b>.",
                fj_markup(missing))
        owner = row["invite_owner"]
        params = {"p_uid": u.id, "p_owner": owner}
        if row.get("invite_alias"):
            params["p_chats"] = chats
        reward = await db._req("POST", "/rpc/verify_invite", body=params)
    except Exception:
        log.exception("Invite verification unavailable")
        return await retry_panel("Verification is temporarily unavailable. Please retry in a moment.",
                                 kb([btn("Retry verification", "joinchk")]))
    FJ_OK[u.id] = time.time()+FJ_TTL
    spawn(db.mark_join(u.id))
    if reward:
        spawn(notify_invite_reward(bot, owner, reward))
    if not reward and not row.get("invite_alias"):
        # Legacy deployments may leave a denied guest pending. Preserve shop access.
        await db._req("PATCH", "/users", params={"tg_id": f"eq.{u.id}", "verified_at": "is.null"},
                      body={"invite_owner": None, "invite_reward": None})
    t, k = home_view(row, u)
    await bot.send_message(u.id, "<b>✓ Membership confirmed</b>\n\n"+t, reply_markup=k)


async def force_join_gate(event, u, dbuser: dict) -> bool:
    """Force join. True = the user has NOT joined every required chat: the join screen was shown and the update must stop here.
    Fails OPEN (lets the user in) when a chat / link / membership check is unavailable, so a wrong setup never locks everybody out."""
    if not join_chat() and not FJ_EXTRA:
        return False
    if FJ_OK.get(u.id, 0) > time.time():
        return False
    bot = event.bot
    missing = await fj_missing(bot, u.id)
    if not missing:
        FJ_OK[u.id] = time.time() + FJ_TTL
        return False
    if any(item["main"] for item in missing):
        _l, title, members = await join_info(bot)
        text = tidy(S.render("force_join", C.BOT_NAME, name=esc(u.first_name or "there"), group=esc(title or C.BOT_NAME), members=members or "Many"))
    else:
        text = S.render("join_not_yet", C.BOT_NAME)
    if isinstance(event, CallbackQuery):
        with suppress(Exception):
            await event.answer()
    try:
        await show(event, text, fj_markup(missing), S.photo("force_join"))
    except Exception:
        log.exception("force join screen failed")
        return False  # fail open
    return True


async def send_join(bot: Bot, uid: int, first_name: str, new: bool):
    sid = "join_welcome" if new else "join_reminder"
    link, title, members = await join_info(bot)
    if not link:
        raise RuntimeError("no group link")
    text = tidy(S.render(sid, C.BOT_NAME, name=esc(first_name or "there"), group=esc(title or C.BOT_NAME), members=members or "Many"))
    mk = kb([sb(sid, "join", None, "primary", url=link)], [sb(sid, "check", "joinchk")])
    ph = S.photo(sid)
    if ph:
        with suppress(TelegramBadRequest):
            return await bot.send_photo(uid, ph, caption=text, reply_markup=mk)
    if new and C.WELCOME_FX:
        return await send_fx(bot, uid, text, FX_PARTY, reply_markup=mk)
    return await bot.send_message(uid, text, reply_markup=mk)


async def join_cycle(bot: Bot, since: datetime) -> int:
    if not C.JOIN_NUDGE or not join_chat():
        return 0
    link, _t, _m = await join_info(bot)
    if not link:
        if time.time() - _join_err["t"] > 3600:
            _join_err["t"] = time.time()
            await notify_admins(bot, "<b>Join message paused</b>\nNo group link available. Set one in Admin → Settings → Group invite link, or make the bot admin of the group.")
        return 0
    iso = since.isoformat()
    rows = [(r, True) for r in await db.join_pending(60, since=iso, new=True)]  # brand-new users first, so they are never stuck behind old ones
    if C.JOIN_REMIND_OLD:
        rows += [(r, False) for r in await db.join_pending(60, since=iso, new=False)]
    done, now = 0, datetime.now(timezone.utc)
    for r, new in rows:
        uid = r["tg_id"]
        if new:
            created = datetime.fromisoformat(str(r["created_at"]).replace("Z", "+00:00"))
            if (now - created).total_seconds() < float(C.JOIN_DELAY) * 60:
                continue  # not due yet
        try:
            member = await is_member(bot, uid)
        except Exception as ex:  # bot not in the group / not admin / wrong id -> stop this round, tell the admins once an hour
            log.warning("join check failed: %r", ex)
            if time.time() - _join_err["t"] > 3600:
                _join_err["t"] = time.time()
                await notify_admins(bot, f"<b>Join message can't check members</b>\n<code>{esc(str(ex)[:200])}</code>\nMake the bot an <b>admin</b> of the group and run /setfeed inside it.")
            return done
        if not member:
            try:
                await send_join(bot, uid, r.get("first_name") or "", new)
            except TelegramRetryAfter as ex:
                await asyncio.sleep(ex.retry_after + 1)
                continue  # not marked -> retried next round
            except (TelegramForbiddenError, TelegramBadRequest):
                pass  # blocked the bot / chat deleted: nothing more to do for this user
            except Exception:
                log.exception("join send failed uid=%s", uid)
                continue
            done += 1
        await db.mark_join(uid)
        await asyncio.sleep(0.08)
    return done


async def join_watch(bot: Bot):
    await asyncio.sleep(40)
    since = None
    while since is None:  # the moment this feature first runs: users created after it are "new", the rest are "old"
        try:
            raw = await db.get_setting("join_since")
            if not raw:
                raw = datetime.now(timezone.utc).isoformat()
                await db.set_setting("join_since", raw)
            since = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except Exception:
            log.exception("join_since")
            await asyncio.sleep(60)
    while True:
        try:
            n = await join_cycle(bot, since)
            if n:
                log.info("join messages sent: %s", n)
        except DBError as ex:
            log.warning("join watcher DB error (run the v27 block of schema.sql): %s", str(ex)[:200])
            await asyncio.sleep(300)
        except Exception:
            log.exception("join watcher")
        await asyncio.sleep(20)


@router.callback_query(F.data == "joinchk")
async def cb_join_check(cb: CallbackQuery, dbuser: dict):
    if not join_chat() and not (C.FORCE_JOIN and FJ_EXTRA):
        return await cb.answer()
    try:
        missing = await fj_missing(cb.bot, cb.from_user.id, strict=True, confirm=True,
                                   main_only=not C.FORCE_JOIN)
    except Exception:
        log.exception("join check")
        return await cb.answer("Could not verify right now. Please try again in a moment.", show_alert=True)
    if missing:
        # Repair old keyboards too: the user may already be in the main group.
        text = S.render("join_not_yet", C.BOT_NAME)
        if isinstance(cb.message, Message) and cb.message.chat.id == cb.from_user.id:
            await cb.answer()
            return await edit_ref(cb.bot, (cb.from_user.id, cb.message.message_id, bool(cb.message.photo)),
                                  text, fj_markup(missing))
        return await cb.answer(_plain(text)[:190], show_alert=True)
    FJ_OK[cb.from_user.id] = time.time() + FJ_TTL
    await cb.answer()
    _l, title, _m = await join_info(cb.bot)
    # thank-you message stays as it is (no button), and the store opens right below it
    await show(cb, tidy(S.render("join_thanks", C.BOT_NAME, name=esc(cb.from_user.first_name or "there"), group=esc(title or C.BOT_NAME))), None)
    spawn(db.mark_join(cb.from_user.id))
    t, k = home_view(dbuser, cb.from_user)
    ph = S.photo("home")
    if ph and await _send_photo(cb.message, ph, t, k):
        return
    await cb.message.answer(t, reply_markup=k)


@router.message(Command("jointest"))
async def cmd_jointest(m: Message):
    """Admin: sends you both join messages (new-user + reminder) exactly as users get them."""
    if m.chat.type != "private" or not is_admin(m.from_user.id):
        return
    if not join_chat():
        return await m.answer("Set the group first: send <code>/setfeed</code> inside your group (the bot must be admin there).")
    try:
        await join_info(m.bot, force=True)
        await send_join(m.bot, m.from_user.id, m.from_user.first_name or "", True)
        await send_join(m.bot, m.from_user.id, m.from_user.first_name or "", False)
    except Exception as ex:
        await m.answer(f"<b>Could not send the test</b>\n<code>{esc(str(ex)[:300])}</code>")


def _fj_list_text() -> str:
    lines = [f"0. Main group (/setfeed): {'set' if join_chat() else 'not set'}"]
    lines += [f"{i}. <b>{esc(e.get('label') or 'Join Channel')}</b> · <code>{esc(str(e['chat']))}</code>" for i, e in enumerate(FJ_EXTRA, 1)]
    return "\n".join(lines)


@router.message(Command("forcejoin"))
async def cmd_forcejoin(m: Message, command: CommandObject):
    """Admin: /forcejoin on | off | test | list"""
    if m.chat.type != "private" or not is_admin(m.from_user.id):
        return
    a = (command.args or "").strip().lower()
    if a in ("on", "off"):
        if a == "on" and not join_chat() and not FJ_EXTRA:
            return await m.answer("Set a group first: send <code>/setfeed</code> inside your group, or add a channel with <code>/fjadd @channel</code>.")
        await set_runtime("FORCE_JOIN", "1" if a == "on" else "0", f"bot:{m.from_user.id}")
        FJ_OK.clear()
        return await m.answer(f"Force join: <b>{'ON' if a == 'on' else 'OFF'}</b>")
    if a == "test":
        try:
            await join_info(m.bot, force=True) if join_chat() else None
            links = [{"label": None, "link": (await join_info(m.bot))[0], "main": True}] if join_chat() else []
            for e in FJ_EXTRA:
                links.append({"label": e.get("label") or "Join Channel", "link": await fj_link(m.bot, e), "main": False})
        except Exception as ex:
            return await m.answer(f"<b>Could not build the preview</b>\n<code>{esc(str(ex)[:300])}</code>")
        if not links:
            return await m.answer("No group or channel yet.")
        _l, title, members = await join_info(m.bot) if join_chat() else ("", "", "")
        text = tidy(S.render("force_join", C.BOT_NAME, name=esc(m.from_user.first_name or "there"), group=esc(title or C.BOT_NAME), members=members or "Many"))
        return await show(m, text, fj_markup(links), S.photo("force_join"))
    await m.answer(f"Force join is <b>{'ON' if C.FORCE_JOIN else 'OFF'}</b>.\n\n<b>Required chats</b>\n{_fj_list_text()}\n\n"
                   "<code>/forcejoin on</code> · <code>/forcejoin off</code> · <code>/forcejoin test</code> (preview)\n"
                   "Add a channel / group: <code>/fjadd @channel Button name</code> (or <code>/fjadd -1001234567890 Button name https://t.me/+invite</code>)\n"
                   "Rename its button: <code>/fjname 1 New name</code> · Remove: <code>/fjdel 1</code>\n"
                   "Edit the screen text / main button: Admin → Customize → Community → Force join.")


@router.message(Command("fjadd"))
async def cmd_fjadd(m: Message, command: CommandObject):
    """Admin: /fjadd <@username | -100id> [button name] [invite link]"""
    if m.chat.type != "private" or not is_admin(m.from_user.id):
        return
    parts = (command.args or "").split()
    if not parts:
        return await m.answer("Usage: <code>/fjadd @channel Button name</code>\nPrivate channel: <code>/fjadd -1001234567890 Button name https://t.me/+invitelink</code>\nThe bot must be an <b>admin</b> of that channel / group.")
    chat = parts[0] if parts[0].startswith("-") or parts[0].startswith("@") else "@" + parts[0]
    link = parts[-1] if len(parts) > 1 and parts[-1].startswith("https://") else ""
    label = " ".join(parts[1:-1] if link else parts[1:]).strip()[:40]
    try:
        info = await m.bot.get_chat(fj_chat_id(chat))
        await is_member(m.bot, m.from_user.id, fj_chat_id(chat))  # proves the bot can read members (it must be admin there)
    except Exception as ex:
        return await m.answer(f"<b>Could not add</b>\n<code>{esc(str(ex)[:250])}</code>\nMake the bot an <b>admin</b> of that channel / group first, then try again.")
    if any(str(e["chat"]).lower() == chat.lower() for e in FJ_EXTRA):
        return await m.answer("That chat is already in the list.")
    FJ_EXTRA.append({"chat": chat, "label": label or f"Join {info.title or 'Channel'}"[:40], "link": link})
    await save_fj()
    FJ_OK.clear()
    await m.answer(f"{E('success')} Added <b>{esc(info.title or chat)}</b>.\n\n{_fj_list_text()}\n\nPreview: /forcejoin test")


@router.message(Command("fjname"))
async def cmd_fjname(m: Message, command: CommandObject):
    if m.chat.type != "private" or not is_admin(m.from_user.id):
        return
    a = (command.args or "").split(maxsplit=1)
    if len(a) != 2 or not a[0].isdigit() or not 1 <= int(a[0]) <= len(FJ_EXTRA):
        return await m.answer(f"Usage: <code>/fjname 1 New button name</code>\n\n{_fj_list_text()}")
    FJ_EXTRA[int(a[0]) - 1]["label"] = a[1].strip()[:40]
    await save_fj()
    await m.answer(f"Renamed.\n\n{_fj_list_text()}")


@router.message(Command("fjdel"))
async def cmd_fjdel(m: Message, command: CommandObject):
    if m.chat.type != "private" or not is_admin(m.from_user.id):
        return
    a = (command.args or "").strip()
    if not a.isdigit() or not 1 <= int(a) <= len(FJ_EXTRA):
        return await m.answer(f"Usage: <code>/fjdel 1</code>\n\n{_fj_list_text()}")
    gone = FJ_EXTRA.pop(int(a) - 1)
    await save_fj()
    FJ_OK.clear()
    await m.answer(f"Removed <code>{esc(str(gone['chat']))}</code>.\n\n{_fj_list_text()}")


# ───────────────────────── Force join: admin panel (buttons, no commands needed) ─────────────────────────
class FjState(StatesGroup):
    chat = State()
    link = State()
    label = State()
    rename = State()


def fj_view():
    on = C.FORCE_JOIN
    main = "set (from /setfeed)" if join_chat() else "not set"
    t = (f"{E('lock')} <b>Force join</b>\n\n<blockquote>Status  <b>{'ON' if on else 'OFF'}</b>\nMain group  <b>{main}</b>\n"
         f"Extra channels / groups  <b>{len(FJ_EXTRA)}</b></blockquote>\n"
         "Users must join every chat here before they can use the bot. Tap a channel to rename or remove it.\n"
         "<i>The bot must be an admin in each chat, otherwise it cannot check members.</i>")
    rows = [[btn(f"Force join: {'ON' if on else 'OFF'} (tap to switch)", "fjt", "success" if on else "danger", icon="none")]]
    rows += [[btn(e.get("label") or "Join Channel", f"fjc:{i}", icon="none")] for i, e in enumerate(FJ_EXTRA)]
    rows += [[btn("Add channel / group", "fja", "primary", icon="none")],
             [btn("Edit screen text and main button", "czs:force_join", icon="none"), btn("Preview", "fjp", icon="none")]]
    rows.append(nav("adm"))
    return t, kb(*rows)


@router.callback_query(F.data == "adm_fj")
async def cb_fj(cb: CallbackQuery, state: FSMContext):
    if not await _guard(cb):
        return
    await state.clear()
    await cb.answer()
    t, k = fj_view()
    await show(cb, t, k)


@router.callback_query(F.data == "fjt")
async def cb_fj_toggle(cb: CallbackQuery):
    if not await _guard(cb):
        return
    if not C.FORCE_JOIN and not join_chat() and not FJ_EXTRA:
        return await cb.answer("Add a channel / group first (or run /setfeed inside your group).", show_alert=True)
    await set_runtime("FORCE_JOIN", "0" if C.FORCE_JOIN else "1", f"bot:{cb.from_user.id}")
    FJ_OK.clear()
    await cb.answer(f"Force join: {'ON' if C.FORCE_JOIN else 'OFF'}")
    t, k = fj_view()
    await show(cb, t, k)


@router.callback_query(F.data == "fjp")
async def cb_fj_preview(cb: CallbackQuery):
    if not await _guard(cb):
        return
    try:
        links = []
        if join_chat():
            links.append({"label": None, "link": (await join_info(cb.bot, force=True))[0], "main": True})
        for e in FJ_EXTRA:
            links.append({"label": e.get("label") or "Join Channel", "link": await fj_link(cb.bot, e), "main": False})
        if not links:
            return await cb.answer("Nothing to preview yet. Add a channel first.", show_alert=True)
        _l, title, members = await join_info(cb.bot) if join_chat() else ("", "", "")
    except Exception as ex:
        return await cb.answer(f"Could not build the preview: {str(ex)[:150]}", show_alert=True)
    await cb.answer()
    text = tidy(S.render("force_join", C.BOT_NAME, name=esc(cb.from_user.first_name or "there"), group=esc(title or C.BOT_NAME), members=members or "Many"))
    await cb.message.answer(text, reply_markup=fj_markup(links))


@router.callback_query(F.data == "fja")
async def cb_fj_add(cb: CallbackQuery, state: FSMContext):
    if not await _guard(cb):
        return
    await cb.answer()
    await ask(cb, state, FjState.chat,
              "<b>Add channel / group</b>\nSend its <code>@username</code> (public) or its numeric id like <code>-1001234567890</code> (private).\n"
              "Make the bot an <b>admin</b> there first.", "adm_fj")


async def _fj_next(m: Message, state: FSMContext, st, text: str, **data):
    d = await state.get_data()
    await state.set_state(st)
    await state.update_data(prompt=text, **data)
    with suppress(Exception):
        await m.delete()
    if d.get("ref"):
        await edit_ref(m.bot, d["ref"], text, kb([btn("Cancel", "adm_fj", "danger")]))


@router.message(FjState.chat)
async def msg_fj_chat(m: Message, state: FSMContext):
    if not is_admin(m.from_user.id):
        return
    raw = (m.text or "").strip().split()[0] if (m.text or "").strip() else ""
    if not raw:
        return await retry_prompt(m, state, "Send the @username or the numeric id.")
    chat = raw if raw.startswith(("-", "@")) else "@" + raw
    if any(str(e["chat"]).lower() == chat.lower() for e in FJ_EXTRA):
        return await retry_prompt(m, state, "That chat is already added.")
    try:
        info = await m.bot.get_chat(fj_chat_id(chat))
        await is_member(m.bot, m.from_user.id, fj_chat_id(chat))  # proves the bot can read members (it must be admin there)
    except Exception as ex:
        return await retry_prompt(m, state, f"Could not use that chat: {esc(str(ex)[:150])}. Make the bot an admin there, then send it again.")
    title = info.title or chat
    if getattr(info, "username", None):
        return await _fj_next(m, state, FjState.label, f"<b>{esc(title)}</b> found.\nNow send the <b>button name</b> users will see (for example <code>Join Channel</code>). Send <code>-</code> for the default.", chat=chat, title=title, link="")
    await _fj_next(m, state, FjState.link, f"<b>{esc(title)}</b> is private.\nSend its <b>invite link</b> (https://t.me/+...), or <code>-</code> to let the bot create one.", chat=chat, title=title)


@router.message(FjState.link)
async def msg_fj_link(m: Message, state: FSMContext):
    if not is_admin(m.from_user.id):
        return
    v = (m.text or "").strip()
    if v != "-" and not v.startswith("https://"):
        return await retry_prompt(m, state, "Send a link that starts with https:// , or - .")
    await _fj_next(m, state, FjState.label, "Now send the <b>button name</b> users will see (for example <code>Join Channel</code>). Send <code>-</code> for the default.", link="" if v == "-" else v)


@router.message(FjState.label)
async def msg_fj_label(m: Message, state: FSMContext):
    if not is_admin(m.from_user.id):
        return
    d = await state.get_data()
    v = (m.text or "").strip()
    label = (f"Join {d.get('title', 'Channel')}" if v in ("", "-") else v)[:40]
    FJ_EXTRA.append({"chat": d["chat"], "label": label, "link": d.get("link", "")})
    await save_fj()
    FJ_OK.clear()
    t, k = fj_view()
    await answer_in(m, state, f"{E('success')} <b>Added</b>\n\n{t}", k)


def _fj_idx(data: str):
    i = data.split(":", 1)[1]
    return int(i) if i.isdigit() and int(i) < len(FJ_EXTRA) else None


@router.callback_query(F.data.startswith("fjc:"))
async def cb_fj_chat(cb: CallbackQuery, state: FSMContext):
    if not await _guard(cb):
        return
    i = _fj_idx(cb.data)
    if i is None:
        return await cb.answer("Not found", show_alert=True)
    await state.clear()
    await cb.answer()
    e = FJ_EXTRA[i]
    t = (f"{E('lock')} <b>{esc(e.get('label') or 'Join Channel')}</b>\n<blockquote>Chat  <code>{esc(str(e['chat']))}</code>\n"
         f"Link  {esc(e.get('link') or 'auto')}</blockquote>")
    await show(cb, t, kb([btn("Rename button", f"fjr:{i}", "primary", icon="none"), btn("Remove", f"fjd:{i}", "danger", icon="none")], nav("adm_fj")))


@router.callback_query(F.data.startswith("fjr:"))
async def cb_fj_rename(cb: CallbackQuery, state: FSMContext):
    if not await _guard(cb):
        return
    i = _fj_idx(cb.data)
    if i is None:
        return await cb.answer("Not found", show_alert=True)
    await cb.answer()
    await ask(cb, state, FjState.rename, f"Send the new <b>button name</b> for <code>{esc(str(FJ_EXTRA[i]['chat']))}</code>.", f"fjc:{i}", idx=i)


@router.message(FjState.rename)
async def msg_fj_rename(m: Message, state: FSMContext):
    if not is_admin(m.from_user.id):
        return
    i = (await state.get_data()).get("idx")
    v = (m.text or "").strip()
    if i is None or i >= len(FJ_EXTRA):
        return await retry_prompt(m, state, "That channel no longer exists.")
    if not v:
        return await retry_prompt(m, state, "Name can't be empty.")
    FJ_EXTRA[i]["label"] = v[:40]
    await save_fj()
    t, k = fj_view()
    await answer_in(m, state, f"{E('success')} <b>Renamed</b>\n\n{t}", k)


@router.callback_query(F.data.startswith("fjd:"))
async def cb_fj_delete(cb: CallbackQuery):
    if not await _guard(cb):
        return
    i = _fj_idx(cb.data)
    if i is None:
        return await cb.answer("Not found", show_alert=True)
    FJ_EXTRA.pop(i)
    await save_fj()
    FJ_OK.clear()
    await cb.answer("Removed")
    t, k = fj_view()
    await show(cb, t, k)


@router.message(Command("joinresend"))
async def cmd_joinresend(m: Message):
    """Admin: forget who was already asked, so every user who is not in the group gets the message again."""
    if m.chat.type != "private" or not is_admin(m.from_user.id):
        return
    await db.reset_join()
    spawn(db.audit(f"bot:{m.from_user.id}", "join_resend"))
    await m.answer("Done. Every user who is not in the group will get the join message again (members are skipped automatically).")


# fallback — any other text shows the menu
# ═════════════════════════ v13: redeem codes ═════════════════════════
class RedeemState(StatesGroup):
    waiting = State()


_REDEEM_FAIL: dict[int, list] = {}  # uid -> [count, first_ts]  (stops code guessing)
REDEEM_ERR = {
    "code_invalid": "That code isn't valid.", "code_inactive": "This code is no longer active.",
    "code_expired": "This code has expired.", "code_used_up": "This code has been fully redeemed.",
    "code_already_used": "You have already used this code.",
    "deposit_required": "Promo codes can be used only after your first deposit. Add funds first, then redeem.",
}


@router.callback_query(F.data == "redeem")
async def cb_redeem(cb: CallbackQuery, state: FSMContext):
    await cb.answer()
    if not await db.has_credited_deposit(cb.from_user.id):  # v28: promo codes are for users who have deposited
        await state.clear()
        return await show(cb, f"{E('warning')} <b>Deposit required</b>\nPromo codes can be used only after your first deposit. Add funds first, then come back to redeem your code.",
                          kb([sb("wallet", "add", "dep", "primary")], nav("wallet")))
    await ask(cb, state, RedeemState.waiting, S.render("redeem_ask", C.BOT_NAME), "wallet")


@router.message(RedeemState.waiting)
async def msg_redeem(m: Message, state: FSMContext):
    uid = m.from_user.id
    code = (m.text or "").strip().upper()
    f = _REDEEM_FAIL.get(uid)
    if f and time.time() - f[1] > 600:
        _REDEEM_FAIL.pop(uid, None)
        f = None
    if f and f[0] >= 5:
        return await retry_prompt(m, state, "Too many wrong codes. Try again in a few minutes.")
    if not re.fullmatch(r"[A-Z0-9_-]{3,32}", code):
        return await retry_prompt(m, state, "Send the code as plain text.")
    try:
        r = await db.redeem_promo(code, uid)
    except DBError as e:
        msg = next((v for k, v in REDEEM_ERR.items() if k in str(e)), None)
        if "deposit_required" in str(e):
            await state.clear()
            return await answer_in(m, state, f"{E('warning')} <b>Deposit required</b>\n{msg}", kb([sb("wallet", "add", "dep", "primary")], nav("wallet")))
        if not msg:
            log.exception("redeem failed")
            return await retry_prompt(m, state, "Something went wrong. Try again.")
        cur = _REDEEM_FAIL.setdefault(uid, [0, time.time()])
        cur[0] += 1
        return await retry_prompt(m, state, msg)
    _REDEEM_FAIL.pop(uid, None)
    spawn(db.audit(f"user:{uid}", "redeem", code, f"+${money(r['amount'])}"))
    await answer_in(m, state, S.render("redeem_ok", C.BOT_NAME, amount=both(r["amount"]), balance=both(r["balance"], up=False)),
                    kb([btn("Shop", "shop", "primary", icon="shop")], nav("wallet")))


# ═════════════════════════ v13: admin — Customize (screens) ═════════════════════════
BANNER_SCREENS = {"home", "shop", "wallet", "refer", "deposit_offer", "bonus_offer"}


class CzState(StatesGroup):
    text = State()
    label = State()
    photo = State()


class SetState(StatesGroup):
    value = State()


class PromoState(StatesGroup):
    new = State()


def _grp_list():
    return S.GROUPS


@router.callback_query(F.data == "adm_cz")
async def cb_cz(cb: CallbackQuery, state: FSMContext | None):
    if not await _guard(cb):
        return
    if state:
        await state.clear()
    await cb.answer()
    n = sum(1 for sid in S.REG if S.is_custom(sid))
    rows = [[btn(g, f"czg:{i}", icon="none")] for i, g in enumerate(_grp_list())]
    rows.append([btn("Reset everything to default", "czra", "danger", icon="none")])
    rows.append(nav("adm"))
    await show(cb, f"<b>Customize bot</b>\nEdit the text, buttons, icons and banner of every screen. Any button can be renamed, hidden or have its icon switched off.\n<i>{n} screen(s) customised</i>", kb(*rows))


@router.callback_query(F.data == "czra")
async def cb_cz_reset_all_ask(cb: CallbackQuery):
    if not await _guard(cb):
        return
    await cb.answer()
    await show(cb, f"{E('warning')} <b>Reset everything?</b>\nAll custom texts, button names, hidden buttons, icons and banners return to the default design. Emoji theme and logos are not touched.",
               kb([btn("Yes, reset all", "czrax", "danger", icon="none")], [btn("Cancel", "adm_cz", icon="none")]))


@router.callback_query(F.data == "czrax")
async def cb_cz_reset_all(cb: CallbackQuery):
    if not await _guard(cb):
        return
    S.reset_all()
    await S.save(db)
    spawn(db.audit(f"bot:{cb.from_user.id}", "screen_reset_all", "all"))
    await cb.answer("All screens reset")
    await cb_cz(cb, None)


@router.callback_query(F.data.startswith("czg:"))
async def cb_cz_group(cb: CallbackQuery):
    if not await _guard(cb):
        return
    await cb.answer()
    gi = int(cb.data[4:])
    g = _grp_list()[gi]
    rows = [[btn(("● " if S.is_custom(sid) else "") + r["title"], f"czs:{sid}", icon="none")] for sid, r in S.REG.items() if r["group"] == g]
    rows.append(nav("adm_cz"))
    await show(cb, f"<b>{esc(g)}</b>\n<i>● = customised</i>", kb(*rows))


def _btn_summary(sid: str) -> str:
    bs = S.REG[sid]["buttons"]
    if not bs:
        return ""
    parts = []
    for key in bs:
        lab = esc(S.current_label(sid, key))
        parts.append(f"<s>{lab}</s> (hidden)" if not S.visible(sid, key) else lab)
    return "\n\n<b>Buttons</b>\n" + " · ".join(parts)


def _cz_screen_view(sid: str):
    r = S.REG[sid]
    vars_ = "\n".join(f"<code>{{{k}}}</code> – {esc(v)}" for k, v in r["vars"].items()) or "<i>none</i>"
    text = (
        f"<b>{esc(r['title'])}</b>  {'● customised' if S.is_custom(sid) else ''}\n\n"
        f"<b>Placeholders</b>\n{vars_}\n"
        f"<code>{{e_wallet}}</code> – any emoji slot (e_shop, e_success …)\n\n"
        f"<b>Current text</b>\n<pre>{esc(S.current_text(sid)[:1800])}</pre>"
        + _btn_summary(sid)
    )
    rows = [] if sid == "nav" else [[btn("Edit text", f"czt:{sid}", "primary", icon="none")]]
    if r["buttons"]:
        rows.append([btn("Buttons · rename / hide / icon", f"czb:{sid}", icon="none")])
    if sid in BANNER_SCREENS:
        rows.append([btn("Banner photo", f"czp:{sid}", icon="none")])
    rows.append([btn("Preview", f"czv:{sid}", "success", icon="none"), btn("Reset", f"czr:{sid}", "danger", icon="none")])
    rows.append(nav(f"czg:{_grp_list().index(r['group'])}"))
    return text, kb(*rows)


@router.callback_query(F.data.startswith("czs:"))
async def cb_cz_screen(cb: CallbackQuery, state: FSMContext):
    if not await _guard(cb):
        return
    sid = cb.data[4:]
    if sid not in S.REG:
        return await cb.answer("Unknown screen", show_alert=True)
    await state.clear()
    await cb.answer()
    t, k = _cz_screen_view(sid)
    await show(cb, t, k)


@router.callback_query(F.data.startswith("czt:"))
async def cb_cz_text(cb: CallbackQuery, state: FSMContext):
    if not await _guard(cb):
        return
    sid = cb.data[4:]
    await cb.answer()
    hint = ", ".join(f"{{{k}}}" for k in S.REG[sid]["vars"]) or "no placeholders"
    await ask(cb, state, CzState.text,
              f"<b>Edit · {esc(S.REG[sid]['title'])}</b>\nSend the new text. Bold / italic / quote / links and premium emoji are kept exactly as you format them.\n"
              f"Placeholders: <code>{esc(hint)}</code>", f"czs:{sid}", sid=sid)


@router.message(CzState.text)
async def msg_cz_text(m: Message, state: FSMContext):
    if not is_admin(m.from_user.id):
        return
    sid = (await state.get_data())["sid"]
    new = (m.html_text or "").strip()
    err = S.check_html(new)
    if err:
        return await retry_prompt(m, state, esc(err))
    S.set_text(sid, new)
    await S.save(db)
    spawn(db.audit(f"bot:{m.from_user.id}", "screen_text", sid))
    unk = S.unknown_vars(sid, new)
    note = f"\n{E('warning')} Unknown placeholders: <code>{esc(', '.join(unk))}</code>" if unk else ""
    t, k = _cz_screen_view(sid)
    await answer_in(m, state, f"{E('success')} <b>Saved</b>{note}\n\n{t}", k)


@router.callback_query(F.data.startswith("czb:"))
async def cb_cz_buttons(cb: CallbackQuery, state: FSMContext):
    if not await _guard(cb):
        return
    await state.clear()
    sid = cb.data[4:]
    await cb.answer()
    rows = []
    for key, (_d, meaning) in S.REG[sid]["buttons"].items():
        mark = "Hidden · " if not S.visible(sid, key) else ""
        rows.append([btn(f"{mark}{S.current_label(sid, key)}", f"czk:{sid}:{key}", icon="none")])
    rows.append(nav(f"czs:{sid}"))
    await show(cb, f"<b>Buttons · {esc(S.REG[sid]['title'])}</b>\nTap a button to rename it, hide it or change its icon.", kb(*rows))


def _cz_button_view(sid: str, key: str):
    meaning = S.REG[sid]["buttons"][key][1]
    hidden = not S.visible(sid, key)
    protected = not S.can_hide(sid, key)
    text = (
        f"<b>Button · {esc(S.current_label(sid, key))}</b>\n"
        f"<i>{esc(meaning)} · {esc(S.REG[sid]['title'])}</i>\n\n"
        f"<blockquote>Label  <b>{esc(S.current_label(sid, key))}</b>\n"
        f"Default  {esc(S.default_label(sid, key))}\n"
        f"Visible  <b>{'No (hidden)' if hidden else 'Yes'}</b>\n"
        f"Icon  <b>{'On' if S.icon_is_on(sid, key) else 'Off'}</b></blockquote>"
        + ("\n\n<i>This button is required for navigation or purchase, so it cannot be hidden.</i>" if protected else "")
    )
    rows = [[btn("Rename", f"czkr:{sid}:{key}", "primary", icon="none")]]
    if not protected:
        rows.append([btn("Show button" if hidden else "Hide button", f"czkh:{sid}:{key}", "success" if hidden else "danger", icon="none")])
    rows.append([btn("Icon: On · switch off" if S.icon_is_on(sid, key) else "Icon: Off · switch on", f"czki:{sid}:{key}", icon="none")])
    rows.append([btn("Reset this button", f"czkx:{sid}:{key}", icon="none")])
    rows.append(nav(f"czb:{sid}"))
    return text, kb(*rows)


@router.callback_query(F.data.startswith("czk:"))
async def cb_cz_button(cb: CallbackQuery, state: FSMContext):
    if not await _guard(cb):
        return
    _, sid, key = cb.data.split(":", 2)
    if sid not in S.REG or key not in S.REG[sid]["buttons"]:
        return await cb.answer("Unknown button", show_alert=True)
    await state.clear()
    await cb.answer()
    t, k = _cz_button_view(sid, key)
    await show(cb, t, k)


@router.callback_query(F.data.startswith(("czkh:", "czki:", "czkx:")))
async def cb_cz_button_act(cb: CallbackQuery):
    if not await _guard(cb):
        return
    act, sid, key = cb.data.split(":", 2)
    if sid not in S.REG or key not in S.REG[sid]["buttons"]:
        return await cb.answer("Unknown button", show_alert=True)
    if act == "czkh":
        if not S.can_hide(sid, key):
            return await cb.answer("This button is required and cannot be hidden.", show_alert=True)
        hid = S.toggle_hidden(sid, key)
        note = "Button hidden" if hid else "Button visible"
    elif act == "czki":
        on = S.toggle_icon(sid, key)
        note = "Icon on" if on else "Icon off"
    else:
        S.reset_button(sid, key)
        note = "Button reset"
    await S.save(db)
    spawn(db.audit(f"bot:{cb.from_user.id}", "screen_button", f"{sid}.{key}", note))
    await cb.answer(note)
    t, k = _cz_button_view(sid, key)
    await show(cb, t, k)


@router.callback_query(F.data.startswith("czkr:"))
async def cb_cz_label(cb: CallbackQuery, state: FSMContext):
    if not await _guard(cb):
        return
    _, sid, key = cb.data.split(":", 2)
    await cb.answer()
    await ask(cb, state, CzState.label,
              f"<b>Rename button</b>\nNow: <b>{esc(S.current_label(sid, key))}</b>\nSend the new label (max 40 characters). "
              f"Default: <code>{esc(S.default_label(sid, key))}</code>", f"czk:{sid}:{key}", sid=sid, key=key)


@router.message(CzState.label)
async def msg_cz_label(m: Message, state: FSMContext):
    if not is_admin(m.from_user.id):
        return
    d = await state.get_data()
    val = (m.text or "").strip()
    if not val or len(val) > 40 or "\n" in val:
        return await retry_prompt(m, state, "Label must be 1–40 characters, one line.")
    S.set_label(d["sid"], d["key"], val)
    await S.save(db)
    spawn(db.audit(f"bot:{m.from_user.id}", "screen_label", f"{d['sid']}.{d['key']}", val))
    t, k = _cz_button_view(d["sid"], d["key"])
    await answer_in(m, state, f"{E('success')} <b>Button renamed</b>\n\n{t}", k)


@router.callback_query(F.data.startswith("czp:"))
async def cb_cz_photo(cb: CallbackQuery, state: FSMContext):
    if not await _guard(cb):
        return
    sid = cb.data[4:]
    await cb.answer()
    has = bool(S.photo(sid))
    await state.set_state(CzState.photo)
    await state.update_data(sid=sid, ref=(cb.message.chat.id, cb.message.message_id, bool(cb.message.photo)),
                            prompt="Send a photo (banner).", cancel=f"czs:{sid}")
    rows = [[btn("Remove banner", f"czpx:{sid}", "danger")]] if has else []
    rows.append([btn("Cancel", f"czs:{sid}", "danger")])
    await show(cb, f"<b>Banner · {esc(S.REG[sid]['title'])}</b>\n{'A banner is set. ' if has else ''}Send a photo to show above this screen.\n"
                   "<i>Caption limit is 1024 characters, keep the text short.</i>", kb(*rows), KEEP)


@router.message(CzState.photo, F.photo)
async def msg_cz_photo(m: Message, state: FSMContext):
    if not is_admin(m.from_user.id):
        return
    sid = (await state.get_data())["sid"]
    S.set_photo(sid, m.photo[-1].file_id)
    await S.save(db)
    spawn(db.audit(f"bot:{m.from_user.id}", "screen_banner", sid))
    t, k = _cz_screen_view(sid)
    await answer_in(m, state, f"{E('success')} <b>Banner saved</b>\n\n{t}", k)


@router.message(CzState.photo)
async def msg_cz_notphoto(m: Message, state: FSMContext):
    if is_admin(m.from_user.id):
        await retry_prompt(m, state, "Please send a photo.")


@router.callback_query(F.data.startswith("czpx:"))
async def cb_cz_photo_del(cb: CallbackQuery, state: FSMContext):
    if not await _guard(cb):
        return
    sid = cb.data[5:]
    await state.clear()
    S.set_photo(sid, None)
    await S.save(db)
    await cb.answer("Banner removed")
    t, k = _cz_screen_view(sid)
    await show(cb, t, k)


@router.callback_query(F.data.startswith("czv:"))
async def cb_cz_preview(cb: CallbackQuery):
    if not await _guard(cb):
        return
    sid = cb.data[4:]
    await cb.answer()
    v = {**S.SAMPLE, **S.sample_vars(sid)}
    rows = []
    for key in S.REG[sid]["buttons"]:
        if sid == "nav" or not S.visible(sid, key):
            continue
        rows.append([btn(S.label(sid, key, **v), "noop", icon=S.icon_for(sid, key) or "none")])
    rows.append(nav(f"czs:{sid}"))
    note = "\n\n<i>Preview with sample data. Buttons shown exactly as users will see them (hidden ones are skipped).</i>"
    await show(cb, tidy(S.render(sid, C.BOT_NAME, **v)) + note, kb(*rows), S.photo(sid))


@router.callback_query(F.data.startswith("czr:"))
async def cb_cz_reset(cb: CallbackQuery):
    if not await _guard(cb):
        return
    sid = cb.data[4:]
    S.reset(sid)
    await S.save(db)
    spawn(db.audit(f"bot:{cb.from_user.id}", "screen_reset", sid))
    await cb.answer("Reset to default")
    t, k = _cz_screen_view(sid)
    await show(cb, t, k)


# ═════════════════════════ v13: admin — Settings ═════════════════════════
RT: dict = {}  # runtime overrides persisted in settings "runtime"


async def referral_panel():
    setting = await db.get_setting("invite_product")
    selected = json.loads(setting or "{}")
    name = esc(selected.get("name") or "Not selected")
    if setting is None:
        name = "Apply upgrade_v63.sql to enable product restrictions"
    status = "Ready" if invites_ready() else "Setup needed · check HTTPS and required chats"
    text = (f"<b>Referral rewards</b>\n\n"
            f"<blockquote>Bonus per verified invite\n<b>{credit_usdt(C.INVITE_REWARD)}</b></blockquote>\n\n"
            f"Credit applies to   <b>{name}</b>\n\n"
            f"Verification   <b>{status}</b>\nMini App CAPTCHA → Required chats → Credit\n\n"
            "New amounts apply to new signups. Pending invites keep their original bonus.")
    gift = await gemini.settings(db)
    label = "Setup" if gift is None else ("ON" if gift.get("enabled") else "OFF")
    return text, kb([btn(f"Gemini Plus 12M · {label}", "refadm:gem:home", "success", icon="gemini")],
                    [btn("Change bonus", "refadm:edit", "primary", icon="none")],
                    [btn("Choose credit product", "refadm:products:0", icon="none")],
                    [btn("Referral emojis", "reficons", icon="none")],
                    [btn("Required chats", "adm_fj"), btn("View invite page", "ref")],
                    [btn("Back to admin", "adm")])


async def reward_product_picker(cb, action):
    if not re.fullmatch(r"products:[0-9]{1,6}|(?:choose|apply):[0-9a-f]{8}", action):
        return
    step, token = action.split(":")
    back = [btn("Back to referral settings", "refadm:home")]
    if await db.get_setting("invite_product") is None:
        return await show(cb, "Run <code>upgrade_v63.sql</code> in Supabase before choosing a product.", kb(back))
    try:
        products = await get_products()
    except Exception:
        return await show(cb, "Could not load products. Try again shortly.", kb(back))
    if step == "products":
        items = sorted(products.values(), key=lambda p: (p["name"].casefold(), p["key"]))
        last = max(0, (len(items)-1)//8)
        page = min(int(token), last)
        rows = [[btn(short(p["name"], 42), "refadm:choose:"+pkh(p["key"]), icon="none")]
                for p in items[page*8:page*8+8]]
        arrows = []
        if page:
            arrows.append(btn("Previous", f"refadm:products:{page-1}"))
        if page < last:
            arrows.append(btn("Next", f"refadm:products:{page+1}"))
        return await show(cb, f"<b>Choose one reward product</b>   ·   {page+1}/{last+1}\n\n"
                          + ("Select a product below." if rows else
                             "No products available. Publish a product first."), kb(*rows, arrows, back))
    matches = [p for p in products.values() if pkh(p["key"]) == token]
    if len(matches) != 1:
        return await show(cb, "Product unavailable or ambiguous. Pick another item.", kb(back))
    p = matches[0]
    product = {"key": p["key"], "name": nice(p["name"])}
    if step == "choose":
        return await show(cb, f"<b>{esc(product['name'])}</b>\n<code>{esc(p['key'])}</code>\n\n"
                          "Set this as the reward product?",
                          kb([btn("Confirm product", "refadm:apply:"+token, "success")],
                             [btn("Choose another", "refadm:products:0")], back))
    await db.set_setting("invite_product", json.dumps(product))
    spawn(db.audit(f"bot:{cb.from_user.id}", "setting", "invite_product", p["key"]))
    await show(cb, *await referral_panel())


@router.callback_query(F.data.startswith("refadm:"))
async def referral_admin(cb: CallbackQuery, state: FSMContext):
    if not await _guard(cb):
        return
    action = cb.data.split(":", 1)[1]
    await state.clear()
    await cb.answer()
    if action.startswith("gem:"):
        view = await gemini.admin(db, action[4:], f"bot:{cb.from_user.id}", invites_ready())
        return await show(cb, *view)
    if action.startswith(("products:", "choose:", "apply:")):
        return await reward_product_picker(cb, action)
    if action == "edit":
        rows = [[btn(f"{v} USDT", "refadm:pick:"+v, icon="none") for v in pair]
                for pair in C.INVITE_PRESETS]
        return await show(cb, f"<b>Choose a referral bonus</b>\n\nCurrent   {credit_usdt(C.INVITE_REWARD)}\n"
                          "Select a preset or enter a custom USDT amount.",
                          kb(*rows, [btn("Custom amount", "refadm:custom", "primary")],
                             [btn("Back", "refadm:home")]))
    if action == "custom":
        return await ask(cb, state, SetState.value,
                         "<b>Custom referral bonus</b>\nSend a positive USDT amount with up to six decimals, e.g. <code>0.025</code>.",
                         "refadm:home", key="INVITE_REWARD")
    if action.startswith(("pick:", "save:")):
        step, amount = action.split(":", 1)
        if not any(amount in pair for pair in C.INVITE_PRESETS):
            return await show(cb, *await referral_panel())
        if step == "pick":
            return await show(cb, f"<b>Confirm bonus</b>\n\n{credit_usdt(C.INVITE_REWARD)} → <b>{amount} USDT</b>\n"
                              "Applies to new signups only.",
                              kb([btn("Save bonus", "refadm:save:"+amount, "success")],
                                 [btn("Cancel", "refadm:edit")]))
        await set_runtime("INVITE_REWARD", amount, f"bot:{cb.from_user.id}")
    await show(cb, *await referral_panel())


async def set_runtime(key: str, value, actor: str = "bot"):
    RT[key] = value
    C.apply_runtime({key: value})
    await db.set_setting("runtime", json.dumps(RT))
    spawn(db.audit(actor, "setting", key, str(value)[:200]))


def _settings_view():
    vals = C.runtime_values()
    lines, rows = [], []
    for k, (t, label, _h) in C.RUNTIME.items():
        v = vals[k]
        shown = ("On" if v else "Off") if t == "flag" else (esc(v) or "—")
        lines.append(f"{esc(label)}  <b>{shown[:60]}</b>")
        rows.append(btn(f"{label}: {'On' if v else 'Off'}" if t == "flag" else label, f"stf:{k}" if t == "flag" else f"stk:{k}", "success" if (t == "flag" and v) else None, icon="admin" if t != "flag" else "check"))
    krows = [rows[i:i + 2] for i in range(0, len(rows), 2)]
    krows.append(nav("adm"))
    return "<b>Settings</b>\n<blockquote>" + "\n".join(lines) + "</blockquote>\nChanges apply instantly, no redeploy.", kb(*krows)


@router.callback_query(F.data == "adm_set")
async def cb_set(cb: CallbackQuery, state: FSMContext):
    if not await _guard(cb):
        return
    await state.clear()
    await cb.answer()
    t, k = _settings_view()
    await show(cb, t, k)


@router.callback_query(F.data.startswith("stf:"))
async def cb_set_flag(cb: CallbackQuery):
    if not await _guard(cb):
        return
    key = cb.data[4:]
    if key not in C.RUNTIME or C.RUNTIME[key][0] != "flag":
        return await cb.answer()
    await set_runtime(key, "0" if getattr(C, key) else "1", f"bot:{cb.from_user.id}")
    await cb.answer(f"{C.RUNTIME[key][1]}: {'On' if getattr(C, key) else 'Off'}")
    t, k = _settings_view()
    await show(cb, t, k)


@router.callback_query(F.data.startswith("stk:"))
async def cb_set_ask(cb: CallbackQuery, state: FSMContext):
    if not await _guard(cb):
        return
    key = cb.data[4:]
    if key not in C.RUNTIME:
        return await cb.answer()
    await cb.answer()
    t, label, hint = C.RUNTIME[key]
    await ask(cb, state, SetState.value, f"<b>{esc(label)}</b>\nNow: <code>{esc(C.runtime_values()[key])}</code>\n{esc(hint)}\nSend the new value.", "adm_set", key=key)


@router.message(SetState.value)
async def msg_set_value(m: Message, state: FSMContext):
    if not is_admin(m.from_user.id):
        return
    key = (await state.get_data())["key"]
    t = C.RUNTIME[key][0]
    val = (m.text or "").strip()
    if key == "INVITE_REWARD" and not C.valid_reward(val):
        return await retry_prompt(m, state, "Use a positive USDT amount with up to six decimals.")
    if t == "dec":
        if _parse_amount(val) is None and val != "0":
            return await retry_prompt(m, state, "Send a valid number.")
    elif not val:
        return await retry_prompt(m, state, "Value can't be empty.")
    await set_runtime(key, val, f"bot:{m.from_user.id}")
    tt, k = await referral_panel() if key == "INVITE_REWARD" else _settings_view()
    await answer_in(m, state, f"{E('success')} <b>Saved</b>\n\n{tt}", k)


# ═════════════════════════ v13: admin — Promo codes ═════════════════════════
def _promo_line(p) -> str:
    exp = str(p["expires_at"])[:10] if p.get("expires_at") else "no expiry"
    return f"<code>{esc(p['code'])}</code>  ·  {rs(p['amount_usd'])}  ·  used {p['used']}/{p['max_uses']}  ·  {'active' if p['active'] else 'disabled'}  ·  {exp}"


async def _promo_list_view():
    promos = await db.list_promos(10)
    body = "<blockquote>" + "\n".join(_promo_line(p) for p in promos) + "</blockquote>" if promos else "No promo codes yet. Create one to reward your customers."
    rows = [[btn("Create code", "prn", "primary", icon="none")]]
    rows += [[btn(f"{p['code']} · {p['used']}/{p['max_uses']}", f"prc:{p['code']}", icon="none")] for p in promos[:8]]
    rows.append(nav("adm"))
    return f"{E('gift')} <b>Promo codes</b>\n\n{body}", kb(*rows)


@router.callback_query(F.data == "adm_pr")
async def cb_pr(cb: CallbackQuery, state: FSMContext):
    if not await _guard(cb):
        return
    await state.clear()
    await cb.answer()
    t, k = await _promo_list_view()
    await show(cb, t, k)


@router.callback_query(F.data == "prn")
async def cb_pr_new(cb: CallbackQuery, state: FSMContext):
    if not await _guard(cb):
        return
    await cb.answer()
    await ask(cb, state, PromoState.new,
              f"{E('gift')} <b>New promo code</b>\nSend the details in one line:\n<blockquote><code>CODE  AMOUNT_₹  USES  [DAYS]</code></blockquote>\n"
              "Example: <code>WELCOME 50 100 30</code>\n₹50 bonus · 100 users · valid for 30 days.\n"
              "Use <code>RANDOM</code> as the code to generate one automatically.", "adm_pr")


def parse_promo(text: str):
    """'CODE 50 100 30' -> (code, inr, uses, days|None) or an error string."""
    p = (text or "").split()
    if len(p) not in (3, 4):
        return "Format: CODE AMOUNT_₹ USES [DAYS]"
    code = p[0].upper()
    if code == "RANDOM":
        code = "".join(random.choice("ABCDEFGHJKLMNPQRSTUVWXYZ23456789") for _ in range(8))
    if not re.fullmatch(r"[A-Z0-9_-]{3,32}", code):
        return "Code: 3-32 letters/digits (A-Z, 0-9, - _)."
    amt = _parse_amount(p[1])
    if amt is None:
        return "Amount must be a positive number (in ₹)."
    if not p[2].isdigit() or int(p[2]) < 1:
        return "Uses must be a whole number ≥ 1."
    days = None
    if len(p) == 4:
        if not p[3].isdigit() or int(p[3]) < 1:
            return "Days must be a whole number ≥ 1."
        days = int(p[3])
    return code, amt, int(p[2]), days


@router.message(PromoState.new)
async def msg_pr_new(m: Message, state: FSMContext):
    if not is_admin(m.from_user.id):
        return
    r = parse_promo(m.text or "")
    if isinstance(r, str):
        return await retry_prompt(m, state, esc(r))
    code, inr_amt, uses, days = r
    usd = (inr_amt / RATE["inr"]).quantize(SIX, rounding=ROUND_DOWN)
    if usd <= 0:
        return await retry_prompt(m, state, "Amount too small for the current rate.")
    exp = (datetime.now(timezone.utc) + timedelta(days=days)).isoformat() if days else None
    try:
        await db.create_promo(code, usd, uses, exp)
    except DBError as e:
        return await retry_prompt(m, state, "Code already exists." if "duplicate" in str(e).lower() or "23505" in str(e) else esc(str(e)[:120]))
    spawn(db.audit(f"bot:{m.from_user.id}", "promo_create", code, f"₹{inr_amt} x{uses}"))
    await answer_in(m, state, f"{E('success')} <b>Code created</b>\n<code>{esc(code)}</code> · {rs(usd)} · {uses} use(s)" + (f" · {days} days" if days else ""),
                    kb([btn("Promo codes", "adm_pr", icon="none")], nav("adm")))


async def _promo_detail_view(code: str):
    p = next((x for x in await db.list_promos(100) if x["code"] == code), None)
    if not p:
        return None
    return f"{E('gift')} <b>Promo code</b>\n\n<blockquote>{_promo_line(p)}</blockquote>", kb(
        [btn("Disable" if p["active"] else "Enable", f"prt:{code}", "danger" if p["active"] else "primary", icon="none"), btn("Delete", f"prd:{code}", "danger", icon="none")],
        nav("adm_pr"))


@router.callback_query(F.data.startswith("prc:"))
async def cb_pr_code(cb: CallbackQuery):
    if not await _guard(cb):
        return
    v = await _promo_detail_view(cb.data[4:])
    if not v:
        return await cb.answer("Code not found", show_alert=True)
    await cb.answer()
    await show(cb, *v)


@router.callback_query(F.data.startswith("prt:"))
async def cb_pr_toggle(cb: CallbackQuery):
    if not await _guard(cb):
        return
    code = cb.data[4:]
    p = next((x for x in await db.list_promos(100) if x["code"] == code), None)
    if p:
        await db.set_promo_active(code, not p["active"])
        spawn(db.audit(f"bot:{cb.from_user.id}", "promo_toggle", code))
    await cb.answer("Updated")
    v = await _promo_detail_view(code)
    if v:
        await show(cb, *v)


@router.callback_query(F.data.startswith("prd:"))
async def cb_pr_delete(cb: CallbackQuery):
    if not await _guard(cb):
        return
    await db.delete_promo(cb.data[4:])
    spawn(db.audit(f"bot:{cb.from_user.id}", "promo_delete", cb.data[4:]))
    await cb.answer("Deleted")
    t, k = await _promo_list_view()
    await show(cb, t, k)


@router.message(F.text & ~F.text.startswith("/"))
async def fallback(m: Message, dbuser: dict):
    t, k = home_view(dbuser, m.from_user)
    await m.answer(t, reply_markup=k)


# ───────────────────────── app wiring ─────────────────────────
def build_dp() -> Dispatcher:
    dp = Dispatcher(storage=MemoryStorage())
    dp.message.outer_middleware(UserMW())
    dp.callback_query.outer_middleware(UserMW())
    dp.include_router(stock_admin.make_router(db, is_admin, show, ask, retry_prompt, answer_in))
    dp.include_router(bonus.make_router(is_admin, db))
    dp.include_router(offer.router)
    dp.include_router(RA.router)
    dp.include_router(feed.router)  # before the main router: that one has a catch-all handler
    dp.include_router(router)
    return dp


async def health(_):
    return web.Response(text="ok")


async def first_start_setup(bot: Bot):
    if not EMO or (await db.get_setting("theme_ver")) != T.THEME_VERSION:  # first start / new theme version: apply default premium theme once
        try:
            f, _ = await apply_default_theme(bot)
            if f:
                await db.set_setting("theme_ver", T.THEME_VERSION)
            log.info("auto-applied %s emoji slots", len(f))
        except Exception:
            log.exception("auto emoji theme failed")
    elif (await db.get_setting("slots_ver")) != "v18":  # new emoji slots (party, fire, bolt...) get a premium emoji; existing choices stay
        try:
            f, _ = await apply_default_theme(bot, only_missing=True)
            await db.set_setting("slots_ver", "v18")
            log.info("filled %s new emoji slots", len(f))
        except Exception:
            log.exception("filling new emoji slots failed")
    try:
        await invites.load_page_emojis(db)
    except Exception:
        log.exception("could not load referral emojis")
    if not BRANDS:  # first start: auto-apply all built-in logos
        try:
            n, _ = await apply_brand_presets(bot)
            log.info("auto-applied %s brand logos", n)
        except Exception:
            log.exception("auto brand apply failed")


async def check_store_schema():
    try:
        if await db._req("POST", "/rpc/store_ready_v60", body={}) is True:
            return
    except Exception as exc:
        raise RuntimeError("Cannot verify V60 migration. Check Supabase connectivity and upgrade_v60.sql.") from exc
    raise RuntimeError("Missing wallet functions. Apply schema.sql before starting the bot.")


async def register_telegram_webhook(bot, dp, path, secret):
    base = C.telegram_base_url()
    await bot.set_webhook(
        base + path,
        secret_token=secret,
        allowed_updates=dp.resolve_used_update_types(),
        drop_pending_updates=False,
    )
    log.info("Telegram webhook registered on %s", base)


def main():
    global cryptopay
    bot = Bot(C.BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = build_dp()
    dp["broadcast_manager"] = broadcasts.Manager(db, bot)
    dp.shutdown.register(membership.close)
    token = C.CRYPTOBOT_API_TOKEN
    if token and token.isascii() and token.isprintable():
        cryptopay = CryptoPay(token, db, lambda ref, extra: credit_deposit(bot, ref, extra))
        dp.startup.register(cryptopay.start)
        dp.shutdown.register(cryptopay.close)
    bot.session.middleware(T.PremiumEmojiMW())
    bot.session.middleware(group_cleanup.protect_group_messages)

    if not C.BASE_URL:
        log.info("No WEBHOOK_BASE_URL / RENDER_EXTERNAL_URL → polling mode")

        async def run():
            await check_store_schema()
            await bot.delete_webhook(drop_pending_updates=False)
            await load_markups()
            await first_start_setup(bot)
            await feed.start(bot, db, get_products, is_admin, notify_admins)
            await offer.start(bot, db, is_admin, notify_admins)
            spawn(reconcile_store(bot))
            spawn(alert_watch(bot))
            spawn(stock_admin.watch(bot, db, notify_admins, _broadcast_alert, ALERT_COOLDOWN, ALERT_MIN_DROP,
                                    get_suppliers=_supplier_products if C.CUPPON_API_KEY else None))
            spawn(join_watch(bot))
            spawn(watch_invites(bot))
            spawn(gemini.watch(bot, db, deliver))
            if ccpay:
                spawn(cc_reconcile(bot))  # polling mode has no webhook: reconciliation credits the deposits
            try:
                await dp.start_polling(bot)
            finally:
                await api.close()
                await db.close()
                if rzp:
                    await rzp.close()
                if ccpay:
                    await ccpay.close()
                if bpay:
                    await bpay.close()

        asyncio.run(run())
        return

    secret = hashlib.sha256(C.BOT_TOKEN.encode()).hexdigest()[:48]
    path = f"/webhook/{secret[:16]}"

    async def on_startup(bot: Bot):
        await check_store_schema()
        await register_telegram_webhook(bot, dp, path, secret)
        await load_markups()
        await first_start_setup(bot)
        await feed.start(bot, db, get_products, is_admin, notify_admins)
        await offer.start(bot, db, is_admin, notify_admins)
        if C.API_ENABLED:
            await RA.start()
        spawn(reconcile_store(bot))
        spawn(alert_watch(bot))
        spawn(stock_admin.watch(bot, db, notify_admins, _broadcast_alert, ALERT_COOLDOWN, ALERT_MIN_DROP,
                                    get_suppliers=_supplier_products if C.CUPPON_API_KEY else None))
        spawn(join_watch(bot))
        spawn(watch_invites(bot))
        spawn(gemini.watch(bot, db, deliver))
        if bp_enabled():
            log.info("Binance Pay (amount + Order ID verification) enabled")
        if ccpay:
            spawn(cc_reconcile(bot))

    async def on_shutdown(bot: Bot):
        await api.close()
        await db.close()
        if ccpay:
            await ccpay.close()
        if bpay:
            await bpay.close()
        if rzp:
            await rzp.close()

    dp.startup.register(on_startup)
    dp.shutdown.register(on_shutdown)

    app = web.Application()
    app["bot"] = bot
    invites.setup(app, db, WEB.verify_webapp, invite_captcha_passed)
    if WEB.enabled():  # v47: the website is served at "/" (health check still answers 200 there) + /health
        WEB.setup(app, db=db, supplier=api, get_products=get_products, markup=markup, qty_limit=qty_limit, item_text=_item_text,
                  notify_admins=notify_admins, is_admin=is_admin, bot=bot, feed_purchase=feed.purchase, rzp=rzp, rzp_enabled=rzp_enabled,
                  rzp_verify=rzp_verify, deliver=deliver, spawn=spawn,
                  cryptopay=cryptopay,
                  bpay=bpay, pay_id=C.BINANCE_PAY_ID, bp_lock=BP_LOCK, deposit_receipt=deposit_receipt)
    else:
        app.router.add_get("/", health)
    if C.API_ENABLED:  # reseller REST API + docs (/api/docs)
        RA.setup(app, db=db, supplier=api, get_products=get_products, markup=markup, qty_limit=qty_limit, item_text=_item_text,
                 notify_admins=notify_admins, is_admin=is_admin, bot=bot, feed_purchase=feed.purchase)
    if C.ADMIN_WEB_PASSWORD:
        webadmin.setup(app, SimpleNamespace(db=db, bot=bot, broadcasts=dp["broadcast_manager"], render_alert=_render_resend,
                                            get_products=get_products, MARKUPS=MARKUPS, markup=markup, set_runtime=set_runtime, E=E, group_targets=admin_group_targets, announce_source=announce_source))
    else:
        log.info("Web admin disabled (set ADMIN_WEB_PASSWORD to enable)")
    if upi_enabled():
        app.router.add_post("/ipn/upi", upi_webhook)
        log.info("UPI gateway enabled")
    if rzp_enabled() and C.RAZORPAY_WEBHOOK_SECRET and C.BASE_URL:
        app.router.add_post("/ipn/razorpay", rzp_webhook)
        log.info("Razorpay webhook enabled")
    if ccpay and C.BASE_URL:
        app.router.add_post("/ipn/ccpayment", cc_webhook)
        log.info("Auto-deposits enabled (CCPayment) - webhook: %s/ipn/ccpayment", C.BASE_URL)
    SimpleRequestHandler(dispatcher=dp, bot=bot, secret_token=secret).register(app, path=path)
    setup_application(app, dp, bot=bot)
    web.run_app(app, host="0.0.0.0", port=C.PORT)


if __name__ == "__main__":
    main()
