"""Receipts and admin actions for automatic private product alerts."""
import json
import logging

from aiogram.exceptions import TelegramBadRequest
from aiogram.types import InlineKeyboardMarkup

import stock
import theme
from broadcasts import Manager, InvalidAction, telegram

log = logging.getLogger(__name__)
KINDS = {"alert_new": "New in store", "alert_stock": "Stock alert",
         "alert_restock": "Back in stock", "alert_price": "Price drop"}


class ProductAlerts(Manager):
    # The two automatic watchers and the admin panel share one process. Different
    # alerts can be in flight, but admin actions must never race their receipt writes.
    active = set()

    @property
    def prefix(self):
        return f"productbc-{self.bot.id}-"

    def receipts_key(self, row, page):
        return f"productrefs-{self.bot.id}-{row['id']}-{page}"

    async def load(self, bid, revision, *, allow_deleted=False):
        row = await super().load(bid, revision, allow_deleted=allow_deleted)
        if bid in self.active or row.get("alert_kind") not in KINDS:
            raise InvalidAction("Wait for the alert to finish and refresh history.")
        return row

    async def publish(self, sid, product, extra, text, markup, ids, *, parent=None, correction=False):
        row = self.new(text, KINDS[sid], "send", len(ids))
        row.update(alert_kind=sid, product_key=product["key"], product_name=product["name"],
                   extra=extra, keyboard=markup.model_dump(mode="json", exclude_none=True),
                   parent=parent, has_photo=False, correction=correction)
        self.active.add(row["id"])
        try:
            # Keep the reusable upload ID scoped to this delivery, never to another product.
            delivery = ProductAlerts(self.db, self.bot)
            # A correction was previewed as text with an inline brand emoji.
            delivery.photo = None if correction else theme.logo_src(product)
            await delivery.collect(row, ids, markup=markup)
        except Exception:
            # The private stock queue retries failed events. Once delivery has started,
            # retrying the entire event could duplicate messages in hundreds of chats.
            if not row["checked"] or parent or correction:
                raise
            log.exception("Product alert interrupted after %s attempts", row["checked"])
        finally:
            self.active.discard(row["id"])
        return row

    async def send_one(self, row, chat, loud, thread, markup=None):
        if self.photo:
            try:
                m = await telegram(self.bot.send_photo, chat_id=chat, photo=self.photo,
                                   caption=row["text"], reply_markup=markup.model_copy(deep=True))
            except TelegramBadRequest:
                # Only fall back on an explicit rejection. A timeout could have delivered the photo.
                self.photo = None
            else:
                if m.message_id <= 0 or m.chat.id != chat:
                    raise InvalidAction("Invalid photo receipt.")
                if m.photo:
                    self.photo = m.photo[-1].file_id
                row["has_photo"] = True
                return [chat, m.message_id, m.date.timestamp(), True]
        ref = await super().send_one(row, chat, loud, thread, markup)
        if ref[0] != chat:
            raise InvalidAction("Invalid alert receipt.")
        return ref

    async def edit_copy(self, row, ref, text):
        kwargs = dict(chat_id=ref[0], message_id=ref[1],
                      reply_markup=InlineKeyboardMarkup.model_validate(row["keyboard"]))
        if len(ref) > 3 and ref[3]:
            await telegram(self.bot.edit_message_caption, caption=text, **kwargs)
        else:
            await telegram(self.bot.edit_message_text, text=text, **kwargs)

    async def resend(self, original, get_products, render):
        row = await self.load(original["id"], str(original["revision"]), allow_deleted=True)
        if row.get("resent"):
            raise InvalidAction("This alert has already been resent. Review the latest delivery.")
        recipients = set()
        for page in range(row["pages"]):
            refs = json.loads(await self.db.get_setting(self.receipts_key(row, page)))
            recipients.update(r[0] for r in refs if r[0] > 0)
        ids = [uid for uid in await self.db.all_user_ids(alerts_only=True) if uid in recipients]
        if not ids:
            raise InvalidAction("No original recipients still have alerts enabled.")
        product = await stock.lookup(self.db, get_products, row["product_key"])
        if not product or product["stock"] <= 0 or product["name"] != row["product_name"]:
            raise InvalidAction("The original product is unavailable, renamed or sold out.")
        sid, extra = row["alert_kind"], dict(row["extra"])
        if sid == "alert_stock":
            extra["total"] = f"{product['stock']:,}"
        text, markup = render(sid, product, **extra)
        # Reserve this resend before contacting Telegram. A repeated form submission,
        # including a retry after a lost HTTP response, cannot send another copy.
        row.update(resent=True, revision=row["revision"] + 1)
        await self.save(row)
        return await self.publish(sid, product, extra, text, markup, ids, parent=row["id"],
                                  correction=row.get("correction", False))
