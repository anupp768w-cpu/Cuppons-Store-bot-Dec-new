"""Public Reseller REST API (v1).

Every bot user can create an API key in the bot (menu -> API) and then list products, check balance and place orders from
their own site / bot / script. Orders are paid from the user's bot wallet at the *API price*:

    API price = (normal bot price) x (1 - API_DISCOUNT %)        default 15 %

and never below the supplier cost (+ API_MIN_MARGIN %, default 0). All three numbers are editable in Admin -> Settings.

Files:  resellerapi.py (this)  ·  apidocs.html (documentation page, served at /api/docs)  ·  /api/openapi.json (OpenAPI 3 spec)
Needs webhook mode (a public URL), like the web admin panel.

Security notes
  * keys look like  chk_<43 random chars>; only their SHA-256 hash is stored, the key is shown once.
  * one key per user; regenerating revokes the old key at once.
  * per-key rate limit (API_RATE requests / minute), failed-key throttle per IP, max 5 orders in flight per user.
  * wallet is charged with the same atomic hold -> settle logic as the bot; a retry with the same client_ref can never double-charge.
Admin commands: /apiban <id> · /apiunban <id> · /apirevoke <id> · /apistats
"""
import asyncio
import hashlib
import html
import json
import logging
import re
import secrets
import time
import uuid
from collections import defaultdict, deque
from contextlib import suppress
from datetime import datetime, timezone
from decimal import ROUND_UP, Decimal
from pathlib import Path
from types import SimpleNamespace

from aiogram import Bot, F, Router
from aiogram.filters import Command, CommandObject
from aiogram.types import CallbackQuery, Message
from aiohttp import web

import config as C
import screens
import stock
import supplier_pricing as pricing
import theme as T
from cupponhub import delivery, uncertain, APIError, APIUncertain
from db import DBError
from fmt import usdt
from theme import btn, kb, nav

log = logging.getLogger("resellerapi")
router = Router()
SIX = Decimal("0.000001")
VERSION = "1.0.0"
MAX_INFLIGHT = 5          # parallel orders per user
FAIL_LIMIT = 30           # wrong keys per IP per 5 minutes

KEYS: dict[str, dict] = {}      # sha256(key) -> {"uid", "prefix", "created", "last", "calls"}
BY_USER: dict[int, str] = {}    # uid -> sha256(key)
BLOCKED: set[int] = set()
_dirty = {"v": False}
_hits: dict[str, deque] = defaultdict(deque)     # key hash -> request timestamps (last minute)
_fails: dict[str, deque] = defaultdict(deque)    # ip -> failed auth timestamps
_inflight: dict[int, int] = defaultdict(int)
_ban_cache: dict[int, tuple] = {}                # uid -> (is_banned, expires)
ctx = SimpleNamespace(db=None, supplier=None, get_products=None, markup=None, qty_limit=None, item_text=None,
                      notify_admins=None, is_admin=lambda uid: False, feed_purchase=None, bot=None)
_tasks: set = set()


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str, headers: dict | None = None, **extra):
        super().__init__(code)
        self.status, self.code, self.message, self.headers, self.extra = status, code, message, headers or {}, extra


def esc(x) -> str:
    return html.escape(str(x), quote=False)


def dstr(d) -> str:
    """Decimal -> plain string without exponent / trailing zeros ('1.02', '10')."""
    s = format(Decimal(str(d)).quantize(SIX).normalize(), "f")
    return s


def enabled() -> bool:
    return bool(C.API_ENABLED) and bool(C.BASE_URL)


def base_url() -> str:
    return C.BASE_URL + "/api/v1"


# ───────────────────────── pricing ─────────────────────────
def price_from_cost(cost, key: str | None, qty=1, *, fixed=None) -> Decimal:
    """API price for a supplier cost: bot price (with markup) minus the API discount, never below cost (+ min margin)."""
    cost = Decimal(cost)
    retail = fixed * qty if fixed is not None else ctx.markup(cost, key)
    price = (retail * (Decimal(100) - C.API_DISCOUNT) / 100).quantize(SIX, rounding=ROUND_UP)
    floor = (cost * (1 + C.API_MIN_MARGIN / 100)).quantize(SIX, rounding=ROUND_UP)
    return max(price, floor)


def total_for(p: dict, qty: int) -> Decimal:
    p = stock.source(p)
    if stock.local(p["key"]):
        return p["price"] * qty
    return price_from_cost(p["price"] * qty, p["key"], qty, fixed=pricing.FIXED.get(p["key"]))


def product_json(p: dict) -> dict:
    return {
        "key": p["key"], "name": T.nice(p["name"]), "category": T.category_of(p),
        "price_usd": dstr(total_for(p, 1)), "stock": max(int(p["stock"]), 0), "max_quantity": int(ctx.qty_limit(p)),
        "in_stock": p["stock"] > 0,
    }


# ───────────────────────── keys ─────────────────────────
def _hash(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


async def _save_keys():
    await ctx.db.set_setting("api_keys", json.dumps(KEYS))
    _dirty["v"] = False


async def _save_blocked():
    await ctx.db.set_setting("api_blocked", json.dumps(sorted(BLOCKED)))


async def create_key(uid: int) -> str:
    """New key for a user (the old one stops working). The plain key is returned ONCE and never stored."""
    old = BY_USER.pop(uid, None)
    if old:
        KEYS.pop(old, None)
    key = "chk_" + secrets.token_urlsafe(32)
    h = _hash(key)
    KEYS[h] = {"uid": uid, "prefix": key[:12], "suffix": key[-6:], "created": datetime.now(timezone.utc).isoformat(), "last": None, "calls": 0}
    BY_USER[uid] = h
    await _save_keys()
    return key


async def revoke_key(uid: int) -> bool:
    h = BY_USER.pop(uid, None)
    if not h:
        return False
    KEYS.pop(h, None)
    await _save_keys()
    return True


async def _load():
    for key, fn in (
        ("api_keys", lambda v: KEYS.update(json.loads(v))),
        ("api_blocked", lambda v: BLOCKED.update(int(x) for x in json.loads(v))),
    ):
        try:
            raw = await ctx.db.get_setting(key)
            if raw:
                fn(raw)
        except Exception:
            log.exception("could not load %s", key)
    BY_USER.update({int(v["uid"]): h for h, v in KEYS.items()})


async def _flush_loop():
    while True:
        await asyncio.sleep(90)
        if _dirty["v"]:
            try:
                await _save_keys()
            except Exception:
                log.exception("api usage flush")


# ───────────────────────── auth + rate limit ─────────────────────────
def _ip(request) -> str:
    return (request.headers.get("X-Forwarded-For", "").split(",")[0].strip() or request.remote or "?")


async def _banned(uid: int) -> bool:
    c = _ban_cache.get(uid)
    if c and c[1] > time.time():
        return c[0]
    u = await ctx.db.get_user(uid)
    b = bool(u and u.get("is_banned"))
    _ban_cache[uid] = (b, time.time() + 30)
    return b


async def authenticate(request, *, key=None) -> tuple[int, dict]:
    if not enabled():
        raise ApiError(503, "api_disabled", "The API is currently disabled.")
    ip = _ip(request)
    fl = _fails[ip]
    now = time.time()
    while fl and now - fl[0] > 300:
        fl.popleft()
    if len(fl) >= FAIL_LIMIT:
        raise ApiError(429, "too_many_failed_attempts", "Too many invalid API keys from this address. Try again in a few minutes.", {"Retry-After": "300"})
    if key is None:
        key = request.headers.get("X-API-Key", "").strip()
        if not key:
            auth = request.headers.get("Authorization", "")
            if auth.lower().startswith("bearer "):
                key = auth[7:].strip()
    if not key:
        raise ApiError(401, "missing_api_key", "Send your API key in the X-API-Key header.")
    h = _hash(key)
    rec = KEYS.get(h)
    if not rec:  # keys are looked up by their SHA-256 hash, the plain key is never stored
        fl.append(now)
        raise ApiError(401, "invalid_api_key", "This API key is not valid. Generate a new one in the bot.")
    return await authorize_key(h)


async def authorize_key(h: str) -> tuple[int, dict]:
    """Apply the same access rules to API calls and authenticated panel sessions."""
    if not enabled():
        raise ApiError(503, "api_disabled", "The API is currently disabled.")
    rec = KEYS.get(h)
    if not rec:
        raise ApiError(401, "invalid_api_key", "This key is no longer active.")
    uid = int(rec["uid"])
    if uid in BLOCKED or await _banned(uid):
        raise ApiError(403, "account_blocked", "This account is not allowed to use the API.")
    if C.MAINTENANCE:
        raise ApiError(503, "maintenance", "The store is under maintenance. Try again shortly.", {"Retry-After": "120"})
    if BY_USER.get(uid) != h:
        raise ApiError(401, "invalid_api_key", "This key is no longer active.")
    now = time.time()
    limit = max(1, int(C.API_RATE))
    q = _hits[h]
    while q and now - q[0] > 60:
        q.popleft()
    reset = int(60 - (now - q[0])) if q else 60
    hdr = {"X-RateLimit-Limit": str(limit), "X-RateLimit-Remaining": str(max(0, limit - len(q) - 1)), "X-RateLimit-Reset": str(reset)}
    if len(q) >= limit:
        hdr.update({"X-RateLimit-Remaining": "0", "Retry-After": str(max(1, reset))})
        raise ApiError(429, "rate_limited", f"Rate limit of {limit} requests per minute exceeded.", hdr)
    q.append(now)
    rec["calls"] = int(rec.get("calls", 0)) + 1
    rec["last"] = datetime.now(timezone.utc).isoformat()
    _dirty["v"] = True
    return uid, hdr


# ───────────────────────── core operations (no web framework in here) ─────────────────────────
def _status_of(row: dict) -> str:
    return {"completed": "completed", "failed": "failed", "pending": "processing", "review": "processing"}.get(row.get("status"), "processing")


def order_json(row: dict, with_items: bool = True) -> dict:
    st = _status_of(row)
    out = {
        "order_id": row["order_id"], "product": row.get("product_key"), "product_name": T.nice(row.get("product_name") or row.get("product_key") or ""),
        "quantity": int(row.get("quantity") or 0), "status": st,
        "total_usd": dstr(row["charged"] if (st == "completed" and row.get("charged") is not None) else (row.get("held") or 0)),
        "created_at": row.get("created_at"), "completed_at": row.get("completed_at"),
    }
    if st == "completed" and with_items:
        out["items"] = [i if stock.local(row.get("product_key")) else ctx.item_text(i) for i in (row.get("items") or [])]
    if st == "failed":
        out["error"] = (row.get("error") or "failed").split(":")[-1][:60]
    return out


async def op_purchase(uid: int, body: dict, idem_header: str | None, *, expected_total=None) -> tuple[int, dict]:
    key = body.get("product")
    qty = body.get("quantity", 1)
    ref = idem_header or body.get("client_ref")
    if not isinstance(key, str) or not key:
        raise ApiError(422, "invalid_request", "Field 'product' (string) is required.")
    if isinstance(qty, bool) or not isinstance(qty, int) or qty < 1:
        raise ApiError(422, "invalid_quantity", "Field 'quantity' must be a whole number of 1 or more.")
    if ref is not None and not (isinstance(ref, str) and re.fullmatch(r"[A-Za-z0-9_.:\-]{1,64}", ref)):
        raise ApiError(422, "invalid_client_ref", "client_ref / Idempotency-Key: 1-64 characters, letters, digits and _ . : - only.")

    idem = f"api-{uid}-{ref}" if ref else None
    if idem:  # retry of an order we already know -> same answer, nothing is charged again
        old = await ctx.db._req("GET", "/orders", params={"idem_key": f"eq.{idem}"})
        if old:
            row = old[0]
            if (row["tg_id"] != uid or row["quantity"] != qty
                    or not await stock.same_product(row, key, ctx.get_products)):
                raise ApiError(409, "client_ref_in_use", "This client_ref belongs to a different order.")
            code = 200 if row["status"] in ("completed", "failed") else 202
            return code, {"ok": True, "idempotent_replay": True, "order": order_json(row)}

    if _inflight[uid] >= MAX_INFLIGHT:
        raise ApiError(429, "too_many_concurrent_orders", f"At most {MAX_INFLIGHT} orders can be processed at the same time.", {"Retry-After": "3"})
    _inflight[uid] += 1
    try:
        return await _purchase_locked(uid, key, qty, idem, expected_total=expected_total)
    finally:
        _inflight[uid] -= 1


async def purchase_product(key: str, qty: int) -> dict:
    try:
        p = await stock.lookup(ctx.db, ctx.get_products, key)
    except Exception:
        raise ApiError(503, "supplier_unavailable", "The catalog is temporarily unavailable. Try again shortly.", {"Retry-After": "30"})
    p = stock.for_reseller(p)
    if not stock.visible_to_api(p):
        raise ApiError(404, "product_not_found", f"No product with key '{key}'.")
    if p["stock"] <= 0:
        raise ApiError(409, "out_of_stock", "This product is out of stock.")
    if qty > p["max"]:
        raise ApiError(422, "quantity_too_large", f"Maximum quantity per order for this product is {p['max']}.", max_quantity=p["max"])
    if qty > p["stock"]:
        raise ApiError(409, "insufficient_stock", f"Only {p['stock']} in stock.", stock=p["stock"])

    return p


async def _purchase_locked(uid: int, key: str, qty: int, idem: str | None, *, expected_total=None) -> tuple[int, dict]:
    p = await purchase_product(key, qty)
    source_key = stock.source(p)["key"]
    fixed = pricing.FIXED.get(key)
    held = total_for(p, qty)
    if expected_total is not None and held != expected_total:
        raise ApiError(409, "price_changed", "The price changed. Review the updated total before paying.")
    order_id = f"AP{datetime.now(timezone.utc):%y%m%d}{uuid.uuid4().hex[:12].upper()}"
    idem_key = idem or f"api-{order_id}"
    try:
        if stock.local(source_key):
            settled = await stock.buy(ctx.db, uid, p, qty, order_id, idem_key, api=True)
            if not settled["changed"]:
                return 200, {"ok": True, "idempotent_replay": True, "order": order_json(settled["order"])}
            charged = Decimal(str(settled["order"]["charged"]))
        else:
            reservation = await ctx.db.reserve(uid, order_id, idem_key, p, qty, held)
    except Exception as e:
        if "insufficient_balance" in str(e):
            bal = (await ctx.db.get_user(uid) or {}).get("balance") or 0
            raise ApiError(402, "insufficient_balance", "Not enough wallet balance.", required_usd=dstr(held), balance_usd=dstr(bal))
        if "stock_changed" in str(e) or "price_changed" in str(e):
            raise ApiError(409, "product_changed", "Stock or price changed. Refresh the product.")
        if "ref_conflict" in str(e):
            raise ApiError(409, "client_ref_in_use", "Reference already used for a different order.")
        raise ApiError(503, "reservation_unknown", "Check orders before retrying with the same client_ref.")
    if not stock.local(source_key):
        if not reservation["created"]:
            row = reservation["order"]
            return (200 if row["status"] in ("completed", "failed") else 202), {
                "ok": True, "idempotent_replay": True, "order": order_json(row)}

        async def review(reason):
            with suppress(Exception):
                await ctx.db.settle(order_id, "review", error=reason)
            await _admin(f"Reseller order {order_id} requires review. Check supplier ref {esc(idem_key)}.")
            return 202, {"ok": True, "order": order_json(reservation["order"])}

        try:
            o, items, cost = delivery(await ctx.supplier.purchase(key, qty, idem_key), qty)
            charged = min(price_from_cost(cost, key, qty, fixed=fixed), held)
        except APIError as e:
            if uncertain(e.status):
                return await review("Supplier outcome uncertain")
            try:
                await ctx.db.settle(order_id, "failed", error=f"{e.status}:{e.code}")
            except Exception:
                return await review("Unconfirmed refund")
            if e.status in (401, 402, 0):
                await _admin(f"Supplier HTTP {e.status}. Order {order_id} refunded.")
            if e.status == 404:
                raise ApiError(404, "product_not_found", "This product is no longer available.")
            if e.status == 409:
                raise ApiError(409, "out_of_stock", "Stock changed while ordering. Nothing was charged.")
            if e.status == 422:
                raise ApiError(422, "invalid_quantity", "The supplier rejected this quantity. Nothing was charged.")
            raise ApiError(503, "supplier_unavailable", "The supplier is busy right now. Nothing was charged. Try again shortly.", {"Retry-After": "10"})
        except Exception:
            return await review("Incomplete delivery or uncertain purchase")
        try:
            settled = await ctx.db.settle(order_id, "completed", items=items, cost=cost,
                                         charge=charged, supplier=o.get("order_id"))
        except Exception:
            return await review("Unconfirmed settlement")
    new_bal = settled.get("balance")
    if ctx.feed_purchase:
        with suppress(Exception):
            u = await ctx.db.get_user(uid) or {}
            asyncio.create_task(ctx.feed_purchase(u.get("first_name") or u.get("username") or "User", p, qty, charged))
    row = settled["order"]
    out = {"ok": True, "order": order_json(row)}
    if new_bal is not None:
        out["balance_usd"] = dstr(new_bal)
    return 200, out


async def _admin(text: str):
    if ctx.notify_admins and ctx.bot:
        with suppress(Exception):
            await ctx.notify_admins(ctx.bot, text)


# ───────────────────────── HTTP glue ─────────────────────────
def _json(data: dict, status: int = 200, headers: dict | None = None):
    return web.json_response(data, status=status, headers=headers, dumps=lambda o: json.dumps(o, default=str, ensure_ascii=False))


def _err(e: ApiError):
    return _json({"ok": False, "error": {"code": e.code, "message": e.message, **e.extra}}, e.status, e.headers)


PUBLIC = {"/api/v1/ping"}


@web.middleware
async def api_mw(request: web.Request, handler):
    try:
        if request.path.rstrip("/") in PUBLIC:
            if not enabled():
                raise ApiError(503, "api_disabled", "The API is currently disabled.")
            return await handler(request)
        uid, hdr = await authenticate(request)
        request["uid"] = uid
        resp = await handler(request)
        resp.headers.update(hdr)
        return resp
    except ApiError as e:
        return _err(e)
    except web.HTTPNotFound:
        return _err(ApiError(404, "not_found", "Unknown endpoint. See /api/docs."))
    except web.HTTPMethodNotAllowed:
        return _err(ApiError(405, "method_not_allowed", "This endpoint does not support that HTTP method."))
    except web.HTTPException as e:
        return _err(ApiError(e.status, "http_error", e.reason or "Error"))
    except Exception:
        log.exception("api unhandled")
        return _err(ApiError(500, "internal_error", "Something went wrong on our side. Please retry."))


async def h_ping(request):
    return _json({"ok": True, "service": "reseller-api", "version": VERSION, "time": datetime.now(timezone.utc).isoformat()})


async def h_me(request):
    uid = request["uid"]
    u = await ctx.db.get_user(uid) or {}
    rec = KEYS.get(BY_USER.get(uid, ""), {})
    return _json({"ok": True, "user_id": uid, "balance_usd": dstr(u.get("balance") or 0), "discount_percent": dstr(C.API_DISCOUNT),
                  "rate_limit_per_minute": int(C.API_RATE), "key_prefix": rec.get("prefix"), "key_created_at": rec.get("created")})


async def h_balance(request):
    u = await ctx.db.get_user(request["uid"]) or {}
    return _json({"ok": True, "balance_usd": dstr(u.get("balance") or 0)})


async def catalog():
    try:
        prods = [stock.for_reseller(p) for p in (await ctx.get_products()).values() if stock.visible_to_api(p)]
    except Exception:
        raise ApiError(503, "supplier_unavailable", "The catalog is temporarily unavailable. Try again shortly.", {"Retry-After": "30"})
    prods.sort(key=lambda p: (p["stock"] <= 0, p["name"].lower()))
    return prods


async def h_products(request):
    prods = await catalog()
    q = request.query
    if q.get("in_stock", "").lower() in ("1", "true", "yes"):
        prods = [p for p in prods if p["stock"] > 0]
    if q.get("category"):
        prods = [p for p in prods if T.category_of(p).lower() == q["category"].strip().lower()]
    if q.get("search"):
        s = q["search"].strip().lower()
        prods = [p for p in prods if s in f"{p['name']} {p['key']}".lower()]
    return _json({"ok": True, "discount_percent": dstr(C.API_DISCOUNT), "count": len(prods), "products": [product_json(p) for p in prods]})


async def h_product(request):
    key = request.match_info["key"]
    try:
        p = await stock.lookup(ctx.db, ctx.get_products, key, force=False)
    except Exception:
        raise ApiError(503, "supplier_unavailable", "The catalog is temporarily unavailable. Try again shortly.", {"Retry-After": "30"})
    p = stock.for_reseller(p)
    if not stock.visible_to_api(p):
        raise ApiError(404, "product_not_found", f"No product with key '{key}'.")
    return _json({"ok": True, "product": product_json(p)})


async def h_purchase(request):
    try:
        body = await request.json()
    except Exception:
        raise ApiError(400, "invalid_json", "The request body must be valid JSON.")
    if not isinstance(body, dict):
        raise ApiError(400, "invalid_json", "The request body must be a JSON object.")
    status, data = await op_purchase(request["uid"], body, request.headers.get("Idempotency-Key", "").strip() or None)
    return _json(data, status)


async def h_order(request):
    oid = request.match_info["order_id"]
    row = await ctx.db.get_order(oid) if re.fullmatch(r"[A-Za-z0-9_\-]{6,40}", oid) else None
    if not row or row["tg_id"] != request["uid"]:
        raise ApiError(404, "order_not_found", "No order with this id on your account.")
    return _json({"ok": True, "order": order_json(row)})


async def h_orders(request):
    try:
        limit = min(100, max(1, int(request.query.get("limit", 20))))
        offset = max(0, int(request.query.get("offset", 0)))
    except ValueError:
        raise ApiError(422, "invalid_request", "limit and offset must be whole numbers.")
    rows = await ctx.db.list_orders(request["uid"], limit, offset)
    return _json({"ok": True, "limit": limit, "offset": offset, "orders": [order_json(r, with_items=False) for r in rows]})


# ───────────────────────── docs + OpenAPI ─────────────────────────
DOCS_FILE = Path(__file__).parent / "apidocs.html"


def render_docs() -> str:
    t = DOCS_FILE.read_text(encoding="utf-8")
    rep = {"__API_BUTTON__": esc(screens.current_label("home", "api")),
           "__BASE__": base_url() if C.BASE_URL else "https://YOUR-DOMAIN/api/v1", "__DISC__": dstr(C.API_DISCOUNT), "__BOT__": esc(C.BOT_NAME),
           "__RATE__": str(int(C.API_RATE)), "__VERSION__": VERSION, "__INFLIGHT__": str(MAX_INFLIGHT)}
    for k, v in rep.items():
        t = t.replace(k, v)
    return t


def openapi() -> dict:
    err = {"$ref": "#/components/schemas/Error"}
    def resp(desc, schema=None):
        r = {"description": desc}
        if schema:
            r["content"] = {"application/json": {"schema": schema}}
        return r
    sec = [{"ApiKey": []}]
    errs = {c: resp(d, err) for c, d in {"401": "Missing or invalid API key", "403": "Account blocked", "429": "Rate limited", "503": "Unavailable / maintenance"}.items()}
    return {
        "openapi": "3.0.3",
        "info": {"title": f"{C.BOT_NAME} Reseller API", "version": VERSION,
                 "description": f"Order digital products from your own code. Resellers pay the normal bot price minus {dstr(C.API_DISCOUNT)}%. Human docs: /api/docs"},
        "servers": [{"url": base_url() if C.BASE_URL else "https://YOUR-DOMAIN/api/v1"}],
        "components": {
            "securitySchemes": {"ApiKey": {"type": "apiKey", "in": "header", "name": "X-API-Key"}},
            "schemas": {
                "Error": {"type": "object", "properties": {"ok": {"type": "boolean", "example": False}, "error": {"type": "object", "properties": {
                    "code": {"type": "string", "example": "insufficient_balance"}, "message": {"type": "string"}}}}},
                "Product": {"type": "object", "properties": {"key": {"type": "string"}, "name": {"type": "string"}, "category": {"type": "string"},
                            "price_usd": {"type": "string", "example": "1.02"}, "stock": {"type": "integer"}, "max_quantity": {"type": "integer"}, "in_stock": {"type": "boolean"}}},
                "Order": {"type": "object", "properties": {"order_id": {"type": "string"}, "product": {"type": "string"}, "product_name": {"type": "string"},
                          "quantity": {"type": "integer"}, "status": {"type": "string", "enum": ["completed", "processing", "failed"]},
                          "total_usd": {"type": "string"}, "items": {"type": "array", "items": {"type": "string"}},
                          "created_at": {"type": "string", "format": "date-time"}, "completed_at": {"type": "string", "format": "date-time", "nullable": True}}},
                "PurchaseRequest": {"type": "object", "required": ["product"], "properties": {
                    "product": {"type": "string", "example": "gemini_link"}, "quantity": {"type": "integer", "minimum": 1, "default": 1},
                    "client_ref": {"type": "string", "maxLength": 64, "description": "Your own unique id for this order. Makes retries safe."}}},
            },
        },
        "paths": {
            "/ping": {"get": {"summary": "Health check (no key needed)", "security": [], "responses": {"200": resp("OK")}}},
            "/me": {"get": {"summary": "Account and key info", "security": sec, "responses": {"200": resp("OK"), **errs}}},
            "/balance": {"get": {"summary": "Wallet balance in USD", "security": sec, "responses": {"200": resp("OK"), **errs}}},
            "/products": {"get": {"summary": "List products with API prices", "security": sec,
                                  "parameters": [{"name": "in_stock", "in": "query", "schema": {"type": "boolean"}}, {"name": "category", "in": "query", "schema": {"type": "string"}},
                                                 {"name": "search", "in": "query", "schema": {"type": "string"}}],
                                  "responses": {"200": resp("OK", {"type": "object", "properties": {"products": {"type": "array", "items": {"$ref": "#/components/schemas/Product"}}}}), **errs}}},
            "/products/{key}": {"get": {"summary": "One product", "security": sec, "parameters": [{"name": "key", "in": "path", "required": True, "schema": {"type": "string"}}],
                                        "responses": {"200": resp("OK", {"$ref": "#/components/schemas/Product"}), "404": resp("Not found", err), **errs}}},
            "/purchase": {"post": {"summary": "Place an order (charged from your wallet)", "security": sec,
                                   "parameters": [{"name": "Idempotency-Key", "in": "header", "required": False, "schema": {"type": "string"}}],
                                   "requestBody": {"required": True, "content": {"application/json": {"schema": {"$ref": "#/components/schemas/PurchaseRequest"}}}},
                                   "responses": {"200": resp("Delivered", {"$ref": "#/components/schemas/Order"}), "202": resp("Still processing: poll GET /orders/{id}"),
                                                 "402": resp("Insufficient balance", err), "404": resp("Product not found", err), "409": resp("Out of stock", err),
                                                 "422": resp("Invalid request", err), **errs}}},
            "/orders/{order_id}": {"get": {"summary": "One order (with delivered items)", "security": sec,
                                           "parameters": [{"name": "order_id", "in": "path", "required": True, "schema": {"type": "string"}}],
                                           "responses": {"200": resp("OK", {"$ref": "#/components/schemas/Order"}), "404": resp("Not found", err), **errs}}},
            "/orders": {"get": {"summary": "Your recent orders", "security": sec,
                                "parameters": [{"name": "limit", "in": "query", "schema": {"type": "integer", "default": 20, "maximum": 100}}, {"name": "offset", "in": "query", "schema": {"type": "integer"}}],
                                "responses": {"200": resp("OK"), **errs}}},
        },
    }


async def h_docs(request):
    return web.Response(text=render_docs(), content_type="text/html", charset="utf-8",
                        headers={"Cache-Control": "no-cache", "X-Content-Type-Options": "nosniff"})


async def h_openapi(request):
    return _json(openapi())


def setup(app: web.Application, **deps):
    """Mount /api/v1/*, /api/docs and /api/openapi.json on the bot's web app. Call before the app starts."""
    for k, v in deps.items():
        setattr(ctx, k, v)
    sub = web.Application(middlewares=[api_mw])
    sub.router.add_get("/ping", h_ping)
    sub.router.add_get("/me", h_me)
    sub.router.add_get("/balance", h_balance)
    sub.router.add_get("/products", h_products)
    sub.router.add_get("/products/{key}", h_product)
    sub.router.add_post("/purchase", h_purchase)
    sub.router.add_get("/orders", h_orders)
    sub.router.add_get("/orders/{order_id}", h_order)
    app.add_subapp("/api/v1", sub)
    app.router.add_get("/api/docs", h_docs)
    app.router.add_get("/api/openapi.json", h_openapi)
    import reseller_panel
    reseller_panel.setup(app)


async def start():
    await _load()
    t = asyncio.create_task(_flush_loop())
    _tasks.add(t)
    t.add_done_callback(_tasks.discard)
    log.info("reseller API ready (%s keys, discount %s%%)", len(KEYS), C.API_DISCOUNT)


async def init_state(db):
    """Load keys even when the web server is not used (so the bot menu can still show key status)."""
    ctx.db = db
    await _load()


# ───────────────────────── bot menu: API ─────────────────────────
async def _screen(cb: CallbackQuery, text: str, mk):
    try:
        await cb.message.edit_text(text, reply_markup=mk, disable_web_page_preview=True)
    except Exception:
        await cb.message.answer(text, reply_markup=mk, disable_web_page_preview=True)
        with suppress(Exception):
            await cb.message.delete()


async def _stats(uid: int) -> tuple[int, Decimal]:
    """(completed API orders, total spent through the API) for one user. Spent is in USDT."""
    try:
        rows = await ctx.db._req("GET", "/orders", params={"tg_id": f"eq.{uid}", "idem_key": "like.api-*", "status": "eq.completed",
                                                           "select": "charged,held", "limit": "10000"})
    except Exception:
        log.exception("api stats")
        return 0, Decimal(0)
    spent = sum((Decimal(str(r.get("charged") if r.get("charged") is not None else (r.get("held") or 0))) for r in rows), Decimal(0))
    return len(rows), spent


async def _menu(uid: int):
    if not enabled():
        return f"{T.E('warning')} <b>Reseller API</b>\nThe reseller API is not available right now.", kb(nav())
    rec = KEYS.get(BY_USER.get(uid, ""))
    user = await ctx.db.get_user(uid) or {}
    wallet = Decimal(str(user.get("balance") or 0))
    if rec:
        masked = esc(rec["prefix"]) + "••••••" + esc(rec.get("suffix", ""))
        orders, spent = await _stats(uid)
        status = f"Status: <b>Active</b>\nKey: <code>{masked}</code>\nOrders: {orders:,}\nSpent: <b>{usdt(spent)}</b>\nWallet: <b>{usdt(wallet)}</b>"
    else:
        status = f"Status: <b>No active key</b>\nWallet: <b>{usdt(wallet)}</b>"
    text = (
        f"{T.E('shop')} <b>Reseller API</b>\n\n"
        "Sell available products through your own bot or website. Purchases use this account's cash wallet and are delivered atomically.\n\n"
        f"<blockquote>{status}</blockquote>\n"
        "A newly generated key is shown once. Store it securely."
    )
    rows = []
    if rec:
        rows.append([btn("Rotate API Key", "apir", "primary", icon="none")])
        rows.append([btn("Disable API Key", "apid", "danger", icon="none")])
    else:
        rows.append([btn("Generate API Key", "apik", "primary", icon="none")])
    rows.append([btn("API Documentation", url=C.BASE_URL + "/api/docs", icon="none")])
    rows.append([btn("Reseller Web Panel", style="success", url=C.BASE_URL + "/reseller/panel", icon="globe")])
    rows.append([btn("Back", "home", icon="back")])
    return text, kb(*rows)


@router.callback_query(F.data == "apiu")
async def cb_api(cb: CallbackQuery):
    await cb.answer()
    t, k = await _menu(cb.from_user.id)
    await _screen(cb, t, k)


async def _blocked_check(cb: CallbackQuery) -> bool:
    if cb.from_user.id in BLOCKED:
        await cb.answer("API access is disabled for your account.", show_alert=True)
        return True
    return False


@router.callback_query(F.data == "apik")
async def cb_api_new(cb: CallbackQuery):
    if not enabled() or await _blocked_check(cb):
        return await cb.answer("The API is not available right now.", show_alert=True)
    uid = cb.from_user.id
    if uid in BY_USER:
        return await cb.answer("You already have a key. Use Rotate API Key to replace it.", show_alert=True)
    key = await create_key(uid)
    await cb.answer("Key created")
    await cb.message.answer(
        f"{T.E('success')} <b>Your API key</b>\n<code>{esc(key)}</code>\n\n"
        "Copy it now. For your security it is <b>shown only once</b> and we cannot recover it. Never share it or put it in public code.\n"
        f"Send it in the <code>X-API-Key</code> header. Docs: {esc(C.BASE_URL)}/api/docs",
        disable_web_page_preview=True)
    t, k = await _menu(uid)
    await _screen(cb, t, k)


@router.callback_query(F.data == "apir")
async def cb_api_regen_ask(cb: CallbackQuery):
    await cb.answer()
    await _screen(cb, f"{T.E('warning')} <b>Rotate API key?</b>\nThe current key stops working immediately. Update your apps with the new one.",
                  kb([btn("Yes, rotate", "apir2", "danger", icon="none")], [btn("Cancel", "apiu", icon="none")]))


@router.callback_query(F.data == "apir2")
async def cb_api_regen(cb: CallbackQuery):
    if not enabled() or await _blocked_check(cb):
        return await cb.answer("The API is not available right now.", show_alert=True)
    key = await create_key(cb.from_user.id)
    await cb.answer("New key created")
    await cb.message.answer(f"{T.E('success')} <b>Your new API key</b>\n<code>{esc(key)}</code>\n\nThe old key no longer works. Shown only once.")
    t, k = await _menu(cb.from_user.id)
    await _screen(cb, t, k)


@router.callback_query(F.data == "apid")
async def cb_api_del_ask(cb: CallbackQuery):
    await cb.answer()
    await _screen(cb, f"{T.E('warning')} <b>Disable API key?</b>\nAnything using it will stop working. You can generate a new key later.",
                  kb([btn("Yes, disable", "apid2", "danger", icon="none")], [btn("Cancel", "apiu", icon="none")]))


@router.callback_query(F.data == "apid2")
async def cb_api_del(cb: CallbackQuery):
    await revoke_key(cb.from_user.id)
    await cb.answer("API key disabled")
    t, k = await _menu(cb.from_user.id)
    await _screen(cb, t, k)


# ───────────────────────── admin commands ─────────────────────────
def _adm(m: Message) -> bool:
    return bool(m.from_user) and ctx.is_admin(m.from_user.id)


def _uid_arg(command: CommandObject):
    a = (command.args or "").strip().split()
    return int(a[0]) if a and a[0].isdigit() else None


@router.message(Command("apiban"))
async def cmd_apiban(m: Message, command: CommandObject):
    if not _adm(m):
        return
    uid = _uid_arg(command)
    if not uid:
        return await m.answer("Usage: <code>/apiban &lt;user_id&gt;</code>")
    BLOCKED.add(uid)
    await _save_blocked()
    await m.answer(f"API access blocked for <code>{uid}</code>. Their key stays stored but is rejected.")


@router.message(Command("apiunban"))
async def cmd_apiunban(m: Message, command: CommandObject):
    if not _adm(m):
        return
    uid = _uid_arg(command)
    if not uid:
        return await m.answer("Usage: <code>/apiunban &lt;user_id&gt;</code>")
    BLOCKED.discard(uid)
    await _save_blocked()
    await m.answer(f"API access restored for <code>{uid}</code>.")


@router.message(Command("apirevoke"))
async def cmd_apirevoke(m: Message, command: CommandObject):
    if not _adm(m):
        return
    uid = _uid_arg(command)
    if not uid:
        return await m.answer("Usage: <code>/apirevoke &lt;user_id&gt;</code>")
    await m.answer("Key deleted." if await revoke_key(uid) else "That user has no key.")


@router.message(Command("apistats"))
async def cmd_apistats(m: Message):
    if not _adm(m):
        return
    calls = sum(int(v.get("calls", 0)) for v in KEYS.values())
    top = sorted(KEYS.values(), key=lambda v: int(v.get("calls", 0)), reverse=True)[:5]
    lines = "\n".join(f"<code>{v['uid']}</code> · {int(v.get('calls', 0)):,} requests" for v in top) or "—"
    await m.answer(f"<b>Reseller API</b>\nStatus  <b>{'ON' if enabled() else 'OFF'}</b> · discount <b>{dstr(C.API_DISCOUNT)}%</b> · limit <b>{int(C.API_RATE)}/min</b>\n"
                   f"Keys  <b>{len(KEYS)}</b> · blocked  <b>{len(BLOCKED)}</b> · total requests  <b>{calls:,}</b>\n\n<b>Most active</b>\n{lines}")
