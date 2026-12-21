"""Private inventory shared by Telegram, the storefront and opted-in API listings."""
import re
import time
from decimal import Decimal

from db import DBError

MAX_BYTES = 512 * 1024
FIELDS = ("name", "category", "price", "cost", "max_qty", "low_at")
DEFAULTS = dict(name="", category="", price="", cost="0", max_qty=10, low_at=3, description="")
KEY = re.compile(r"own_[0-9a-f]{16}")
_MISSING_UNTIL = 0


class StockError(Exception):
    """A safe message for an authenticated administrator."""


def local(key):
    return isinstance(key, str) and key.startswith("own_")


def visible_to_api(p):
    return bool(p and (not local(p["key"]) or p.get("reseller")))


def metadata(form):
    data = {k: str(form.get(k, "")).strip() for k in (*FIELDS, "description")}
    for k, limit in (("name", 80), ("category", 28), ("description", 400)):
        v = data[k]
        if len(v) > limit or (k != "description" and (not v or re.search(r"[|\r\n]", v))):
            raise StockError(f"Check {k}. Maximum {limit} characters. Use a single line for name and category.")
    for k in ("price", "cost"):
        v = data[k]
        if not re.fullmatch(r"[0-9]{1,8}(?:\.[0-9]{1,6})?", v) or Decimal(v) > 99999999:
            raise StockError(f"Enter a valid {k} in USDT with up to 6 decimals.")
    if not Decimal(data["price"]):
        raise StockError("Selling price must be positive.")
    for k, low, high in (("max_qty", 1, 100), ("low_at", 0, 100000)):
        if not re.fullmatch(r"[0-9]{1,6}", data[k]) or not low <= int(data[k]) <= high:
            raise StockError(f"{k} must be a whole number from {low} to {high}.")
        data[k] = int(data[k])
    if form.get("revision") is not None:
        data["revision"] = str(form["revision"])
    return data


def parse_form(text, revision=None):
    first, _, desc = text.strip().partition("\n")
    values = first.split("|")
    if len(values) != len(FIELDS):
        raise StockError("Send all six fields separated by | on the first line.")
    return dict(zip(FIELDS, values), description=desc, revision=revision)


def parse_units(text):
    if not isinstance(text, str) or len(text.encode()) > MAX_BYTES:
        raise StockError("Send up to 512 KB per import.")
    text = text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    if re.search(r"[\x00-\x08\x0b-\x1f\x7f]", text):
        raise StockError("Only plain text is allowed.")
    divider = r"(?m)^[ \t]*---[ \t]*$"
    chunks = re.split(divider, text) if re.search(divider, text) else text.split("\n")
    items = [s.strip() for s in chunks if s.strip()]
    if not 1 <= len(items) <= 500 or any(len(s) > 2000 for s in items):
        raise StockError("Send 1–500 items per batch, up to 2,000 characters per item.")
    return items


async def rpc(db, method, **args):
    return await db._req("POST", "/rpc/stock_" + method, body=args)


def missing(exc):
    return isinstance(exc, DBError) and ("PGRST202" in str(exc) or "42883" in str(exc))


async def listings(db, key=None, admin=False):
    global _MISSING_UNTIL
    if not admin and time.monotonic() < _MISSING_UNTIL:
        return []
    try:
        rows = await rpc(db, "list", p_key=key, p_admin=admin)
    except DBError as exc:
        if not missing(exc):
            raise
        _MISSING_UNTIL = time.monotonic() + 30
        if admin:
            raise StockError("Run upgrade_v61.sql in Supabase to enable My Products.") from None
        return []
    _MISSING_UNTIL = 0
    return rows


async def catalog(db, key=None):
    rows = await listings(db, key)
    return {r["key"]: dict(key=r["key"], name=r["name"], stock=int(r["available"]),
                           price=Decimal(str(r["price"])), max=int(r["max_qty"]),
                           own=True, reseller=r["reseller"],
                           raw=dict(category=r["category"], description=r["description"]))
            for r in rows if r["active"]}


async def lookup(db, get_products, key, force=True):
    if local(key):
        if not KEY.fullmatch(key):
            return None
        return (await catalog(db, key)).get(key)
    return (await get_products(force=force)).get(key)


async def buy(db, uid, p, qty, oid, idem, api=False):
    return await rpc(db, "buy", p_uid=uid, p_key=p["key"], p_qty=qty,
                     p_price=str(p["price"]), p_id=oid, p_idem=idem, p_api=api)


async def manage(db, actor, action, key=None, form=None):
    data = {}
    if action != "create" and not KEY.fullmatch(key or ""):
        raise StockError("Select an existing product.")
    if action in ("create", "edit"):
        data = metadata(form)
    elif action == "import":
        data = {"items": parse_units(form.get("items"))}
    elif action == "withdraw":
        if not re.fullmatch(r"[0-9a-f]{16}", form.get("batch", "")):
            raise StockError("Select a valid batch.")
        data = {"batch": form["batch"]}
    elif action not in ("publish", "pause", "api_on", "api_off"):
        raise StockError("Unknown action.")
    try:
        return await rpc(db, "manage", p_action=action, p_key=key, p_data=data, p_actor=actor)
    except Exception as exc:
        # Never log or forward database responses containing inventory data.
        for code, message in (
            ("empty_stock", "Import stock before publishing."),
            ("empty_batch", "No unused entries left in this batch."),
            ("stale_edit", "Another admin changed this product. Reopen it and try again."),
            ("unknown_product", "Product no longer available."),
        ):
            if code in str(exc):
                raise StockError(message) from None
        raise StockError("Could not confirm this change. Refresh My Products before retrying.") from None


def result_text(action, result):
    if action == "import":
        return f"Added {result['count']} · Skipped {result['duplicates']} duplicates"
    if action == "withdraw":
        return f"Removed {result['count']} unused items."
    return {"create": "Draft saved. Add stock, then publish.", "edit": "Product updated.",
            "publish": "Published.", "pause": "Sales paused.", "api_on": "Reseller API enabled.",
            "api_off": "Reseller API disabled."}[action]


def status(p):
    if not p["active"]:
        return "Paused" if p["launched"] else "Draft"
    if not p["available"]:
        return "Sold out"
    return "Low stock" if p["available"] <= p["low_at"] else "Live"
