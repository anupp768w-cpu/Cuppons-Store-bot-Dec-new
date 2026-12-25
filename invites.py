"""Telegram verified invites. Only a new account can acquire a sponsor."""
import asyncio
import base64
import hashlib
import hmac
import io
import ipaddress
import json
import logging
import os
import re
import secrets
import time
from datetime import datetime, timezone, timedelta
from decimal import Decimal
from pathlib import Path
from urllib.parse import parse_qs

from aiohttp import web
from PIL import Image, ImageDraw, ImageFont

import config as C
import theme

PAGE = Path(__file__).with_name("verify.html")
CODE = re.compile(r"c[0-9a-f]{32}")


SHORT = re.compile(r"[A-HJ-NP-Z][A-HJ-NP-Z2-9]{5}")
ALIAS = re.compile(r"[0-9A-F]{12}")
VIRTUAL_CLIENT = re.compile(
    r"genymotion|bluestacks|noxplayer|ldplayer|vbox|virtualbox|vmware|parallels display|"
    r"android sdk built for|sdk_gphone|android emulator|parallel space|dualspace|app cloner",
    re.IGNORECASE,
)


def start_code(text):
    match = re.fullmatch(r"/start(?:@\w+)?\s+(?:ref_(c[0-9a-f]{32})|([0-9A-F]{12}))", text.strip())
    if match:
        return match[1] or match[2]
    short = re.fullmatch(r"/start(?:@\w+)?\s+([a-zA-Z0-9]{6})", text.strip())
    if short and SHORT.fullmatch(short[1].upper()):
        return short[1].upper()
    return None


def network_address(request):
    """Use only the configured right-hand proxy hops, never arbitrary client headers."""
    try:
        hops = int(os.getenv("INVITE_PROXY_HOPS", "1" if os.getenv("RENDER") else "0"))
        if hops < 0:
            return None
        address = request.remote if not hops else request.headers.get("X-Forwarded-For", "").split(",")[-hops].strip()
        ip = ipaddress.ip_address(address)
        ip = getattr(ip, "ipv4_mapped", None) or ip
        return ip if ip.is_global else None
    except (IndexError, ValueError, TypeError):
        return None


def referral_signals(request, body):
    """Browser storage and client hints are abuse signals, not hardware attestation."""
    token = body.get("installation")
    risk = None
    device = network = None
    if isinstance(token, str) and re.fullmatch("[a-f0-9]{32}", token):
        device = digest("installation", token)
    else:
        risk = "missing_client"
    if body.get("virtual") is True or VIRTUAL_CLIENT.search(request.headers.get("User-Agent", "")):
        risk = "virtual_client"
    ip = network_address(request)
    if ip:
        prefix = ipaddress.ip_network((ip, 64 if ip.version == 6 else 32), strict=False)
        network = digest("network", prefix)
        for item in os.getenv("INVITE_BLOCKED_NETWORKS", "").split(","):
            try:
                if item.strip() and ip in ipaddress.ip_network(item.strip(), strict=False):
                    risk = "blocked_network"
                    break
            except ValueError:
                logging.warning("Ignoring invalid INVITE_BLOCKED_NETWORKS entry")
    return {"invite_device": device, "invite_network": network, "invite_risk": risk}


async def register(db, user, code):
    if SHORT.fullmatch(code):
        column = "invite_short"
    elif ALIAS.fullmatch(code):
        column = "invite_alias"
    elif CODE.fullmatch(code):
        column = "invite_code"
    else:
        return
    sponsors = await db._req("GET", "/users", params={
        column: "eq." + code, "is_banned": "eq.false", "select": "tg_id"})
    if not sponsors:
        return
    owner = sponsors[0]["tg_id"]
    if owner <= 0 or owner == user.id:
        return
    # A repeat /start cannot replace the sponsor, even under concurrent requests.
    await db._req("POST", "/users", params={"on_conflict": "tg_id"},
                  prefer="resolution=ignore-duplicates,return=minimal",
                  body={"tg_id": user.id, "invite_owner": owner,
                        "invite_reward": C.INVITE_REWARD})


def digest(uid, answer):
    return hmac.new(C.BOT_TOKEN.encode(), f"invite:{uid}:{answer}".encode(), hashlib.sha256).hexdigest()


def challenge():
    answer = "".join(secrets.choice("23456789ABCDEFGHJKLMNPQRSTUVWXYZ") for _ in range(6))
    image = Image.new("RGB", (320, 108), "#eff6ff")
    draw = ImageDraw.Draw(image)
    rng = secrets.SystemRandom()
    for _ in range(14):
        draw.line((0, rng.randrange(108), 320, rng.randrange(108)), "#c2d8ec", width=2)
    font = ImageFont.load_default(size=47)
    for i, letter in enumerate(answer):
        glyph = Image.new("RGBA", (56, 70))
        ImageDraw.Draw(glyph).text((28, 35), letter, font=font, anchor="mm", fill="#172d57")
        glyph = glyph.rotate(rng.randint(-17, 17), Image.Resampling.BICUBIC)
        image.paste(glyph, (11 + 48*i, rng.randint(6, 31)), glyph)
    data = io.BytesIO()
    image.save(data, "PNG")
    return answer, base64.b64encode(data.getvalue()).decode()


def setup(app, db, verify_webapp, next_step):
    async def page(request):
        return web.Response(text=PAGE.read_text(), content_type="text/html",
                            headers={"Cache-Control": "no-store"})

    async def check(request):
        try:
            body = await request.json()
            raw = body["init"]
            if not isinstance(raw, str) or len(raw)>8192:
                raise ValueError()
            user = verify_webapp(raw)
            age = time.time() - int(parse_qs(raw)["auth_date"][0])
            if not user or not -30 <= age <= 300:
                raise ValueError()
        except (KeyError, ValueError, TypeError, IndexError):
            return web.json_response({"error": "Reopen verification from Telegram."}, status=403)
        uid = user["id"]
        if C.MAINTENANCE:
            return web.json_response({"error": "Verification paused. Return to the store."})
        now = datetime.now(timezone.utc)
        params = {"tg_id": f"eq.{uid}", "invite_owner": "not.is.null", "verified_at": "is.null",
                  "is_banned": "eq.false", "captcha_ok": "eq.false", "select": "tg_id"}
        async def patch(fields):
            return await db._req("PATCH", "/users", params=params, body=fields, prefer="return=representation")
        if "answer" not in body:
            params["or"] = "(captcha_sent.is.null,captcha_sent.lt." + (now-timedelta(seconds=5)).isoformat() + ")"
            answer, png = challenge()
            if await patch({"captcha_hash": digest(uid, answer), "captcha_sent": now.isoformat()}):
                return web.json_response({"image": png})
            return web.json_response({"error": "Wait 5 seconds and refresh, or return to the bot and tap Continue."})
        answer = str(body["answer"]).strip().upper()
        params["captcha_sent"] = "gt." + (now-timedelta(minutes=2)).isoformat()
        params["captcha_hash"] = "not.is.null"
        # Consume the challenge in one conditional write. A stale tab cannot verify a new image.
        row = await db.get_user(uid)
        expected = (row or {}).get("captcha_hash")
        if expected:
            params["captcha_hash"] = "eq." + expected
            valid = hmac.compare_digest(expected, digest(uid, answer))
            fields = {"captcha_hash": None, "captcha_ok": valid}
            if valid and "invite_alias" in row:
                fields.update(referral_signals(request, body))
            if await patch(fields) and valid:
                name = row.get("first_name") or row.get("username") or "Someone"
                await next_step(request.app["bot"], uid, name)
                return web.json_response({"ok": True})
        return web.json_response({"error": "Incorrect or expired code. Refresh for a new image."})

    app.router.add_get("/invite/verify", page)
    app.router.add_post("/invite/verify", check)


def amount(value):
    """Show at least four places, preserving smaller USDT amounts."""
    whole, fraction = format(Decimal(str(value)), ".6f").split(".")
    return f"{whole}.{fraction.rstrip('0').ljust(4, '0')} USDT"


PAGE_LABELS = {
    "money": "Refer & Earn", "gift": "Per verified invite", "pay": "Referral credits",
    "group": "Active referrals", "share": "Your invite link", "star": "How to earn",
}
PAGE_EMOJIS: dict[str, str] = {}
_emoji_lock = asyncio.Lock()


def _theme_snapshot():
    return {slot: theme.emoji_id(slot) or "" for slot in PAGE_LABELS}


async def load_page_emojis(db):
    """Copy the current theme once, after the startup theme has been applied."""
    raw = await db.get_setting("referral_emojis")
    if raw is None:
        if not theme.EMO:
            return
        icons = _theme_snapshot()
        await db.set_setting("referral_emojis", json.dumps(icons))
    else:
        saved = json.loads(raw)
        icons = {s: value if isinstance(value := saved.get(s), str) and value.isdecimal() else ""
                 for s in PAGE_LABELS}
    PAGE_EMOJIS.clear()
    PAGE_EMOJIS.update(icons)


async def set_page_emoji(db, slot, emoji_id):
    if slot not in PAGE_LABELS or not emoji_id.isdecimal():
        raise ValueError("Invalid referral emoji")
    async with _emoji_lock:
        icons = PAGE_EMOJIS.copy() or _theme_snapshot()
        icons[slot] = emoji_id
        await db.set_setting("referral_emojis", json.dumps(icons))
        PAGE_EMOJIS.update(icons)


def page_emoji(slot):
    # Older themes sometimes assigned the same premium card to multiple rows.
    # Preserve the saved choices and resolve duplicates only when rendering.
    if slot == "gift":
        lookup = PAGE_EMOJIS.get if PAGE_EMOJIS else theme.emoji_id
        gift = lookup("gift")
        if gift and gift in (lookup("pay"), lookup("star")):
            if theme.emoji_id("check") != lookup("pay"):
                return theme.E("check")
            return theme.GLYPH["gift"]
    return theme.E(slot, icons=PAGE_EMOJIS or None)


def program_text(stats, balance, link):
    from html import escape
    modern = stats.get("version", 0) >= 63
    return (
        f"{page_emoji('money')} <b>Refer &amp; Earn</b>\n"
        "Earn referral credits for eligible purchases. Your cash balance stays separate.\n\n"
        f"<blockquote>{page_emoji('gift')} Per verified invite   <b>{amount(C.INVITE_REWARD)}</b>\n"
        f"{page_emoji('pay')} Referral credits   <b>{amount(stats.get('available', balance))}</b>\n"
        f"{page_emoji('group')} {'Active' if modern else 'Verified'} referrals   <b>{stats['verified']}</b></blockquote>\n\n"
        f"{page_emoji('share')} <b>Your invite link</b>\n<code>{escape(link)}</code>\n\n"
        f"{page_emoji('star')} <b>How to earn</b>\n"
        "1. Share your link with a new friend.\n"
        "2. They solve the Mini App CAPTCHA, join the required chats and confirm membership.\n"
        "3. Once the invite passes our checks, your reward balance updates automatically.\n"
        "4. Your referral balance is automatically applied to every eligible purchase."
    )
