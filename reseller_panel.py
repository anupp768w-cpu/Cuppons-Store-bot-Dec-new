"""Browser access to the store's existing reseller account and cash checkout."""
import html
import logging
import re
import secrets
import time
from dataclasses import dataclass, field
from pathlib import Path

from aiohttp import web

import config as C
import resellerapi as api
import screens
import theme

log = logging.getLogger(__name__)
ROOT = Path(__file__).parent / "web"
PATH = "/reseller/panel"
COOKIE = "reseller_session"
TTL = 1800
PAGE = 20
ASSETS = {"panel.js", "panel.css", "icons.svg", "brands.svg", "dm.woff2", "jakarta.woff2"}
BRANDS = set(re.findall(r'id="([a-z0-9]+)"', (ROOT / "assets/brands.svg").read_text()))
HEADERS = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'; object-src 'none'",
}


@dataclass
class Session:
    key_hash: str
    expires: float
    quotes: dict = field(default_factory=dict)


def invalid():
    return api.ApiError(401, "session_expired", "Sign in with your active API key.")


# Older aiohttp versions use string keys for request state.
DATA = web.RequestKey("data", dict) if hasattr(web, "RequestKey") else "data"
USER = web.RequestKey("uid", int) if hasattr(web, "RequestKey") else "uid"
SESSION = web.RequestKey("session", Session) if hasattr(web, "RequestKey") else "session"


class Panel:
    def __init__(self):
        # Like the API key registry, sessions are local to this bot process.
        self.sessions: dict[str, Session] = {}

    def revoke(self, key_hash, keep=None):
        for token, session in list(self.sessions.items()):
            if session.key_hash == key_hash and token != keep:
                self.sessions.pop(token)

    @web.middleware
    async def guard(self, request, handler):
        try:
            if request.method == "POST":
                if (request.headers.get("Origin") not in {C.BASE_URL, C.RENDER_URL} or
                        not request.headers.get("Origin") or request.headers.get("X-Panel") != "1" or
                        request.content_type != "application/json"):
                    raise api.ApiError(403, "bad_origin", "Open the panel from your bot and retry.")
                try:
                    data = await request.json()
                except ValueError:
                    data = None
                if not isinstance(data, dict):
                    raise api.ApiError(400, "invalid_request", "Invalid request.")
                request[DATA] = data
            if handler not in (self.asset, self.index, self.login, self.logout):
                token = request.cookies.get(COOKIE, "")
                session = self.sessions.get(token)
                if not session or session.expires <= time.monotonic():
                    self.sessions.pop(token, None)
                    raise invalid()
                uid, _ = await api.authorize_key(session.key_hash)
                if self.sessions.get(token) is not session:
                    raise invalid()
                request[USER], request[SESSION] = uid, session
            response = await handler(request)
        except api.ApiError as exc:
            response = api._err(exc)
        except web.HTTPException as exc:
            response = api._err(api.ApiError(exc.status, "request_error", exc.reason))
        except Exception:
            log.exception("Reseller panel request failed")
            response = api._err(api.ApiError(503, "unavailable", "Service unavailable. Check purchases before retrying."))
        response.headers.update(HEADERS)
        return response

    async def index(self, request):
        markup = (ROOT / "panel.html").read_text(encoding="utf-8")
        markup = markup.replace("{{api_button}}", html.escape(screens.current_label("home", "api")))
        return web.Response(text=markup.replace("{{store}}", html.escape(C.BOT_NAME)), content_type="text/html")

    async def asset(self, request):
        name = request.match_info["name"]
        if name not in ASSETS:
            raise web.HTTPNotFound()
        return web.FileResponse(ROOT / "assets" / name)

    async def login(self, request):
        key = request[DATA].get("key")
        key = key.strip() if isinstance(key, str) else ""
        await api.authenticate(request, key=key)
        now = time.monotonic()
        for token, session in list(self.sessions.items()):
            if session.expires <= now or session.key_hash not in api.KEYS:
                self.sessions.pop(token)
        self.sessions.pop(request.cookies.get(COOKIE), None)
        token = secrets.token_urlsafe(32)
        self.sessions[token] = Session(api._hash(key), now + TTL)
        resp = api._json({"ok": True})
        resp.set_cookie(COOKIE, token, max_age=TTL, secure=True, httponly=True, samesite="Strict", path=PATH)
        return resp

    async def logout(self, request):
        self.sessions.pop(request.cookies.get(COOKIE), None)
        resp = api._json({"ok": True})
        resp.del_cookie(COOKIE, path=PATH)
        return resp

    async def revoke_others(self, request):
        self.revoke(request[SESSION].key_hash, keep=request.cookies[COOKIE])
        return api._json({"ok": True})

    async def rotate(self, request):
        key = request[DATA].get("key")
        uid, _ = await api.authenticate(request, key=key.strip() if isinstance(key, str) else "")
        if uid != request[USER] or self.sessions.get(request.cookies[COOKIE]) is not request[SESSION]:
            raise invalid()
        new_key = await api.create_key(uid)
        self.revoke(request[SESSION].key_hash)
        resp = api._json({"ok": True, "key": new_key})
        resp.del_cookie(COOKIE, path=PATH)
        return resp

    async def account(self, request):
        user = await api.ctx.db.get_user(request[USER])
        if not user or user.get("is_banned"):
            raise invalid()
        rec = api.KEYS.get(request[SESSION].key_hash)
        if not rec:
            raise invalid()
        return api._json({"uid": request[USER], "balance": api.dstr(user.get("balance") or 0),
                          "key": rec["prefix"] + "••••••" + rec.get("suffix", ""),
                          "expires_in": max(0, int(request[SESSION].expires - time.monotonic()))})

    async def products(self, request):
        products = []
        for p in await api.catalog():
            brand = theme.simpleicons_slug(p)
            products.append(dict(api.product_json(p), brand=brand if brand in BRANDS else None))
        return api._json({"products": products})

    async def quote(self, request):
        body = request[DATA]
        key, qty = body.get("product"), body.get("quantity")
        if not isinstance(key, str) or not key or type(qty) is not int or qty < 1:
            raise api.ApiError(422, "invalid_request", "Select a product and a positive whole quantity.")
        p = await api.purchase_product(key, qty)
        total = api.total_for(p, qty)
        quotes = request[SESSION].quotes
        if len(quotes) >= 20:
            quotes.pop(next(iter(quotes)))
        ref = "panel-" + secrets.token_hex(16)
        quotes[ref] = (key, qty, total, time.monotonic() + 300)
        return api._json({"ref": ref, "name": theme.nice(p["name"]), "quantity": qty, "total": api.dstr(total)})

    async def purchase(self, request):
        ref = request[DATA].get("ref")
        quote = request[SESSION].quotes.get(ref) if isinstance(ref, str) else None
        if not quote or quote[3] <= time.monotonic():
            raise api.ApiError(409, "quote_expired", "Review the price again before paying.")
        key, qty, total, _ = quote
        # The quote reference doubles as the API idempotency key, including on retries.
        status, result = await api.op_purchase(request[USER], {"product": key, "quantity": qty},
                                               ref, expected_total=total)
        return api._json(result, status)

    async def orders(self, request):
        offset = request.query.get("offset", "0")
        if not re.fullmatch(r"[0-9]{1,8}", offset):
            raise api.ApiError(422, "invalid_page", "Invalid page.")
        rows = await api.ctx.db._req("GET", "/orders", params={
            "tg_id": f"eq.{request[USER]}", "idem_key": "like.api-*", "limit": PAGE + 1,
            "offset": int(offset), "order": "created_at.desc,order_id.desc",
            "select": "order_id,product_key,product_name,quantity,status,held,charged,created_at,completed_at"})
        return api._json({"orders": [api.order_json(r, with_items=False) for r in rows[:PAGE]],
                          "more": len(rows) > PAGE, "limit": PAGE})

    async def order(self, request):
        row = await api.ctx.db.get_order(request.match_info["oid"])
        if not row or row["tg_id"] != request[USER] or not (row.get("idem_key") or "").startswith("api-"):
            raise api.ApiError(404, "order_not_found", "Order unavailable.")
        return api._json({"order": api.order_json(row)})


def setup(app):
    panel = Panel()
    sub = web.Application(middlewares=[panel.guard], client_max_size=8192)
    sub.add_routes([
        web.get("/panel", panel.index), web.get("/panel/", panel.index),
        web.get("/assets/{name}", panel.asset),
        web.post("/panel/login", panel.login), web.post("/panel/logout", panel.logout),
        web.post("/panel/revoke", panel.revoke_others), web.post("/panel/rotate", panel.rotate),
        web.get("/panel/account", panel.account), web.get("/panel/products", panel.products),
        web.post("/panel/quote", panel.quote), web.post("/panel/purchase", panel.purchase),
        web.get("/panel/orders", panel.orders), web.get(r"/panel/orders/{oid:[A-Za-z0-9_-]{6,40}}", panel.order),
    ])
    app.add_subapp("/reseller", sub)
