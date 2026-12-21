"""v59 website: premium storefront served by the bot's own web server.

Same wallet, same prices, same supplier stock as the Telegram bot.
  /                     the website (web/index.html)
  /w/api/*              JSON API used by the page
  /w/logo/<id>          product logo (admin photo -> supplier image -> ./logos -> premium-emoji sticker)

Login:  email first (existing -> password, new -> name + password, optional email OTP when SMTP_* is set)
        |  "Continue with Telegram": website gives a one-time link, the user confirms in the bot (no BotFather domain setup needed)
        |  (legacy) Telegram Login Widget / Mini App initData still verified
Wallet: email accounts get a private wallet row in `users` with a NEGATIVE id (-web_accounts.id). Linking Telegram moves it.
"""

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import smtplib
import time
import uuid
from collections import defaultdict, deque
from contextlib import suppress
from datetime import datetime, timedelta, timezone
from decimal import ROUND_DOWN, ROUND_UP, Decimal
from email.message import EmailMessage
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qsl
from weakref import WeakValueDictionary

import httpx
from aiohttp import web

import bonus
from bestsellers import Bestsellers
import config as C
from cryptopay import payment_link
import stock
import supplier_pricing as pricing
import payment_qr
import theme as T
from cupponhub import delivery, APIError
from db import DBError
from fmt import RATE

log = logging.getLogger("website")
STORE_NAME = "Cuppon's Store"
SIX = Decimal("0.000001")
INDEX = Path(__file__).parent / "web" / "index.html"
ASSETS = INDEX.parent / "assets"
SESSION_DAYS = 30
_hash_slots = asyncio.Semaphore(3)
_logo_slots = asyncio.Semaphore(6)
_next_sweep = 0.0
ctx = SimpleNamespace(
    db=None,
    supplier=None,
    get_products=None,
    markup=None,
    qty_limit=None,
    item_text=None,
    notify_admins=None,
    is_admin=lambda uid: False,
    bot=None,
    feed_purchase=None,
    rzp=None,
    rzp_enabled=lambda: False,
    rzp_verify=None,
    render_qr=payment_qr.razorpay_png,
    bpay=None,
    cryptopay=None,
    pay_id="",
    bp_lock=asyncio.Lock(),
    deposit_receipt=None,
    deliver=None,
    spawn=None,
)
_locks = WeakValueDictionary()
_hits: dict[str, deque] = defaultdict(deque)
_resets = {}
_pending: dict[str, dict] = {}  # email -> signup waiting for its OTP code
_tgl: dict[str, dict] = {}  # one-time Telegram login links: token -> {exp, mode, acc, state, u}
_logo_cache: dict[str, tuple] = {}  # logo id -> (expires, bytes|None, content_type)
_meta = {"username": None, "http": None}


def enabled() -> bool:
    return os.getenv("WEBSITE_ENABLED", "1").strip() not in ("0", "false", "False", "off") and bool(
        INDEX.exists()
    )


def site_url() -> str:
    """HTTPS address of the website (used for the bot's Open Website button). WEBSITE_URL overrides the server URL (custom domain)."""
    return (os.getenv("WEBSITE_URL", "").strip() or C.BASE_URL).rstrip("/")


class WErr(Exception):
    def __init__(self, status: int, message: str, **extra):
        super().__init__(message)
        self.status, self.message, self.extra = status, message, extra


# ───────────────────────── small helpers ─────────────────────────
def _ip(request) -> str:
    return request.headers.get("X-Forwarded-For", "").split(",")[0].strip() or request.remote or "?"


def _limit(key: str, n: int, per: int):
    global _next_sweep
    now = time.time()
    if now >= _next_sweep:
        for k in [k for k, v in _hits.items() if not v or v[-1] < now - 600]:
            _hits.pop(k, None)
        for pool in (_pending, _tgl, _resets):
            for k in [k for k, v in pool.items() if v["exp"] < now]:
                pool.pop(k, None)
        _next_sweep = now + 60
    if len(_hits) >= 50000 and key not in _hits:
        raise WErr(429, "Store is busy. Try again shortly.")
    q = _hits[key]
    while q and q[0] < now - per:
        q.popleft()
    if len(q) >= n:
        raise WErr(429, "Too many attempts. Please wait a few minutes and try again.")
    q.append(now)


def _secret() -> bytes:
    return (
        os.getenv("WEB_SECRET", "").strip() or hashlib.sha256(("web|" + C.BOT_TOKEN).encode()).hexdigest()
    ).encode()


def _sign(payload: dict) -> str:
    raw = base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode()).decode().rstrip("=")
    return f"{raw}.{hmac.new(_secret(), raw.encode(), hashlib.sha256).hexdigest()[:40]}"


def _unsign(tok: str | None) -> dict | None:
    try:
        raw, mac = (tok or "").split(".")
        good = hmac.new(_secret(), raw.encode(), hashlib.sha256).hexdigest()[:40]
        if not hmac.compare_digest(good, mac):
            return None
        d = json.loads(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)))
        return d if d.get("e", 0) > time.time() else None
    except Exception:
        return None


def _json(data: dict, status: int = 200) -> web.Response:
    return web.json_response(data, status=status, headers={"Cache-Control": "no-store"})


async def _body(request) -> dict:
    if request.content_type != "application/json":
        raise WErr(415, "Send a JSON request.")
    try:
        d = await request.json()
    except (ValueError, UnicodeError, RecursionError):
        raise WErr(400, "Invalid JSON.")
    if not isinstance(d, dict):
        raise WErr(400, "Expected a JSON object.")
    return d


async def _rpc(name, **params):
    try:
        return await ctx.db._req("POST", "/rpc/web_" + name, body=params)
    except DBError as exc:
        for reason, message in {
            "link_conflict": "This Telegram account is already linked.",
            "order_in_progress": "Wait for outstanding orders to finish before linking.",
            "wallet_changed": "Your account changed. Refresh and try again.",
            "ref_conflict": "This checkout reference belongs to another order.",
        }.items():
            if reason in str(exc):
                raise WErr(409, message) from exc
        raise


def _inr(usd) -> Decimal:
    return (Decimal(str(usd)) * RATE["inr"]).quantize(Decimal("0.01"), rounding=ROUND_UP)


def _inr_floor(usd) -> Decimal:
    return (Decimal(str(usd)) * RATE["inr"]).quantize(Decimal("0.01"), rounding=ROUND_DOWN)


def _num(d) -> float:
    return float(Decimal(str(d)))


# ───────────────────────── passwords / email ─────────────────────────
def _hash_pw(pw: str) -> str:
    salt = os.urandom(16)
    h = hashlib.scrypt(pw.encode(), salt=salt, n=2**14, r=8, p=1, dklen=32)
    return f"s1${salt.hex()}${h.hex()}"


def _check_pw(pw: str, stored: str) -> bool:
    try:
        _v, salt, h = stored.split("$")
        calc = hashlib.scrypt(pw.encode(), salt=bytes.fromhex(salt), n=2**14, r=8, p=1, dklen=32)
        return hmac.compare_digest(calc.hex(), h)
    except Exception:
        return False


def smtp_ready() -> bool:
    return all(os.getenv(k, "").strip() for k in ("SMTP_HOST", "SMTP_USER", "SMTP_PASS"))


def _send_mail(to: str, subject: str, text: str):
    msg = EmailMessage()
    msg["Subject"], msg["To"] = subject, to
    msg["From"] = os.getenv("SMTP_FROM", "").strip() or os.getenv("SMTP_USER")
    msg.set_content(text)
    host, port = os.getenv("SMTP_HOST"), int(os.getenv("SMTP_PORT", "465"))
    if port == 465:
        s = smtplib.SMTP_SSL(host, port, timeout=20)
    else:
        s = smtplib.SMTP(host, port, timeout=20)
        s.starttls()
    with s:
        s.login(os.getenv("SMTP_USER"), os.getenv("SMTP_PASS"))
        s.send_message(msg)


_EMAIL = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,120}\.[A-Za-z]{2,}$")


def _email(v) -> str:
    e = str(v or "").strip().lower()
    if not _EMAIL.match(e) or len(e) > 150:
        raise WErr(422, "Enter a valid email address.")
    return e


def _pw(v) -> str:
    p = v if isinstance(v, str) else ""
    if len(p) < 8 or len(p) > 72:
        raise WErr(422, "Password must be 8 to 72 characters.")
    return p


def _name(v) -> str:
    n = re.sub(r"\s+", " ", v if isinstance(v, str) else "").strip()[:40]
    if not n:
        raise WErr(422, "Enter your name.")
    return n


# ───────────────────────── accounts / sessions ─────────────────────────
async def _find_acc(email: str):
    rows = await ctx.db._req("GET", "/web_accounts", params={"email": f"eq.{email}", "limit": 1})
    return rows[0] if rows else None


async def _make_acc(email: str, name: str, pass_hash: str) -> dict:
    try:
        aid = await _rpc("create_account", p_email=email, p_name=name, p_hash=pass_hash)
    except DBError as e:
        if "23505" in str(e):
            raise WErr(409, "An account with this email already exists. Sign in instead.")
        raise
    return {"id": aid, "tg_id": -aid, "pass_hash": pass_hash}


def _password_tag(acc):
    return hmac.new(_secret(), acc["pass_hash"].encode(), hashlib.sha256).hexdigest()[:32]


def _session(request, kind: str, ident: int, data: dict | None = None, acc=None) -> web.Response:
    resp = _json({"ok": True, **(data or {})})
    https = request.headers.get("X-Forwarded-Proto", request.scheme) == "https"
    tok = _sign({"pw": _password_tag(acc) if acc else None, "k": kind, "i": ident, "e": int(time.time()) + SESSION_DAYS * 86400})
    resp.set_cookie(
        "cs", tok, max_age=SESSION_DAYS * 86400, httponly=True, samesite="Lax", secure=https, path="/"
    )
    return resp


async def _me(request, required: bool = True):
    s = _unsign(request.cookies.get("cs"))
    me = None
    if s:
        acc = None
        if s["k"] == "t":
            uid = int(s["i"])
        else:
            rows = await ctx.db._req("GET", "/web_accounts", params={"id": f"eq.{int(s['i'])}", "limit": 1})
            acc = rows[0] if rows else None
            uid = acc["tg_id"] if acc and s.get("pw") == _password_tag(acc) else None
        if uid is not None:
            u = await ctx.db.get_user(uid)
            if u and not u.get("is_banned"):
                me = {"uid": uid, "user": u, "acc": acc}
    if required and not me:
        raise WErr(401, "Please sign in to continue.", login=True)
    return me


def _me_json(me: dict) -> dict:
    u, acc = me["user"], me["acc"]
    bal = Decimal(str(u.get("balance") or 0))
    return {
        "name": (acc or {}).get("name") or u.get("first_name") or u.get("username") or "Customer",
        "email": (acc or {}).get("email"),
        "telegram": me["uid"] > 0,
        "username": u.get("username"),
        "id": me["uid"],
        "balance_usd": _num(bal),
        "balance_inr": _num(_inr_floor(bal)),
        "spent_usd": _num(u.get("total_spent") or 0),
    }


# ───────────────────────── Telegram verification ─────────────────────────
def _tg_fresh(auth_date) -> bool:
    try:
        return -60 <= time.time() - int(auth_date) < 86400
    except Exception:
        return False


def verify_widget(d: dict) -> dict | None:
    """Telegram Login Widget payload -> user dict, or None."""
    d = {k: str(v) for k, v in d.items() if v is not None}
    h = d.pop("hash", "")
    s = "\n".join(f"{k}={d[k]}" for k in sorted(d))
    calc = hmac.new(hashlib.sha256(C.BOT_TOKEN.encode()).digest(), s.encode(), hashlib.sha256).hexdigest()
    if not h or not hmac.compare_digest(calc, h) or not _tg_fresh(d.get("auth_date")):
        return None
    try:
        return {"id": int(d["id"]), "first_name": d.get("first_name"), "username": d.get("username")}
    except Exception:
        return None


def verify_webapp(init_data: str) -> dict | None:
    """Telegram Mini App initData -> user dict, or None."""
    pairs = dict(parse_qsl(init_data or "", keep_blank_values=True))
    h = pairs.pop("hash", "")
    s = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    key = hmac.new(b"WebAppData", C.BOT_TOKEN.encode(), hashlib.sha256).digest()
    if (
        not h
        or not hmac.compare_digest(hmac.new(key, s.encode(), hashlib.sha256).hexdigest(), h)
        or not _tg_fresh(pairs.get("auth_date"))
    ):
        return None
    try:
        u = json.loads(pairs["user"])
        return {"id": int(u["id"]), "first_name": u.get("first_name"), "username": u.get("username")}
    except Exception:
        return None


async def _tg_user(u: dict) -> dict:
    row = await ctx.db.upsert_user(u["id"], u.get("username"), u.get("first_name"))
    if row.get("is_banned"):
        raise WErr(403, "This account is blocked. Contact support.")
    return row


# ───────────────────────── catalog ─────────────────────────
def _pub(p: dict) -> dict:
    unit = pricing.total(p, 1, ctx.markup)
    raw = stock.source(p).get("raw") or {}
    desc = next(
        (
            str(raw[k]).strip()[:2000]
            for k in ("description", "short_description", "desc")
            if isinstance(raw.get(k), str) and raw[k].strip()
        ),
        "",
    )
    category = T.category_of(p)
    category = {"ai tools": "AI Tools", "vpn": "VPN"}.get(category.lower(), category)
    name = re.sub(r"[\s_]+", " ", str(p.get("name") or p["key"])).strip()[:240]
    if name.islower():
        name = name.title()
    return {
        "key": p["key"],
        "id": T.pkh(p["key"]),
        "name": name or str(p["key"]),
        "category": category,
        "desc": desc,
        "brand": T.simpleicons_slug(p),
        "custom_logo": T.logo_src(p) is not None,
        "usd": _num(unit),
        "inr": _num(_inr(unit)),
        "stock": max(int(p["stock"]), 0),
        "max": int(ctx.qty_limit(p)),
    }


def _binance_enabled():
    return bool(ctx.bpay and ctx.pay_id and "USDT" in C.BINANCE_PAY_ASSETS)


async def h_config(request):
    bot, me = await asyncio.gather(_bot_username(), _me(request, required=False))
    crypto_ready = bool(ctx.cryptopay and ctx.cryptopay.ready)
    return _json(
        {
            "ok": True,
            "demo": getattr(ctx, "demo", False),
            "name": STORE_NAME,
            "bot": bot,
            "support": C.SUPPORT_USERNAME,
            "channel": C.JOIN_LINK,
            "rate": _num(RATE["inr"]),
            "topup": bool(ctx.rzp_enabled() or _binance_enabled() or crypto_ready),
            "cryptobot": crypto_ready,
            "crypto_min": _num(C.MIN_DEPOSIT),
            "crypto_max": _num(C.MAX_DEPOSIT),
            "upi": bool(ctx.rzp_enabled()),
            "qr_minutes": C.RAZORPAY_EXPIRY_MIN,
            "binance": _binance_enabled(),
            "min_usdt": _num(C.MIN_DEPOSIT_BINANCE),
            "max_usdt": _num(C.MAX_DEPOSIT_BINANCE),
            "order_minutes": C.BINANCE_ORDER_LOOKBACK_MIN,
            "min_inr": _num(C.MIN_DEPOSIT_INR),
            "max_inr": _num(C.MAX_DEPOSIT_INR),
            "otp": smtp_ready(),
            "maintenance": bool(C.MAINTENANCE and not (me and ctx.is_admin(me["uid"]))),
            "me": _me_json(me) if me else None,
        }
    )


_refresh_lock = asyncio.Lock()
_bestsellers = Bestsellers()


async def h_products(request):
    try:
        if request.query.get("refresh") == "1":
            # Collapse simultaneous refresh clicks into one supplier request.
            async with _refresh_lock:
                force = time.monotonic() - _meta.get("last_refresh", -10) >= 5
                prods = await ctx.get_products(force=force)
                _meta["last_refresh"] = time.monotonic() if force else _meta["last_refresh"]
        else:
            prods = await ctx.get_products()
    except Exception:
        raise WErr(503, "The catalog is temporarily unavailable. Please try again shortly.")
    items = sorted(
        (_pub(p) for p in prods.values()),
        key=lambda x: (x["stock"] <= 0, x["category"].lower(), x["name"].lower()),
    )
    popular = await _bestsellers.available(ctx.db, items)
    resp = _json({"ok": True, "bestsellers": popular, "products": items, "rate": _num(RATE["inr"])})
    resp.enable_compression()
    return resp


# ───────────────────────── logos ─────────────────────────
async def _http() -> httpx.AsyncClient:
    if not _meta["http"]:
        _meta["http"] = httpx.AsyncClient(timeout=10.0, follow_redirects=True)
    return _meta["http"]


_CT = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".svg": "image/svg+xml",
}


async def _tg_file(file_id: str):
    f = await ctx.bot.get_file(file_id)
    buf = await ctx.bot.download_file(f.file_path)
    return buf.read(), _CT.get(Path(f.file_path or "").suffix.lower(), "image/jpeg")


async def _logo_source(p: dict):
    src = T.logo_src(p)
    try:
        if src is not None:
            if hasattr(src, "path"):
                path = Path(src.path)
                return path.read_bytes(), _CT.get(path.suffix.lower(), "image/png")
            if isinstance(src, str) and src.startswith("https://"):
                r = await (await _http()).get(src)
                ct = r.headers.get("content-type", "").split(";")[0]
                if r.status_code == 200 and ct.startswith("image/") and len(r.content) < 3_000_000:
                    return r.content, ct
            elif isinstance(src, str):
                return await _tg_file(src)
    except Exception:
        log.warning("logo source failed for %s", p.get("key"), exc_info=True)
    # Last-resort real logo: Simple Icons CDN, keyed by a brand word in the
    # product NAME only (theme.simpleicons_slug). No supplier image, admin
    # photo or emoji mapping exists for most products, which is why /w/logo
    # used to 404 for ~73 of 81 products and the page fell back to monograms.
    slug = T.simpleicons_slug(p)
    if slug:
        try:
            r = await (await _http()).get(f"https://cdn.simpleicons.org/{slug}")
            ct = r.headers.get("content-type", "").split(";")[0]
            if r.status_code == 200 and ct.startswith("image/") and len(r.content) < 3_000_000:
                return r.content, ct
        except Exception:
            log.warning("simpleicons logo failed for %s", p.get("key"), exc_info=True)
    bid = T.brand_id(p)
    if bid:
        try:
            st = (await ctx.bot.get_custom_emoji_stickers([bid]))[0]
            fid = st.thumbnail.file_id if ((st.is_animated or st.is_video) and st.thumbnail) else st.file_id
            data, _ct = await _tg_file(fid)
            return data, "image/webp"
        except Exception:
            log.warning("emoji logo failed for %s", p.get("key"), exc_info=True)
    return None


async def h_logo(request):
    h = request.match_info["h"][:16]
    hit = _logo_cache.get(h)
    if not hit or hit[0] < time.time():
        prods = await ctx.get_products()
        p = next((x for x in prods.values() if T.pkh(x["key"]) == h), None)
        if not p:
            raise web.HTTPNotFound()
        async with _logo_slots:
            got = await _logo_source(p)
        if len(_logo_cache) >= 400 or sum(len(row[1] or b"") for row in _logo_cache.values()) > 24_000_000:
            _logo_cache.clear()
        hit = _logo_cache[h] = (
            time.time() + (6 * 3600 if got else 600),
            got[0] if got else None,
            got[1] if got else "",
        )
    if not hit[1]:
        raise web.HTTPNotFound()
    return web.Response(
        body=hit[1],
        content_type=hit[2],
        headers={
            "Cache-Control": "public, max-age=3600, stale-while-revalidate=86400",
            "Content-Security-Policy": "default-src 'none'; sandbox",
            "X-Content-Type-Options": "nosniff",
        },
    )


# ───────────────────────── auth endpoints ─────────────────────────
async def h_signup(request):
    _limit(f"su:{_ip(request)}", 6, 600)
    b = await _body(request)
    email, name, pw = _email(b.get("email")), _name(b.get("name")), _pw(b.get("password"))
    if await _find_acc(email):
        raise WErr(409, "An account with this email already exists. Sign in instead.")
    async with _hash_slots:
        ph = await asyncio.to_thread(_hash_pw, pw)
    if smtp_ready():
        code = f"{secrets.randbelow(10**6):06d}"
        _pending[email] = {
            "name": name,
            "ph": ph,
            "code": hashlib.sha256(code.encode()).hexdigest(),
            "exp": time.time() + 600,
            "tries": 0,
        }
        try:
            await asyncio.to_thread(
                _send_mail,
                email,
                f"{STORE_NAME}: your verification code",
                f"Your {STORE_NAME} verification code is {code}\nIt is valid for 10 minutes. If this was not you, ignore this email.",
            )
        except Exception:
            log.exception("OTP email failed")
            _pending.pop(email, None)
            raise WErr(503, "We could not send the verification email. Please try again later.")
        return _json({"ok": True, "verify": True})
    acc = await _make_acc(email, name, ph)
    return _session(request, "a", acc["id"], {"me": True}, acc)


async def h_verify(request):
    _limit(f"vf:{_ip(request)}", 12, 600)
    b = await _body(request)
    email = _email(b.get("email"))
    pend = _pending.get(email)
    if not pend or pend["exp"] < time.time():
        raise WErr(410, "The code expired. Create your account again.")
    pend["tries"] += 1
    if pend["tries"] > 5:
        _pending.pop(email, None)
        raise WErr(429, "Too many wrong codes. Create your account again.")
    if not hmac.compare_digest(
        pend["code"], hashlib.sha256(str(b.get("code", "")).strip().encode()).hexdigest()
    ):
        raise WErr(422, "That code is not correct.")
    _pending.pop(email, None)
    acc = await _make_acc(email, pend["name"], pend["ph"])
    return _session(request, "a", acc["id"], {"me": True}, acc)


async def h_reset(request):
    if not smtp_ready():
        raise WErr(503, "Email recovery is unavailable.")
    _limit(f"reset:{_ip(request)}", 12, 600)
    b = await _body(request)
    email = _email(b.get("email"))
    if "code" not in b:
        _limit(f"reset-send:{email}", 3, 600)
        acc = await _find_acc(email)
        if acc:
            code = f"{secrets.randbelow(10**6):06d}"
            entry = {"id": acc["id"], "old": acc["pass_hash"], "exp": time.time()+600,
                     "tries": 0, "digest": hmac.digest(_secret(), code.encode(), "sha256")}
            _resets[email] = entry
            try:
                await asyncio.to_thread(_send_mail, email, f"{STORE_NAME}: password reset",
                    f"Your password reset code is {code}. It expires in 10 minutes. Never share it.")
            except Exception:
                if _resets.get(email) is entry:
                    _resets.pop(email)
                raise WErr(503, "Could not send the email. Try again later.")
        return _json({"ok": True})
    pw = _pw(b.get("password"))
    entry = _resets.get(email)
    if not entry or entry["exp"] < time.time():
        raise WErr(410, "Request a new password reset code.")
    entry["tries"] += 1
    digest = hmac.digest(_secret(), str(b["code"]).strip().encode(), "sha256")
    if not hmac.compare_digest(entry["digest"], digest):
        if entry["tries"] >= 5:
            _resets.pop(email)
        raise WErr(422, "Invalid code. Request a new code after five attempts.")
    _resets.pop(email)
    async with _hash_slots:
        ph = await asyncio.to_thread(_hash_pw, pw)
    if not await _rpc("reset_password", p_id=entry["id"], p_old=entry["old"], p_new=ph):
        raise WErr(409, "Password has changed. Sign in again.")
    return _json({"ok": True})


async def h_login(request):
    ip = _ip(request)
    b = await _body(request)
    email = _email(b.get("email"))
    _limit(f"li:{ip}", 12, 600)
    _limit(f"le:{email}", 8, 600)
    acc = await _find_acc(email)
    async with _hash_slots:
        ok = bool(acc) and await asyncio.to_thread(_check_pw, str(b.get("password") or ""), acc["pass_hash"])
    if not ok:
        raise WErr(401, "Wrong email or password.")
    u = await ctx.db.get_user(acc["tg_id"])
    if u and u.get("is_banned"):
        raise WErr(403, "This account is blocked. Contact support.")
    return _session(request, "a", acc["id"], {"me": True}, acc)


async def h_tg_login(request):
    _limit(f"tg:{_ip(request)}", 20, 600)
    b = await _body(request)
    if not isinstance(b.get("user", {}), dict) or not isinstance(b.get("init_data", ""), str):
        raise WErr(422, "Invalid Telegram data.")
    u = verify_webapp(b["init_data"]) if b.get("init_data") else verify_widget(b.get("user") or {})
    if not u:
        raise WErr(401, "Telegram login could not be verified. Please try again.")
    await _tg_user(u)
    return _session(request, "t", u["id"], {"me": True})


async def _do_link(me: dict, u: dict):
    """Email account -> attach a real Telegram account. The wallet, orders and deposits move to the Telegram id."""
    if not me["acc"]:
        raise WErr(400, "Your session is already a Telegram account.")
    if me["uid"] > 0:
        raise WErr(409, "Telegram is already connected.")
    await _tg_user(u)
    await _rpc("link_wallet", p_account=me["acc"]["id"], p_telegram=u["id"])


async def h_link_tg(request):
    me = await _me(request)
    b = await _body(request)
    if not isinstance(b.get("user", {}), dict) or not isinstance(b.get("init_data", ""), str):
        raise WErr(422, "Invalid Telegram data.")
    u = verify_webapp(b["init_data"]) if b.get("init_data") else verify_widget(b.get("user") or {})
    if not u:
        raise WErr(401, "Telegram login could not be verified. Please try again.")
    await _do_link(me, u)
    return _json({"ok": True})


# ───────────────────────── "Continue with Telegram" (one-time link confirmed inside the bot) ─────────────────────────
async def h_auth_check(request):
    """Email-first sign in: tells the page whether to ask for a password (existing) or for name + password (new)."""
    _limit(f"ck:{_ip(request)}", 25, 600)
    b = await _body(request)
    email = _email(b.get("email"))
    return _json({"ok": True, "exists": bool(await _find_acc(email)), "otp": smtp_ready()})


async def _bot_username() -> str:
    if getattr(ctx, "demo", False):
        return ""
    if not _meta["username"]:
        with suppress(Exception):
            _meta["username"] = (await asyncio.wait_for(ctx.bot.get_me(), 3)).username or ""
    return _meta["username"] or ""


async def h_tg_start(request):
    _limit(f"ts:{_ip(request)}", 15, 600)
    b = await _body(request)
    mode, acc_id = ("link" if b.get("mode") == "link" else "login"), None
    if mode == "link":
        me = await _me(request)
        if not me["acc"] or me["uid"] > 0:
            raise WErr(400, "Telegram is already connected.")
        acc_id = me["acc"]["id"]
    bot = await _bot_username()
    if not bot:
        raise WErr(503, "Telegram sign-in is not available right now. Use email instead.")
    now = time.time()
    for k in [k for k, v in _tgl.items() if v["exp"] < now]:
        _tgl.pop(k, None)
    if len(_tgl) > 5000:
        raise WErr(429, "Too many sign-in requests. Please try again in a minute.")
    tok = secrets.token_hex(12)
    _tgl[tok] = {"exp": now + 300, "mode": mode, "acc": acc_id, "state": "wait", "u": None}
    return _json(
        {
            "ok": True,
            "token": tok,
            "url": f"https://t.me/{bot}?start=wl_{tok}",
            "app": f"tg://resolve?domain={bot}&start=wl_{tok}",
            "expires_in": 300,
        }
    )


def tg_peek(token: str):
    """Used by the bot: 'login' / 'link' when the token is valid and waiting, else None."""
    d = _tgl.get(token)
    return d["mode"] if d and d["exp"] > time.time() and d["state"] == "wait" else None


def tg_decide(token: str, user, ok: bool) -> bool:
    """Used by the bot when the user taps Yes / Cancel."""
    d = _tgl.get(token)
    if not d or d["exp"] < time.time() or d["state"] != "wait":
        return False
    d["state"] = "ok" if ok else "denied"
    if ok:
        d["u"] = {"id": int(user.id), "first_name": user.first_name, "username": user.username}
    return True


async def h_tg_poll(request):
    _limit(f"tp:{_ip(request)}", 300, 600)
    b = await _body(request)
    tok = str(b.get("token") or "")
    d = _tgl.get(tok)
    if not d or d["exp"] < time.time():
        _tgl.pop(tok, None)
        return _json({"ok": True, "status": "expired"})
    if d["state"] == "denied":
        _tgl.pop(tok, None)
        return _json({"ok": True, "status": "denied"})
    if d["state"] != "ok":
        return _json({"ok": True, "status": "pending"})
    _tgl.pop(tok, None)
    u = d["u"]
    if d["mode"] == "link":
        me = await _me(request)
        if not me["acc"] or me["acc"]["id"] != d["acc"]:
            raise WErr(403, "Your session changed. Please try connecting Telegram again.")
        await _do_link(me, u)
        return _json({"ok": True, "status": "done", "linked": True})
    await _tg_user(u)
    return _session(request, "t", u["id"], {"status": "done", "me": True})


async def h_logout(request):
    resp = _json({"ok": True})
    resp.del_cookie("cs", path="/")
    return resp


async def h_me(request):
    me = await _me(request)
    return _json({"ok": True, "me": _me_json(me)})


# ───────────────────────── orders / purchase ─────────────────────────
def _order_json(row: dict) -> dict:
    st = {"completed": "completed", "failed": "failed"}.get(row.get("status"), "processing")
    paid = row.get("charged") if st == "completed" else row.get("held")
    paid = 0 if st == "failed" else (paid or 0)
    out = {
        "order_id": row["order_id"],
        "name": T.nice(row.get("product_name") or row.get("product_key") or ""),
        "key": row.get("product_key"),
        "id": T.pkh(row.get("product_key") or ""),
        "quantity": int(row.get("quantity") or 0),
        "status": st,
        "usd": _num(paid),
        "inr": _num(_inr(paid)),
        "created_at": row.get("created_at"),
    }
    if st == "completed" and "items" in row:
        out["items"] = [i if stock.local(row.get("product_key")) else ctx.item_text(i) for i in (row.get("items") or [])]
    return out


async def h_orders(request):
    me = await _me(request)
    try:
        offset = int(request.query.get("offset", 0))
        if not 0 <= offset <= 1_000_000:
            raise ValueError
    except ValueError:
        raise WErr(422, "Invalid page.")
    rows = await ctx.db.list_orders(me["uid"], 21, offset)
    return _json({"ok": True, "orders": [_order_json(r) for r in rows[:20]], "more": len(rows) > 20})


async def h_order(request):
    me = await _me(request)
    order_id = request.match_info["order_id"]
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", order_id):
        raise WErr(404, "Order not found.")
    rows = await ctx.db._req(
        "GET", "/orders", params={"tg_id": f"eq.{me['uid']}", "order_id": f"eq.{order_id}", "limit": 1}
    )
    if not rows:
        raise WErr(404, "Order not found.")
    return _json({"ok": True, "order": _order_json(rows[0])})


async def h_checkout_status(request):
    """Recover a lost response without reserving another payment or requiring more funds."""
    me = await _me(request)
    uid = me["uid"]
    ref = request.match_info["ref"]
    if not re.fullmatch(r"[a-f0-9]{32}", ref):
        raise WErr(422, "Invalid checkout reference.")
    rows = await ctx.db._req(
        "GET",
        "/orders",
        params={
            "tg_id": f"eq.{uid}",
            "idem_key": f"eq.web-{uid}-{ref}",
            "select": "order_id,product_key,quantity,status",
            "limit": 1,
        },
    )
    if not rows:
        return _json({"ok": True, "order": None})
    row = rows[0]
    return _json(
        {"ok": True, "order": {key: row[key] for key in ("order_id", "product_key", "quantity", "status")}}
    )


async def h_deposits(request):
    me = await _me(request)
    rows = await ctx.db._req(
        "GET",
        "/deposits",
        params={
            "tg_id": f"eq.{me['uid']}",
            "order": "created_at.desc",
            "limit": 10,
            "select": "payment_ref,amount,credited,status,created_at,method,inr_amount,invoice_url,expires_at",
        },
    )
    history = []
    for row in rows:
        d = {
            "ref": row["payment_ref"],
            "usd": _num(row["amount"]),
            "created_at": row["created_at"],
            "status": "paid" if row["credited"] else row["status"],
            "method": row["method"],
        }
        if d["method"] == "razorpay" and d["status"] == "waiting" and row.get("expires_at"):
            left = int(
                datetime.fromisoformat(row["expires_at"].replace("Z", "+00:00")).timestamp() - time.time()
            )
            if left > 0 and row.get("invoice_url"):
                d.update(has_qr=True, inr=_num(row["inr_amount"]), expires_in=left)
            elif left <= 0:
                d["status"] = "expired"
        if (d["method"] == "cryptobot" and d["status"] == "waiting" and ctx.cryptopay
                and row.get("expires_at") and payment_link(row.get("invoice_url"))):
            d.update(url=row["invoice_url"], expires_at=row["expires_at"])
        history.append(d)
    return _json({"ok": True, "deposits": history})


async def _receipt(uid, row, balance=None):
    if row["status"] == "failed":
        raise WErr(409, "This order was refunded. Check the updated stock and try again.", refunded=True)
    if balance is None:
        balance = (await ctx.db.get_user(uid))["balance"]
    return _json(
        {
            "ok": True,
            "order": _order_json(row),
            "balance_usd": _num(balance),
            "balance_inr": _num(_inr_floor(balance)),
        },
        200 if row["status"] == "completed" else 202,
    )


async def h_buy(request):
    me = await _me(request)
    uid = me["uid"]
    _limit(f"buy:{uid}", 20, 60)
    b = await _body(request)
    key, qty, ref = b.get("product"), b.get("quantity", 1), b.get("ref")
    if not isinstance(key, str) or not key or type(qty) is not int or qty < 1:
        raise WErr(422, "Invalid product or quantity.")
    if not isinstance(ref, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,64}", ref):
        raise WErr(422, "A checkout reference is required.")
    if str(b.get("wallet_id", uid)) != str(uid):
        raise WErr(409, "Your account changed. Refresh and check your orders.")
    idem = f"web-{uid}-{ref}"
    lock = _locks.setdefault(uid, asyncio.Lock())
    async with lock:
        old = await ctx.db._req("GET", "/orders", params={"idem_key": f"eq.{idem}"})
        if old:
            if (old[0]["tg_id"] != uid or old[0]["quantity"] != qty
                    or not await stock.same_product(old[0], key, ctx.get_products)):
                raise WErr(409, "This checkout reference belongs to a different order.")
            return await _receipt(uid, old[0])
        if C.MAINTENANCE and not ctx.is_admin(uid):
            raise WErr(503, "The store is under maintenance. Please try again soon.")
        return await _buy_locked(me, key, qty, idem, b.get("unit_usd"))


async def _flag_order(row, reason):
    oid = row["order_id"]
    result = None
    with suppress(Exception):
        result = await _rpc("finish_order", p_id=oid, p_status="review", p_error=reason)
    if result and result["order"]["status"] != "review":
        return await _receipt(row["tg_id"], result["order"])
    with suppress(Exception):
        await ctx.notify_admins(
            ctx.bot,
            f"Website order needs review: <code>{oid}</code>\n"
            f"User {row['tg_id']} · held {row['held']} USDT\n"
            f"Supplier reference <code>{row['idem_key']}</code>. Check before settling.",
        )
    return await _receipt(row["tg_id"], row)


async def _buy_locked(me, key, qty, idem, quoted):
    uid, user = me["uid"], me["user"]
    try:
        p = await stock.lookup(ctx.db, ctx.get_products, key)
    except Exception:
        raise WErr(503, "The catalog is temporarily unavailable. Please try again shortly.")
    if not p or p["stock"] <= 0 or qty > ctx.qty_limit(p):
        raise WErr(409, "Stock changed. Review the quantity in your cart.", refresh=True)
    source_key = stock.source(p)["key"]
    fixed = key in pricing.FIXED
    unit = pricing.total(p, 1, ctx.markup)
    if (
        unit <= 0
        or not isinstance(quoted, (str, int, float))
        or not re.fullmatch(r"\d{1,12}(?:\.\d{1,6})?", str(quoted))
        or Decimal(str(quoted)) != unit
    ):
        raise WErr(409, "The price changed. Review the updated cart before paying.", refresh=True)
    held = pricing.total(p, qty, ctx.markup)
    oid = f"WB{datetime.now(timezone.utc):%y%m%d}{uuid.uuid4().hex[:12].upper()}"
    try:
        if stock.local(source_key):
            finished = await stock.buy(ctx.db, uid, p, qty, oid, idem)
            if not finished["changed"]:
                return await _receipt(uid, finished["order"])
            row = finished["order"]
            items, cost, charged = row["items"], Decimal(str(row["cost_usdt"])), Decimal(str(row["charged"]))
        else:
            reservation = await _rpc(
                "reserve_order",
                p_uid=uid,
                p_id=oid,
                p_idem=idem,
                p_key=key,
                p_name=p["name"],
                p_qty=qty,
                p_held=held,
            )
    except DBError as e:
        if "stock_changed" in str(e) or "price_changed" in str(e):
            raise WErr(409, "Stock or price changed. Review your cart.", refresh=True)
        if "insufficient_balance" in str(e):
            bal = (await ctx.db.get_user(uid) or {}).get("balance") or 0
            raise WErr(
                402,
                "Not enough wallet balance. Add funds to continue.",
                need_usd=_num(held),
                balance_usd=_num(bal),
                need_inr=_num(_inr(held)),
            )
        raise
    if not stock.local(source_key):
        row = reservation["order"]
        if not reservation["created"]:
            return await _receipt(uid, row)
        try:
            result = await ctx.supplier.purchase(key, qty, idem)
            order, items, cost = delivery(result, qty)
            charged = held if fixed else min(ctx.markup(cost, key), held)
        except APIError as e:
            if e.status >= 500 or 0 < e.status < 400 or e.status == 408:
                return await _flag_order(row, f"Supplier HTTP {e.status}")
            try:
                await _rpc("finish_order", p_id=oid, p_status="failed", p_error=f"Supplier HTTP {e.status}")
            except Exception:
                return await _flag_order(row, "Refund not confirmed")
            if e.status in (0, 401, 402):
                with suppress(Exception):
                    await ctx.notify_admins(ctx.bot, f"Website supplier error {e.status}. Order {oid} refunded.")
            raise WErr(
                409,
                "The supplier declined this order. The reservation was refunded.",
                refunded=True,
                refresh=True,
            )
        except Exception:
            return await _flag_order(row, "Unconfirmed supplier response")
        try:
            finished = await _rpc(
                "finish_order",
                p_id=oid,
                p_status="completed",
                p_items=items,
                p_cost=cost,
                p_charge=charged,
                p_supplier=order.get("order_id"),
            )
        except Exception:
            return await _flag_order(
                row, f"Settlement not confirmed for supplier order {str(order.get('order_id'))[:80]}"
            )
    if not finished["changed"]:
        return await _receipt(uid, finished["order"])

    _bestsellers.invalidate()
    charged = Decimal(str(finished["order"]["charged"]))
    name = user.get("first_name") or user.get("username") or "User"
    ctx.spawn(ctx.feed_purchase(name, p, qty, charged))
    if uid > 0:

        async def _tg():
            with suppress(Exception):
                await ctx.deliver(ctx.bot, uid, oid, p["name"], items, key=source_key)

        ctx.spawn(_tg())
    return await _receipt(uid, finished["order"], finished["balance"])


# ───────────────────────── website wallet top-ups ─────────────────────────
async def h_cryptobot(request):
    me = await _me(request)
    if C.MAINTENANCE and not ctx.is_admin(me["uid"]):
        raise WErr(503, "CryptoBot payments are currently unavailable.")
    invoice = await crypto_invoice(ctx.cryptopay, me["uid"], (await _body(request)).get("amount", ""))
    return _json({"ok": True, **invoice})


async def crypto_invoice(gateway, uid, amount_text):
    """Share invoice validation and the per-wallet limit across both entry points."""
    if not gateway or not gateway.ready:
        raise WErr(503, "CryptoBot payments are currently unavailable.")
    _limit(f"cryptobot:{uid}", 6, 600)
    raw = str(amount_text).strip()
    if not re.fullmatch(r"[0-9]{1,12}(?:\.[0-9]{1,6})?", raw):
        raise WErr(422, "Enter a USDT amount with up to six decimal places.")
    amount = Decimal(raw)
    if amount <= 0 or not C.MIN_DEPOSIT <= amount <= C.MAX_DEPOSIT:
        raise WErr(422, f"Enter {C.MIN_DEPOSIT} to {C.MAX_DEPOSIT} USDT.")
    try:
        return await gateway.create(uid, amount)
    except Exception as exc:
        log.warning("Crypto Pay invoice creation failed (%s)", type(exc).__name__)
        raise WErr(502, "Could not create a CryptoBot invoice. Please try again later.") from None


async def h_deposit(request):
    me = await _me(request)
    uid = me["uid"]
    if C.MAINTENANCE and not ctx.is_admin(uid):
        raise WErr(503, "Payments are paused for maintenance.")
    if not ctx.rzp_enabled():
        raise WErr(503, "Online top-up is not available right now. Contact support.")
    _limit(f"dep:{uid}", 6, 600)
    b = await _body(request)
    if b.get("method", "upi") != "upi":
        raise WErr(422, "Choose a valid payment method.")
    try:
        inr = Decimal(str(b.get("inr")))
        if not inr.is_finite() or inr != inr.to_integral_value():
            raise ValueError
    except Exception:
        raise WErr(422, "Enter a valid amount.")
    if not (C.MIN_DEPOSIT_INR <= inr <= C.MAX_DEPOSIT_INR):
        raise WErr(422, f"Amount must be between ₹{C.MIN_DEPOSIT_INR:,.0f} and ₹{C.MAX_DEPOSIT_INR:,.0f}.")
    await ctx.db.expire_upi()
    ref = f"DPW{datetime.now(timezone.utc):%y%m%d}{uuid.uuid4().hex[:10].upper()}"
    usd = (inr / RATE["inr"]).quantize(SIX)
    expires = time.time() + C.RAZORPAY_EXPIRY_MIN * 60
    await _rpc(
        "open_deposit",
        p_uid=uid,
        p_ref=ref,
        p_inr=inr,
        p_usd=usd,
        p_exp=datetime.fromtimestamp(expires, timezone.utc).isoformat(),
    )
    qr = {}
    try:
        qr = await ctx.rzp.create_qr(
            inr, ref, C.BOT_NAME, f"Wallet top-up {uid}", expires, {"tg_id": str(uid), "src": "web"}
        )
        if not qr.get("id"):
            raise ValueError("Missing Razorpay invoice")
        image = payment_qr.image_uri(await ctx.render_qr(qr, inr))
        await ctx.db.update_deposit(ref, {"status": "waiting", "invoice_id": qr["id"], "invoice_url": image})
    except Exception:
        log.exception("web razorpay QR failed")
        if qr.get("id"):
            with suppress(Exception):
                await ctx.rzp.close_qr(qr["id"])
        await ctx.db.update_deposit(ref, {"status": "failed"})
        raise WErr(502, "Could not create the payment QR. Please try again.")
    return _json(
        {
            "ok": True,
            "ref": ref,
            "image": image,
            "inr": _num(inr),
            "usd": _num(usd),
            "expires_in": max(0, int(expires - time.time())),
        }
    )


async def h_deposit_qr(request):
    me = await _me(request)
    _limit(f"qr:{me['uid']}", 15, 60)
    d = await ctx.db.get_deposit(request.match_info["ref"])
    if not d or d["tg_id"] != me["uid"] or d["method"] != "razorpay":
        raise WErr(404, "Payment not found.")
    if d["credited"] or d["status"] != "waiting" or not d.get("expires_at"):
        raise WErr(409, "Payment closed. Refresh your wallet.")
    expiry = datetime.fromisoformat(d["expires_at"].replace("Z", "+00:00")).timestamp()
    if expiry <= time.time():
        raise WErr(409, "This QR has expired.")
    image = d.get("invoice_url") or ""
    if not image.startswith(payment_qr.PNG_PREFIX):
        # Also clean up old, still-active v55–57 gateway posters when resumed.
        try:
            raw = await ctx.render_qr({"image_url": image}, Decimal(str(d["inr_amount"])))
            image = payment_qr.image_uri(raw)
        except Exception:
            raise WErr(502, "Unable to load this QR. Check your wallet or contact support.")
    return _json(
        {
            "ok": True,
            "ref": d["payment_ref"],
            "image": image,
            "expires_in": max(0, int(expiry - time.time())),
            "inr": _num(d["inr_amount"]),
        }
    )


async def h_binance(request):
    me = await _me(request)
    uid = me["uid"]
    if C.MAINTENANCE and not ctx.is_admin(uid):
        raise WErr(503, "Payments are paused for maintenance.")
    if not _binance_enabled():
        raise WErr(503, "Binance Pay is unavailable.")
    body = await _body(request)
    value = str(body.get("usdt", ""))
    if not re.fullmatch(r"[0-9]{1,12}(?:\.[0-9]{1,6})?", value):
        raise WErr(422, "Enter a USDT amount with up to six decimal places.")
    expected = Decimal(value)
    if not (0 < expected and C.MIN_DEPOSIT_BINANCE <= expected <= C.MAX_DEPOSIT_BINANCE):
        raise WErr(422, f"Enter {C.MIN_DEPOSIT_BINANCE} to {C.MAX_DEPOSIT_BINANCE} USDT.")
    if "order_id" not in body:
        _limit(f"bp-start:{uid}", 12, 600)
        try:
            ready = await _rpc("credit_binance", p_uid=uid)
        except DBError:
            log.exception("Binance Pay unavailable. Check upgrade_v58.sql.")
            raise WErr(503, "Binance Pay is temporarily unavailable. Please contact support.")
        if not ready or not ready.get("ready"):
            raise WErr(503, "Binance Pay is temporarily unavailable.")
        return _json({"ok": True, "pay_id": ctx.pay_id, "usdt": _num(expected)})

    _limit(f"bp-check:{uid}", 6, 600)
    _limit(f"bp-ip:{_ip(request)}", 20, 600)
    oid = str(body.get("order_id", "")).strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{8,64}", oid):
        raise WErr(422, "Copy the Order ID from Binance Pay history.")
    now = int(time.time() * 1000)
    cutoff = now - C.BINANCE_ORDER_LOOKBACK_MIN * 60000
    try:
        transfers = await asyncio.wait_for(ctx.bpay.incoming(cutoff, {"USDT"}), timeout=20)
    except Exception:
        log.warning("Binance Pay history unavailable")
        raise WErr(503, "Binance could not confirm the transfer. Retry the same ID in a minute.")
    # Binance may show a different orderId and transactionId. Match an exact returned
    # identifier, then always claim the primary transaction ID used by the bot.
    matches = [
        t
        for t in transfers
        if t.get("id")
        and t.get("asset") == "USDT"
        and cutoff <= t["ts"] <= now + 60000
        and oid in (t.get("ids") or [t["id"]])
    ]
    if len(matches) != 1:
        raise WErr(422, "No matching recent payment. Check the Order ID or retry in a minute.")
    tx = matches[0]
    amount = tx["amount"]
    if not amount.is_finite() or amount != expected:
        raise WErr(422, "The amount does not match. Enter the exact USDT amount sent.")
    ref = f"DPB{uuid.uuid4().hex[:16].upper()}"
    used = "This payment has already been claimed. Check your wallet."
    async with ctx.bp_lock:
        if await ctx.db.get_deposit_by_utr(tx["id"]):
            raise WErr(409, used)
        bon = bonus.bonus_usd(amount * RATE["inr"])
        try:
            result = await _rpc(
                "credit_binance", p_uid=uid, p_ref=ref, p_utr=tx["id"], p_usd=amount, p_bonus=bon
            )
        except Exception as exc:
            if isinstance(exc, DBError) and "23505" in str(exc):
                raise WErr(409, used) from exc
            raise
    bon = Decimal(str(result.get("bonus", 0)))
    if bon:
        bonus.ELIG.discard(uid)
    if ctx.deposit_receipt:
        ctx.spawn(ctx.deposit_receipt(ctx.bot, result["deposit"], ref, Decimal(str(result["balance"])), bon))
    return _json({"ok": True, "status": "paid", "me": _me_json(await _me(request)), "ref": ref})


async def h_deposit_status(request):
    me = await _me(request)
    _limit(f"ds:{me['uid']}", 60, 60)
    d = await ctx.db.get_deposit(request.match_info["ref"])
    if not d or d["tg_id"] != me["uid"] or d["method"] not in ("razorpay", "cryptobot"):
        raise WErr(404, "Payment not found.")
    status = (
        "paid"
        if d["credited"]
        else ("closed" if d["status"] in ("cancelled", "expired", "failed") else "waiting")
    )
    if status == "waiting" and d["method"] == "razorpay":
        with suppress(Exception):
            if await ctx.rzp_verify(ctx.bot, d["payment_ref"], d):
                status = "paid"
    if status == "waiting" and d["method"] == "razorpay" and d.get("expires_at"):
        if datetime.fromisoformat(d["expires_at"].replace("Z", "+00:00")).timestamp() < time.time():
            status = "closed"
    out = {"ok": True, "status": status}
    if status == "paid":
        out["me"] = _me_json(await _me(request))
    return _json(out)


# ───────────────────────── page + wiring ─────────────────────────
_page: dict = {"html": None}


async def h_index(request):
    if _page["html"] is None or os.getenv("WEB_DEV") == "1":
        _page["html"] = INDEX.read_text(encoding="utf-8")
    resp = web.Response(text=_page["html"], content_type="text/html", headers={"Cache-Control": "no-cache"})
    resp.headers["Content-Security-Policy"] = (
        "default-src 'self'; img-src 'self' data: https:; base-uri 'none'; object-src 'none'; "
        "form-action 'self'; frame-ancestors 'self' https://web.telegram.org https://*.telegram.org"
    )
    resp.headers["Referrer-Policy"] = "no-referrer"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.enable_compression()
    return resp


async def _stale_orders():
    """A process can stop after reservation but before receiving a supplier response."""
    while True:
        try:
            cutoff = (datetime.now(timezone.utc) - timedelta(minutes=15)).isoformat()
            rows = await ctx.db._req(
                "PATCH",
                "/orders",
                params={
                    "order_id": "like.WB*",
                    "status": "eq.pending",
                    "created_at": f"lt.{cutoff}",
                    "select": "order_id",
                },
                body={"status": "review", "error": "Checkout interrupted"},
                prefer="return=representation",
            )
            if rows:
                await ctx.notify_admins(
                    ctx.bot,
                    f"{len(rows)} interrupted website order(s) moved to Review. "
                    "Check the supplier before settling any held funds.",
                )
        except Exception:
            log.warning("Could not reconcile interrupted website orders")
        await asyncio.sleep(300)


async def _watch_orders(app):
    task = asyncio.create_task(_stale_orders())
    try:
        yield
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


async def _cleanup(app):
    if _meta["http"]:
        await _meta["http"].aclose()
        _meta["http"] = None


async def h_health(request):
    return web.Response(text="ok")


@web.middleware
async def _mw(request: web.Request, handler):
    if request.method == "POST" and request.path.startswith("/w/api/") and request.headers.get("X-W") != "1":
        return _json({"ok": False, "error": "Bad request."}, 400)
    try:
        resp = await handler(request)
    except WErr as e:
        return _json({"ok": False, "error": e.message, **e.extra}, e.status)
    except web.HTTPRequestEntityTooLarge:
        return _json({"ok": False, "error": "Request too large."}, 413)
    except (DBError, httpx.HTTPError):
        log.warning("Store service unavailable on %s", request.path)
        return _json(
            {"ok": False, "error": "Store service unavailable. Check your orders before retrying."}, 503
        )
    except web.HTTPException:
        raise
    except Exception:
        log.exception("website error on %s", request.path)
        return _json({"ok": False, "error": "Something went wrong. Please try again."}, 500)
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    resp.headers.setdefault(
        "Content-Security-Policy", "frame-ancestors 'self' https://web.telegram.org https://*.telegram.org"
    )
    return resp


def setup(app: web.Application, **deps):
    for k, v in deps.items():
        setattr(ctx, k, v)
    ctx.cryptopay = deps.get("cryptopay")
    sub = web.Application(middlewares=[_mw], client_max_size=32768)
    r = sub.router
    r.add_get("/config", h_config)
    r.add_get("/products", h_products)
    r.add_get("/me", h_me)
    r.add_get("/orders", h_orders)
    r.add_get("/orders/{order_id}", h_order)
    r.add_get("/deposits", h_deposits)
    r.add_get("/checkout/{ref}", h_checkout_status)
    r.add_get("/deposit/{ref}", h_deposit_status)
    r.add_get("/deposit/{ref}/qr", h_deposit_qr)
    for path, h in (
        ("/auth/check", h_auth_check),
        ("/tg/start", h_tg_start),
        ("/tg/poll", h_tg_poll),
        ("/signup", h_signup),
        ("/verify", h_verify),
        ("/reset", h_reset),
        ("/login", h_login),
        ("/tg-login", h_tg_login),
        ("/link-telegram", h_link_tg),
        ("/logout", h_logout),
        ("/buy", h_buy),
        ("/deposit", h_deposit),
        ("/cryptobot", h_cryptobot),
        ("/binance", h_binance),
    ):
        r.add_post(path, h)
    app.add_subapp("/w/api", sub)
    app.router.add_get("/w/logo/{h}", h_logo)
    app.router.add_get("/", h_index)
    app.router.add_get("/health", h_health)
    app.router.add_static("/w/assets/", ASSETS)
    app.on_cleanup.append(_cleanup)
    if not deps.get("demo"):
        app.cleanup_ctx.append(_watch_orders)
    log.info(
        "website enabled at %s/ (email OTP: %s)",
        site_url() or "<set WEBHOOK_BASE_URL>",
        "on" if smtp_ready() else "off",
    )
