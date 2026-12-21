"""Single Telegram ZIP listing. Files stay on Telegram, separate from consumable stock."""
import asyncio
import hashlib
import hmac
import json
import re
import uuid
from decimal import Decimal

from db import DBError

SETTING = "telegram_source_v1"
PREFIX = "zip_"
_edit = asyncio.Lock()
DEFAULT = dict(title="Premium Store Bot", price="", terms="", published=False,
               filename="", edition="", revision="new")


class ListingError(ValueError):
    pass


async def load(db):
    raw = await db.get_setting(SETTING)
    return {**DEFAULT, **json.loads(raw)} if raw else DEFAULT.copy()


async def _save(db, item):
    item["revision"] = uuid.uuid4().hex
    await db.set_setting(SETTING, json.dumps(item, ensure_ascii=False))
    return item


async def attach(db, document):
    filename = document.file_name or ""
    if not filename.lower().endswith(".zip") or not document.file_unique_id or not document.file_id:
        raise ListingError("Send a ZIP document with the caption /sourcezip.")
    edition = hashlib.sha256(document.file_unique_id.encode()).hexdigest()[:32]
    async with _edit:
        item = await load(db)
        # Keep every sold edition available through My Orders after replacements.
        await db.set_setting("source_file_" + edition, document.file_id)
        item.update(filename=filename[:160], edition=edition, published=False)
        return await _save(db, item)


async def configure(db, form):
    async with _edit:
        item = await load(db)
        if form.get("revision") != item["revision"]:
            raise ListingError("The listing changed. Review the latest version and try again.")
        action = form.get("action")
        if action == "unpublish":
            item["published"] = False
            return await _save(db, item)
        if action not in ("publish", "draft", "update"):
            raise ListingError("Unknown action.")
        title = form.get("title", "").strip()
        price = form.get("price", "").strip()
        terms = form.get("terms", "").replace("\r\n", "\n").strip()
        if not 1 <= len(title) <= 80 or len(terms) > 1600:
            raise ListingError("Use a title of up to 80 characters and up to 1,600 characters for terms.")
        if price and (not re.fullmatch(r"[0-9]{1,8}(?:\.[0-9]{1,4})?", price) or Decimal(price) <= 0):
            raise ListingError("Enter a positive USDT price with up to four decimal places.")
        live = action == "publish" or (action == "update" and item["published"])
        if live and not (item["edition"] and terms and price):
            raise ListingError("Attach a ZIP, set a price and enter the Terms of Service before publishing.")
        item.update(title=title, terms=terms, price=price, published=live)
        return await _save(db, item)


def confirmation(item, uid, secret):
    # Bind acceptance to the exact version displayed to this Telegram user.
    return hmac.digest(secret.encode(), f'{uid}:{item["revision"]}'.encode(), "sha256").hex()[:32]


def is_source(order):
    return bool(re.fullmatch(r"zip_[0-9a-f]{32}", order.get("product_key") or ""))


async def purchased_file(db, order, uid):
    if not is_source(order) or order["tg_id"] != uid or order["status"] != "completed":
        raise ListingError("This download is unavailable.")
    file_id = await db.get_setting("source_file_" + order["product_key"][len(PREFIX):])
    if not file_id:
        raise ListingError("This file is unavailable. Please contact support with your order ID.")
    return file_id


async def checkout(db, uid, token, secret):
    async with _edit:
        item = await load(db)
        if not item["published"] or not hmac.compare_digest(confirmation(item, uid, secret).encode(), token.encode()):
            raise ListingError("This offer changed or was unpublished. Reopen the shop to check availability.")
        edition = item["edition"]
        price = Decimal(item["price"])
        if not await db.get_setting("source_file_" + edition):
            raise ListingError("The ZIP is unavailable. Please contact support.")
        # The wallet RPC serializes by user and returns an existing order on replay.
        # Terms and price edits never sell the same file twice to the same account.
        product = dict(key=PREFIX + edition, name=item["title"])
        ref = f"zip-{uid}-{edition}"
        oid = "CH" + uuid.uuid4().hex[:18].upper()
        try:
            reservation = await db.reserve(uid, oid, ref, product, 1, price)
        except DBError as exc:
            if "insufficient_balance" in str(exc):
                raise ListingError("Insufficient wallet balance. Add funds and reopen the offer.") from exc
            raise
        order = reservation["order"]
        if order["status"] == "completed":
            return order, False
        if order["status"] != "pending":
            raise ListingError("This order needs review. Please check My Orders or contact support.")
        # A retry after a lost reservation response settles only the original hold.
        result = await db.settle(order["order_id"], "completed", cost=0, charge=order["held"],
                                 items=["Download your ZIP in Telegram under My Orders."])
        return result["order"], result["changed"]
