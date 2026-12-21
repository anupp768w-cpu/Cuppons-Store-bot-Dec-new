"""Telegram inventory controls and the durable stock notification worker."""
import asyncio
import io
import logging
from decimal import Decimal
from html import escape

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.fsm.state import State, StatesGroup

import config as C
import feed
import stock
from fmt import inr_only, rs
from theme import btn, kb

log = logging.getLogger("stock")
PAGE = 7


class Input(StatesGroup):
    waiting = State()


def button(label, cmd, style=None):
    return btn(label, "inv:" + cmd, style, icon="none")


def pages(items, index, dest):
    index = min(max(index, 0), max(0, (len(items)-1)//PAGE))
    start = index * PAGE
    arrows = []
    if index:
        arrows.append(button("‹ Previous", f"{dest}:{index-1}"))
    if start + PAGE < len(items):
        arrows.append(button("Next ›", f"{dest}:{index+1}"))
    return items[start:start+PAGE], arrows


def home(products, index=0):
    subset, arrows = pages(products, index, "list")
    live = [p for p in products if p["active"]]
    low = sum(p["available"] <= p["low_at"] for p in live)
    text = (f"<b>My products</b>\n{len(live)} live · {len(products)-len(live)} hidden · {low} need stock\n"
            f"<blockquote>{sum(p['available'] for p in products):,} available  ·  "
            f"{sum(p['sold'] for p in products):,} delivered</blockquote>\n"
            "Create a draft, add your stock and publish. Every purchase uses one entry per unit.")
    rows = [[button(f"{p['name'][:30]}  ·  {p['available']}  ·  {stock.status(p)}", "view:"+p["key"])]
            for p in subset]
    return text, kb([button("+ Add product", "create", "primary")], *rows, arrows,
                    [btn("‹ Admin", "adm", icon="none"), button("Refresh", f"list:{index}")])


def number(v):
    return f"{Decimal(str(v)).normalize():f}"


def detail(p, notice=""):
    key = p["key"]
    name = escape(p["name"])
    text = (f"<b>{name}</b> · {stock.status(p)}\n{escape(p['category'])} · <code>{key}</code>\n"
            f"<blockquote>In stock  <b>{p['available']:,}</b>    Sold  <b>{p['sold']:,}</b>\n"
            f"Price  {number(p['price'])} USDT · {inr_only(p['price'])}\n"
            f"Cost  {number(p['cost'])} USDT per unit\n"
            f"Limit  {p['max_qty']} per order · Alert at {p['low_at']} left</blockquote>\n"
            f"{escape(p['description'])}\n\n"
            "Price is final across enabled channels. Delivery comes directly from your stock.")
    if notice:
        text = f"<b>{escape(notice)}</b>\n\n" + text
    return text, kb(
        [button("+ Add stock", "import:"+key, "success"), button("Batches", f"batches:{key}:0")],
        [button("Edit details", "edit:"+key), button("Refresh", "view:"+key)],
        [button("Pause sales", "pause:"+key, "danger") if p["active"]
         else button("Publish", "publish:"+key, "primary")],
        [button("Disable reseller API", "api_off:"+key) if p["reseller"]
         else button("Enable reseller API", "api_on:"+key)],
        [button("‹ My products", "list:0")])


def editor(p):
    text = ("<b>Edit product</b>" if p else "<b>Add product · Draft</b>")
    text += ("\nSend one line in this order\n"
             "<code>Name | Category | Price | Cost | Max | Low</code>\n"
             "Match the full API product name to sell your stock first. Prices are per unit in USDT. Max is 1–100 per order. Low is your alert threshold."
             " Add an optional description on the next line. Buyers see it in Terms of Service after choosing a quantity.\n\n")
    if not p:
        return text + "<pre>Design Pass | Software | 4.99 | 2 | 5 | 3\nValid for 30 days</pre>"
    values = [number(p[k]) if k in ("cost", "price") else str(p[k]) for k in stock.FIELDS]
    return text + "Copy, edit and send back\n<pre>" + escape(" | ".join(values)+"\n"+p["description"]) + "</pre>"


def batches(p, entries, index):
    key = p["key"]
    subset, arrows = pages(entries, index, "batches:"+key)
    text = f"<b>{escape(p['name'])}</b>\n{len(entries)} batches · newest first\n"
    rows = []
    for b in subset:
        batch = b["batch"]
        text += (f"\n<code>{batch}</code> · {b['created_at'][:10]}\n"
                 f"{b['ready']} available · {b['sold']} sold · {b['withdrawn']} removed\n")
        if b["ready"]:
            rows.append([button(f"Remove {b['ready']} unused · …{batch[-6:]}", f"confirm:{key}:{batch}")])
    return text, kb(*rows, arrows, [button("‹ Product", "view:"+key)])


async def read_upload(m):
    if not m.document:
        return m.text or ""
    doc = m.document
    if not (doc.file_name or "").lower().endswith(".txt") or not 0 < (doc.file_size or 0) <= stock.MAX_BYTES:
        raise stock.StockError("Upload a UTF-8 .txt file up to 512 KB.")
    stream = io.BytesIO()
    try:
        await m.bot.download(doc, destination=stream)
        return stream.getvalue().decode("utf-8-sig")
    except Exception:
        raise stock.StockError("Could not read the TXT file. Use UTF-8 encoding.") from None


def make_router(db, is_admin, show, ask, retry_prompt, answer_in):
    router = Router(name="own-inventory")

    async def product(key):
        if not stock.KEY.fullmatch(key):
            raise stock.StockError("Invalid product.")
        rows = await stock.listings(db, key, admin=True)
        if not rows:
            raise stock.StockError("Product not found.")
        return rows[0]

    @router.message(Command("stock"))
    async def start(m, state):
        if not is_admin(m.from_user.id) or m.chat.type != "private":
            return
        await state.clear()
        try:
            await show(m, *home(await stock.listings(db, admin=True)))
        except stock.StockError as exc:
            await m.answer(escape(str(exc)))
        except Exception:
            await m.answer("Inventory temporarily unavailable. Please retry /stock.")

    @router.callback_query(F.data.startswith("inv:"))
    async def action(cb, state):
        if not is_admin(cb.from_user.id) or not cb.message or cb.message.chat.type != "private":
            return await cb.answer("Private admin access only.", show_alert=True)
        await cb.answer()
        await state.clear()
        cmd, key, arg = (cb.data.split(":")[1:]+["", ""])[:3]
        try:
            if cmd == "list":
                return await show(cb, *home(await stock.listings(db, admin=True), int(key or 0)))
            if cmd == "create":
                return await ask(cb, state, Input.waiting, editor(None), "inv:list:0", action=cmd)
            p = await product(key)
            if cmd in ("edit", "import"):
                text = editor(p) if cmd == "edit" else (
                    f"<b>Add stock · {escape(p['name'])}</b>\n"
                    "Paste one item per line or send a UTF-8 .txt file. For multiline items, put "
                    "<code>---</code> on a separate line between items.\n\n"
                    "Up to 500 items · 512 KB · 2,000 characters each. Duplicates are skipped."
                    "\nPublished products go on sale immediately.")
                return await ask(cb, state, Input.waiting, text, "inv:view:"+key,
                                 action=cmd, key=key, revision=p["revision"])
            if cmd == "batches":
                entries = await stock.rpc(db, "batches", p_key=key)
                return await show(cb, *batches(p, entries, int(arg)))
            if cmd == "confirm":
                return await show(cb, f"<b>Remove unused stock from {escape(p['name'])}?</b>\n"
                                  f"Batch <code>{escape(arg)}</code>\nSold items stay in order history. "
                                  "Removed entries cannot be imported again.",
                                  kb([button("Remove permanently", f"withdraw:{key}:{arg}", "danger")],
                                     [button("Cancel", f"batches:{key}:0")]))
            notice = ""
            if cmd != "view":
                result = await stock.manage(db, f"bot:{cb.from_user.id}", cmd, key, {"batch": arg})
                notice = stock.result_text(cmd, result)
                p = await product(key)
            return await show(cb, *detail(p, notice))
        except stock.StockError as exc:
            msg = str(exc)
        except Exception:
            msg = "Could not refresh inventory. Check /stock before retrying."
        await show(cb, escape(msg), kb([button("‹ My products", "list:0")], [btn("Admin", "adm")]))

    @router.message(Input.waiting, F.document | ~F.text.startswith("/"))
    async def receive(m, state):
        if not is_admin(m.from_user.id) or m.chat.type != "private":
            return
        d = await state.get_data()
        command = d["action"]
        try:
            form = ({"items": await read_upload(m)} if command == "import"
                    else stock.parse_form(m.text or "", d.get("revision")))
            result = await stock.manage(db, f"bot:{m.from_user.id}", command, d.get("key"), form)
        except stock.StockError as exc:
            return await retry_prompt(m, state, escape(str(exc)))
        notice = stock.result_text(command, result)
        try:
            view = detail(await product(result["key"]), notice)
        except Exception:
            view = (escape(notice)+"\nOpen /stock to refresh.", kb([button("My products", "list:0")]))
        await answer_in(m, state, *view)

    return router


async def dispatch(event, bot, db, notify, broadcast, *, get_suppliers=None):
    key, kind = event["key"], event["kind"]
    public_alert = kind not in ("low", "out") and get_suppliers is not None
    private = await stock.catalog(db, None if public_alert else key)
    p = private.get(key)
    if not p:
        return
    count = p["stock"]
    if kind in ("low", "out"):
        if (kind == "out") != (count == 0):
            return
        label = "Sold out" if not count else "Low stock"
        return await notify(bot, f"<b>{label} · {escape(p['name'])}</b>\n{count} left · <code>{key}</code>\n"
                            "Open /stock to replenish.")
    if not count:
        return
    added = min(count, event["added"])
    if public_alert:
        try:
            suppliers = await get_suppliers()
        except Exception:
            # A cold cache plus an unavailable API cannot establish a first launch.
            log.warning("Supplier catalog unavailable for inventory alert")
            suppliers = {}
            if kind == "new":
                kind = "stock"
        catalog = stock.merge(suppliers, private)
        listing = next((item for item in catalog.values() if key in item.get("_aliases", ())), None)
        if listing:
            if kind == "price" and stock.source(listing)["key"] != key:
                return  # A later batch's price isn't the current selling price.
            p = listing
            count = listing["stock"]
            if kind in ("new", "restock"):
                kind = "restock" if count == added else "stock"
        elif kind == "new" and any(stock.match_name(row["name"]) == stock.match_name(p["name"])
                                   for row in suppliers.values()):
            # Ambiguous supplier names are kept separate, without a new-product claim.
            kind = "stock"
    if kind == "price":
        old, new = Decimal(str(event["old_price"])), p["price"]
        if C.ALERT_PRICE and old > new:
            await broadcast(bot, "alert_price", p, old=rs(old), new=rs(new), drop=int(100*(old-new)/old))
        return
    if feed._on("stock_add") and added >= max(1, int(feed.CFG.get("min_add", 1))):
        feed.post(feed.t_stock_one(p, added), await feed.buy_button(p))
    if kind == "new":
        if C.ALERT_NEW:
            await broadcast(bot, "alert_new", p)
    elif kind == "restock" and C.ALERT_RESTOCK:
        await broadcast(bot, "alert_restock", p)
    elif C.ALERT_STOCK and added >= max(1, int(C.ALERT_STOCK_MIN)):
        await broadcast(bot, "alert_stock", p, added=f"{added:,}", total=f"{count:,}")


async def watch(bot, db, notify, broadcast, price_cooldown, min_drop, *, get_suppliers=None):
    while True:
        wait = 10
        try:
            event = await stock.rpc(db, "next_alert", p_min=max(1, int(C.ALERT_STOCK_MIN)),
                                    p_cooldown=max(0, int(C.ALERT_STOCK_COOLDOWN * 60)),
                                    p_price_cooldown=price_cooldown, p_drop=min_drop)
            if event:
                await dispatch(event, bot, db, notify, broadcast, get_suppliers=get_suppliers)
                await stock.rpc(db, "ack", p_lease=event["lease"])
                wait = 1
        except Exception as exc:
            wait = 60
            if not stock.missing(exc):
                log.warning("Inventory alert worker will retry (%s)", type(exc).__name__)
        await asyncio.sleep(wait)
