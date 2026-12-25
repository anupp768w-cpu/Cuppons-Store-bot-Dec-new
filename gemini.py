"""One free Gemini Plus 12M order per referrer, independent of referral credits."""
import asyncio
import json
import logging
import re
from html import escape

import config as C
import feed
import invites
import stock
from theme import E, btn, kb, pkh, short

log = logging.getLogger(__name__)
SETTING = "gemini_reward"
TARGET = 15


async def settings(db):
    raw = await db.get_setting(SETTING)
    return json.loads(raw) if isinstance(raw, str) and raw else None


def progress(result):
    state = result.get("state")
    if state == "progress":
        n = result["verified"]
        left = TARGET - n
        bar = "▰" * n + "▱" * left
        return (f"<code>{bar}</code>  <b>{n}/{TARGET}</b>\n"
                f"{left} more verified {'friend' if left == 1 else 'friends'} to go")
    if state == "waiting":
        return "15/15 verified · Waiting for stock\nKeep 15 active invites. Delivery retries automatically."
    if state == "claimed":
        return "Reward unlocked · Saved in My Orders"
    return ""


def panel(result, stats, balance, link):
    icon = invites.page_emoji
    intro = ("You earned a free year. Keep inviting friends to earn referral credits."
             if result["state"] == "claimed" else "Invite 15 friends to unlock your one-time gift.")
    return (
        f"{E('gemini')} <b>Gemini Plus 12M · FREE</b>\n"
        f"{intro}\n\n"
        f"<blockquote>{progress(result)}</blockquote>\n\n"
        f"{icon('group')} Active referrals   <b>{stats['verified']}</b>   ·   Pending   <b>{stats.get('pending', 0)}</b>\n"
        f"{icon('gift')} Per verified invite   <b>{invites.amount(C.INVITE_REWARD)}</b>\n"
        f"{icon('pay')} Referral credits   <b>{invites.amount(stats.get('available', balance))}</b>\n\n"
        f"{icon('share')} <b>Your invite link</b>\n<code>{escape(link)}</code>\n\n"
        f"{icon('star')} <b>How to qualify</b>\n"
        "New friends open your link, pass the CAPTCHA and confirm membership in the required chats. "
        "Only active, verified invites count. Your gift arrives here automatically. "
        "You keep earning referral credits for every verified invite, even after 15."
    )


async def claim(bot, db, owner, deliver):
    """Only the transaction that created the order can notify the winner and group."""
    result = await db._req("POST", "/rpc/claim_gemini", body={"p_owner": owner})
    if result["state"] != "awarded":
        return result
    oid = result["order_id"]
    try:
        await bot.send_message(owner,
            f"{E('gemini')} <b>Gemini Plus 12M unlocked!</b>\n\n"
            "15 verified friends · Your gift is free.\nYour referral credits stay in your account.",
            reply_markup=kb([btn("View my gift", f"o:{oid}", "success", icon="gemini")]))
    except Exception:
        log.warning("Gemini winner notice failed for order %s", oid)
    try:
        await deliver(bot, owner, oid, result["name"], result["items"], key=result["key"])
    except Exception:
        log.warning("Private delivery failed for %s. Gift available in My Orders.", oid)
    try:
        username = (await bot.me()).username
        queued = feed.post(
            f"{E('gemini')} <b>Gemini Plus 12M unlocked!</b>\n\n"
            f"<b>{feed.mask_name(result.get('first_name'))}</b> earned a free year with 15 verified invites.\n"
            f"{invites.page_emoji('star')} Earn referral credits for every verified invite.",
            kb([btn("Get my invite link", url=f"https://t.me/{username}?start=gemini_reward",
                    style="success", icon="gemini")]))
    except Exception:
        queued = False
    if not queued:
        log.warning("Could not queue Gemini group announcement for %s", oid)
    return {"state": "claimed", "order_id": oid}


async def check(bot, db, owner, deliver):
    # A missing migration or a notification outage must never block ordinary referrals.
    try:
        if (await settings(db) or {}).get("enabled"):
            return await claim(bot, db, owner, deliver)
    except Exception:
        log.warning("Gemini referral check unavailable. Will retry.")
    return {"state": "off"}


async def watch(bot, db, deliver):
    while True:
        try:
            if (await settings(db) or {}).get("enabled"):
                owners = await db._req("POST", "/rpc/gemini_candidates", body={})
                for owner in owners:
                    await claim(bot, db, owner, deliver)
                    await asyncio.sleep(1.5)
        except Exception:
            log.warning("Gemini reconciliation unavailable. Will retry.")
        await asyncio.sleep(60)


def token(product):
    return pkh(product["key"] + ":" + product["name"])


async def admin(db, action, actor, ready):
    back = [btn("Referral settings", "refadm:home")]
    cfg = await settings(db)
    if cfg is None:
        return "Run <code>upgrade_v65.sql</code> in Supabase to enable Gemini rewards.", kb(back)
    if action == "off":
        cfg["enabled"] = False
        await db.set_setting(SETTING, json.dumps(cfg))
        await db.audit(actor, "setting", SETTING, "off")
    products = [p for p in await stock.listings(db, admin=True)
                if p["active"] and "gemini" in p["name"].casefold()]
    match = re.fullmatch(r"(select|enable):([0-9a-f]{8})", action)
    if match:
        matches = [p for p in products if token(p) == match[2]]
        if len(matches) != 1:
            return "Product changed. Choose the Gemini Plus 12M listing again.", kb(back)
        p = matches[0]
        if not ready or not feed.CFG.get("chat"):
            return ("Set up invite verification and use /setfeed in the announcement group first.", kb(back))
        if match[1] == "select":
            return (f"<b>Enable Gemini Plus 12M?</b>\n\n{escape(p['name'])}\n"
                    f"<code>{escape(p['key'])}</code> · {p['available']} in stock\n\n"
                    "Confirm this is the 12-month Plus plan. Each eligible user gets one free unit, "
                    "including users who already have 15 active verified friends. "
                    "Delivery starts automatically. Out-of-stock gifts retry on restock.\n\n"
                    "The group sees a masked name. You still award referral credits.",
                    kb([btn("Confirm & turn ON", "refadm:gem:enable:"+token(p), "success", icon="gemini")],
                       [btn("Cancel", "refadm:gem:home")]))
        cfg = {"enabled": True, "key": p["key"], "name": p["name"]}
        await db.set_setting(SETTING, json.dumps(cfg))
        await db.audit(actor, "setting", SETTING, "on "+p["key"])
    active = cfg.get("enabled")
    rows = []
    if active:
        rows.append([btn("Turn OFF", "refadm:gem:off", "danger", icon="none")])
    text = (f"{E('gemini')} <b>Gemini Plus 12M · {'ON' if active else 'OFF'}</b>\n\n"
            "15 active verified friends · One gift per user\n"
            "Users keep earning referral credits while this gift is off.\n\n")
    if cfg.get("key"):
        selected = next((p for p in products if token(p) == token(cfg)), None)
        status = f"{selected['available']} in stock" if selected else "Unavailable · check listing"
        text += f"Selected   <b>{escape(cfg['name'])}</b>\n{status}\n\n"
    if products:
        text += "Choose your published Gemini Plus 12M product to enable delivery."
        rows.extend([btn(f"{short(p['name'], 36)} · {p['available']}", "refadm:gem:select:"+token(p),
                         icon="gemini")] for p in products)
    else:
        text += "Publish your Gemini Plus 12M listing in My Products first."
    return text, kb(*rows, back)
