"""Web admin panel (aiohttp, server-rendered, no extra dependencies).

Enabled only when ADMIN_WEB_PASSWORD is set. Mounted at ADMIN_WEB_PATH (default /admin).
Security: signed HttpOnly SameSite=Strict session cookie, per-session CSRF token on every POST, login rate limit,
everything HTML-escaped. All changes are written to the audit log.
"""
import asyncio
import csv
import hashlib
import hmac
import html
import io
import json
import logging
import random
import re
import time
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from decimal import ROUND_DOWN, Decimal
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlencode

import httpx
from aiohttp import web

import config as C
import admin_deposits as D
import broadcasts
from product_alerts import ProductAlerts
import stock
import source_sale
import feed
import theme
from theme import category_of, raw_category, simpleicons_slug
import supplier_pricing as pricing
import screens as S
from db import DBError, SEGMENT_LABELS
from fmt import credit_usdt, RATE, both, inr_only, money, rs, usdt

log = logging.getLogger("webadmin")
SIX = Decimal("0.000001")
PAGE = 25
_FAILS: dict[str, list] = {}
REASONS = {
    "add": ["Refund", "Order failed / not delivered", "Deposit not credited (UPI / crypto)", "Replacement for faulty product", "Bonus / reward",
            "Giveaway / contest prize", "Referral reward", "Compensation for delay", "Correction of an earlier mistake", "Other (write a note)"],
    "deduct": ["Wrong credit correction", "Duplicate credit", "Payment reversed / chargeback", "Fraud or abuse", "Order adjustment", "Payout / withdrawal", "Other (write a note)"],
}


def e(x) -> str:
    return html.escape(str(x if x is not None else ""))


# ───────────────────────── auth ─────────────────────────
def _secret() -> bytes:
    return hashlib.sha256(f"{C.BOT_TOKEN}|{C.ADMIN_WEB_PASSWORD}|webadmin".encode()).digest()


def make_token(ttl=7 * 86400) -> str:
    exp = str(int(time.time()) + ttl)
    return f"{exp}.{hmac.new(_secret(), exp.encode(), hashlib.sha256).hexdigest()}"


def valid_token(tok: str | None) -> bool:
    try:
        exp, sig = (tok or "").split(".", 1)
        good = hmac.new(_secret(), exp.encode(), hashlib.sha256).hexdigest()
        return hmac.compare_digest(sig, good) and int(exp) > time.time()
    except Exception:
        return False


def csrf_for(tok: str) -> str:
    return hmac.new(_secret(), f"csrf|{tok}".encode(), hashlib.sha256).hexdigest()[:32]


def _ip(request) -> str:
    return (request.headers.get("X-Forwarded-For", "").split(",")[0].strip() or request.remote or "?")


# ───────────────────────── layout ─────────────────────────
ASSETS = Path(__file__).parent / "web" / "assets"
UI = Path(__file__).parent / "admin_ui"
try:
    BRAND_ICONS = frozenset(re.findall(r'id="([a-z0-9]+)"', (ASSETS / "brands.svg").read_text(encoding="utf-8")))
except OSError:
    BRAND_ICONS = frozenset()


def ui_files(prefix):
    return (f'<link rel="icon" href="{prefix}/ui/mark.svg">'
            f'<link rel="stylesheet" href="{prefix}/ui/admin.css?v=minimal3">'
            f'<script src="{prefix}/ui/admin.js?v=minimal3" defer></script>')


THEME_JS = """<script>(function(){try{var t=localStorage.getItem('adm-theme');if(!t)t=matchMedia('(prefers-color-scheme:dark)').matches?'dark':'light';document.documentElement.setAttribute('data-theme',t)}catch(e){}})();</script>"""
_IC = {
    "calendar": '<rect x="3" y="5" width="18" height="16" rx="3"/><path d="M7 3v4m10-4v4M3 10h18"/>',
    "rupee": '<path d="M6 4h12M6 9h12M8 4h2a5 5 0 0 1 0 10H7l8 7"/>',
    "plus": '<path d="M5 12h14M12 5v14"/>',
    "right": '<path d="m9 6 6 6-6 6"/>',
    "rise": '<path d="M5 19 19 5M6 5h13v13"/>',
    "box": '<path d="M3 7l9-5 9 5v10l-9 5-9-5ZM3 7l9 5 9-5m-9 5v10M7.5 4.5l9 5"/>',
    "code": '<path d="m7 7-5 5 5 5m10-10 5 5-5 5M14 4l-4 16"/>',
    "eye": '<path d="M2 12Q12 -3 22 12Q12 27 2 12Z"/><circle cx="12" cy="12" r="3"/>',
    "lock": '<rect x="5" y="10" width="14" height="11" rx="2"/><path d="M8 10V7a4 4 0 0 1 8 0v3m-4 4v3"/>',
    "download": '<path d="M12 3v12m-5-5 5 5 5-5M4 16v4h16v-4"/>',
    "down": '<path d="m6 9 6 6 6-6"/>',
    "arrow": '<path d="M5 12h14m-6-6 6 6-6 6"/>',
    "sun": '<circle cx="12" cy="12" r="4"/><path d="M12 2v2m0 16v2M2 12h2m16 0h2M5 5l1.5 1.5m11 11L19 19M19 5l-1.5 1.5m-11 11L5 19"/>',
    "close": '<path d="m6 6 12 12M6 18 18 6"/>',
    "dash": '<rect x="3" y="3" width="7" height="9" rx="1.5"/><rect x="14" y="3" width="7" height="5" rx="1.5"/><rect x="14" y="12" width="7" height="9" rx="1.5"/><rect x="3" y="16" width="7" height="5" rx="1.5"/>',
    "users": '<path d="M16 21v-2a4 4 0 0 0-4-4H6a4 4 0 0 0-4 4v2"/><circle cx="9" cy="7" r="4"/><path d="M22 21v-2a4 4 0 0 0-3-3.87M16 3.13a4 4 0 0 1 0 7.75"/>',
    "orders": '<path d="M6 2 3 6v14a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2V6l-3-4z"/><path d="M3 6h18"/><path d="M16 10a4 4 0 0 1-8 0"/>',
    "deposits": '<path d="M20 12V8H6a2 2 0 0 1 0-4h12v4"/><path d="M4 6v12a2 2 0 0 0 2 2h14v-4"/><path d="M18 12a2 2 0 0 0 0 4h4v-4z"/>',
    "pricing": '<path d="M20.59 13.41 13.42 20.58a2 2 0 0 1-2.83 0L2 12V2h10l8.59 8.59a2 2 0 0 1 0 2.82z"/><circle cx="7" cy="7" r="1.5"/>',
    "promos": '<path d="M19 5 5 19"/><circle cx="6.5" cy="6.5" r="2.5"/><circle cx="17.5" cy="17.5" r="2.5"/>',
    "screens": '<rect x="3" y="3" width="18" height="18" rx="2"/><path d="M3 9h18M9 21V9"/>',
    "settings": '<path d="M4 21v-7M4 10V3M12 21v-9M12 8V3M20 21v-5M20 12V3M1 14h6M9 8h6M17 16h6"/>',
    "broadcast": '<path d="m22 2-7 20-4-9-9-4z"/><path d="M22 2 11 13"/>',
    "audit": '<path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><path d="M14 2v6h6M8 13h8M8 17h8"/>',
    "logout": '<path d="M9 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h4M16 17l5-5-5-5M21 12H9"/>',
    "menu": '<path d="M4 6h16M4 12h16M4 18h16"/>',
    "moon": '<path d="M21 12.8A9 9 0 1 1 11.2 3a7 7 0 0 0 9.8 9.8z"/>',
    "search": '<circle cx="11" cy="11" r="7"/><path d="m21 21-4.3-4.3"/>',
    "alert": '<path d="M10.3 3.9 1.8 18a2 2 0 0 0 1.7 3h17a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0z"/><path d="M12 9v4M12 17h.01"/>',
    "inbox": '<path d="M22 12h-6l-2 3h-4l-2-3H2"/><path d="M5.5 5.1 2 12v6a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2v-6l-3.5-6.9A2 2 0 0 0 16.7 4H7.3a2 2 0 0 0-1.8 1.1z"/>',
    "trend": '<path d="m22 7-8.5 8.5-5-5L2 17"/><path d="M16 7h6v6"/>',
    "cart": '<circle cx="9" cy="21" r="1"/><circle cx="20" cy="21" r="1"/><path d="M1 1h4l2.7 13.4a2 2 0 0 0 2 1.6h9.7a2 2 0 0 0 2-1.6L23 6H6"/>',
    "coins": '<circle cx="8" cy="8" r="6"/><path d="M18.1 10.4A6 6 0 1 1 10.4 18"/><path d="M7 6h1v4"/>',
    "check": '<path d="M20 6 9 17l-5-5"/>',
}


def ic(name: str, cls: str = "") -> str:
    return f'<svg class="i {cls}" viewBox="0 0 24 24" aria-hidden="true">{_IC[name]}</svg>'


NAV = [
    ("", "Dashboard", "dash"), ("orders", "Orders", "orders"),
    ("users", "Users", "users"), ("deposits", "Deposits", "deposits"),
    ("|", "Catalog", ""), ("inventory", "My products", "box"),
    ("pricing", "Pricing", "pricing"), ("source", "Source code", "code"),
    ("|", "Engagement", ""), ("promos", "Promo codes", "promos"),
    ("broadcast", "Broadcast", "broadcast"), ("screens", "Bot screens", "screens"),
    ("|", "System", ""), ("audit", "Audit log", "audit"), ("settings", "Settings", "settings"),
]


def initials(name) -> str:
    s = "".join(w[0] for w in str(name or "?").replace("@", " ").split()[:2]).upper()
    return e(s or "?")


def avatar_bg(seed) -> str:
    hues = [222, 262, 190, 150, 24, 340, 40, 205]
    h = hues[int(hashlib.md5(str(seed).encode()).hexdigest(), 16) % len(hues)]
    return f"background:hsl({h} 55% 46%)"


def page(title: str, body: str, active: str = "", csrf: str = "", flash: str = "", bad: bool = False, prefix: str = "") -> str:
    nav = '<div class="sec">Workspace</div>'
    for key, label, icon in NAV:
        if key == "|":
            nav += f'<div class="sec">{e(label)}</div>'
        else:
            current = ' aria-current="page"' if key == active else ""
            nav += f'<a{current} class="{"on" if key == active else ""}" href="{prefix}/{key}">{ic(icon)}<span>{e(label)}</span></a>'
    fl = f'<div class="flash {"bad" if bad else "ok"}" role="status">{e(flash)}</div>' if flash else ""
    bn = e(C.BOT_NAME)
    dock = "".join(f'<a href="{prefix}/{k}" class="{"active" if k == active else ""}">{ic(icon)}{label}</a>'
                   for k,label,icon in NAV[:4])
    status = ('<span class="shop-state paused">Maintenance</span>' if C.MAINTENANCE
              else '<span class="shop-state">Store open</span>')
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex,nofollow"><title>{e(title)} · {bn}</title>{THEME_JS}{ui_files(prefix)}</head><body>
<div class="app"><aside class="side" id="sidebar">
<a class="brand" href="{prefix}/"><img src="{prefix}/ui/mark.svg" width="38" height="38" alt=""><div><b>{bn}</b>{status}</div></a>
<button type="button" class="ib" id="close-menu" aria-label="Close menu">{ic("close")}</button>
<nav class="nav" aria-label="Admin navigation">{nav}</nav>
<div class="side-foot"><div class="avatar">A</div><div class="who">Administrator<small>Store workspace</small></div>
<form method="post" action="{prefix}/logout">{hidden(csrf)}<button class="ib" title="Log out" aria-label="Log out">{ic("logout")}</button></form></div></aside>
<div class="stage"><header class="top">
<button class="ib" id="menu" aria-label="Menu" aria-controls="sidebar" aria-expanded="false">{ic("menu")}</button>
<button class="quick ib" id="find" aria-label="Quick search">{ic("search")}<span>Search orders, customers, products</span><kbd>Ctrl K</kbd></button>
<div class="top-space"></div>
<button class="ib" id="theme" aria-label="Toggle dark mode">{ic("moon","night")}{ic("sun","day")}</button>
<details class="actions"><summary class="btn" aria-label="Quick actions">{ic("plus")}<span>Quick actions</span></summary>
<div><a href="{prefix}/inventory?key=new">{ic("box")}Add product</a>
<a href="{prefix}/promos">{ic("promos")}Create promo code</a>
<a href="{prefix}/broadcast">{ic("broadcast")}New broadcast</a>
<a href="{prefix}/orders?status=review">{ic("alert")}Review orders</a>
<a href="{prefix}/inventory?stock=low">{ic("box")}Restock products</a></div></details></header>
<main class="main">{fl}{body}</main></div></div>
<nav class="dock" aria-label="Shortcuts">{dock}
<button type="button" id="all-pages" aria-controls="sidebar" aria-expanded="false">{ic("menu")}More</button></nav>
<dialog id="finder"><form method="dialog"><button class="ib" aria-label="Close">{ic("close")}</button></form>
<h2>Quick search</h2><form method="get" action="{prefix}/users">
<input type="search" name="q" placeholder="Name, ID, product, reference or UTR" aria-label="Search term" maxlength="100" required>
<button class="btn g" formaction="{prefix}/users">{ic("users")} Users</button>
<button class="btn g" formaction="{prefix}/orders">{ic("orders")} Orders</button>
<button class="btn g" name="view" value="payments" formaction="{prefix}/deposits">{ic("deposits")} Deposits</button>
<button class="btn g" formaction="{prefix}/inventory">{ic("box")} Products</button>
</form></dialog>
<dialog id="receipt"><form method="dialog"><button class="ib" aria-label="Close">{ic("close")}</button></form><div></div></dialog>
</body></html>"""


def head(title: str, sub: str = "", actions: str = "") -> str:
    s = f'<p class="sub">{sub}</p>' if sub else ""
    return f'<div class="ph"><div><h1>{title}</h1>{s}</div>{actions}</div>'


def table(head_: list[str], rows: list[list[str]], empty="Nothing here yet.", cls="") -> str:
    if not rows:
        return f'<div class="panel empty"><div class="ei">{ic("inbox")}</div><b>{e(empty)}</b></div>'
    th = "".join(f"<th>{e(h)}</th>" for h in head_)
    tr = "".join("<tr>" + "".join(f'<td data-label="{e(label)}">{c}</td>'
                                  for label, c in zip(head_, row, strict=True)) + "</tr>" for row in rows)
    return f'<div class="tw records {cls}"><table><thead><tr>{th}</tr></thead><tbody>{tr}</tbody></table></div>'


def when(ts) -> str:
    return e(str(ts or "")[:16].replace("T", " ")) or "—"


def status_pill(s: str) -> str:
    cls = {"completed": "ok", "finished": "ok", "pending": "warn", "waiting": "warn", "review": "bad", "failed": "bad", "expired": "bad", "cancelled": "bad"}.get(s, "")
    return f'<span class="pill {cls}">{e(s)}</span>'


def hidden(csrf: str, **kw) -> str:
    return f'<input type="hidden" name="csrf" value="{csrf}">' + "".join(f'<input type="hidden" name="{e(k)}" value="{e(v)}">' for k, v in kw.items())


def pager(base: str, pg: int, more: bool, extra: str = "") -> str:
    prev = f'<a class="btn g s" href="{base}?page={pg-1}{extra}">‹ Previous</a>' if pg > 0 else ""
    nxt = f'<a class="btn g s" href="{base}?page={pg+1}{extra}">Next ›</a>' if more else ""
    return f'<div class="pg">{prev}<span>Page {pg+1}</span>{nxt}</div>' if (prev or nxt) else ""


def person(name, sub="", seed=None) -> str:
    return (f'<div class="person"><span class="av" style="{avatar_bg(seed if seed is not None else name)}">{initials(name)}</span>'
            f'<div><b>{e(name)}</b>{f"<small>{sub}</small>" if sub else ""}</div></div>')


# ───────────────────────── page renderers (pure: take x = ctx, return html) ─────────────────────────
def metric(label, key, period, previous):
    value = sum(row[key] for row in period)
    prior = sum(row[key] for row in previous)
    is_price = key in ("revenue", "profit")

    def fmt(n):
        return inr_only(n) if is_price else f"{n:,}"

    equivalent = ""
    if key == "revenue":
        whole, fraction = money(value).split(".")
        equivalent = f'<span class="equivalent">{int(whole):,}.{fraction} USDT</span>'
    pressed = "true" if key == "revenue" else "false"
    result = (f'<button type="button" class="metric" data-measure="{key}" aria-pressed="{pressed}" '
              f'aria-controls="growth-chart"><span class="metric-label">{label}</span>'
              f'<span class="amount"><strong>{fmt(value)}</strong>{equivalent}</span>')
    if not previous:
        return result + "</button>"
    delta = value - prior
    if prior > 0:
        change = f'{abs(delta) * 100 / prior:.1f}%'
    elif not delta:
        change = "0%"
    else:
        # With a zero/negative baseline the absolute difference is more useful.
        change = fmt(abs(delta))
    direction = "up" if delta > 0 else "down" if delta < 0 else "flat"
    arrow = ic("rise") if delta else ""
    return (result + f'<span class="comparison"><span class="delta {direction}" '
            f'title="Previous period · {fmt(prior)}" aria-label="{direction} {change}">{arrow}{change}</span>'
            f'<small>vs {fmt(prior)}</small></span></button>')


def report_csv(series):
    # Only server-generated dates and numbers. No customer or fulfillment details.
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["Date (UTC)", "Revenue (USDT)", "Profit (USDT)", "Revenue (INR)",
                     "Profit (INR)", "Completed orders", "New users"])
    for row in series:
        writer.writerow([row["day"], row["revenue"], row["profit"],
                         f'{row["revenue"] * RATE["inr"]:.2f}', f'{row["profit"] * RATE["inr"]:.2f}',
                         row["orders"], row["users"]])
    return output.getvalue().encode("utf-8-sig")


def trend_chart(series, previous=()):
    if not series:
        return ""
    hourly = "T" in series[0]["day"]
    monthly = len(series) > 90
    if monthly:
        months = {}
        for day in series:
            key = day["day"][:7]
            row = months.setdefault(key, dict(day=key+"-01", revenue=0, profit=0, orders=0, users=0))
            for field in ("revenue", "profit", "orders", "users"):
                row[field] += day[field]
        series = list(months.values())
    def point(day):
        return [day["day"], float(day["revenue"] * RATE["inr"]), float(day["profit"] * RATE["inr"]),
                day["orders"], day["users"]]
    points = [point(day) for day in series]
    comparison = [point(day) for day in previous]
    interval = "Hourly" if hourly else "Monthly" if monthly else "Daily"
    prior = "Yesterday" if hourly else "Previous period"
    return f"""<section class="chart-box" id="growth-chart">
    <div class="section-title">
      <h2 id="growth-heading" aria-live="polite">Revenue</h2>
      <div class="plot-mode" role="group" aria-label="Chart totals">
        <button type="button" aria-pressed="true" data-mode="daily">{interval}</button>
        <button type="button" aria-pressed="false" data-mode="running">Cumulative</button>
      </div>
    </div>
    <div class="plot" data-interval="{interval}" data-points="{e(json.dumps(points))}" data-previous="{e(json.dumps(comparison))}"
      role="slider" tabindex="0" aria-labelledby="growth-heading" aria-valuemin="1" aria-valuemax="{len(series)}"
      aria-valuenow="{len(series)}" aria-describedby="growth-hint">
      <svg aria-hidden="true"></svg><div class="plot-tip" hidden></div>
    </div>
    <div class="growth-key">
      <label{'' if comparison else ' hidden'}><input type="checkbox" id="compare" checked>{prior}</label>
      <small id="growth-hint">Today is in progress · UTC</small>
    </div>
    </section>"""


def product_icon(name, prefix):
    slug = simpleicons_slug({"name": name})
    if slug in BRAND_ICONS:
        return (f'<span class="app-icon app-{slug}"><svg aria-hidden="true">'
                f'<use href="{prefix}/ui/brands.svg#{slug}"/></svg></span>')
    return f'<span class="app-icon">{initials(name)}</span>'


def ranking(x, products, rank, days):
    choices = [("sales", "Revenue"), ("units", "Units sold")]
    if days:
        choices.append(("all", "All time"))
    options = "".join(f'<option value="{key}"{" selected" if key == rank else ""}>{label}</option>'
                      for key, label in choices)
    rows = ""
    for p in products:
        name = e(p["name"])
        rows += (f'<li>{product_icon(p["name"], x.p)}<div><b title="{name}">{name}</b>'
                 f'<small>{p["qty"]:,} sold</small></div><strong>{inr_only(p["revenue"])}</strong></li>')
    return (f'<section class="ranking"><div class="section-title"><h2>Top products</h2>'
            f'<form method="get" action="#products"><input type="hidden" name="days" value="{days}">'
            f'<select name="rank" aria-label="Rank products by" onchange="this.form.submit()">{options}</select></form></div>'
            + (f'<ol>{rows}</ol>' if rows else '<p class="empty">No product sales in this period.</p>') + '</section>')


def order_feed(x, orders):
    rows = []
    for o in orders:
        oid, name = o["order_id"], o["product_name"] or "Unknown product"
        due = o["charged"] if o["charged"] is not None else o["held"]
        rows.append([f'<a href="{x.p}/orders?{e(urlencode({"q": oid}))}">{e(oid)}</a>',
                     f'<div class="recent-item">{product_icon(name, x.p)}<div class="order-name" title="{e(name)}">{e(name)}</div></div>',
                     inr_only(due or 0), status_pill(o["status"])])
    return (f'<section class="order-feed"><div class="section-title"><h2>Recent orders</h2>'
            f'<a href="{x.p}/orders">View all {ic("arrow")}</a></div>'
            + table(["Order ID", "Product", "Amount", "Status"], rows, "No orders yet", "mini-table") + "</section>")


async def inventory_alerts(db):
    try:
        products = await stock.listings(db, admin=True)
    except (DBError, stock.StockError, httpx.HTTPError):
        log.warning("Could not load inventory alerts")
        return None
    return [p for p in products if p["active"] and p["available"] <= p["low_at"]]


def attention(x, review, alerts):
    sold = sum(p["available"] == 0 for p in alerts) if alerts is not None else None
    low = len(alerts) - sold if alerts is not None else None
    links = [
        ("to review", "orders?status=review", review),
        ("sold out", "inventory?stock=out", sold),
        ("low stock", "inventory?stock=low", low),
    ]
    rows = [f'<a href="{x.p}/{url}"><b>{count}</b> {label}</a>' for label, url, count in links if count]
    if alerts is None:
        rows.append(f'<a href="{x.p}/inventory">Stock unavailable</a>')
    if not rows:
        return ""
    return ('<nav class="attention" aria-label="Needs attention">' + ic("alert") + "".join(rows) + '</nav>')


def lifetime(st):
    profit = Decimal(str(st["revenue"])) - Decimal(str(st["cost"]))
    items = [("Revenue", inr_only(st["revenue"])), ("Profit", inr_only(profit)),
             ("Orders", f'{st["orders"]:,}'), ("Users", f'{st["users"]:,}'),
             ("Wallet balances", inr_only(st["balances"], up=False)), ("Deposits", inr_only(st["deposits"])),
             ("Per referral", credit_usdt(C.INVITE_REWARD))]
    return '<section class="panel lifetime"><h2>All-time overview</h2><dl>' + "".join(
        f'<div><dt>{label}</dt><dd>{value}</dd></div>' for label, value in items) + '</dl></section>'


def kpi(label: str, value, note: str) -> str:
    return (f'<div class="kpi"><div class="k">{e(label)}</div>'
            f'<div class="v">{e(value)}</div><div class="d">{note}</div></div>')


async def optional_deposits(request):
    """Keep the dashboard and user controls usable during report outages."""
    try:
        return await request
    except (DBError, httpx.HTTPError):
        log.warning("Could not load the admin deposit summary")
        return None


def day_picker(days, *, dashboard=False):
    choices = [(7, "Last 7 days"), (14, "Last 14 days"), (30, "Last 30 days")]
    if dashboard:
        choices = [(0, "All time"), (1, "Today")] + choices
    options = "".join(f'<option value="{n}"{" selected" if n == days else ""}>{label}</option>'
                      for n, label in choices)
    return (f'<label>{ic("calendar")}<select name="days" aria-label="Reporting period" '
            f'onchange="this.form.submit()">{options}</select></label>')


def reporting_days(request, *, dashboard=False):
    raw = request.query.get("days")
    if dashboard and raw in (None, "0", "all", "1", "today"):
        return 1 if raw in ("1", "today") else 0
    return {"7": 7, "30": 30}.get(raw, 14)


async def r_dashboard(x, days=0, rank="sales"):
    sales = (x.db.sales_report(2, product_days=1, hourly=True) if days == 1 else
             x.db.sales_report(days * 2, product_days=days))
    st, (series, products), recent, orders, alerts = await asyncio.gather(
        x.db.stats(), sales,
        optional_deposits(D.recent(x.db)), x.db.list_orders_admin(limit=5), inventory_alerts(x.db))
    split = 24 if days == 1 else days
    previous, period = series[:split], series[split:]
    if days == 1:
        previous = previous[:len(period)]  # Compare the same UTC hours on both days.
    if rank == "all" and days:
        top = await x.db.top_products(5)
    else:
        if rank == "all":
            rank = "sales"
        key = "qty" if rank == "units" else "revenue"
        top = sorted(products, key=lambda p: p[key], reverse=True)[:5]
    totals = period if days else [dict(revenue=st["revenue"], orders=st["orders"], users=st["users"],
                                      profit=Decimal(str(st["revenue"])) - Decimal(str(st["cost"])))]
    metrics = "".join(metric(label, key, totals, previous) for label, key in (
        ("Revenue" if days else "All-time revenue", "revenue"), ("Profit", "profit"),
        ("Orders", "orders"), ("New users" if days else "Total users", "users")))
    tools = (f'<div class="dash-tools"><form method="get" action="{x.p}/"><input type="hidden" name="rank" value="{rank}">'
             f'{day_picker(days, dashboard=True)}</form>'
             f'<a class="btn g" href="?days={days}&amp;export=csv" aria-label="Export CSV" title="Export CSV">{ic("download")}<span>Export CSV</span></a></div>')
    start, end = (datetime.fromisoformat(d["day"]) for d in (period[0], period[-1]))
    subtitle = f'{start:%d %b %Y} – {end:%d %b %Y} UTC'
    if days:
        subtitle = ("Today · UTC · vs yesterday" if days == 1 else
                    f'{start:%d %b} – {end:%d %b %Y} UTC · vs previous {days} days')
    latest = (f'<div class="dep-caption"><h2>Latest wallet credits</h2><a href="{x.p}/deposits">View deposits {ic("arrow")}</a></div>'
              + deposit_table(x, recent))
    views = [
        ("recent", "Orders", order_feed(x, orders)),
        ("products", "Products", ranking(x, top, rank, days)),
        ("credits", "Deposits", latest),
        ("totals", "All time", lifetime(st)),
    ]
    links = "".join(f'<a href="#{key}" aria-controls="{key}">{label}</a>' for key, label, _ in views)
    panels = "".join(f'<div class="report-view" id="{key}">{body}</div>' for key, _, body in views)
    return (head("Dashboard", subtitle, tools)
            + '<section class="dashboard-card performance" aria-label="Store performance">'
            + f'<div class="metrics" role="group" aria-label="Growth metric">{metrics}</div>'
            + trend_chart(period, previous) + attention(x, int(st["review"]), alerts)
            + '</section><section class="dashboard-card reports">'
            + f'<nav aria-label="Store reports">{links}</nav>{panels}</section>')


def user_overview(total, counts):
    # Count all accounts, independently of search filters and table pagination.
    summary = f'<div><div class="metric-label">Total users</div><strong>{total:,}</strong></div>'
    if not counts or sum(counts.values()) > total:
        return (f'<div class="user-overview"><section class="user-summary">{summary}</section>'
                '<section class="mu">User growth data is temporarily unavailable.</section></div>')
    new_users = sum(counts.values())
    running = total - new_users
    points = []
    for day, count in counts.items():
        running += count
        points.append([day, count, running])
    return f"""<div class="user-overview">
    <section class="user-summary">{summary}
    <div><span>New in {len(counts)} days</span><b>{new_users:,}</b></div>
    <div><span>Joined today</span><b>{points[-1][1]:,}</b></div></section>
    <section class="chart-box"><div class="section-title"><h2>User growth</h2>
    <div class="plot-mode"><button aria-pressed="true" data-mode="new">Daily</button>
    <button aria-pressed="false" data-mode="total">Total</button></div></div>
    <div class="plot" data-points="{e(json.dumps(points))}" role="slider" tabindex="0"
      aria-label="Daily user growth, UTC. Use the arrow keys to explore." aria-valuemin="1" aria-valuemax="{len(points)}">
    <svg aria-hidden="true"></svg><div class="plot-tip" hidden></div></div></section></div>"""


async def user_analytics(db, days):
    async def signups():
        try:
            return await db.user_signups(days)
        except (DBError, httpx.HTTPError):
            log.warning("User signup history unavailable")
            return None

    try:
        counts, stats = await asyncio.gather(signups(), db.stats())
        return user_overview(int(stats["users"]), counts)
    except (DBError, httpx.HTTPError):
        log.warning("User growth data unavailable")
        return '<p class="mu">User analytics are temporarily unavailable.</p>'


async def r_users(x, q="", pg=0, banned="", days=14):
    flt = {"1": True, "0": False}.get(banned)
    rows_, analytics = await asyncio.gather(
        x.db.search_users(q, PAGE + 1, pg * PAGE, flt), user_analytics(x.db, days))
    period = (f'<div class="dash-tools"><form method="get"><input type="hidden" name="q" value="{e(q)}">'
              f'<input type="hidden" name="banned" value="{e(banned)}">{day_picker(days)}</form></div>')
    more = len(rows_) > PAGE
    rows = [[f'<a href="{x.p}/users/{u["tg_id"]}">{person(u["first_name"] or u["tg_id"], ("@" + e(u["username"])) if u["username"] else "no username", u["tg_id"])}</a>',
             f'<code>{u["tg_id"]}</code>', both(u["balance"], up=False), rs(u["total_spent"]),
             '<span class="pill bad">Banned</span>' if u["is_banned"] else '<span class="pill ok">Active</span>', when(u["created_at"])]
            for u in rows_[:PAGE]]
    form = (f'<form class="toolbar" method="get"><div class="search">{ic("search")}<input name="q" value="{e(q)}" placeholder="Search by ID, @username or name"></div>'
            f'<input type="hidden" name="days" value="{days}"><select name="banned" aria-label="Account status"><option value="">All users</option><option value="1"{" selected" if banned=="1" else ""}>Banned</option>'
            f'<option value="0"{" selected" if banned=="0" else ""}>Active</option></select><button class="btn">Search</button>'
            + (f'<a href="{x.p}/users?days={days}">Reset</a>' if q or banned else "") + '</form>')
    return (head("Users", "All accounts · Daily signups in UTC", period) + analytics + form + table(["User", "Telegram ID", "Balance", "Total spent", "Status", "Joined"], rows, "No users found", "users-list")
            + pager(f"{x.p}/users", pg, more, "&amp;" + e(urlencode({"q": q, "banned": banned, "days": days}))))


async def r_user(x, uid: int):
    u = await x.db.get_user(uid)
    if not u:
        return head("User not found", f'<a href="{x.p}/users">‹ Back to users</a>')
    orders = await x.db.list_orders(uid, 10, 0)
    refs = await x.db._req("POST", "/rpc/invite_stats", body={"p_owner": uid})
    orows = [[f'<a href="{x.p}/orders?q={e(o["order_id"])}"><code>{e(o["order_id"])}</code></a>', e(o["product_name"]), o["quantity"], status_pill(o["status"]),
              rs(o["charged"] if o["charged"] is not None else (o["held"] or 0)), when(o["created_at"])] for o in orders]
    ban = (f'<form method="post" action="{x.p}/users/{uid}/ban" style="margin:0" onsubmit="return confirm(\'{"Unban" if u["is_banned"] else "Ban"} this user?\')">{hidden(x.csrf, ban="0" if u["is_banned"] else "1")}'
           f'<button class="btn {"g" if u["is_banned"] else "r"}">{"Unban user" if u["is_banned"] else "Ban user"}</button></form>')
    def _opts(op):
        return f'<optgroup label="{"Add funds" if op == "add" else "Deduct funds"}" data-op="{op}">' + "".join(f'<option value="{op}:{e(r)}">{e(r)}</option>' for r in REASONS[op]) + "</optgroup>"
    bal = (f'<div class="panel"><div class="ph-in"><div><h2>Adjust wallet</h2><p>Pick a reason. It is saved in the audit log and can be shown to the user.</p></div></div>'
           f'<form method="post" action="{x.p}/users/{uid}/balance" class="row" style="margin:0">{hidden(x.csrf)}'
           f'<select name="op" id="op"><option value="add">Add funds</option><option value="deduct">Deduct funds</option></select>'
           f'<input name="amount" type="number" step="0.01" min="0.01" placeholder="Amount" required style="width:130px">'
           f'<select name="unit"><option value="inr">₹ INR</option><option value="usd">$ USD</option></select>'
           f'<select name="reason" id="reason" style="min-width:250px">{_opts("add")}{_opts("deduct")}</select>'
           f'<input name="note" maxlength="120" placeholder="Note (optional, required for Other)" style="flex:1;min-width:220px">'
           f'<div style="flex-basis:100%;height:0"></div>'
           f'<label class="mu"><input type="checkbox" name="notify" checked>Notify user in Telegram</label>'
           f'<label class="mu"><input type="checkbox" name="show_reason" checked>Show reason to user</label><button class="btn">Apply</button></form>'
           '<script>(function(){var op=document.getElementById("op"),r=document.getElementById("reason");function f(){[].forEach.call(r.querySelectorAll("optgroup"),function(g){var on=g.getAttribute("data-op")===op.value;g.disabled=!on;g.hidden=!on});var c=r.options[r.selectedIndex];if(!c||c.parentNode.disabled){var o=r.querySelector("optgroup:not([disabled]) option");if(o)r.value=o.value}}op.addEventListener("change",f);f()})();</script></div>')
    msg = (f'<div class="panel" style="margin-top:14px"><div class="ph-in"><div><h2>Message this user</h2><p>Sent by the bot, only to this person.</p></div></div>'
           f'<form method="post" action="{x.p}/broadcast">{hidden(x.csrf, target="user", user=uid, back=uid)}'
           f'<textarea name="text" placeholder="Write a message (Telegram HTML works)" required style="min-height:110px"></textarea>'
           f'<div class="row"><label class="mu"><input type="checkbox" name="pin" value="1">Pin it in their chat</label><button class="btn">Send message</button></div></form></div>')
    try:
        hist_rows = await x.db.list_audit_for(uid, 8)
    except Exception:
        hist_rows = []
    hrows = [[when(h["at"]), '<span class="pill ok nodot">Added</span>' if h["action"] == "balance_add" else '<span class="pill bad nodot">Deducted</span>', e(h["detail"]), f'<span class="mu">{e(h["actor"])}</span>'] for h in hist_rows]
    hist = f'<h2>Wallet adjustments</h2>{table(["When", "Type", "Amount and reason", "By"], hrows, "No manual adjustments yet")}'
    cards = (f'<div class="grid">{kpi("Wallet balance", inr_only(u["balance"], up=False), e(usdt(u["balance"])) + " available to spend")}'
             f'{kpi("Total spent", inr_only(u["total_spent"]), e(usdt(u["total_spent"])) + " lifetime purchases")}'
             f'{kpi("Verified invites", refs["verified"], "earned " + e(credit_usdt(refs["earned"])))}'
             f'{kpi("Joined", str(u["created_at"] or "")[:10] or "—", "last seen " + when(u["last_seen"]))}</div>')
    badge = '<span class="pill bad">Banned</span>' if u["is_banned"] else '<span class="pill ok">Active</span>'
    name = e(u["first_name"] or u["tg_id"])
    sub = (f'<a href="{x.p}/users">‹ Users</a> · ID <code>{u["tg_id"]}</code> · {("@" + e(u["username"])) if u["username"] else "no username"}'
           f'{" · referred by <code>" + str(u["referred_by"]) + "</code>" if u.get("referred_by") else ""}')
    credits = await optional_deposits(D.Report.load(x.db, {"uid": str(uid), "view": "payments", "status": "credited"}))
    activity = (f'<div class="dep-caption"><h2>Deposits · {credits.count} credits</h2>'
                f'<a class="btn g s" href="{deposit_url(x, view="payments", uid=uid)}">All transactions {ic("arrow")}</a></div>'
                f'<div class="dep-caption"><b>{dep_amount(credits.amount)}</b><span>{e(D.TZ)}</span></div>'
                + deposit_table(x, credits.rows[:5])) if credits is not None else deposit_table(x, None)
    return (head(f'<span class="av" style="{avatar_bg(uid)};width:44px;height:44px;font-size:16px">{initials(u["first_name"] or uid)}</span>{name} {badge}', sub, ban)
            + cards + activity + f'<div style="margin-top:14px">{bal}</div>{msg}{hist}<h2>Recent orders</h2>{table(["Order", "Product", "Qty", "Status", "Amount", "Date"], orows, "No orders yet")}')


def order_summary(x, order):
    uid = order["tg_id"]
    name = order["product_name"] or "Unknown product"
    amount = order["charged"]
    cost = order["cost_usdt"]
    total = amount if amount is not None else (order["held"] or 0)
    pnl = "—"
    if order["status"] == "completed" and amount is not None and cost is not None:
        pnl = both(Decimal(str(amount)) - Decimal(str(cost)))
    fields = [
        ("Product", f'{e(name)} × {order["quantity"]}'),
        ("Account", f'<a href="{x.p}/users/{uid}">{uid}</a>'),
        ("Status", status_pill(order["status"])),
        ("Charged" if amount is not None else "Reserved", both(total)),
        ("Cost", both(cost) if cost is not None else "—"), ("Profit", pnl),
        ("Created (UTC)", when(order["created_at"])),
        ("Completed (UTC)", when(order.get("completed_at"))),
    ]
    if order.get("error"):
        fields.append(("Error", e(order["error"][:300])))
    info = "".join(f'<dt>{key}</dt><dd>{value}</dd>' for key, value in fields)
    oid = e(order["order_id"])
    details = (f'<button type="button" class="btn g s receipt" aria-haspopup="dialog">Details</button>'
               f'<template><h2>Order details</h2><dl><dt>Order ID<button type="button" class="copy-ref">Copy</button></dt>'
               f'<dd>{oid}</dd>{info}</dl></template>')
    return [f'<div class="order-product">{product_icon(name, x.p)}<div><b title="{e(name)}">{e(name)}</b>'
            f'<small title="{oid}">{oid}</small></div></div>', f'<a href="{x.p}/users/{uid}">{uid}</a>',
            f'<b>{inr_only(total)}</b><small>{usdt(total)}</small>', status_pill(order["status"]),
            when(order["created_at"]), details]


async def r_orders(x, status="", q="", pg=0):
    rows_ = await x.db.list_orders_admin(status, q, PAGE + 1, pg * PAGE)
    more = len(rows_) > PAGE
    rows = [order_summary(x, order) for order in rows_[:PAGE]]
    opts = "".join(f'<option value="{s}"{" selected" if s==status else ""}>{s.title() if s else "All statuses"}</option>' for s in ["", "completed", "pending", "review", "failed"])
    form = (f'<form class="toolbar" method="get"><div class="search">{ic("search")}<input name="q" value="{e(q)}" placeholder="Order ID or user ID"></div>'
            f'<select name="status" aria-label="Order status">{opts}</select><button class="btn">Apply filter</button>'
            + (f'<a href="{x.p}/orders">Reset</a>' if q or status else "") + '</form>')
    note = (f'<div class="callout">{ic("alert")}<div>These orders got an uncertain response from the supplier. Check with the supplier before refunding, '
            f'then adjust the user’s wallet manually.</div></div>') if status == "review" else ""
    return (head("Orders") + note + form
            + table(["Product / Order ID", "User", "Amount", "Status", "Date (UTC)", ""], rows, "No orders match", "orders-list")
            + pager(f"{x.p}/orders", pg, more, "&amp;" + e(urlencode({"status": status, "q": q}))))


def deposit_url(x, opts=None, **changes):
    values = {**(opts or {}), **changes}
    query = urlencode({k: v for k, v in values.items() if v})
    return x.p + "/deposits" + ("?" + e(query) if query else "")


def deposit_user(x, row):
    uid = int(row["tg_id"])
    handle = D.user(row).get("username")
    detail = f"@{e(handle)} · " if handle else ("Web · " if uid < 0 else "")
    return f'<a class="dep-user" href="{x.p}/users/{uid}">{person(D.name(row), detail+str(uid), uid)}</a>'


def dep_amount(value):
    amount = credit_usdt(value).split()[0]
    whole, fraction = amount.split(".")
    return f'<strong>{int(whole):,}.{fraction}</strong> <small>USDT</small>'


def deposit_summary(report):
    stats = [
        ("Credited volume", dep_amount(report.amount), "coins"),
        ("Depositors", f"{report.unique:,}", "users"),
        ("Credits", f"{report.count:,}", "deposits"),
        ("Repeat depositors", f"{report.repeat:,}", "trend"),
    ]
    metrics = "".join(f'<div><span>{ic(icon)}{label}</span><b>{value}</b></div>' for label,value,icon in stats)
    colors = ["#6271ec", "#10ad91", "#ffaf4a", "#a872e7", "#45a9e6", "#ee728c"]
    bars, labels = [], []
    for index, (label, value) in enumerate(report.methods.most_common()):
        if not report.amount or not value:
            continue
        pct = 100 * value / report.amount
        color = colors[index % len(colors)]
        bars.append(f'<i style="width:{pct:.4f}%;background:{color}"></i>')
        labels.append(f'<span><i style="background:{color}"></i>{e(label)} <b>{dep_amount(value)}</b></span>')
    mix = (f'<div class="mix">{"".join(bars)}</div><div class="mix-labels">{"".join(labels)}</div>' if labels else "")
    return f'<section class="panel dep-summary"><div class="dep-stats">{metrics}</div>{mix}</section>'


def payment_details(row):
    fields = [("Payment reference", row["payment_ref"]), ("UTR / Transaction ID", row.get("utr")),
              ("Account ID", row["tg_id"]), ("Method", D.method(row)), ("Provider status", row["status"]),
              ("Created", row["created_at"]), ("Credited", row.get("credited_at"))]
    details = ""
    for label, value in fields:
        copy = '<button type="button" class="copy-ref">Copy</button>' if value and label in ("Payment reference", "UTR / Transaction ID") else ""
        details += f'<dt>{label}{copy}</dt><dd>{e(value) if value else "—"}</dd>'
    return (f'<button type="button" class="btn g s receipt" aria-haspopup="dialog">Details</button>'
            f'<template><h2>Payment details</h2><p>{dep_amount(row["amount"])} · {e(D.name(row))}</p>'
            f'<dl>{details}</dl></template>')


def deposit_table(x, rows, people=False, opts=None):
    if rows is None:
        return '<p class="mu">Deposit data is temporarily unavailable.</p>'
    if not rows:
        return table([], [], "No matching depositors" if people else "No matching transactions")
    labels = (["Customer", "Total credited", "Wallet balance", "Credits", "Last method", "Last credit", ""] if people
              else ["Customer", "Amount", "Method", "Wallet status", "Date", ""])
    output = []
    for item in rows:
        row = item["latest"] if people else item
        date = D.timestamp(row)
        date_cell = f'{date:%d %b %Y}<small>{date:%H:%M}</small>'
        if people:
            link = deposit_url(x, opts, view="payments", uid=row["tg_id"], q="", status="credited", sort="")
            balance = D.user(row).get("balance")
            wallet = ('<span class="mu">Unavailable</span>' if balance is None else
                      f'{dep_amount(balance)}<small>≈ {e(inr_only(balance, up=False))}</small>')
            cells = [deposit_user(x, row), dep_amount(item["total"]), wallet,
                     f'{item["count"]:,}<span class="credit-label"> credit{"s" if item["count"] != 1 else ""}</span>',
                     e(D.method(row)), date_cell, f'<a class="btn g s" href="{link}">History {ic("arrow")}</a>']
        else:
            value = dep_amount(row["amount"])
            if row.get("inr_amount") is not None:
                value += f'<small>₹{Decimal(str(row["inr_amount"])):,.2f}</small>'
            badge = ('<span class="pill ok">Credited</span>' if row["credited"]
                     else status_pill("pending" if row["status"] in D.PENDING else
                                      "not credited" if row["status"] == "finished" else row["status"].replace("_", " ")))
            cells = [deposit_user(x, row), value, e(D.method(row)), badge, date_cell, payment_details(row)]
        output.append("<tr>" + "".join(f'<td data-col="{label}">{cell}</td>' for label,cell in zip(labels,cells)) + "</tr>")
    css = "tw ledger depositors" if people else "tw ledger"
    return (f'<div class="{css}"><table><thead><tr>' + "".join(f"<th>{label}</th>" for label in labels)
            + '</tr></thead><tbody>' + "".join(output) + '</tbody></table></div>')


async def r_deposits(x, query, pg):
    report = await D.Report.load(x.db, query)
    opts = report.opts
    count = len(report.rows)
    start = pg * PAGE
    label = "depositors" if report.people else "transactions"
    if count == 1:
        label = label[:-1]

    def select(key, title, choices):
        options = "".join(f'<option value="{val}"{" selected" if opts.get(key, "") == val else ""}>{e(txt)}</option>'
                          for val, txt in choices.items())
        return f'<select name="{key}" aria-label="{title}">{options}</select>'
    tabs = "".join(f'<a class="{"selected" if opts["view"] == val else ""}" href="{deposit_url(x,opts,view=val,status="",sort="")}">{title}</a>'
                   for val,title in (("people","Depositors"),("payments","Transactions")))
    tools = (f'<a class="btn g" href="{deposit_url(x,opts,export="csv")}">{ic("download")} Export CSV</a>' if count else "")
    reset = f'<a class="reset" href="{deposit_url(x,view=opts["view"])}">Reset</a>' if len(opts) > 1 else ""
    form = (f'<form class="dep-filters" method="get"><input type="hidden" name="view" value="{opts["view"]}">'
            + (f'<input type="hidden" name="uid" value="{opts["uid"]}">' if opts.get("uid") else "")
            + f'<div class="search">{ic("search")}<input type="search" aria-label="Search deposits" name="q" maxlength="100" '
              f'placeholder="Name, @username, ID, ref or UTR" value="{e(opts.get("q"))}"></div>'
            + select("period", "Period", D.PERIODS) + select("method", "Method", {"":"All methods", **D.METHODS})
            + ("" if report.people else select("status", "Payment status", D.STATES))
            + select("sort", "Sort by", {k:v for k,v in D.SORTS.items() if report.people or k != "count"})
            + f'<button class="btn">Apply</button>{reset}</form>')
    scoped = (f'<a class="btn g s" href="{deposit_url(x,opts,uid="")}">Account {opts["uid"]} ×</a>' if opts.get("uid") else "")
    note = ("Filters apply to deposits. Wallet balances are current as of page load." if report.people else
            "Totals include only credited payments. Open Details for references and UTRs.")
    return (head("Deposits", note, tools) + f'<div class="dep-switch"><div class="seg">{tabs}</div>{scoped}</div>'
            + form + deposit_summary(report)
            + f'<div class="dep-caption"><b>{count:,} {label}</b><span>Times in {e(D.TZ)}</span></div>'
            + deposit_table(x, report.rows[start:start+PAGE], report.people, opts)
            + pager(x.p+"/deposits", pg, count > start+PAGE, "&amp;"+e(urlencode(opts))))


def inventory_table(labels, rows, empty):
    if not rows:
        return table(labels, rows, empty)
    header = "".join(f"<th>{e(label)}</th>" for label in labels)
    body = ""
    for row in rows:
        cells = "".join(f'<td data-label="{e(label)}">{value}</td>' for label, value in zip(labels, row))
        body += "<tr>"+cells+"</tr>"
    return f'<div class="tw inv-table"><table><thead><tr>{header}</tr></thead><tbody>{body}</tbody></table></div>'


INVENTORY_UPLOAD = r"""
<label class="k">Paste stock or choose a TXT file
<input id="stock-file" type="file" accept=".txt,text/plain" style="display:block;width:100%;margin:6px 0 12px">
</label>
<textarea aria-label="Stock entries" name="items" rows="9" required spellcheck="false" autocomplete="off"
          style="width:100%" placeholder="One unique entry per unit"></textarea>
<p id="stock-size" role="status" class="k">0 items</p>
<p class="d">Use UTF-8 text, up to 500 items and 512 KB. Previously sold, removed and duplicate entries are skipped.</p>
<button class="btn">Import stock</button>
<p class="d">Stock added to a published product goes on sale immediately.</p>
<script>
(() => {
  const file = document.getElementById('stock-file'), form = file.form;
  const box = form.elements.items, count = document.getElementById('stock-size');
  function update() {
    const split = /^[ \t]*---[ \t]*$/m;
    const items = box.value.split(split.test(box.value) ? split : '\n').map(v => v.trim()).filter(Boolean);
    const unique = new Set(items).size;
    let error = '';
    if (items.length > 500 || new Blob([box.value]).size > 524288) error = 'Maximum 500 entries or 512 KB per batch.';
    else if (items.some(v => [...v].length > 2000)) error = 'An entry is longer than 2,000 characters.';
    else if (!items.length && box.value) error = 'Add at least one entry.';
    count.textContent = error || (unique + ' unique in this batch · ' + (items.length-unique) + ' duplicates');
    box.setCustomValidity(error);
  }
  box.addEventListener('input', update);
  file.addEventListener('change', async () => {
    const f = file.files[0];
    if (!f) return;
    file.value = '';
    if (f.size > 524288 || !f.name.toLowerCase().endsWith('.txt')) {
      alert('Select a .txt file up to 512 KB.'); return;
    }
    if (box.value && !confirm('Replace the text in this form with the contents of the file?')) return;
    const submit = form.querySelector('button');
    submit.disabled = true;
    try {
      const lines = new TextDecoder('utf-8',{fatal:true}).decode(await f.arrayBuffer());
      if (!lines.trim()) throw new Error();
      box.value = lines;
      update();
    } catch (_) {
      alert('Choose a non-empty UTF-8 text file.');
    } finally {
      submit.disabled = false;
    }
  });
})();
</script>
"""


def inventory_form(x, p):
    key = p.get("key", "")
    action = "edit" if key else "create"
    labels = ("Product name", "Category", "Selling price · USDT", "Cost · USDT",
              "Maximum per order", "Low stock alert at")
    attrs = ('maxlength="80"', 'maxlength="28"', 'type="number" min="0.000001" step="0.000001"',
             'type="number" min="0" step="0.000001"', 'type="number" min="1" max="100"',
             'type="number" min="0" max="100000"')
    fields = ""
    for k, label, attr in zip(stock.FIELDS, labels, attrs):
        fields += (f'<label class="k">{label}<input name="{k}" {attr} value="{e(p[k])}"'
                   ' style="display:block;width:100%;margin-top:6px" required></label>')
    return (f'<form class="panel inv-form" method="post" action="{x.p}/inventory">'
            + hidden(x.csrf, action=action, key=key, revision=p.get("revision", ""))
            + f'<h2>Product details</h2><div class="two">{fields}</div>'
            '<label class="k" style="display:block;margin-top:16px">Description'
            f'<textarea name="description" rows="4" maxlength="400" style="width:100%;margin-top:6px">{e(p["description"])}</textarea></label>'
            '<p class="d">Your selling price applies to your stock. Match the full API name to share one listing. Cost is private.</p>'
            f'<button class="btn">{"Save changes" if key else "Create draft"}</button></form>')


def source_file_status(item, saved):
    if not item["edition"]:
        return ('<div id="zip-state" class="zip-state" role="status"><strong>No ZIP uploaded</strong>'
                '<small>Choose a file below and press Upload ZIP.</small></div>')
    name = e(item["filename"])
    if not saved:
        return ('<div id="zip-state" class="zip-state error" role="alert"><strong>ZIP unavailable</strong>'
                f'<b>{name}</b><small>The delivery file is missing. Upload it again.</small></div>')
    details = []
    size = item.get("file_size")
    if size:
        details.append(f"{size / 1_000_000:.2f} MB" if size >= 1_000_000 else f"{max(1, round(size / 1000)):,} KB")
    if item.get("uploaded_at"):
        when = datetime.fromisoformat(item["uploaded_at"]).astimezone(D.TZ)
        details.append(when.strftime("%d %b %Y, %I:%M:%S %p %Z"))
    metadata = f'<small>{e(" · ".join(details))}</small>' if details else ""
    visibility = ("Published · Visible to buyers." if item["published"]
                  else "Draft · File saved. Press Publish to show it to buyers.")
    return ('<div id="zip-state" class="zip-state saved" role="status">'
            f'<strong>✓ ZIP uploaded</strong><b>{name}</b>{metadata}<small>{visibility}</small></div>')


def source_upload_form(x, item, saved):
    admins = sorted(uid for uid in C.ADMIN_IDS if uid > 0)
    if not admins:
        return '<p class="d">Set a Telegram admin ID in ADMIN_IDS to enable ZIP uploads.</p>'
    if len(admins) == 1:
        recipient = (f'<input type="hidden" name="admin_id" value="{admins[0]}">'
                     f'<p class="d">The bot saves a private copy in Telegram admin chat {admins[0]} for delivery.</p>')
    else:
        options = "".join(f'<option value="{uid}">{uid}</option>' for uid in admins)
        recipient = ('<div class="fld"><label for="zip-admin">Private Telegram chat for the delivery copy</label>'
                     '<select id="zip-admin" name="admin_id" required>'
                     f'<option value="">Select your admin ID</option>{options}</select></div>')
    confirm = ("if (!confirm('Replace the ZIP and unpublish this listing until you publish again?')) return false; "
               if item["published"] else "")
    form = f"""
      <form id="zip-form" action="{x.p}/source/upload" method="post" enctype="multipart/form-data"
            onsubmit="{confirm}
              this.querySelector('button').disabled=true;
              this.querySelector('button').textContent='Uploading…';
              document.getElementById('zip-progress').hidden=false;
              document.getElementById('zip-feedback').textContent='Uploading and saving to Telegram. Keep this page open.'">
        {hidden(x.csrf, revision=item["revision"])}
        <div class="fld"><label for="source-zip">Customer ZIP · Up to 50 MB</label>
          <input id="source-zip" name="archive" type="file" accept=".zip,application/zip" required></div>
        <p id="zip-feedback" role="status"></p>
        <progress id="zip-progress" aria-label="Uploading ZIP" hidden></progress>
        {recipient}
        <p class="d">Remove secrets and customer data first. Uploading saves a draft and hides the listing until you publish it.</p>
        <button class="btn" type="submit">{"Upload replacement" if saved else "Upload ZIP"}</button>
      </form>
      <script>
        document.getElementById('source-zip').addEventListener('change', function() {{
          document.getElementById('zip-feedback').textContent = this.files.length
            ? 'File selected. Press ' + this.form.querySelector('button').textContent + ' to save it.' : '';
        }});
      </script>"""
    if saved:
        return ('<details><summary class="btn g">Replace ZIP</summary>'
                f'<div style="margin-top:16px">{form}</div></details>')
    return form


def source_audience():
    targets = []
    if C.ALERT_NEW:
        targets.append("users with alerts enabled")
    if feed.source_enabled():
        targets.append("the group feed")
    return " and ".join(targets)


def source_notifications(x, item, saved):
    notice = item["announcement"]
    audience = source_audience()
    if notice:
        if notice["running"]:
            return '<p class="d">Sending alerts. Refresh this page to see the results.</p>'
        return (f'<p class="d">Messages sent to {int(notice["sent"]):,} users · '
                f'Group post {e(notice["group"])} · {int(notice["failed"]):,} errors</p>')
    if not audience:
        return '<p class="d">Alerts are disabled. Check New product alerts and group stock settings.</p>'
    if not item["published"]:
        return f'<p class="d">Publishing automatically notifies {audience}. Saving a draft sends nothing.</p>'
    if not saved:
        return ""
    return f"""
        <form method="post" action="{x.p}/source"
              onsubmit="return confirm('Announce this published product to {audience}?')">
          {hidden(x.csrf, revision=item['revision'], action="announce")}
          <p class="d">Announce the saved listing once to {audience}. Save any edits first.</p>
          <button class="btn g">Notify users</button>
        </form>"""


async def r_source(x):
    item = await source_sale.load(x.db)
    live = item["published"]
    badge = '<span class="pill ok">Published</span>' if live else '<span class="pill">Draft</span>'
    action, label = ("update", "Save changes") if live else ("publish", "Publish")
    secondary = ('<button class="btn g" name="action" value="unpublish" formnovalidate>Unpublish</button>'
                 if live else '<button class="btn g" name="action" value="draft" formnovalidate>Save draft</button>')
    saved = bool(item["edition"] and await x.db.get_setting("source_file_" + item["edition"]))
    hint = '<p class="d">Upload a ZIP to enable publishing.</p>' if not item["edition"] else ""
    disabled = 'disabled style="opacity:.55"' if not saved else ""
    icons = "".join(f'<option value="{key}"{" selected" if key == item["icon"] else ""}>{label}</option>'
                    for key, label in source_sale.ICONS.items())
    return head("Source Code", "Telegram shop · Instant ZIP delivery", badge) + f"""
    <div class="two">
      <section class="panel inv-form">
        <h2>Delivery file</h2>
        {source_file_status(item, saved)}
        {source_upload_form(x, item, saved)}
        <p class="d">You can also send the ZIP to the bot with <code>/sourcezip</code> in its caption.</p>
        <h2>Release alerts</h2>
        {source_notifications(x, item, saved)}
        <h2>Buyer checkout</h2>
        <p>Buy Vouchers → {e(item["title"])} → Terms of Service → Agree &amp; Pay</p>
        <p class="d">Existing buyers keep their original ZIP in My Orders after you replace or unpublish it.</p>
      </section>
      <form class="panel inv-form" method="post" action="{x.p}/source">
        {hidden(x.csrf, revision=item['revision'])}
        <h2>Product details</h2>
        <div class="fld"><label for="src-title">Product name</label>
        <input id="src-title" name="title" maxlength="80" value="{e(item['title'])}" required></div>
        <div class="fld"><label for="src-icon">Product icon</label>
        <select id="src-icon" name="icon">{icons}</select></div>
        <div class="fld"><label for="src-price">Selling price (USDT)</label>
        <input id="src-price" type="number" inputmode="decimal" name="price" min="0.0001" max="99999999.9999"
               step="0.0001" value="{e(item['price'])}" placeholder="0.00" required></div>
        <div class="fld"><label for="src-terms">Terms of Service</label>
        <textarea id="src-terms" name="terms" rows="9" maxlength="1600" required
          placeholder="Describe permitted use, redistribution, support and refunds.">{e(item['terms'])}</textarea></div>
        <p class="d">Use theme emojis in the description with <code>{{e_rocket}}</code>,
        <code>{{e_star}}</code> or <code>{{e_diamond}}</code>. Start a line with ✦ for a star.</p>
        {hint}
        <div class="row"><button class="btn" name="action" value="{action}" {disabled}>{label}</button>{secondary}</div>
      </form>
    </div>"""


async def r_inventory(x, key, supplier="", query="", state=""):
    url = x.p + "/inventory"
    back = f'<a class="btn g" href="{url}">All products</a>'
    if key == "new":
        defaults = stock.DEFAULTS
        if supplier and not stock.local(supplier):
            catalog = await x.get_products()
            listing = catalog.get(supplier)
            if not listing:
                raise stock.StockError("API product unavailable. Refresh Pricing and try again.")
            api = listing.get("_supplier", listing)
            name = stock.match_name(api["name"])
            if sum(not stock.local(k) and stock.match_name(v["name"]) == name for k, v in catalog.items()) > 1:
                raise stock.StockError("Multiple API products have this name. Automatic matching is disabled for them.")
            if len(api["name"]) > 80:
                raise stock.StockError("This API name exceeds the 80-character limit for My products.")
            for row in await stock.listings(x.db, admin=True):
                if stock.match_name(row["name"]) == name:
                    raise web.HTTPFound(f'{url}?key={row["key"]}#stock-import')
            defaults = dict(defaults, name=api["name"], category=raw_category(api) or category_of(api),
                            price=format(pricing.total(api, 1, x.markup), "f"))
        return head("Add product", "Publish a matching name to sell your stock before API stock.", back) + inventory_form(x, defaults)
    if key and not stock.KEY.fullmatch(key):
        raise stock.StockError("Choose a product from My products.")
    products = await stock.listings(x.db, key or None, admin=True)
    if not key:
        live = [p for p in products if p["active"]]
        cards = (kpi("Live products", len(live), f"{len(products)-len(live)} hidden")
                 + kpi("In stock", sum(p["available"] for p in products), "Including hidden products")
                 + kpi("Delivered", sum(p["sold"] for p in products), "All channels")
                 + kpi("Needs stock", sum(p["available"] <= p["low_at"] for p in live), "Low or sold out"))
        filters = {"": "All stock", "low": "Low stock", "out": "Sold out", "ready": "Live", "hidden": "Paused or draft"}
        if state not in filters:
            state = ""
        opts = "".join(f'<option value="{k}"{" selected" if k == state else ""}>{v}</option>' for k, v in filters.items())
        tools = (f'<form method="get" class="toolbar stock-search"><div class="search">{ic("search")}'
                 f'<input name="q" value="{e(query)}" placeholder="Product, category or key" aria-label="Search inventory"></div>'
                 f'<select name="stock" aria-label="Stock status">{opts}</select><button class="btn">Filter</button>'
                 + (f'<a href="{url}">Reset</a>' if query or state else "") + '</form>')
        rows = []
        for p in products:
            label = stock.status(p)
            group = {"Low stock": "low", "Sold out": "out", "Live": "ready"}.get(label, "hidden")
            if state and group != state:
                continue
            if query.casefold() not in f'{p["name"]} {p["category"]} {p["key"]}'.casefold():
                continue
            tone = {"Sold out": "bad", "Low stock": "warn", "Live": "ok"}.get(label, "")
            rows.append([f'<div class="order-product">{product_icon(p["name"], x.p)}<div><b>{e(p["name"])}</b>'
                         f'<small>{e(p["category"])}</small></div></div>', f'<span class="pill {tone}">{label}</span>',
                         e(p["price"]), p["available"], p["sold"], "On" if p["reseller"] else "Off",
                         f'<a class="btn g s" href="{url}?key={p["key"]}">Manage</a>'])
        return (head("My products", "",
                     f'<a class="btn" href="{url}?key=new">+ Add product</a>')
                + f'<div class="grid">{cards}</div><h2>Inventory · {len(rows)}</h2>{tools}'
                + inventory_table(["Product", "Status", "USDT", "Available", "Sold", "Reseller API", ""], rows,
                        "No matching products" if query or state else "Add a product to start selling your own stock."))
    if not products:
        raise stock.StockError("Product not found.")
    p = products[0]
    title = head(f'<span class="inv-name">{e(p["name"])}</span>', f'{stock.status(p)} · {p["available"]} available · {p["sold"]} delivered · <code>{key}</code>', back)
    def action(label, cmd, style="g", batch=None):
        confirm = (' onsubmit="return confirm(&quot;Permanently remove all unused entries from this batch? '
                   'These entries cannot be imported again.&quot;)"' if batch else "")
        return (f'<form method="post" action="{url}" style="margin:0"{confirm}>'
                + hidden(x.csrf, key=key, action=cmd, batch=batch or "")
                + f'<button class="btn {style}">{label}</button></form>')

    toggle = action("Pause sales", "pause", "r") if p["active"] else action("Publish", "publish", "")
    api = action("Disable reseller API", "api_off") if p["reseller"] else action("Enable reseller API", "api_on")
    upload = (f'<form class="panel inv-form" method="post" action="{url}" autocomplete="off" id="stock-import">'
              + hidden(x.csrf, key=key, action="import")
              + '<h2>Add stock</h2><p>Paste one item per line. For multiline entries, put <code>---</code> on a separate line between items.</p>'
              + INVENTORY_UPLOAD + '</form>')
    jump = '<a class="btn inv-jump" href="#stock-import">+ Add stock</a>'
    batches = await stock.rpc(x.db, "batches", p_key=key)
    rows = [[when(b["created_at"]), e(b["batch"]), b["ready"], b["sold"], b["withdrawn"],
             action("Remove unused", "withdraw", "r s", b["batch"]) if b["ready"] else "—"] for b in batches]
    return (title + f'<div class="row">{jump}{toggle}{api}</div><div class="two">{inventory_form(x, p)}{upload}</div>'
            + "<h2>Import history</h2>" + inventory_table(["Date", "Batch", "Available", "Sold", "Removed", ""], rows,
                                              "Import your first batch above."))


async def r_pricing(x):
    try:
        prods = await x.get_products()
    except Exception:
        prods = {}
    cards = []
    for p in sorted(prods.values(), key=lambda p: p["name"].casefold()):
        k = p["key"]
        if stock.local(k):
            continue
        api = p.get("_supplier", p)
        fixed = pricing.FIXED.get(k)
        pct = x.MARKUPS.get(k)
        sell = pricing.total(api, 1, x.markup)
        mode = pricing.label(k, x.MARKUPS, C.MARKUP_PERCENT)
        if fixed is None and pct is None:
            mode = "Default · " + mode
        own = sum(r["stock"] for r in p.get("_private", []))
        if own:
            note = f'<span class="pill ok">Your stock first</span> {own} available · Current price {credit_usdt(p["price"])}'
            link = f'{x.p}/inventory?key={stock.source(p)["key"]}#stock-import'
        else:
            note = '<span class="pill info">API stock</span>'
            link = f'{x.p}/inventory?key=new&amp;' + e(urlencode({"supplier": k}))
        warning = '<small class="loss">API price below cost</small>' if sell < api["price"] else ""
        reset = ('<button class="btn g" formaction="'+x.p+'/pricing/product/del" formnovalidate>Reset</button>'
                 if fixed is not None or pct is not None else "")
        cards.append(
            f'<article class="price-item"><details><summary>'
            f'{person(api["name"], e(k), k)}<span class="price-brief">{credit_usdt(sell)}'
            f'<small>{e(mode)} · {api["stock"]:,} in stock</small>{warning}</span>{ic("right")}</summary>'
            f'<div class="price-edit"><a href="{link}" class="btn g s">Add my stock</a>'
            f'<div class="price-metrics"><div>API cost<b>{credit_usdt(api["price"])}</b></div>'
            f'<div>API sell price<b>{credit_usdt(sell)}</b>{e(inr_only(sell))}</div>'
            f'<div>Pricing rule<b>{e(mode)}</b></div><div>API stock<b>{api["stock"]:,}</b></div></div>'
            f'<div class="price-source">{note}</div>'
            f'<form method="post" action="{x.p}/pricing/product" class="price-form">{hidden(x.csrf, key=k)}'
            f'<select aria-label="Price type" name="mode"><option value="percent">Markup %</option>'
            f'<option value="fixed"{" selected" if fixed is not None else ""}>Fixed USDT</option></select>'
            '<input name="value" aria-label="New value" type="number" inputmode="decimal" step="0.000001" min="0" placeholder="New value" required>'
            f'<button class="btn">Save</button>{reset}</form></div></details></article>')
    top = (f'<div class="two"><div class="card"><div class="k">Exchange rate</div><form method="post" action="{x.p}/pricing/rate" class="row">{hidden(x.csrf)}'
           f'<input name="rate" type="number" step="0.01" min="1" value="{RATE["inr"].normalize():f}"><span class="mu">₹ per $1</span><button class="btn">Save rate</button></form>'
           f'<div class="d">Used for every ₹ price and for UPI conversion.</div></div>'
           f'<div class="card"><div class="k">Default markup</div><form method="post" action="{x.p}/pricing/markup" class="row">{hidden(x.csrf)}'
           f'<input name="pct" type="number" step="0.01" min="0" value="{C.MARKUP_PERCENT.normalize():f}"><span class="mu">%</span><button class="btn">Save markup</button></form>'
           f'<div class="d">Applies to API products without an individual price rule.</div></div></div>')
    listing = ('<div class="price-list">' + "".join(cards) + '</div>' if cards else '<div class="panel empty">No API products available.</div>')
    return (head("Pricing", "Set a markup or a fixed price per unit in USDT. Fixed prices stay the same when API costs change.")
            + top + '<h2>API products</h2>'
            + '<p class="mu">Published stock with the same name sells first at the My products price. API pricing applies once it runs out.</p>'
            + '<input type="search" id="price-search" aria-label="Find an API product" placeholder="Search by product name or key">'
            + '<p id="price-empty" hidden>No matching API products.</p>' + listing)


async def r_settings(x):
    v = C.runtime_values()
    rows = ""
    for k, (t, label, hint) in C.RUNTIME.items():
        if t == "flag":
            inp = f'<select id="set-{k}" name="{k}"><option value="1"{" selected" if v[k] else ""}>On</option><option value="0"{"" if v[k] else " selected"}>Off</option></select>'
        else:
            inp = f'<input id="set-{k}" name="{k}" value="{e(v[k])}">'
        if k == "INVITE_REWARD":
            inp += '<div class="row">' + "".join(
                f'<button class="btn g s" type="button" onclick="this.form.elements.INVITE_REWARD.value=&quot;{v}&quot;">{v} USDT</button>'
                for pair in C.INVITE_PRESETS for v in pair) + '</div>'
        rows += (f'<section class="setting"><div><label for="set-{k}">{e(label)}</label>'
                 f'<div class="mu">{e(hint)}</div></div><div>{inp}</div></section>')
    return (head("Settings", "Changes take effect when you save.")
            + f'<div class="toolbar"><div class="search">{ic("search")}<input type="search" id="settings-search" '
              'placeholder="Find a setting" aria-label="Find a setting"></div></div>'
            + f'<form method="post" action="{x.p}/settings">{hidden(x.csrf)}<div class="settings-list">{rows}</div>'
            + '<p id="no-settings" hidden>No matching settings.</p><div class="settings-save">'
              '<button class="btn">Save settings</button><button class="btn g" type="reset">Undo changes</button></div></form>')


def _preview_js() -> str:
    return """<script>
(function(){var ta=document.getElementById('tpl'),pv=document.getElementById('pv');if(!ta||!pv)return;
var ok={B:1,STRONG:1,I:1,EM:1,U:1,INS:1,S:1,STRIKE:1,DEL:1,CODE:1,PRE:1,A:1,BLOCKQUOTE:1,'TG-SPOILER':1,'TG-EMOJI':1};
var sample=JSON.parse(document.getElementById('sv').textContent);
function clean(n){[].slice.call(n.childNodes).forEach(function(c){if(c.nodeType===1){if(!ok[c.tagName]){c.replaceWith(document.createTextNode(c.textContent));return}
[].slice.call(c.attributes).forEach(function(a){if(!(c.tagName==='A'&&a.name==='href'&&/^(https?:|tg:)/i.test(a.value)))c.removeAttribute(a.name)});clean(c)}})}
function draw(){var t=ta.value.replace(/\\{(\\w+)\\}/g,function(m,k){return sample[k]!==undefined?sample[k]:(k.indexOf('e_')===0?'•':m)});
var d=new DOMParser().parseFromString('<div>'+t+'</div>','text/html').body.firstChild;clean(d);pv.innerHTML=d.innerHTML}
ta.addEventListener('input',draw);draw()})();</script>"""


async def r_screens(x, sid: str = ""):
    if sid and sid in S.REG:
        r = S.REG[sid]
        sample = S.sample_vars(sid)
        vars_ = " ".join(f'<span class="pill nodot">{{{e(k)}}}&nbsp;<span class="mu">{e(v)}</span></span>' for k, v in r["vars"].items()) or '<span class="mu">This screen has no placeholders.</span>'
        btns = ""
        for key, (dflt, meaning) in r["buttons"].items():
            can = S.can_hide(sid, key)
            show_cb = (f'<input type="checkbox" name="show_{e(key)}" value="1"{" checked" if S.visible(sid, key) else ""}>' if can else '<span class="mu">Always</span>')
            ico_cb = f'<input type="checkbox" name="icon_{e(key)}" value="1"{" checked" if S.icon_is_on(sid, key) else ""}>'
            btns += (f'<tr><td>{e(meaning)}</td><td><input name="btn_{e(key)}" value="{e(S.current_label(sid, key))}" maxlength="40" style="width:100%"></td>'
                     f'<td style="text-align:center">{show_cb}</td><td style="text-align:center">{ico_cb}</td>'
                     f'<td class="mu">Default: {e(dflt)}</td></tr>')
        btn_tbl = (f'<h2>Buttons</h2><div class="tw form-table"><table><thead><tr><th>Button</th><th>Label</th><th style="text-align:center">Show</th><th style="text-align:center">Icon</th><th></th></tr></thead>'
                   f'<tbody>{btns}</tbody></table></div>') if btns else ""
        photo = ('<p class="hint">Banner photo is set from the bot: Admin → Customize bot → this screen → Banner photo.</p>' if sid in {"home", "shop", "wallet", "refer"} else "")
        state = '<span class="pill warn">Customised</span>' if S.is_custom(sid) else '<span class="pill nodot">Default</span>'
        reset = (f'<form method="post" action="{x.p}/screens/{e(sid)}/reset" style="margin:0" onsubmit="return confirm(\'Reset this screen to default?\')">{hidden(x.csrf)}'
                 f'<button class="btn r">Reset to default</button></form>')
        return (head(f'{e(r["title"])} {state}', f'<a href="{x.p}/screens">‹ All screens</a>', reset)
                + f'<form method="post" action="{x.p}/screens/{e(sid)}">{hidden(x.csrf)}<div class="two" style="align-items:start"><div class="panel"><div class="ph-in"><div><h2>Message text</h2><p>Telegram HTML</p></div></div>'
                f'<textarea id="tpl" name="text" spellcheck="false">{e(S.current_text(sid))}</textarea>'
                f'<p class="hint">Allowed tags: &lt;b&gt; &lt;i&gt; &lt;u&gt; &lt;s&gt; &lt;code&gt; &lt;pre&gt; &lt;blockquote&gt; &lt;a href&gt; &lt;tg-spoiler&gt;. Emoji slots: <code>{{e_wallet}}</code> <code>{{e_shop}}</code></p>'
                f'<div class="row" style="margin-bottom:0">{vars_}</div></div>'
                f'<div class="phone"><div class="hd">{ic("broadcast")}Live preview</div><div class="bubble" id="pv"></div></div></div>{btn_tbl}{photo}'
                f'<div class="row"><button class="btn">Save screen</button><a class="btn g" href="{x.p}/screens">Cancel</a></div></form>'
                f'<script type="application/json" id="sv">{json.dumps(sample, ensure_ascii=False).replace("<", "\\u003c").replace("&", "\\u0026")}</script>{_preview_js()}')
    out = ""
    for g in S.GROUPS:
        items = [(s_, r) for s_, r in S.REG.items() if r["group"] == g]
        out += f"<h2>{e(g)}</h2>" + table(["Screen", "Status", ""], [[f'<b>{e(r["title"])}</b>', '<span class="pill warn">Customised</span>' if S.is_custom(s_) else '<span class="pill nodot">Default</span>',
                                                                     f'<a class="btn g s" href="{x.p}/screens/{s_}">Edit</a>'] for s_, r in items])
    return head("Customize screens", "Edit every message and button the bot shows. Changes are live as soon as you save.") + out


async def r_promos(x):
    promos = await x.db.list_promos(100)
    rows = []
    for p in promos:
        c = e(p["code"])
        rows.append([f'<code style="font-size:13px;font-weight:650">{c}</code>', rs(p["amount_usd"]), f'{p["used"]} / {p["max_uses"]}', when(p["expires_at"]) if p.get("expires_at") else "Never",
                     '<span class="pill ok">Active</span>' if p["active"] else '<span class="pill">Disabled</span>',
                     f'<div class="row" style="margin:0;gap:6px;flex-wrap:nowrap"><form method="post" action="{x.p}/promos/{c}/toggle" style="margin:0">{hidden(x.csrf)}<button class="btn g s">{"Disable" if p["active"] else "Enable"}</button></form>'
                     f'<form method="post" action="{x.p}/promos/{c}/delete" style="margin:0" onsubmit="return confirm(\'Delete {c}?\')">{hidden(x.csrf)}<button class="btn r s">Delete</button></form></div>'])
    form = (f'<div class="panel" style="margin-bottom:18px"><div class="ph-in"><div><h2>Create a code</h2><p>Type RANDOM to generate one automatically.</p></div></div>'
            f'<form method="post" action="{x.p}/promos/new" class="row" style="margin:0">{hidden(x.csrf)}<input name="code" placeholder="CODE or RANDOM" required>'
            f'<input name="amount" type="number" step="0.01" min="0.01" placeholder="Bonus ₹" required style="width:130px"><input name="uses" type="number" min="1" value="1" style="width:110px" title="Max uses" placeholder="Max uses">'
            f'<input name="days" type="number" min="1" placeholder="Valid days" style="width:130px"><button class="btn">Create code</button></form></div>')
    return (head("Promo codes", "Users redeem them in the bot under Wallet → Redeem code. One use per user.") + form
            + table(["Code", "Bonus", "Used", "Expires", "Status", ""], rows, "No codes yet. Create your first one above."))


_BC_STYLE = """
<style>
.bc-entry,.bc-recovery{margin:12px 0}
#bc-history,.bc-recovery{scroll-margin-top:84px}
.bc-compose .segs .seg{padding:0;background:none}
.bc-compose .seg span{width:100%;justify-content:center}
@media(max-width:520px){.bc-compose .segs{display:grid;grid-template-columns:1fr 1fr;gap:6px}
.bc-compose .segs .seg:last-child{grid-column:1/-1}
.bc-compose .segs .seg span{padding:9px 5px;font-size:13px}}
.bc-entry summary,.bc-recovery summary{cursor:pointer;font-weight:650;overflow-wrap:anywhere}
.bc-entry summary .pill{margin:0 8px 6px 0}
.bc-entry .d,.bc-recovery p{font-size:13px;color:var(--mu);margin:8px 0;overflow-wrap:anywhere}
.bc-entry .bubble{margin:14px 0;max-height:270px;overflow:auto}
.bc-entry textarea,.bc-recovery textarea{min-height:110px;margin:10px 0}
.bc-entry form{margin:12px 0 0;border-top:1px solid var(--line);padding-top:14px}
.bc-entry form label{display:block;color:var(--tx2);margin-bottom:12px}
.bc-entry .btn{margin-right:8px}
.pa-entry>summary{display:flex;align-items:center;gap:12px;list-style:none}
.pa-entry>summary::-webkit-details-marker{display:none}
.pa-info{display:grid;gap:4px;min-width:0;flex:1}
.pa-info small{color:var(--mu);font-weight:500;font-size:12px;font-variant-numeric:tabular-nums}
.pa-entry>summary>svg{width:16px;flex:none}
.pa-entry[open]>summary>svg{transform:rotate(180deg)}
.pa-entry>details{border-top:1px solid var(--line)}
.pa-entry>details summary{padding:12px 0;font-size:14px}
.pa-entry>details p{color:var(--tx2);font-size:14px}
.bc-entry .bar{height:6px;margin-top:10px}
.bc-recovery select{width:100%}
.bc-preview{padding:14px;background:var(--raise);border-radius:12px;margin:12px 0}
.bc-preview .bubble:empty:before{content:'Type a message to preview it here.';opacity:.65}
.bc-preview .bubble{max-height:300px;overflow:auto}
.bc-preview .bubble a{text-decoration:underline;color:inherit}
.bc-compose select,.bc-compose input[type=text]{width:100%}
</style>"""

_BC_SCRIPT = """<script>
(function(){
  if(document.getElementById('bc-busy')){
    const timer = setTimeout(()=>location.reload(), 6000);
    for (const evt of ['input','pointerdown','keydown']) document.addEventListener(evt,()=>clearTimeout(timer), {once:true});
  }
  const tags = new Set('B STRONG I EM U INS S STRIKE DEL CODE PRE BLOCKQUOTE A'.split(' '));
  function copy(from, into) {
    for(const node of from.childNodes) {
      if(node.nodeType === 3) {into.append(node.data);continue;}
      if(node.nodeType !== 1) continue;
      if(!tags.has(node.tagName)){into.append(node.textContent);continue;}
      const el = document.createElement(node.tagName.toLowerCase());
      if(node.tagName === 'A') el.title = node.getAttribute('href') || '';
      copy(node, el);
      into.append(el);
    }
  }
  document.querySelectorAll('[data-bc-preview]').forEach(box=>{
    const field = box.closest('form').querySelector('textarea');
    function draw(){
      const template = document.createElement('template');
      template.innerHTML = field.value;
      box.replaceChildren();
      copy(template.content,box);
    }
    field.addEventListener('input',draw);
    draw();
  });
  document.querySelectorAll('form[data-bc-delete]').forEach(form=>{
    form.onsubmit = () => confirm('Delete this broadcast from up to '+form.dataset.bcDelete+' chats? This cannot be undone.');
  });
})();
</script>"""

_PREVIEW = ('<div class="bc-preview"><b>Live preview</b><p class="hint">Custom emoji use their fallback here. '
            'Choose One user to test the final appearance in Telegram.</p>'
            '<div class="bubble" data-bc-preview></div></div>')


def compose_tools():
    options, seen = [], set()
    logo = theme.brand_id({"name": "ChatGPT"})
    if logo and logo.isdecimal():
        options.append(f'<option value="{logo}" data-glyph="🔹">ChatGPT</option>')
        seen.add(logo)
    for slot in ["gemini", *theme.SLOTS]:
        emoji_id = theme.emoji_id(slot)
        if not emoji_id or not emoji_id.isdecimal() or emoji_id in seen:
            continue
        seen.add(emoji_id)
        name = theme.SLOT_LABEL.get(slot, "Gemini")
        fallback = theme.GLYPH[slot]
        options.append(f'<option value="{emoji_id}" data-glyph="{e(fallback)}">{e(fallback)} {e(name)}</option>')
    return ('<div class="compose-tools" role="group" aria-label="Telegram formatting">'
            '<button type="button" data-tag="b" aria-label="Bold"><b>B</b></button>'
            '<button type="button" data-tag="i" aria-label="Italic"><i>I</i></button>'
            '<button type="button" data-tag="code" aria-label="Code">&lt;/&gt;</button>'
            '<button type="button" data-tag="blockquote" aria-label="Quote">Quote</button>'
            '<select aria-label="Insert premium emoji"><option value="">Premium emoji</option>'
            + "".join(options) + '</select><small></small></div>')


def _product_alert_entry(x, row):
    manager = x.alerts
    remaining = row["sent"] - row["deleted"]
    running = row["id"] in manager.active
    stamp = datetime.fromtimestamp(row["created"], timezone.utc).strftime("%d %b %Y · %H:%M UTC")
    status = [f'{row["sent"]:,} delivered']
    if row["action"] == "edit":
        status.append(f'{row["changed"]:,} edited')
    if row["deleted"]:
        status.append(f'{row["deleted"]:,} deleted')
    if row["expired"]:
        status.append(f'{row["expired"]:,} expired')
    if row["failed"]:
        status.append(f'{row["failed"]:,} failed')
    if not row["done"]:
        status.append(f'{row["checked"]:,} of {row["total"]:,} checked' if running or manager.busy else "Interrupted")
    if row.get("correction"):
        status.append("Logo correction")
    if row.get("parent"):
        status.append("Resent copy")
    if row.get("resent"):
        status.append("Resend requested")
    name = row["product_name"]
    url = x.p + "/broadcast/alerts"
    fields = hidden(x.csrf, bid=row["id"], revision=row["revision"])
    text = row["text"]
    out = (f'<details class="panel bc-entry pa-entry"><summary>{product_icon(name, x.p)}'
           f'<span class="pa-info"><small>{e(row["audience"])} · {stamp}</small>'
           f'<strong>{e(name)}</strong><small>{" · ".join(status)}</small></span>{ic("down")}</summary>'
           f'<div class="bubble">{e(broadcasts.plain(text))}</div>')
    if row.get("mixed"):
        out += '<p class="hint">Only some copies were edited. Retry to update the remaining copies.</p>'
    if row.get("error"):
        out += f'<p class="hint">Last error · {e(row["error"])}</p>'
    if running or manager.busy:
        return out + '</details>'
    if remaining:
        limit = ('<p class="hint">Photo captions have a limit of 1,024 visible characters.</p>'
                 if row["has_photo"] else '')
        out += (f'<details><summary>Edit alert</summary><form method="post" action="{url}">{fields}'
                f'{compose_tools()}<textarea name="text" aria-label="Alert text" required maxlength="3500">{e(text)}</textarea>'
                f'{limit}{_PREVIEW}<label><input type="checkbox" name="confirm" value="yes" required>'
                f'Update the text in up to {remaining:,} chats and keep the product buttons</label>'
                '<button class="btn" name="action" value="edit">Save changes</button></form></details>')
    if row["sent"] and not row.get("resent"):
        out += (f'<details><summary>Resend with updated logo</summary><form method="post" action="{url}">{fields}'
                '<p>Rebuilds the alert from the current product, logo and template. Manual text edits will not carry over. '
                'Existing copies stay in place unless you delete them.</p>'
                f'<label><input type="checkbox" name="confirm" value="yes" required>Send a new copy to up to '
                f'{row["sent"]:,} original recipients who still have alerts on</label>'
                '<button class="btn" name="action" value="resend">Resend alert</button></form></details>')
    if remaining and broadcasts.can_delete(row["latest"]):
        out += (f'<details><summary>Delete for everyone</summary>'
                f'<form method="post" action="{url}" data-bc-delete="{remaining}">{fields}'
                f'<label><input type="checkbox" name="confirm" value="yes" required>Remove up to {remaining:,} saved copies '
                'less than 48 hours old. This cannot be undone.</label>'
                '<button class="btn r" name="action" value="delete">Delete alert</button></form></details>')
    elif remaining:
        out += '<p class="hint">The 48-hour deletion window has closed.</p>'
    return out + '</details>'


async def r_product_alerts(x, pg):
    manager = x.alerts
    rows, more = await manager.history(pg)
    url = x.p + "/broadcast/alerts"
    body = head("Product Alert History", "Automatic product alerts sent to private chats. Only saved deliveries appear here.",
                f'<div class="row"><a class="btn g s" href="{x.p}/broadcast">‹ Broadcast</a>'
                f'<a class="btn g s" href="{url}?page={pg}">Refresh</a></div>')
    if manager.busy or manager.active:
        body += '<p role="status" id="bc-busy">Updating deliveries…</p>'
    if manager.error:
        body += f'<div class="flash bad" role="alert">{e(manager.error)}</div>'
    if not rows:
        body += '<div class="panel">No recorded alerts yet. Earlier alerts without message IDs cannot be recovered.</div>'
    return _BC_STYLE + body + "".join(_product_alert_entry(x, r) for r in rows) + pager(url, pg, more) + _BC_SCRIPT


def _broadcast_entry(x, row):
    remaining = row["sent"] - row["deleted"]
    action = row["action"]
    verb = {"send": "Sending", "edit": "Editing", "delete": "Deleting", "scan": "Checking pins"}[action]
    sent = "matched" if row["recovered"] else "delivered"
    counts = [f'{row["sent"]:,} {sent}', f'{row["deleted"]:,} deleted']
    if row["pin"]:
        counts += [f'{row["pinned"]:,} pinned', f'{row["pin_failed"]:,} pin failures']
    if action == "edit":
        counts.append(f'{row["changed"]:,} updated')
    counts.append(f'{row["failed"]:,} failed')
    if row["expired"]:
        counts.append(f'{row["expired"]:,} expired')
    if row.get("error"):
        counts.append(e(row["error"]))
    if row["done"]:
        label = {"send":"Sent", "edit":"Edited", "delete":"Delete finished", "scan":"Pin scan"}[action]
        if row["failed"] or row["pin_failed"]:
            label = "Check results"
    else:
        label = verb if x.broadcasts.busy else "Interrupted"
        counts.append(f'{row["checked"]:,} of {row["total"]:,} checked')
    stamp = datetime.fromtimestamp(row["created"], timezone.utc).strftime("%d %b %Y · %H:%M UTC")
    details = " · ".join(counts)
    text = row["text"]
    snippet = broadcasts.plain(text)
    summary = (f'<summary><span class="pill nodot">{label}</span>{e(row["audience"])} · {stamp}'
               f'<div class="d">{e(snippet[:110])}{"…" if len(snippet)>110 else ""}</div>'
               f'<div class="d">{details}</div></summary>')
    fields = hidden(x.csrf, bid=row["id"], revision=row["revision"])
    buttons = ""
    if not x.broadcasts.busy and remaining:
        url = x.p + "/broadcast/manage"
        if not row["recovered"] and not row.get("product_alert"):
            buttons += (f'<details><summary>Edit broadcast</summary><form method="post" action="{url}">'
                        f'{fields}{compose_tools()}<textarea name="text" required maxlength="3500">{e(text)}</textarea>{_PREVIEW}'
                        f'<label><input type="checkbox" name="confirm" value="yes" required>Apply to {remaining:,} recorded messages</label>'
                        '<button class="btn" name="action" value="edit">Save changes</button></form></details>')
        if broadcasts.can_delete(row["latest"]):
            buttons += (f'<form method="post" action="{url}" data-bc-delete="{remaining}">{fields}'
                        f'<label><input type="checkbox" name="confirm" value="yes" required>'
                        f'Delete up to {remaining:,} copies of this message. Telegram skips messages 48 hours or older.</label>'
                        '<button class="btn r" name="action" value="delete">Delete for everyone</button></form>')
        else:
            buttons += '<p class="hint">The 48-hour deletion window has closed.</p>'
    note = (f'<p class="hint">Recovered from the {when(row["source"])} UTC broadcast. Only matched pins are listed.</p>'
            if row["recovered"] else '')
    if row.get("mixed"):
        note += '<p class="hint">Some edits failed. Recipients may see different versions. Retry the edit to update all remaining messages.</p>'
    if not row["done"] and not x.broadcasts.busy:
        note += '<p class="hint">Only saved receipts are available. Some messages may be missing.</p>'
    return (f'<details class="panel bc-entry">{summary}{note}'
            f'<div class="bubble">{e(snippet)}</div>{buttons}</details>')


async def _broadcast_history(x, pg):
    manager = x.broadcasts
    rows, more = await manager.history(pg)
    url = x.p + "/broadcast"
    body = (f'<div class="row" id="bc-history"><h2>Broadcast history</h2><a class="btn g s" href="{url}?page={pg}#bc-history">Refresh</a></div>'
            '<p class="hint">Open a broadcast to review, edit or delete its saved messages.</p>')
    if not rows:
        body += '<div class="panel">No broadcasts recorded on this page.</div>'
    for row in rows:
        body += _broadcast_entry(x, row)
    body += pager(url, pg, more)
    if pg or manager.busy:
        return body
    try:
        runs = await manager.legacy()
    except Exception:
        log.exception("Pinned broadcast audit unavailable")
        return body + '<p class="hint">Pinned broadcast lookup is temporarily unavailable.</p>'
    options = "".join(f'<option value="{e(r["id"])}">{when(r["at"])} UTC · {e(SEGMENT_LABELS[r["target"]])} · '
                      f'{e(r["detail"].removesuffix(" [pin]"))}</option>' for r in runs)
    recovery = '<p>No completed pinned broadcasts found in the previous 48 hours.</p>'
    if runs:
        recovery = (f'<form method="post" action="{url}/recover">{hidden(x.csrf)}'
                    '<p>Choose a previous pinned broadcast. Paste the complete original HTML or the exact visible text.</p>'
                    f'<select name="audit_id" required><option value="">Choose a broadcast</option>{options}</select>'
                    '<textarea name="text" required maxlength="3500" placeholder="Full original message"></textarea>'
                    '<p>Only the latest pin in each current segment member’s private chat can be matched. '
                    'The bot checks its own messages and the original send time. No messages will be changed during this scan.</p>'
                    '<button class="btn g">Scan pinned messages</button></form>')
    return body + f'<details class="panel bc-recovery"><summary>Recover an older pinned broadcast</summary>{recovery}</details>'


async def r_broadcast(x, pg=0):
    st = ""
    if x.broadcasts.busy:
        st = (f'<div class="panel" id="bc-busy">Broadcast operation in progress. '
              f'<a href="{x.p}/broadcast">Refresh progress</a></div>')
    elif x.broadcasts.error:
        st = f'<div class="flash bad">{e(x.broadcasts.error)}</div>'
    try:
        groups = list(x.group_targets())
    except Exception:
        groups = []
    gopts = "".join(f'<option value="{i}">{e(lbl)} · {e(cid)}</option>' for i, (lbl, cid, _t) in enumerate(groups))
    gsel = (f'<select name="group" id="bc-group">{gopts}<option value="custom">Another chat (enter ID below)</option></select>' if gopts
            else '<select name="group" id="bc-group"><option value="custom">Enter a chat ID below</option></select>')
    tabs = "".join(f'<label class="seg"><input type="radio" name="target" value="{v}"{" checked" if v == "all" else ""}><span>{ic(i)}{t}</span></label>'
                   for v, t, i in [("all", "Users (segment)", "users"), ("user", "One user", "search"), ("group", "Group or channel", "broadcast")])
    try:
        seg_counts = await x.db.segment_counts()
    except Exception:
        seg_counts = {}
    seg_opts = "".join(f'<option value="{k}">{e(lbl)} · {seg_counts.get(k, "?")} users</option>'
                       for k, lbl in SEGMENT_LABELS.items())
    css = ('<style>.segs{display:flex;gap:8px;flex-wrap:wrap;margin-bottom:16px}.seg input{position:absolute;opacity:0}.seg span{display:inline-flex;align-items:center;gap:8px;padding:9px 14px;border:1px solid var(--line2);border-radius:10px;cursor:pointer;font-weight:600;color:var(--tx2);background:var(--surface)}'
           '.seg input:checked+span{border-color:var(--ac);color:var(--ac);background:var(--ac-soft)}.seg input:focus-visible+span{outline:2px solid var(--ac);outline-offset:2px}.opt{display:none;margin-bottom:14px}.opt.on{display:block}</style>')
    js = ('<script>(function(){var r=document.querySelectorAll("input[name=target]"),o={all:document.getElementById("o-all"),user:document.getElementById("o-user"),group:document.getElementById("o-group")},cf=document.getElementById("bc-confirm"),'
          'g=document.getElementById("bc-group"),c=document.getElementById("bc-custom");function f(){var v=document.querySelector("input[name=target]:checked").value;for(var k in o){if(o[k])o[k].classList.toggle("on",k===v)}cf.style.display=v==="all"?"":"none";'
          'if(c)c.style.display=(v==="group"&&g.value==="custom")?"":"none"}[].forEach.call(r,function(i){i.addEventListener("change",f)});if(g)g.addEventListener("change",f);f()})();</script>')
    form = (f'{css}<form method="post" action="{x.p}/broadcast" class="panel bc-compose">{hidden(x.csrf)}<div class="ph-in"><div><h2>New message</h2><p>Choose an audience, then write your message.</p></div></div>'
            f'<div class="segs">{tabs}</div>'
            f'<div class="opt on" id="o-all"><select name="segment">{seg_opts}</select>'
            f'<p class="hint">Only users in this segment will receive the message.</p></div>'
            f'<div class="opt" id="o-user"><input name="user" placeholder="Telegram ID or @username" style="width:100%"></div>'
            f'<div class="opt" id="o-group">{gsel}<div style="margin-top:10px"><input name="chat_id" id="bc-custom" placeholder="-1001234567890 or @channelname" style="width:100%;display:none"></div>'
            f'<p class="hint">The bot must be an admin of the group or channel, with permission to post.</p></div>'
            f'<div class="composer"><div>{compose_tools()}<textarea name="text" aria-label="Broadcast message" placeholder="Write a message or paste Telegram HTML" maxlength="3500" required></textarea></div>{_PREVIEW}</div>'
            f'<div class="row"><label class="mu"><input type="checkbox" name="pin" value="1">Pin this message</label>'
            f'<label class="mu"><input type="checkbox" name="pin_loud" value="1">Notify members when pinned</label></div>'
            f'<div class="row"><label class="mu" id="bc-confirm"><input type="checkbox" name="confirm">I confirm this goes to the selected segment</label><button class="btn">Send</button></div></form>{js}')
    return (_BC_STYLE + head("Broadcast", "Send a message and manage past deliveries.",
                            f'<div class="row"><a class="btn g s" href="{x.p}/broadcast/alerts">Product Alert History</a>'
                            '<a class="btn g s" href="#bc-history">View history ↓</a></div>') +
            st + form + await _broadcast_history(x, pg) + _BC_SCRIPT)


async def r_audit(x, pg=0):
    rows_ = await x.db.list_audit(PAGE + 1, pg * PAGE)
    more = len(rows_) > PAGE
    rows = [[when(a["at"]), f'<span class="pill info nodot">{e(a["actor"])}</span>', f'<b>{e(a["action"])}</b>', e(a["target"]), f'<span class="mu">{e(a["detail"])}</span>'] for a in rows_[:PAGE]]
    return head("Audit log", "Every admin action from the bot and this panel. Times are UTC.") + table(["When", "Actor", "Action", "Target", "Detail"], rows, "No actions logged yet") + pager(f"{x.p}/audit", pg, more)


# ───────────────────────── actions (pure-ish: return (message, ok)) ─────────────────────────
def parse_dec(v, lo=Decimal("0")) -> Decimal | None:
    try:
        d = Decimal(str(v).strip())
        return d if d.is_finite() and d >= lo else None
    except Exception:
        return None


async def act_balance(x, uid: int, form: dict):
    amt = parse_dec(form.get("amount"), Decimal("0.01"))
    if amt is None:
        return "Enter a valid amount.", False
    op = "add" if form.get("op") == "add" else "deduct"
    raw = str(form.get("reason", ""))
    rop, _, reason = raw.partition(":")
    note = str(form.get("note", "")).strip()[:120]
    if rop != op or reason not in REASONS[op]:
        return "Pick a reason for this change.", False
    if reason.startswith("Other") and not note:
        return "Write a short note for “Other”.", False
    usd = (amt / RATE["inr"] if form.get("unit") == "inr" else amt).quantize(SIX, rounding=ROUND_DOWN)
    sign = 1 if op == "add" else -1
    try:
        nb = await x.db.adjust_balance(uid, usd * sign)
    except Exception as ex:
        return ("Insufficient balance to deduct." if "insufficient" in str(ex) else f"Failed: {str(ex)[:100]}"), False
    label = reason if not reason.startswith("Other") else "Other"
    detail = f"${money(usd)} · {label}" + (f" · {note}" if note else "")
    await x.db.audit("web", "balance_add" if sign > 0 else "balance_deduct", uid, detail)
    if form.get("notify"):
        why = ""
        if form.get("show_reason"):
            why = f"\nReason  <b>{e(note if label == 'Other' else label)}</b>" + (f"\n<i>{e(note)}</i>" if note and label != "Other" else "")
        try:
            if sign > 0:
                await x.bot.send_message(uid, f"{x.E('success')} <b>Wallet credited</b>\nAdded  <b>{both(usd)}</b>\nBalance  <b>{both(nb, up=False)}</b>{why}")
            else:
                await x.bot.send_message(uid, f"{x.E('warning')} <b>Wallet debited</b>\nDeducted  <b>{both(usd)}</b>\nBalance  <b>{both(nb, up=False)}</b>{why}")
        except Exception:
            pass
    return f"Done. New balance {both(nb, up=False)}", True


async def act_settings(x, form: dict):
    cur = C.runtime_values()
    changes = {}
    for k, (t, label, _h) in C.RUNTIME.items():
        if k not in form:
            continue
        val = str(form[k]).strip()
        if k == "INVITE_REWARD" and not C.valid_reward(val):
            return "Use a positive USDT amount with up to six decimals.", False
        if t == "dec" and parse_dec(val) is None:
            return f"“{label}” must be a number.", False
        if t == "str" and not val and k not in ("SUPPORT_USERNAME", "DEPOSIT_INFO"):
            return f"“{label}” can't be empty.", False
        new = (val in ("1", "true", "True")) if t == "flag" else val
        if new != cur[k]:
            changes[k] = "1" if new is True else "0" if new is False else val
    for k, v in changes.items():
        await x.set_runtime(k, v, "web")
    return f"Saved ({len(changes)} changed).", True


async def act_screen(x, sid: str, form: dict):
    if sid not in S.REG:
        return "Unknown screen.", False
    text = (form.get("text") or "").replace("\r\n", "\n").strip()
    err = S.check_html(text)
    if err:
        return err, False
    if text != S.default_text(sid):
        S.set_text(sid, text)
    else:
        S.OVR.get(sid, {}).pop("text", None)
    for key in S.REG[sid]["buttons"]:
        v = (form.get(f"btn_{key}") or "").strip()
        if not v or len(v) > 40 or "\n" in v:
            return f"Button “{key}” must be 1–40 characters.", False
        if v == S.default_label(sid, key):
            S.OVR.get(sid, {}).get("buttons", {}).pop(key, None)
        else:
            S.set_label(sid, key, v)
        # show / hide
        if S.can_hide(sid, key) and (f"show_{key}" in form) == (not S.visible(sid, key)):
            S.toggle_hidden(sid, key)
        # icon on / off
        if (f"icon_{key}" in form) != S.icon_is_on(sid, key):
            S.toggle_icon(sid, key)
    if not S.is_custom(sid):
        S.reset(sid)
    await S.save(x.db)
    await x.db.audit("web", "screen_save", sid)
    unk = S.unknown_vars(sid, text)
    return "Saved." + (f" Unknown placeholders: {', '.join(unk)}" if unk else ""), not unk


async def act_promo_new(x, form: dict):
    code = (form.get("code") or "").strip().upper()
    if code == "RANDOM":
        code = "".join(random.choice("ABCDEFGHJKLMNPQRSTUVWXYZ23456789") for _ in range(8))
    if not re.fullmatch(r"[A-Z0-9_-]{3,32}", code):
        return "Code: 3-32 chars (A-Z, 0-9, - _).", False
    inr_amt = parse_dec(form.get("amount"), Decimal("0.01"))
    uses = int(form["uses"]) if str(form.get("uses", "")).isdigit() and int(form["uses"]) > 0 else None
    if inr_amt is None or uses is None:
        return "Enter a valid bonus and number of uses.", False
    usd = (inr_amt / RATE["inr"]).quantize(SIX, rounding=ROUND_DOWN)
    if usd <= 0:
        return "Bonus too small for the current rate.", False
    days = int(form["days"]) if str(form.get("days", "")).isdigit() and int(form["days"]) > 0 else None
    exp = (datetime.now(timezone.utc) + timedelta(days=days)).isoformat() if days else None
    try:
        await x.db.create_promo(code, usd, uses, exp)
    except Exception as ex:
        return ("Code already exists." if "23505" in str(ex) or "duplicate" in str(ex).lower() else f"Failed: {str(ex)[:100]}"), False
    await x.db.audit("web", "promo_create", code, f"₹{inr_amt} x{uses}")
    return f"Created {code}.", True


# ───────────────────────── aiohttp wiring ─────────────────────────
def setup(app: web.Application, ctx):
    """ctx needs: db, bot, get_products, MARKUPS, markup, set_runtime, E."""
    P = C.ADMIN_WEB_PATH
    secure = C.BASE_URL.startswith("https")
    ctx.p = P
    ctx.bg = set()
    ctx.alerts = ProductAlerts(ctx.db, ctx.bot)
    ctx.broadcasts = getattr(ctx, "broadcasts", None) or broadcasts.Manager(ctx.db, ctx.bot)

    def views(request):
        tok = request.cookies.get("adm")
        return SimpleNamespace(db=ctx.db, bot=ctx.bot, broadcasts=ctx.broadcasts, alerts=ctx.alerts,
                               render_alert=getattr(ctx, "render_alert", None), get_products=ctx.get_products,
                               MARKUPS=ctx.MARKUPS, markup=ctx.markup, set_runtime=ctx.set_runtime,
                               E=ctx.E, p=P, csrf=csrf_for(tok) if tok else "", group_targets=getattr(ctx, "group_targets", lambda: []))

    def authed(fn, *, upload=False):
        async def wrap(request):
            tok = request.cookies.get("adm")
            if not valid_token(tok):
                raise web.HTTPFound(f"{P}/login")
            x = views(request)
            with ExitStack() as files:
                form = {}
                if request.method == "POST":
                    if upload:
                        # Raise the size limit only for this authenticated upload route.
                        limit = source_sale.MAX_ZIP_BYTES + 64 * 1024
                        if request.content_type != "multipart/form-data":
                            flash_redirect("/source", "Select a ZIP file to upload.", False)
                        try:
                            if (request.content_length or 0) > limit:
                                raise web.HTTPRequestEntityTooLarge(max_size=limit, actual_size=request.content_length)
                            parts = await request.clone(client_max_size=limit).post()
                        except web.HTTPRequestEntityTooLarge:
                            flash_redirect("/source", "The ZIP exceeds the 50 MB upload limit.", False)
                        except (ValueError, LookupError, AssertionError):
                            flash_redirect("/source", "Invalid upload. Choose the ZIP again.", False)
                        for part in parts.values():
                            if isinstance(part, web.FileField):
                                files.callback(part.file.close)
                        x.archive = parts.get("archive")
                    else:
                        parts = await request.post()
                    form = {k: v for k, v in parts.items() if isinstance(v, str)}
                    if not hmac.compare_digest(form.get("csrf", "").encode(), x.csrf.encode()):
                        return web.Response(status=403, text="Bad CSRF token. Reload the page and try again.")
                try:
                    return await fn(request, x, form)
                except web.HTTPException:
                    raise
                except Exception:
                    log.exception("web admin error")
                    return html_resp(page("Error", head("Something went wrong", "Check the server logs. The action may not have been applied."), "", x.csrf, prefix=P), 500)
        return wrap

    def html_resp(body, status=200):
        r = web.Response(text=body, status=status, content_type="text/html")
        r.headers.update({"X-Frame-Options": "DENY", "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer", "Cache-Control": "no-store",
                          "Content-Security-Policy": "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; img-src 'self' data:; frame-ancestors 'none'"})
        return r

    def flash_redirect(path, msg, ok=True):
        from urllib.parse import quote
        raise web.HTTPFound(f"{P}{path}{'&' if '?' in path else '?'}m={quote(msg)}&ok={1 if ok else 0}")

    def render(request, x, title, body, active):
        m = request.query.get("m", "")
        return html_resp(page(title, body, active, x.csrf, m, request.query.get("ok") == "0", P))

    def pgn(request):
        try:
            return max(0, int(request.query.get("page", 0)))
        except ValueError:
            return 0

    # ---- login / logout
    async def login_get(request):
        err = request.query.get("e", "")
        errbox = f'<div class="flash bad inline" role="alert">{e(err)}</div>' if err else ""
        bn = e(C.BOT_NAME)
        body = (f'<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta name="robots" content="noindex">'
                f'<title>Sign in · {bn}</title>{THEME_JS}{ui_files(P)}</head><body>'
                f'<main class="auth"><section class="box"><div class="brand"><img src="{P}/ui/mark.svg" width="40" alt="">'
                f'<div><b>{bn}</b><small>Admin panel</small></div></div>'
                f'<h1>Admin sign in</h1><p class="sub">Enter your password to manage your store.</p>{errbox}'
                f'<form method="post" action="{P}/login"><label for="pw">Admin password</label>'
                f'<div class="password"><input id="pw" type="password" name="password" placeholder="Enter your password" autocomplete="current-password" autofocus required>'
                f'<button type="button" id="reveal" class="ib" aria-label="Show password" aria-pressed="false">{ic("eye")}</button></div>'
                f'<button class="btn">{ic("lock")}Sign in</button></form></section></main></body></html>')
        return html_resp(body)

    async def login_post(request):
        ip = _ip(request)
        f = _FAILS.get(ip)
        if f and time.time() - f[1] > 600:
            _FAILS.pop(ip, None)
            f = None
        if f and f[0] >= 5:
            raise web.HTTPFound(f"{P}/login?e=Too+many+attempts.+Try+again+in+10+minutes.")
        data = await request.post()
        pw = str(data.get("password", ""))
        if not hmac.compare_digest(hashlib.sha256(pw.encode()).digest(), hashlib.sha256(C.ADMIN_WEB_PASSWORD.encode()).digest()):
            cur = _FAILS.setdefault(ip, [0, time.time()])
            cur[0] += 1
            await asyncio.sleep(1)
            raise web.HTTPFound(f"{P}/login?e=Wrong+password")
        _FAILS.pop(ip, None)
        resp = web.HTTPFound(P + "/")
        resp.set_cookie("adm", make_token(), max_age=7 * 86400, httponly=True, samesite="Strict", secure=secure, path="/")
        await ctx.db.audit("web", "login", ip)
        raise resp

    async def logout(request, x, form):
        resp = web.HTTPFound(f"{P}/login")
        resp.del_cookie("adm", path="/")
        raise resp

    # ---- read pages
    async def h_dash(request, x, form):
        days = reporting_days(request, dashboard=True)
        rank = request.query.get("rank")
        if rank not in ("sales", "units", "all"):
            rank = "sales"
        if request.query.get("export") == "csv":
            series = await x.db.series(days)
            window = f"{days}d" if days else "all"
            await x.db.audit("web", "sales_export", str(days or "all"), "Daily totals")
            return web.Response(body=report_csv(series), content_type="text/csv", charset="utf-8", headers={
                "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
                "Content-Disposition": f'attachment; filename="sales-{series[-1]["day"]}-{window}.csv"'})
        return render(request, x, "Dashboard", await r_dashboard(x, days, rank), "")

    async def h_users(request, x, form):
        return render(request, x, "Users", await r_users(x, request.query.get("q", ""), pgn(request), request.query.get("banned", ""),
                                                         reporting_days(request)), "users")

    async def h_user(request, x, form):
        try:
            uid = int(request.match_info["uid"])
        except ValueError:
            raise web.HTTPNotFound()
        return render(request, x, "User", await r_user(x, uid), "users")

    async def h_orders(request, x, form):
        return render(request, x, "Orders", await r_orders(x, request.query.get("status", ""), request.query.get("q", ""), pgn(request)), "orders")

    async def h_deposits(request, x, form):
        if request.query.get("export") == "csv":
            report = await D.Report.load(x.db, request.query)
            label = "depositors" if report.people else "transactions"
            await x.db.audit("web", "deposit_export", label, f"{len(report.rows)} rows")
            return web.Response(body=report.csv(), content_type="text/csv", charset="utf-8", headers={
                "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff",
                "Content-Disposition": f'attachment; filename="{label}-{datetime.now(D.TZ):%Y-%m-%d}.csv"'})
        return render(request, x, "Deposits", await r_deposits(x, request.query, pgn(request)), "deposits")

    async def h_source(request, x, form):
        body = await r_source(x)
        if "m" in request.query:
            body += '<script>history.replaceState(null, "", location.pathname)</script>'
        if request.query.get("ok") == "0" and request.query.get("m"):
            body = (f'<div class="zip-state error" role="alert"><strong>Action failed</strong>'
                    f'<small>{e(request.query["m"])}</small></div>' + body)
        return render(request, x, "Source Code", body, "source")

    async def p_source_upload(request, x, form):
        recipient = form.get("admin_id", "")
        if recipient not in {str(uid) for uid in C.ADMIN_IDS if uid > 0}:
            flash_redirect("/source", "Select a configured Telegram admin.", False)
        if not isinstance(x.archive, web.FileField):
            flash_redirect("/source", "Choose a ZIP file before uploading.", False)
        try:
            item = await source_sale.upload_zip(x.db, x.bot, x.archive, int(recipient), form.get("revision"))
        except source_sale.ListingError as exc:
            flash_redirect("/source", str(exc), False)
        await x.db.audit("web", "source_upload", item["edition"], item["filename"])
        flash_redirect("/source", "ZIP uploaded as a draft. Review the price and terms before publishing.")

    async def p_source(request, x, form):
        announce = getattr(ctx, "announce_source", None)
        notify = bool(announce and form.get("action") in ("publish", "announce") and source_audience())
        try:
            item = await source_sale.configure(x.db, form, notify=notify)
        except source_sale.ListingError as exc:
            flash_redirect("/source", str(exc), False)
        if notify:
            task = asyncio.create_task(announce(x.bot, item))
            ctx.bg.add(task)
            task.add_done_callback(ctx.bg.discard)
        await x.db.audit("web", "source_" + form["action"], item["edition"], item["price"])
        message = "Published in the Telegram shop." if item["published"] else "Saved as a draft. The category is hidden."
        if notify:
            message += " Release alerts queued."
        flash_redirect("/source", message)

    async def h_inventory(request, x, form):
        key = request.query.get("key", "")
        try:
            body = await r_inventory(x, key, request.query.get("supplier", ""),
                                     request.query.get("q", "").strip(), request.query.get("stock", ""))
        except stock.StockError as exc:
            body = head("My products", e(exc))
        return render(request, x, "My products", body, "inventory")

    async def p_inventory(request, x, form):
        action, key = form.get("action", ""), form.get("key", "")
        try:
            result = await stock.manage(x.db, "web", action, key, form)
        except stock.StockError as exc:
            target = "?key=new" if action == "create" else ("?key="+key if stock.KEY.fullmatch(key) else "")
            flash_redirect("/inventory"+target, str(exc), False)
        flash_redirect("/inventory?key="+result["key"], stock.result_text(action, result))

    async def h_pricing(request, x, form):
        return render(request, x, "Pricing", await r_pricing(x), "pricing")

    async def h_settings(request, x, form):
        return render(request, x, "Settings", await r_settings(x), "settings")

    async def h_screens(request, x, form):
        sid = request.match_info.get("sid", "")
        if sid and sid not in S.REG:
            raise web.HTTPNotFound()
        return render(request, x, "Screens", await r_screens(x, sid), "screens")

    async def h_promos(request, x, form):
        return render(request, x, "Promo codes", await r_promos(x), "promos")

    async def h_broadcast(request, x, form):
        return render(request, x, "Broadcast", await r_broadcast(x, pgn(request)), "broadcast")

    async def h_product_alerts(request, x, form):
        return render(request, x, "Product Alert History", await r_product_alerts(x, pgn(request)), "broadcast")

    async def h_audit(request, x, form):
        return render(request, x, "Audit log", await r_audit(x, pgn(request)), "audit")

    # ---- actions
    async def p_balance(request, x, form):
        uid = int(request.match_info["uid"])
        msg, ok = await act_balance(x, uid, form)
        flash_redirect(f"/users/{uid}", msg, ok)

    async def p_ban(request, x, form):
        uid = int(request.match_info["uid"])
        ban = form.get("ban") == "1"
        await x.db.update_user(uid, {"is_banned": ban})
        await x.db.audit("web", "ban" if ban else "unban", uid)
        flash_redirect(f"/users/{uid}", "User banned." if ban else "User unbanned.")

    async def p_rate(request, x, form):
        r = parse_dec(form.get("rate"), Decimal("1"))
        if r is None:
            flash_redirect("/pricing", "Enter a valid rate.", False)
        await x.db.set_setting("inr_per_usd", r)
        RATE["inr"] = r
        await x.db.audit("web", "rate", "", str(r))
        flash_redirect("/pricing", f"Rate set: ₹{r.normalize():f} = $1")

    async def p_markup(request, x, form):
        r = parse_dec(form.get("pct"))
        if r is None:
            flash_redirect("/pricing", "Enter a valid percentage.", False)
        await x.set_runtime("MARKUP_PERCENT", str(r), "web")
        flash_redirect("/pricing", f"Default markup {r.normalize():f}%")

    async def p_prod(request, x, form):
        key = form.get("key", "")
        mode = form.get("mode", "percent")
        if stock.local(key):
            flash_redirect("/inventory", "Edit the fixed price in My products.", False)
        raw = form.get("value", form.get("pct", "")).strip()
        if mode not in ("percent", "fixed") or not key:
            flash_redirect("/pricing", "Choose a product and price type.", False)
        if mode == "fixed":
            if not re.fullmatch(r"[0-9]{1,8}(?:\.[0-9]{1,6})?", raw) or Decimal(raw) <= 0:
                flash_redirect("/pricing", "Enter a positive unit price in USDT with up to 6 decimals.", False)
        elif not re.fullmatch(r"[0-9]{1,6}(?:\.[0-9]{1,2})?", raw):
            flash_redirect("/pricing", "Enter a markup of 0–999999.99% with up to 2 decimals.", False)
        await pricing.save(x.db, x.MARKUPS, key, mode, Decimal(raw))
        label = pricing.label(key, x.MARKUPS, C.MARKUP_PERCENT)
        await x.db.audit("web", "fixed_price" if mode == "fixed" else "markup", key, label)
        flash_redirect("/pricing", f"{key} · {label}")

    async def p_prod_del(request, x, form):
        key = form.get("key", "")
        if not key or stock.local(key):
            flash_redirect("/pricing", "Choose a supplier product.", False)
        await pricing.save(x.db, x.MARKUPS, key, "reset")
        await x.db.audit("web", "markup_reset", key)
        flash_redirect("/pricing", f"{key} · back to default")

    async def p_settings(request, x, form):
        msg, ok = await act_settings(x, form)
        flash_redirect("/settings", msg, ok)

    async def p_screen(request, x, form):
        sid = request.match_info["sid"]
        msg, ok = await act_screen(x, sid, form)
        flash_redirect(f"/screens/{sid}", msg, ok)

    async def p_screen_reset(request, x, form):
        sid = request.match_info["sid"]
        if sid in S.REG:
            S.reset(sid)
            await S.save(x.db)
            await x.db.audit("web", "screen_reset", sid)
        flash_redirect(f"/screens/{sid}", "Reset to default.")

    async def p_promo_new(request, x, form):
        msg, ok = await act_promo_new(x, form)
        flash_redirect("/promos", msg, ok)

    async def p_promo_toggle(request, x, form):
        code = request.match_info["code"]
        p = next((q for q in await x.db.list_promos(200) if q["code"] == code), None)
        if p:
            await x.db.set_promo_active(code, not p["active"])
            await x.db.audit("web", "promo_toggle", code)
        flash_redirect("/promos", "Updated.")

    async def p_promo_del(request, x, form):
        code = request.match_info["code"]
        await x.db.delete_promo(code)
        await x.db.audit("web", "promo_delete", code)
        flash_redirect("/promos", f"Deleted {code}.")

    async def p_product_alert(request, x, form):
        path = "/broadcast/alerts"
        action = form.get("action")
        if action not in ("edit", "delete", "resend") or form.get("confirm") != "yes":
            flash_redirect(path, "Confirm this action first.", False)
        manager = x.alerts
        try:
            row = await manager.load(form.get("bid", ""), form.get("revision", ""), allow_deleted=action == "resend")
            text = form.get("text", "").strip()
            if action == "edit":
                error = S.check_html(text)
                if error or not broadcasts.plain(text):
                    raise broadcasts.InvalidAction(error or "Enter a message.")
                if row["has_photo"] and len(broadcasts.plain(text)) > 1024:
                    raise broadcasts.InvalidAction("Photo captions must be 1,024 characters or shorter.")
            if action == "delete" and not broadcasts.can_delete(row["latest"]):
                raise broadcasts.InvalidAction("The deletion window has closed.")
            if action == "resend":
                if not x.render_alert or row.get("resent"):
                    raise broadcasts.InvalidAction("Resend is unavailable. Review the latest delivery.")
                manager.start(ctx.bg, manager.resend, row, x.get_products, x.render_alert)
            else:
                manager.start(ctx.bg, manager.change, row, action, text)
        except broadcasts.InvalidAction as exc:
            flash_redirect(path, str(exc), False)
        await x.db.audit("web", "product_alert_" + action + "_start", row["id"])
        flash_redirect(path, "Request accepted. Check delivery counts below.")

    async def p_manage_broadcast(request, x, form):
        action = form.get("action")
        if action not in ("edit", "delete") or form.get("confirm") != "yes":
            flash_redirect("/broadcast", "Confirm your changes first.", False)
        text = form.get("text", "").strip()
        if action == "edit":
            err = S.check_html(text)
            if err:
                flash_redirect("/broadcast", err, False)
        manager = x.broadcasts
        try:
            row = await manager.load(form.get("bid", ""), form.get("revision", ""))
            if action == "edit" and (row["recovered"] or row.get("product_alert")):
                raise broadcasts.InvalidAction("This message can only be deleted.")
            if action == "delete" and not broadcasts.can_delete(row["latest"]):
                raise broadcasts.InvalidAction("The deletion window has closed.")
            manager.start(ctx.bg, manager.change, row, action, text)
        except broadcasts.InvalidAction as exc:
            flash_redirect("/broadcast", str(exc), False)
        await x.db.audit("web", "webbc_" + action + "_start", row["id"])
        flash_redirect("/broadcast", "Updating messages. Refresh history to check progress.")

    async def p_recover_broadcast(request, x, form):
        text = form.get("text", "").strip()
        if not text or len(text) > 3500:
            flash_redirect("/broadcast", "Paste the full original broadcast.", False)
        try:
            x.broadcasts.start(ctx.bg, x.broadcasts.recover, form.get("audit_id", ""), text)
        except broadcasts.InvalidAction as exc:
            flash_redirect("/broadcast", str(exc), False)
        flash_redirect("/broadcast", "Checking pinned messages. Review the matches in history before deleting.")

    async def p_broadcast(request, x, form):
        text = (form.get("text") or "").strip()
        back = form.get("back", "")
        path = f"/users/{back}" if back.isdigit() else "/broadcast"
        target = form.get("target", "all")
        pin = form.get("pin") == "1"
        loud = form.get("pin_loud") == "1"
        err = S.check_html(text)
        if err:
            flash_redirect(path, err, False)
        if target == "user":
            q = (form.get("user") or "").strip().lstrip("@")
            uid = None
            if q.isdigit():
                uid = int(q) if await x.db.get_user(int(q)) else None
            elif q:
                uid = next((u["tg_id"] for u in await x.db.search_users(q, 10, 0, None) if str(u.get("username") or "").lower() == q.lower()), None)
            if uid is None:
                flash_redirect(path, "User not found. Use their Telegram ID or exact @username.", False)
            result = await x.broadcasts.single(text, uid, pin, loud)
            ok, pinned, er = result["sent"], result["pinned"], result.get("error", "Telegram error")
            await x.db.audit("web", "send_user", uid, (text[:60] + (" [pinned]" if pinned else "")) if ok else f"failed: {er}")
            if not ok:
                flash_redirect(path, f"Could not send: {er}. The user may have blocked the bot.", False)
            flash_redirect(path, "Message sent and pinned." if pinned else ("Message sent. Pinning failed: " + er if pin else "Message sent."), not (pin and not pinned))
        if target == "group":
            sel = form.get("group", "")
            chat, thread = None, None
            try:
                tg = list(x.group_targets())
            except Exception:
                tg = []
            if sel.isdigit() and int(sel) < len(tg):
                chat, thread = tg[int(sel)][1], tg[int(sel)][2]
            else:
                raw = (form.get("chat_id") or "").strip()
                chat = int(raw) if re.fullmatch(r"-?\d+", raw) else (raw if raw.startswith("@") else None)
            if chat is None:
                flash_redirect(path, "Choose a group or enter a valid chat ID.", False)
            result = await x.broadcasts.single(text, chat, pin, loud, thread)
            ok, pinned, er = result["sent"], result["pinned"], result.get("error", "Telegram error")
            await x.db.audit("web", "send_group", chat, (text[:60] + (" [pinned]" if pinned else "")) if ok else f"failed: {er}")
            if not ok:
                flash_redirect(path, f"Could not send: {er}. Is the bot an admin there?", False)
            flash_redirect(path, "Posted and pinned in the group." if pinned else ("Posted. Pinning failed: " + er + " (give the bot the Pin messages right)" if pin else "Posted in the group."), not (pin and not pinned))
        if target != "all" or not form.get("confirm"):
            flash_redirect(path, "Tick the confirmation box to send to the selected segment.", False)
        segment = form.get("segment", "")
        if segment not in SEGMENT_LABELS:
            flash_redirect(path, "Choose a valid segment.", False)
        try:
            x.broadcasts.start(ctx.bg, x.broadcasts.send, text, segment, pin, loud)
        except broadcasts.InvalidAction as exc:
            flash_redirect(path, str(exc), False)
        await x.db.audit("web", "webbc_send_start", segment, text[:80] + (" [pin]" if pin else ""))
        flash_redirect(path, "Broadcast started.")

    # Fixed public assets only. The admin also works with the storefront disabled.
    assets = {name: ASSETS / name for name in ("dm.woff2", "mark.svg", "brands.svg")}
    assets.update({name: UI / name for name in ("admin.css", "admin.js")})

    async def ui_asset(request):
        path = assets.get(request.match_info["name"])
        if not path:
            raise web.HTTPNotFound()
        return web.FileResponse(path, headers={"Cache-Control": "no-cache", "X-Content-Type-Options": "nosniff"})

    R = app.router
    R.add_get(P + "/ui/{name}", ui_asset)
    R.add_get(P + "/login", login_get)
    R.add_post(P + "/login", login_post)
    R.add_post(P + "/logout", authed(logout))
    R.add_post(P + "/source/upload", authed(p_source_upload, upload=True))
    for path, fn in [("", h_dash), ("/", h_dash), ("/users", h_users), ("/users/{uid}", h_user), ("/orders", h_orders), ("/deposits", h_deposits),
                     ("/source", h_source), ("/inventory", h_inventory), ("/pricing", h_pricing), ("/settings", h_settings), ("/screens", h_screens), ("/screens/{sid}", h_screens), ("/promos", h_promos),
                     ("/broadcast", h_broadcast), ("/broadcast/alerts", h_product_alerts), ("/audit", h_audit)]:
        R.add_get(P + path, authed(fn))
    for path, fn in [("/users/{uid}/balance", p_balance), ("/users/{uid}/ban", p_ban), ("/source", p_source), ("/inventory", p_inventory), ("/pricing/rate", p_rate), ("/pricing/markup", p_markup),
                     ("/pricing/product", p_prod), ("/pricing/product/del", p_prod_del), ("/settings", p_settings), ("/screens/{sid}", p_screen),
                     ("/screens/{sid}/reset", p_screen_reset), ("/promos/new", p_promo_new), ("/promos/{code}/toggle", p_promo_toggle),
                     ("/promos/{code}/delete", p_promo_del), ("/broadcast", p_broadcast),
                     ("/broadcast/alerts", p_product_alert), ("/broadcast/manage", p_manage_broadcast), ("/broadcast/recover", p_recover_broadcast)]:
        R.add_post(P + path, authed(fn))
    log.info("Web admin panel enabled at %s", P)
