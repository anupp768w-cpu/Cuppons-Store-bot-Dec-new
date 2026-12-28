"""UI theme engine: animated-emoji slots, buttons, brand logos, categories.

One central map (slot -> custom_emoji_id). Everything in the UI asks for a *slot*, never a raw emoji,
so the admin can re-skin the whole bot from the Emoji Picker. If Telegram rejects a custom emoji the
request is retried with normal emoji automatically (PremiumEmojiMW) - the bot never crashes on it.
"""
import hashlib
import logging
import re
from pathlib import Path

from aiogram.client.session.middlewares.base import BaseRequestMiddleware
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import EditMessageCaption, EditMessageText, SendDocument, SendMessage, SendPhoto
from aiogram.types import CopyTextButton, FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup

log = logging.getLogger("theme")

# ───────────────────────── emoji slots ─────────────────────────
SLOTS = ["shop", "wallet", "orders", "refer", "support", "back", "home", "success", "warning", "money", "loading", "gift",
         "cancel", "search", "next", "prev", "grid", "list", "pay", "check", "admin", "category", "share", "copy", "bell", "tag",
         "upi", "binance", "crypto", "party", "fire", "bolt", "rocket", "diamond", "lock", "star",
         "siren", "stop", "group", "globe", "cryptobot"]  # v27: appended at the END so the bulk "send emojis in order" mapping of older slots does not shift
SLOT_LABEL = {s: s.title() for s in SLOTS}
SLOT_LABEL.update({"back": "Back arrow", "home": "Home icon", "next": "Next page", "prev": "Previous page", "grid": "Grid view",
                   "list": "Linear view", "pay": "Payment", "upi": "UPI button", "binance": "Binance Pay button", "crypto": "Crypto button", "cryptobot": "CryptoBot button", "check": "Refresh / check", "category": "Category / page", "siren": "Siren (stock alert)", "stop": "Stop / mute", "group": "Group / community", "globe": "Language / globe"})  # so they are not confused with the nav buttons
# plain emoji shown when no animated one is mapped / Telegram rejects it
GLYPH = {
    "shop": "🛍", "wallet": "👛", "orders": "🧾", "refer": "🎁", "support": "💬", "back": "‹", "home": "🏠",
    "success": "✅", "warning": "⚠️", "money": "💰", "loading": "⏳", "gift": "🎁",
    "cancel": "✖️", "search": "🔍", "next": "›", "prev": "‹", "grid": "▦", "list": "☰", "pay": "💳", "check": "✔️",
    "admin": "⚙️", "category": "▫️", "share": "↗️", "copy": "📋", "bell": "🔔", "tag": "🏷",
    "upi": "📲", "binance": "🟡", "crypto": "🪙", "cryptobot": "🦋", "gemini": "✨",
    "party": "🎉", "fire": "🔥", "bolt": "⚡", "rocket": "🚀", "diamond": "💎", "lock": "🔒", "star": "⭐",
    "siren": "🚨", "stop": "🚫", "group": "👥", "globe": "🌐",
}
# a new slot that has no emoji of its own yet shows the emoji of this slot instead (keeps today's look until you set one)
SLOT_ALIAS = {"upi": "pay", "binance": "pay", "crypto": "pay", "siren": "warning", "stop": "cancel", "group": "refer", "globe": "category"}
# which pack emoji count as a match for a slot (first = best) - used by /emojipack, /emojitheme, Auto-fill
SLOT_MATCH = {
    "shop": ["🛍", "🛒", "🏪", "🏬", "🎟", "🎫", "🏷"],
    "wallet": ["👛", "👝", "💼", "💰", "💳", "🪙", "🏦", "💎"],
    "orders": ["📦", "🧾", "📋", "📃", "📜", "📑", "📰"],
    "refer": ["👥", "🤝", "🫂", "👫", "🎁", "📣", "📢"],
    "support": ["💬", "🎧", "🛟", "📞", "☎️", "🧑‍💻", "👨‍💻", "🗨"],
    "back": ["⬅️", "◀️", "🔙", "👈", "↩️", "⏪"],
    "home": ["🏠", "🏡", "🏘", "🔝", "🏚"],
    "success": ["✅", "✔️", "☑️", "👍", "🟢", "💚", "🆗"],
    "warning": ["⚠️", "🚨", "❗", "❕", "⛔", "🔴", "‼️"],
    "money": ["💵", "💸", "💲", "💴", "💶", "💷", "🤑", "🪙", "💰"],
    "loading": ["⏳", "⌛", "🔄", "🕐", "🕒", "⏱", "⏰"],
    "gift": ["🎁", "🎉", "🎊", "🎀", "🎈", "🏆", "🥳"],
    "cancel": ["❌", "✖️", "🚫", "⛔", "❎", "🛑"],
    "search": ["🔍", "🔎"],
    "next": ["▶️", "➡️", "⏩", "👉", "⏭", "🔜"],
    "prev": ["◀️", "⬅️", "⏪", "👈", "⏮"],
    "grid": ["🔲", "🔳", "🧩", "⬛", "🟦", "📊"],
    "list": ["📋", "📃", "📄", "📝", "🗒", "📑"],
    "pay": ["💳", "📲", "📱", "🏧", "💸", "💎"],
    "check": ["🔄", "🔁", "♻️", "🔃", "🔂"],
    "admin": ["⚙️", "🛠", "🔧", "🔑", "👑"],
    "category": ["📂", "🗂", "📁", "🗃"],
    "share": ["📤", "🔗", "📣", "📢", "↗️"],
    "copy": ["📎", "🔗", "📋"],
    "bell": ["🔔", "🛎", "📣", "📢", "📰"],
    "tag": ["🏷", "💲", "🔖", "💸"],
    "upi": ["📲", "📱", "🏧", "💸"],
    "binance": ["🟡", "🔶", "💛", "🪙", "💎"],
    "cryptobot": [],  # Do not replace the brand logo with an unrelated butterfly from auto-fill.
    "crypto": ["🪙", "₿", "💎", "🔷", "💠"],
    "party": ["🎉", "🎊", "🥳", "🎆", "🎇", "✨"],
    "fire": ["🔥", "💥", "🌋"],
    "bolt": ["⚡", "⚡️", "🌩", "💨"],
    "rocket": ["🚀", "🛸", "✈️", "🛫"],
    "diamond": ["💎", "💠", "🔷", "👑"],
    "lock": ["🔒", "🔐", "🛡", "🔑"],
    "star": ["⭐", "🌟", "✨", "💫", "🏅", "🏆"],
    "siren": ["🚨", "📢", "🔔", "⚠️"],
    "stop": ["🚫", "🔕", "⛔", "🛑", "❌"],
    "group": ["👥", "👪", "🫂", "🤝", "💬"],
    "globe": ["🌐", "🌍", "🌎", "🌏", "🗺"],
}
# v16 packs. Order = fallback order when the preferred pack has no matching emoji for a slot.
THEME_VERSION = "v16"  # bump this to make the bot re-apply the default theme once on next start
DEFAULT_PACKS = (
    "FinanceEmoji", "NewsEmoji", "EffectEmoji", "VariousAnimations9", "TONEmoji", "Taj_Mehyar", "ZEROX_660_by_TgEmodziBot",
)
THEME_PACKS = list(DEFAULT_PACKS)
LOGO_PACKS = ["ApplicationEmoji", "streaming_emojis"]
PACK_LABEL = {
    "FinanceEmoji": "Finance", "NewsEmoji": "News", "EffectEmoji": "Effects", "VariousAnimations9": "Animations",
    "TONEmoji": "TON", "Taj_Mehyar": "Taj", "ZEROX_660_by_TgEmodziBot": "ZeroX", "ApplicationEmoji": "Apps",
    "streaming_emojis": "Streaming",
}
# which pack wins for which slot (first listed pack that has a match); the rest fall back to THEME_PACKS order
THEME_PREF = {
    "shop": ["FinanceEmoji", "EffectEmoji"], "wallet": ["FinanceEmoji", "TONEmoji"], "orders": ["NewsEmoji", "FinanceEmoji"],
    "money": ["FinanceEmoji", "TONEmoji"], "pay": ["FinanceEmoji", "TONEmoji"], "tag": ["FinanceEmoji", "NewsEmoji"],
    "refer": ["EffectEmoji", "VariousAnimations9"], "gift": ["EffectEmoji", "VariousAnimations9"],
    "success": ["VariousAnimations9", "EffectEmoji"], "warning": ["VariousAnimations9", "NewsEmoji"],
    "loading": ["VariousAnimations9", "EffectEmoji"], "bell": ["NewsEmoji", "VariousAnimations9"],
    "list": ["NewsEmoji"], "share": ["NewsEmoji", "VariousAnimations9"], "support": ["VariousAnimations9", "Taj_Mehyar"],
    "back": ["VariousAnimations9", "Taj_Mehyar"], "home": ["VariousAnimations9", "Taj_Mehyar"],
    "next": ["VariousAnimations9", "Taj_Mehyar"], "prev": ["VariousAnimations9", "Taj_Mehyar"],
    "party": ["EffectEmoji", "VariousAnimations9"], "fire": ["EffectEmoji", "VariousAnimations9"], "bolt": ["EffectEmoji", "VariousAnimations9"],
    "rocket": ["EffectEmoji", "VariousAnimations9"], "star": ["EffectEmoji", "VariousAnimations9"], "diamond": ["FinanceEmoji", "EffectEmoji"],
    "lock": ["VariousAnimations9", "FinanceEmoji"],
    "check": ["VariousAnimations9"], "cancel": ["VariousAnimations9"], "search": ["VariousAnimations9", "NewsEmoji"],
}

EMO: dict[str, str] = {}  # slot -> custom_emoji_id  (persisted in settings "emoji_slots")
BRANDS: dict[str, str] = {}  # product keyword -> custom_emoji_id  (persisted in "brand_map")
LOGO_FILES: dict[str, str] = {}  # product key -> Telegram photo file_id  (persisted in "logo_files")
CE = {"on": True, "fail": 0}
FALLBACK: dict[str, str] = {}  # custom_emoji_id -> plain emoji, filled as buttons/text are built


def base(e: str) -> str:
    return e.replace("️", "")


# Crypto Bot's own custom emoji, as used in https://t.me/CryptoBotEN/360
DEFAULT_ICONS = {
    "cryptobot": "5361836987642815474",
    "gemini": "5237697610856304903",  # https://t.me/i/emoji/5237697610856304903.webp
}


def emoji_id(slot: str) -> str | None:
    return EMO.get(slot) or DEFAULT_ICONS.get(slot) or EMO.get(SLOT_ALIAS.get(slot, ""))


def E(slot: str, *, icons: dict[str, str] | None = None) -> str:
    """Inline emoji for a status moment (success / warning / loading ...). Animated if mapped, else plain."""
    g = GLYPH.get(slot, "")
    cid = emoji_id(slot) if icons is None else icons.get(slot)
    if cid and CE["on"]:
        if icons is None:
            FALLBACK[cid] = g
        return f'<tg-emoji emoji-id="{cid}">{g}</tg-emoji>'
    return g


# ───────────────────────── buttons ─────────────────────────
_ADMIN_CB = ("adm", "au", "es", "ep", "eauto", "ereset", "lg", "ce")


def auto_slot(text: str, cb: str | None, url: str | None, copy) -> str:
    """Every button gets an icon: pick the slot from its label / callback when the caller gave none."""
    tx = re.sub(r"[^A-Za-z0-9₹ ]", "", str(text)).strip().lower()
    c = cb or ""
    rules = [
        (copy, "copy"), (tx.startswith("cancel"), "cancel"), (tx.startswith(("notify", "alert", "price alert", "my alert")), "bell"), (tx.startswith("search"), "search"),
        (tx.startswith("grid"), "grid"), (tx.startswith("linear"), "list"), (tx.startswith("admin") or c.startswith(_ADMIN_CB), "admin"),
        (tx.startswith(("share", "invite")), "share"), (tx.startswith(("check", "refresh", "try", "retry", "reload")), "check"),
        (tx.startswith(("prev", "previous")), "prev"), (tx.startswith("next"), "next"),
        (tx.startswith(("upi", "crypto", "pay", "razorpay")), "pay"), (tx.startswith(("buy", "shop", "order", "get items", "confirm")), "shop"),
        (tx.startswith(("add funds", "custom", "wallet")) or tx.startswith("₹") or tx[:1].isdigit() and "₹" in str(text), "money"),
        (tx.startswith(("contact", "support", "help")), "support"), (tx.startswith(("open", "view", "details")), "orders"),
        (tx.startswith(("ban", "unban")), "warning"),
    ]
    for ok, slot in rules:
        if ok:
            return slot
    return ""  # no icon when nothing matches: cleaner than a generic folder on every button


def btn(text, cb=None, style=None, url=None, icon=None, copy=None):
    """style: 'primary' (blue) | 'success' (green) | 'danger' (red) | None (neutral).
    icon: a slot name ('shop'), a raw custom_emoji_id (brand logo), or 'none' for no icon. Falls back to a plain emoji prefix."""
    kw = {}
    if icon == "none":  # explicitly no icon (category buttons, page counter)
        icon = None
    elif not icon:
        icon = auto_slot(text, cb, url, copy)
    if style:
        kw["style"] = style
    if copy:
        kw["copy_text"] = CopyTextButton(text=copy)
        cb = None
    if icon:
        is_raw = str(icon).isdigit()
        cid = str(icon) if is_raw else emoji_id(icon)
        glyph = "🔹" if is_raw else GLYPH.get(icon, "")
        if cid and CE["on"]:
            FALLBACK[cid] = glyph
            kw["icon_custom_emoji_id"] = cid
        elif glyph and not is_raw:
            text = f"{glyph} {text}"
    return InlineKeyboardButton(text=text, callback_data=cb, url=url, **kw)


def kb(*rows):
    """Keyboard from rows; None entries (hidden buttons) and empty rows are dropped."""
    out = []
    for r in rows:
        r = [b for b in (r or []) if b is not None]
        if r:
            out.append(r)
    return InlineKeyboardMarkup(inline_keyboard=out)


_NAV = {"fn": None}  # main sets: key ('back'/'home') -> (label, icon_on)


def set_nav_hook(fn):
    _NAV["fn"] = fn


def nav(back: str | None = None):
    """Last row on every screen. Depth-1 screens: one 'Home' button. Deeper: 'Back' + 'Home' (same positions everywhere).
    Labels / icons come from the 'Navigation' screen in Admin -> Customize."""
    get = _NAV["fn"] or (lambda k: (k.title(), True))
    hl, hi = get("home")
    home = btn(hl, "home", icon="home" if hi else "none")
    if back:
        bl, bi = get("back")
        return [btn(bl, back, icon="back" if bi else "none"), home]
    return [home]


# ───────────────────────── fallback middleware ─────────────────────────
_TGE = re.compile(r'<tg-emoji emoji-id="\d+">(.*?)</tg-emoji>', re.S)
_CE_METHODS = (SendMessage, EditMessageText, SendPhoto, SendDocument, EditMessageCaption)


def _has_icons(mk) -> bool:
    return isinstance(mk, InlineKeyboardMarkup) and any(b.icon_custom_emoji_id for r in mk.inline_keyboard for b in r)


def _strip_ce(method):
    for attr in ("text", "caption"):
        v = getattr(method, attr, None)
        if isinstance(v, str):
            setattr(method, attr, _TGE.sub(r"\1", v))
    mk = getattr(method, "reply_markup", None)
    if isinstance(mk, InlineKeyboardMarkup):
        for row in mk.inline_keyboard:
            for b in row:
                if b.icon_custom_emoji_id:
                    g = FALLBACK.get(b.icon_custom_emoji_id, "🔹")
                    b.text = f"{g} {b.text}"
                    b.icon_custom_emoji_id = None


class PremiumEmojiMW(BaseRequestMiddleware):
    """If Telegram rejects a custom emoji / icon, resend the same request with plain emoji. 3 rejections in a row
    switch animated emoji off (usually: bot owner has no Telegram Premium)."""

    async def __call__(self, make_request, bot, method):
        if not isinstance(method, _CE_METHODS):
            return await make_request(bot, method)
        body = f"{getattr(method, 'text', '') or ''}{getattr(method, 'caption', '') or ''}"
        used = "<tg-emoji" in body or _has_icons(getattr(method, "reply_markup", None))
        if not used:
            return await make_request(bot, method)
        try:
            res = await make_request(bot, method)
            CE["fail"] = 0
            return res
        except TelegramBadRequest as e:
            if "not modified" in str(e).lower():
                raise
            log.warning("custom emoji rejected (%s) -> retrying with plain emoji", e)
            _strip_ce(method)
            res = await make_request(bot, method)
            CE["fail"] += 1
            if CE["fail"] >= 3:
                CE["on"] = False
                log.warning("custom emoji disabled after repeated rejections")
            return res


# ───────────────────────── names, logos, categories ─────────────────────────
def nice(name) -> str:
    """'gemini_link' -> 'Gemini Link'."""
    n = re.sub(r"[\s_]+", " ", str(name or "")).strip(" -|·")
    if n and (n.islower() or "_" in str(name)):
        n = n.title()
    return n[:48]


def short(name, n: int = 26) -> str:
    s = nice(name)
    return s if len(s) <= n else s[: n - 1].rstrip() + "…"


def pkh(key: str) -> str:
    """8-char id for a product key (keeps callback_data small and safe)."""
    return hashlib.sha1(str(key).encode()).hexdigest()[:8]


TYPOS = {"linkdin": "linkedin", "linkedn": "linkedin", "likedin": "linkedin", "spotfy": "spotify", "spotifi": "spotify", "netflx": "netflix",
         "chatgtp": "chatgpt", "gemni": "gemini", "canvaa": "canva", "vedio": "video", "youtub ": "youtube "}


def chatgpt_brand(p: dict) -> bool:
    name = re.sub(r"[\s_-]+", " ", str(p.get("name") or "")).strip()
    return bool(re.search(r"\bchat ?gpt\b", name, re.I))


def brand_id(p: dict) -> str | None:
    """Prefer explicit logos, then the store's brand map, then keyword matches."""
    chatgpt = chatgpt_brand(p)
    wrong_logo = BRANDS.get("crunchyroll") if chatgpt else None
    raw = p.get("raw") or {}
    for k in ("custom_emoji_id", "emoji_id", "icon_emoji_id"):
        v = str(raw.get(k) or "")
        if v.isdigit() and len(v) > 8 and v != wrong_logo:
            return v
    explicit = BRANDS.get(str(p.get("key", "")).lower())
    if explicit and explicit != wrong_logo:
        return explicit
    if chatgpt:
        # "Chat GPT" must use the original ChatGPT mapping, never a loose "gpt" alias.
        logo = BRANDS.get("chatgpt")
        return logo if logo != wrong_logo else None
    hay = f"{p.get('name', '')} {p.get('key', '')}".lower()
    for bad, good in TYPOS.items():  # supplier / admin spelling mistakes: "LINKDIN" -> linkedin
        hay = hay.replace(bad, good)
    for kw in sorted(BRANDS, key=len, reverse=True):
        if kw in hay:
            return BRANDS[kw]
    return None


def brand_tag(p: dict) -> str:
    bid = brand_id(p) if CE["on"] else None
    if not bid:
        return ""
    FALLBACK[bid] = "🔹"
    return f'<tg-emoji emoji-id="{bid}">🔹</tg-emoji>'


LOGO_DIR = Path(__file__).parent / "logos"
_LOGO_KEYS = ("image_url", "image", "logo_url", "logo", "icon_url", "icon", "thumbnail", "thumb", "img")

# Brand keyword (matched against the product NAME only, longest first) ->
# Simple Icons slug (https://cdn.simpleicons.org/<slug>). Used as a logo
# fallback when the supplier sends no image, no admin photo exists and no
# custom-emoji logo is mapped. A wrong slug just 404s and the caller falls
# back to a neutral monogram — never guess a brand from the category.
SIMPLEICON_SLUGS = {
    "prime video": "amazonprimevideo", "apple music": "applemusic", "chatgpt": "openai",
    "microsoft copilot": "microsoftcopilot", "google gemini": "googlegemini",
    "adobe photoshop": "adobephotoshop", "adobe premiere": "adobepremierepro",
    "adobe illustrator": "adobeillustrator", "adobe acrobat": "adobereader",
    "spotify": "spotify", "netflix": "netflix", "youtube": "youtube", "canva": "canva",
    "notion": "notion", "capcut": "capcut", "claude": "claude", "gemini": "googlegemini",
    "midjourney": "midjourney", "perplexity": "perplexity", "copilot": "microsoftcopilot",
    "crunchyroll": "crunchyroll", "nordvpn": "nordvpn", "surfshark": "surfshark",
    "expressvpn": "expressvpn", "proton": "protonvpn", "adobe": "adobe", "duolingo": "duolingo",
    "udemy": "udemy", "gaana": "gaana", "deezer": "deezer", "tidal": "tidal",
    "soundcloud": "soundcloud", "coursera": "coursera", "skillshare": "skillshare",
    "telegram": "telegram", "instagram": "instagram", "facebook": "facebook",
    "tiktok": "tiktok", "discord": "discord", "linkedin": "linkedin", "whatsapp": "whatsapp",
    "twitch": "twitch", "reddit": "reddit", "snapchat": "snapchat", "pinterest": "pinterest",
    "vimeo": "vimeo", "dropbox": "dropbox", "trello": "trello", "asana": "asana",
    "airtable": "airtable", "grammarly": "grammarly", "kaspersky": "kaspersky",
    "autodesk": "autodesk", "microsoft": "microsoft", "google": "google", "amazon": "amazon",
    "steam": "steam", "xbox": "xbox", "playstation": "playstation", "roblox": "roblox",
    "zoom": "zoom", "slack": "slack", "github": "github", "figma": "figma",
    "windows": "windows", "office": "microsoftoffice",
}


def simpleicons_slug(p: dict) -> str | None:
    """Simple Icons slug for a product, from its NAME only (never the category).

    Returns None when no known brand word appears in the name, so the caller
    falls back to a neutral monogram instead of a wrong brand logo."""
    if chatgpt_brand(p):
        return "openai"
    name = str(p.get("name", "")).lower()
    for kw in sorted(SIMPLEICON_SLUGS, key=len, reverse=True):
        if kw in name:
            return SIMPLEICON_SLUGS[kw]
    return None


def logo_src(p: dict):
    """Photo card source: 1) admin-uploaded photo (file_id)  2) supplier image URL  3) ./logos/<keyword>.png"""
    fid = LOGO_FILES.get(str(p.get("key", "")))
    if fid:
        return fid
    raw = p.get("raw") or {}
    for k in _LOGO_KEYS:
        v = str(raw.get(k) or "")
        if v.startswith("https://"):
            return v
    if LOGO_DIR.is_dir():
        hay = f"{p.get('name', '')} {p.get('key', '')}".lower().replace(" ", "")
        files = {f.stem.lower().replace(" ", ""): f for f in LOGO_DIR.iterdir() if f.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp")}
        for kw in sorted(files, key=len, reverse=True):
            if kw in hay:
                return FSInputFile(files[kw])
    return None


CAT_ORDER = ["Streaming", "AI Tools", "Music", "Social", "Gaming", "Software"]  # "Other" always last
CAT_KEYS = {
    "AI Tools": ["chatgpt", "gpt", "openai", "gemini", "claude", "midjourney", "perplexity", "copilot", "grok", "deepseek", "leonardo", "runway", "elevenlabs"],
    "Music": ["spotify", "deezer", "tidal", "soundcloud", "tunein", "shazam", "music", "audible", "napster"],
    "Streaming": ["netflix", "prime", "hbo", "hulu", "disney", "hotstar", "crunchyroll", "youtube", "plex", "paramount", "discovery",
                  "starz", "dazn", "vimeo", "sonyliv", "zee5", "jiocinema", "pluto", "looke", "filmbox", "kodi", "oldflix", "globoplay", "telecine", "claro"],
    "Gaming": ["steam", "xbox", "playstation", "psn", "roblox", "pubg", "valorant", "fortnite", "game", "epic"],
    "Social": ["telegram", "instagram", "facebook", "tiktok", "twitter", "discord", "snapchat", "linkedin", "reddit", "whatsapp", "followers", "likes", "twitch"],
    "Software": ["office", "windows", "adobe", "photoshop", "canva", "vpn", "antivirus", "notion", "figma", "github", "microsoft", "autodesk",
                 "capcut", "zoom", "nord", "express", "kaspersky", "norton", "grammarly", "duolingo", "coursera", "udemy", "slack"],
}


def raw_category(p: dict) -> str | None:
    """The supplier's own category / brand name, exactly as sent (no re-casing), or None."""
    raw = p.get("raw") or {}
    for k in ("category", "category_name"):
        v = raw.get(k)
        if isinstance(v, dict):
            v = v.get("name") or v.get("title")
        if isinstance(v, str) and v.strip():
            return re.sub(r"\s+", " ", v.strip())[:28]
    return None


def category_of(p: dict) -> str:
    """Category label, derived from the product NAME.

    The supplier's raw category is only trusted when it is a generic
    category word (Streaming, Music, …). A brand-like raw category (e.g.
    "Spotify" on a Gaana product, "Software" on a VPN) is ignored, because
    it mislabels the card. VPN is checked before Software: the old order
    put every VPN product under Software, since "vpn" was in the Software
    keyword list."""
    c = raw_category(p)
    if c and p.get("own"):
        return c
    if c:
        cl = c.strip().lower()
        generic = ("stream", "music", "ai tool", "software", "gaming", "social",
                   "learn", "design", "video", "vpn", "education", "other")
        if any(g in cl for g in generic) and len(cl) <= 20:
            return c.title()[:24]
        # brand-like raw category (e.g. "Spotify", "Netflix"): ignore it.
    hay = f"{p.get('name', '')} {p.get('key', '')}".lower()
    if any(kw in hay for kw in ("vpn", "nord", "surfshark", "expressvpn", "proton")):
        return "VPN"
    for cat in ("AI Tools", "Music", "Streaming", "Gaming", "Social", "Software"):
        if any(kw in hay for kw in CAT_KEYS[cat]):
            return cat
    return "Other"


def cat_sort_key(c: str):
    if c in CAT_ORDER:
        return (0, CAT_ORDER.index(c), c)
    return (2, 0, c) if c == "Other" else (1, 0, c)


def cid(name: str) -> str:
    return hashlib.sha1(name.encode()).hexdigest()[:6]
