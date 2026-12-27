"""Web admin broadcasts. Store Telegram receipts separately from the history list."""
import asyncio
import html
import json
import logging
import re
import secrets
import time
from datetime import datetime, timezone

from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter

from db import SEGMENT_LABELS
from group_cleanup import DeletePublishedBroadcast

log = logging.getLogger(__name__)
BATCH = 20
DELETE_WINDOW = 48 * 3600
PAGE = 10


class InvalidAction(ValueError):
    pass


def plain(text):
    return html.unescape(re.sub(r"<[^>]*>", "", text)).replace("\r\n", "\n").strip()


def timestamp(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def can_delete(sent):
    return 0 <= time.time() - sent < DELETE_WINDOW


async def telegram(call, **kwargs):
    try:
        return await call(**kwargs)
    except TelegramRetryAfter as exc:
        await asyncio.sleep(exc.retry_after + 1)
        return await call(**kwargs)


class Manager:
    """One active operation in the bot process. Never rebuild an audience for edit/delete."""

    def __init__(self, db, bot):
        self.db, self.bot = db, bot
        self.busy = False
        self.error = ""

    @property
    def prefix(self):
        return f"webbc-{self.bot.id}-"

    def new(self, text, audience, action, total, pin=False):
        return dict(id=f"{time.time_ns()}-{secrets.token_hex(6)}", created=time.time(),
                    audience=audience, text=text, action=action, total=total, pin=pin,
                    pinned=0, pin_failed=0, sent=0, failed=0, checked=0, changed=0, expired=0,
                    deleted=0, pages=0, latest=0, revision=1, done=False, recovered=action == "scan")

    async def history(self, page=0):
        rows = await self.db._req("GET", "/settings", params={
            "key": "like." + self.prefix + "*", "order": "key.desc",
            "select": "value", "offset": page * PAGE, "limit": PAGE + 1})
        return [json.loads(r["value"]) for r in rows[:PAGE]], len(rows) > PAGE

    async def load(self, bid, revision, *, allow_deleted=False):
        if not re.fullmatch(r"[0-9]{19}-[0-9a-f]{12}", bid):
            raise InvalidAction("Select a broadcast from history.")
        value = await self.db.get_setting(self.prefix + bid)
        row = json.loads(value) if value else None
        if not row or row["id"] != bid or str(row["revision"]) != revision:
            raise InvalidAction("The broadcast has changed. Reload history and review it again.")
        if not row["sent"] or (not allow_deleted and row["sent"] <= row["deleted"]):
            raise InvalidAction("No recorded messages remain.")
        return row

    def receipts_key(self, row, page):
        return f"webrefs-{self.bot.id}-{row['id']}-{page}"

    async def save(self, row, page=None, refs=None):
        # A single PostgREST transaction commits both counters and their receipt batch.
        entries = [{"key": self.prefix + row["id"], "value": json.dumps(row, ensure_ascii=False)}]
        if page is not None:
            entries.append({"key": self.receipts_key(row, page), "value": json.dumps(refs)})
        for attempt in range(3):
            try:
                await self.db._req("POST", "/settings", params={"on_conflict": "key"},
                                   prefer="resolution=merge-duplicates", body=entries)
                return
            except Exception:
                if attempt == 2:
                    raise
                await asyncio.sleep(1 + attempt)

    async def legacy(self):
        """Only completed, pinned Web Admin runs with a bounded start/end window."""
        since = datetime.fromtimestamp(time.time() - DELETE_WINDOW, timezone.utc).isoformat()
        rows = await self.db._req("GET", "/audit_log", params={
            "actor": "eq.web", "action": "in.(broadcast_start,broadcast_done)", "at": f"gt.{since}",
            "select": "id,at,target,action,detail", "order": "id.desc", "limit": 200})
        candidates = []
        for end, start in zip(rows, rows[1:]):
            if (start["action"] == "broadcast_start" and end["action"] == "broadcast_done"
                    and start["target"] == end["target"] and start["target"] in SEGMENT_LABELS
                    and start["detail"].endswith(" [pin]")):
                candidates.append(dict(start, until=end["at"]))
        return candidates

    async def recover(self, audit_id, text):
        run = next((r for r in await self.legacy() if str(r["id"]) == audit_id), None)
        if not run:
            raise InvalidAction("Choose a recent pinned broadcast.")
        original = text.replace("\r\n", "\n").strip()
        prefix = run["detail"].removesuffix(" [pin]").replace("\r\n", "\n")
        # The old audit log kept only the first 80 HTML characters.
        visible_prefix = plain(re.sub(r"<[^>]*$", "", prefix))
        if original.startswith(prefix):
            expected = plain(original)
        elif visible_prefix and original.startswith(visible_prefix):
            expected = original
        else:
            raise InvalidAction("The supplied message does not match the selected audit entry.")
        if not expected:
            raise InvalidAction("Paste the complete original broadcast.")
        ids = await self.db.all_user_ids(segment=run["target"])
        row = self.new(html.escape(expected), SEGMENT_LABELS[run["target"]], "scan", len(ids))
        row["source"] = run["at"]
        row["until"] = run["until"]
        await self.collect(row, ids, recovery=(timestamp(run["at"]), timestamp(run["until"]), expected))

    async def find_pin(self, uid, recovery):
        start, end, expected = recovery
        chat = await telegram(self.bot.get_chat, chat_id=uid)
        m = chat.pinned_message
        if (chat.type != "private" or chat.id != uid or not m or m.chat.id != uid
                or not m.from_user or m.from_user.id != self.bot.id or m.text != expected
                or m.edit_date or m.reply_markup or m.message_id <= 0):
            return None
        sent = m.date.timestamp()
        if start - 3 <= sent <= end + 3 and can_delete(sent):
            return [uid, m.message_id, sent]
        return None

    async def send_one(self, row, chat, loud, thread, markup=None):
        kw = {"message_thread_id": int(thread)} if thread else {}
        if markup is not None:
            # Telegram's emoji fallback can mutate the keyboard on one failed delivery.
            kw["reply_markup"] = markup.model_copy(deep=True)
        m = await telegram(self.bot.send_message, chat_id=chat, text=row["text"], **kw)
        if m.message_id <= 0:
            raise InvalidAction("Telegram did not return a usable message ID.")
        ref = [m.chat.id, m.message_id, m.date.timestamp()]
        if row["pin"]:
            try:
                await telegram(self.bot.pin_chat_message, chat_id=m.chat.id, message_id=m.message_id,
                               disable_notification=not loud)
                row["pinned"] += 1
            except Exception as exc:
                row["error"] = type(exc).__name__
                row["pin_failed"] += 1
        return ref

    async def collect(self, row, ids, loud=False, thread=None, recovery=None, *, markup=None):
        await self.save(row)
        for offset in range(0, len(ids), BATCH):
            refs = []
            for uid in ids[offset:offset+BATCH]:
                try:
                    ref = (await self.find_pin(uid, recovery) if recovery else
                           await self.send_one(row, uid, loud, thread, markup))
                    if ref:
                        refs.append(ref)
                        row["sent"] += 1
                        row["latest"] = max(row["latest"], ref[2])
                except Exception as exc:
                    row["failed"] += 1
                    row["error"] = type(exc).__name__
                row["checked"] += 1
            if refs:
                row["pages"] += 1
                await self.save(row, row["pages"] - 1, refs)
            else:
                await self.save(row)
            if row["checked"] < len(ids):
                await asyncio.sleep(1)
        await self.finish(row)
        return row

    async def send(self, text, segment, pin, loud):
        ids = await self.db.all_user_ids(segment=segment)
        row = self.new(text, SEGMENT_LABELS[segment], "send", len(ids), pin)
        return await self.collect(row, ids, loud)

    async def single(self, text, chat, pin, loud, thread=None):
        row = self.new(text, str(chat), "send", 1, pin)
        return await self.collect(row, [chat], loud, thread)

    async def remove(self, row, chat, mid, sent):
        if row["recovered"]:
            window = (timestamp(row["source"]), timestamp(row["until"]), html.unescape(row["text"]))
            if await self.find_pin(chat, window) != [chat, mid, sent]:
                raise InvalidAction("Pinned message no longer matches.")
        if chat < 0:
            result = await telegram(self.bot, method=DeletePublishedBroadcast(chat_id=chat, message_id=mid))
        else:
            result = await telegram(self.bot.delete_message, chat_id=chat, message_id=mid)
        if result is not True:
            raise InvalidAction("Telegram did not confirm deletion.")

    async def edit_copy(self, row, ref, text):
        await telegram(self.bot.edit_message_text, chat_id=ref[0], message_id=ref[1], text=text)

    async def change(self, row, action, text=None):
        row = await self.load(row["id"], str(row["revision"]))
        if action not in ("edit", "delete") or (action == "edit" and (row["recovered"] or row.get("product_alert") or not text)):
            raise InvalidAction("Invalid broadcast action.")
        if action == "delete" and not can_delete(row["latest"]):
            raise InvalidAction("The 48-hour deletion window has closed.")
        # Keep the last successful text when Telegram rejects an entire edit.
        previous = row["text"]
        row.update(action=action, revision=row["revision"]+1, checked=0, changed=0,
                   total=row["sent"]-row["deleted"], failed=0, expired=0, done=False)
        row.pop("error", None)
        if action == "edit":
            row["text"] = text
        await self.save(row)
        for page in range(row["pages"]):
            refs = json.loads(await self.db.get_setting(self.receipts_key(row, page)))
            remaining = []
            for ref in refs:
                chat, mid, sent = ref[:3]
                if not mid:  # Deleted product copy. Retain only the recipient for an explicit resend.
                    remaining.append(ref)
                    continue
                row["checked"] += 1
                keep = True
                if action == "delete" and not can_delete(sent):
                    row["expired"] += 1
                else:
                    try:
                        if action == "delete":
                            await self.remove(row, chat, mid, sent)
                            keep = False
                            row["deleted"] += 1
                        else:
                            await self.edit_copy(row, ref, text)
                        row["changed"] += 1
                    except Exception as exc:
                        if action == "edit" and isinstance(exc, TelegramBadRequest) and "not modified" in str(exc).lower():
                            row["changed"] += 1
                        else:
                            row["failed"] += 1
                            row["error"] = type(exc).__name__
                if keep:
                    remaining.append(ref)
                elif row.get("alert_kind"):
                    remaining.append([chat, 0, 0])
            await self.save(row, page, remaining)
            if refs and page + 1 < row["pages"]:
                await asyncio.sleep(1)
        if action == "edit":
            if not row["changed"]:
                row["text"] = previous
            elif row["failed"]:
                row["mixed"] = True
            else:
                row.pop("mixed", None)
        await self.finish(row)

    async def finish(self, row):
        row["done"] = True
        await self.save(row)
        await self.db.audit("web", "webbc_" + row["action"], row["id"],
                            f"{row['audience']} · {row['sent']} recorded · {row['changed']} changed · {row['failed']} failed")

    def start(self, tasks, operation, *args):
        if self.busy:
            raise InvalidAction("A broadcast operation is already running.")
        self.busy = True
        self.error = ""

        async def run():
            try:
                await operation(*args)
            except InvalidAction as exc:
                self.error = str(exc)
            except Exception as exc:
                log.exception("Broadcast operation stopped")
                self.error = f"Stopped ({type(exc).__name__}). Check recorded progress before retrying."
            finally:
                self.busy = False

        task = asyncio.create_task(run())
        tasks.add(task)
        task.add_done_callback(tasks.discard)
