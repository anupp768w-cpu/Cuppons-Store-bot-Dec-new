"""Single Telegram ZIP listing. Files stay on Telegram, separate from consumable stock."""
import asyncio
import hashlib
import hmac
import json
import re
import uuid
import zipfile
from datetime import datetime, timezone
from decimal import Decimal

from aiogram.types import InputFile

from db import DBError

MAX_ZIP_BYTES = 50_000_000
ICONS = {"diamond": "💎 Diamond", "rocket": "🚀 Rocket", "star": "⭐ Star", "fire": "🔥 Fire", "bolt": "⚡ Lightning"}
SETTING = "telegram_source_v1"
PREFIX = "zip_"
_edit = asyncio.Lock()
DEFAULT = dict(title="Premium Store Bot", price="", terms="", published=False,
               filename="", edition="", revision="new", icon="diamond", announcement=None)


class ListingError(ValueError):
    pass


async def load(db):
    raw = await db.get_setting(SETTING)
    return {**DEFAULT, **json.loads(raw)} if raw else DEFAULT.copy()


async def _save(db, item):
    item["revision"] = uuid.uuid4().hex
    await db.set_setting(SETTING, json.dumps(item, ensure_ascii=False))
    return item


class _Upload(InputFile):
    """Relay the request's temporary file to Telegram without buffering a second copy."""
    def __init__(self, upload):
        super().__init__(filename=upload.filename)
        self.file = upload.file

    async def read(self, bot):
        await asyncio.to_thread(self.file.seek, 0)
        while chunk := await asyncio.to_thread(self.file.read, self.chunk_size):
            yield chunk


def _validate_zip(upload):
    filename = upload.filename
    if (not filename.lower().endswith(".zip") or len(filename) > 160
            or any(c in filename for c in "/\\") or not filename.isprintable()):
        raise ListingError("Choose a ZIP with a simple filename ending in .zip.")
    size = upload.file.seek(0, 2)
    if not 0 < size <= MAX_ZIP_BYTES:
        raise ListingError("Choose a non-empty ZIP file up to 50 MB.")
    upload.file.seek(0)
    try:
        # Read only the directory. Never extract uploaded code on the server.
        with zipfile.ZipFile(upload.file) as archive:
            if not any(not f.is_dir() for f in archive.infolist()):
                raise ListingError("The ZIP contains no files.")
        return size
    except (zipfile.BadZipFile, UnicodeError, OSError, NotImplementedError) as exc:
        raise ListingError("Invalid ZIP. Check the archive and try again.") from exc


async def upload_zip(db, bot, upload, admin_id, revision):
    size = await asyncio.to_thread(_validate_zip, upload)
    if (await load(db))["revision"] != revision:
        raise ListingError("This listing changed. Refresh the page before uploading.")
    try:
        sent = await bot.send_document(
            chat_id=admin_id, document=_Upload(upload), disable_notification=True,
            caption="Source Code · Web admin upload. Check the draft in the admin panel before publishing.",
            request_timeout=180)
    except Exception as exc:
        raise ListingError("Telegram could not save the ZIP. Open the bot as the selected admin, "
                           "send /start and try again.") from exc
    if not sent.document:
        raise ListingError("Telegram did not return a document. The listing was not changed.")
    return await attach(db, sent.document, revision=revision, size=size)


async def attach(db, document, *, revision=None, size=None):
    filename = document.file_name or ""
    if not filename.lower().endswith(".zip") or not document.file_unique_id or not document.file_id:
        raise ListingError("Send a ZIP document with the caption /sourcezip.")
    edition = hashlib.sha256(document.file_unique_id.encode()).hexdigest()[:32]
    async with _edit:
        item = await load(db)
        if revision is not None and item["revision"] != revision:
            raise ListingError("The listing changed during upload. Review it and upload again.")
        # Keep every sold edition available through My Orders after replacements.
        await db.set_setting("source_file_" + edition, document.file_id)
        item.update(filename=filename[:160], edition=edition, published=False, announcement=None,
                    uploaded_at=datetime.now(timezone.utc).isoformat(),
                    file_size=size or getattr(document, "file_size", None))
        return await _save(db, item)


async def configure(db, form, *, notify=False):
    async with _edit:
        item = await load(db)
        if form.get("revision") != item["revision"]:
            raise ListingError("The listing changed. Review the latest version and try again.")
        action = form.get("action")
        if action == "unpublish":
            item.update(published=False, announcement=None)
            return await _save(db, item)
        if action == "announce":
            if not item["published"] or not notify:
                raise ListingError("Notifications are unavailable for this listing.")
            if item["announcement"]:
                raise ListingError("This release has already been announced.")
            if not await db.get_setting("source_file_" + item["edition"]):
                raise ListingError("The delivery ZIP is missing.")
            # Announcing a live offer does not invalidate existing payment buttons.
            item["announcement"] = _new_notice()
            await db.set_setting(SETTING, json.dumps(item, ensure_ascii=False))
            return item
        if action not in ("publish", "draft", "update"):
            raise ListingError("Unknown action.")
        icon = form.get("icon", item["icon"])
        if icon not in ICONS:
            raise ListingError("Choose an available product icon.")
        title = form.get("title", "").strip()
        price = form.get("price", "").strip()
        terms = form.get("terms", "").replace("\r\n", "\n").strip()
        if not 1 <= len(title) <= 80 or len(terms) > 1600:
            raise ListingError("Use a title of up to 80 characters and up to 1,600 characters for terms.")
        if price and (not re.fullmatch(r"[0-9]{1,8}(?:\.[0-9]{1,4})?", price) or Decimal(price) <= 0):
            raise ListingError("Enter a positive USDT price with up to four decimal places.")
        live = action == "publish" or (action == "update" and item["published"])
        if live and not (item["edition"] and terms and price
                         and await db.get_setting("source_file_" + item["edition"])):
            raise ListingError("Attach a ZIP, set a price and enter the Terms of Service before publishing.")
        if not live:
            item["announcement"] = None
        elif not item["published"] and notify:
            item["announcement"] = _new_notice()
        elif action == "publish" and item["published"] and notify:
            raise ListingError("Already published. Use Save changes to edit the listing.")
        item.update(title=title, terms=terms, price=price, published=live, icon=icon)
        return await _save(db, item)


def _new_notice():
    return dict(id=uuid.uuid4().hex, running=True)


async def notice_active(db, item):
    current = await load(db)
    return (current["published"] and current["revision"] == item["revision"]
            and current["announcement"] == item["announcement"])


async def finish_notice(db, item, sent, group, failed):
    async with _edit:
        current = await load(db)
        notice = current.get("announcement")
        if notice and notice["id"] == item["announcement"]["id"]:
            # Keep the current revision, edits and checkout confirmations intact.
            notice.update(running=False, sent=sent, group=group, failed=failed)
            await db.set_setting(SETTING, json.dumps(current, ensure_ascii=False))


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
