"""Tiny async Supabase (PostgREST) client."""
import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import httpx


class DBError(Exception):
    pass


def _dec(v):
    return v if isinstance(v, Decimal) else Decimal(str(v))


SEGMENT_LABELS = {
    "all": "All users",
    "balance": "Wallet balance > 0",
    "never_deposited": "Never deposited",
    "buyers": "Buyers (spent > 0)",
    "no_orders": "No orders yet",
    "inactive7": "Inactive 7+ days",
    "inactive30": "Inactive 30+ days",
}


def _parse_dt(v):
    try:
        d = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except Exception:
        return None



class DB:
    def __init__(self, url: str, key: str):
        self.base = url.rstrip("/") + "/rest/v1"
        self.http = httpx.AsyncClient(
            timeout=20.0,
            headers={
                "apikey": key,
                "Authorization": f"Bearer {key}",
                "Content-Type": "application/json",
            },
        )

    async def close(self):
        await self.http.aclose()

    async def _req(self, method, path, *, params=None, body=None, prefer=None):
        headers = {"Prefer": prefer} if prefer else {}
        content = json.dumps(body, default=str) if body is not None else None
        r = await self.http.request(method, self.base + path, params=params, content=content, headers=headers)
        if r.status_code >= 400:
            raise DBError(f"{r.status_code} {r.text}")
        return json.loads(r.text, parse_float=Decimal) if r.text else None

    # ---------- users ----------
    async def upsert_user(self, tg_id, username, first_name):
        rows = await self._req(
            "POST",
            "/users",
            params={"on_conflict": "tg_id"},
            body={
                "tg_id": tg_id,
                "username": username,
                "first_name": first_name,
                "last_seen": datetime.now(timezone.utc).isoformat(),
            },
            prefer="resolution=merge-duplicates,return=representation",
        )
        return rows[0]

    async def get_user(self, tg_id):
        rows = await self._req("GET", "/users", params={"tg_id": f"eq.{tg_id}"})
        return rows[0] if rows else None

    async def update_user(self, tg_id, patch: dict):
        await self._req("PATCH", "/users", params={"tg_id": f"eq.{tg_id}"}, body=patch)

    async def adjust_balance(self, tg_id, amount: Decimal, spent: Decimal = Decimal(0)) -> Decimal:
        try:
            res = await self._req(
                "POST",
                "/rpc/adjust_balance",
                body={"p_tg_id": tg_id, "p_amount": amount, "p_spent": spent},
            )
        except DBError as e:
            if "insufficient_balance" in str(e):
                raise DBError("insufficient_balance") from e
            raise
        return _dec(res)

    async def recent_users(self, limit, offset):
        return await self._req("GET", "/users", params={
            "select": "tg_id,username,first_name,balance,total_spent,is_banned,created_at",
            "order": "created_at.desc", "limit": limit, "offset": offset})

    async def find_user(self, q: str):
        q = q.strip().lstrip("@")
        if q.removeprefix("-").isdigit():
            return await self.get_user(int(q))
        rows = await self._req("GET", "/users", params={"username": f"ilike.{q}", "limit": 1})
        return rows[0] if rows else None

    async def orders_by_status(self, status, limit=15, offset=0):
        return await self._req("GET", "/orders", params={
            "status": f"eq.{status}", "order": "created_at.desc,id.desc", "limit": limit, "offset": offset,
            "select": "order_id,tg_id,product_name,quantity,held,created_at,error"})

    async def _fetch_all(self, path, params, order):
        out, offset = [], 0
        while True:
            rows = await self._req("GET", path, params={**params, "limit": 1000, "offset": offset, "order": order})
            out += rows
            if len(rows) < 1000:
                return out
            offset += 1000

    def _segment_filter(self, users, segment, credited_ids):
        now = datetime.now(timezone.utc)
        out = []
        for u in users:
            uid = u["tg_id"]
            if segment == "all":
                ok = True
            elif segment == "balance":
                ok = _dec(u.get("balance") or 0) > 0
            elif segment == "never_deposited":
                ok = uid not in credited_ids
            elif segment == "buyers":
                ok = _dec(u.get("total_spent") or 0) > 0
            elif segment == "no_orders":
                ok = _dec(u.get("total_spent") or 0) <= 0
            elif segment in ("inactive7", "inactive30"):
                days = 7 if segment == "inactive7" else 30
                seen = _parse_dt(u.get("last_seen"))
                ok = seen is not None and seen < now - timedelta(days=days)
            else:
                ok = False
            if ok:
                out.append(uid)
        return out

    async def segment_user_ids(self, segment: str = "all"):
        """Non-banned Telegram users in one broadcast segment (see SEGMENT_LABELS)."""
        if segment not in SEGMENT_LABELS:
            segment = "all"
        users = await self._fetch_all(
            "/users",
            {"select": "tg_id,balance,total_spent,last_seen", "is_banned": "eq.false", "tg_id": "gt.0"},
            "tg_id",
        )
        credited = await self.credited_user_ids() if segment == "never_deposited" else set()
        return self._segment_filter(users, segment, credited)

    async def segment_counts(self) -> dict:
        users = await self._fetch_all(
            "/users",
            {"select": "tg_id,balance,total_spent,last_seen", "is_banned": "eq.false", "tg_id": "gt.0"},
            "tg_id",
        )
        credited = await self.credited_user_ids()
        return {s: len(self._segment_filter(users, s, credited)) for s in SEGMENT_LABELS}

    # ---------- v53: source tracking, pending purchase, funnel events ----------
    async def set_source(self, tg_id, source: str):
        """First-touch attribution: only set when the user has no source yet."""
        await self._req(
            "PATCH", "/users",
            params={"tg_id": f"eq.{tg_id}", "source": "is.null"},
            body={"source": source, "source_at": datetime.now(timezone.utc).isoformat()},
        )

    async def set_pending(self, tg_id, product_key: str, qty: int):
        await self._req(
            "PATCH", "/users", params={"tg_id": f"eq.{tg_id}"},
            body={"pending_product_key": product_key, "pending_qty": int(qty),
                  "pending_at": datetime.now(timezone.utc).isoformat()},
        )

    async def clear_pending(self, tg_id):
        await self._req(
            "PATCH", "/users", params={"tg_id": f"eq.{tg_id}"},
            body={"pending_product_key": None, "pending_qty": None, "pending_at": None},
        )

    async def log_event(self, tg_id, event: str, source=None, product_key=None, amount=None, meta=None):
        try:
            await self._req("POST", "/funnel_events", body={
                "tg_id": tg_id, "event": event, "source": source,
                "product_key": product_key, "amount": amount, "meta": meta,
            })
        except Exception:
            pass  # analytics must never break the shop (also covers pre-v53 schema)

    async def source_stats(self) -> list:
        """Per-source users / depositors / buyers / revenue, best revenue first."""
        users = await self._fetch_all("/users", {"select": "tg_id,source", "tg_id": "gt.0"}, "tg_id")
        deposits = await self._fetch_all(
            "/deposits", {"select": "tg_id,amount", "credited": "eq.true"}, "payment_ref")
        orders = await self._fetch_all(
            "/orders", {"select": "tg_id,charged", "status": "eq.completed"}, "order_id")
        by_user = {u["tg_id"]: (u.get("source") or "(direct)") for u in users}
        agg = {}
        def row(src):
            return agg.setdefault(src, {"source": src, "users": 0, "depositors": set(),
                                        "deposits": Decimal(0), "buyers": set(), "orders": 0,
                                        "revenue": Decimal(0)})
        for u in users:
            row(by_user[u["tg_id"]])["users"] += 1
        for d in deposits:
            r = row(by_user.get(d["tg_id"], "(direct)"))
            r["depositors"].add(d["tg_id"])
            r["deposits"] += _dec(d.get("amount") or 0)
        for o in orders:
            r = row(by_user.get(o["tg_id"], "(direct)"))
            r["buyers"].add(o["tg_id"])
            r["orders"] += 1
            r["revenue"] += _dec(o.get("charged") or 0)
        out = [{**r, "depositors": len(r["depositors"]), "buyers": len(r["buyers"])} for r in agg.values()]
        return sorted(out, key=lambda r: (r["revenue"], r["users"]), reverse=True)

    async def all_user_ids(self, alerts_only: bool = False, segment: str = "all"):
        """Every non-banned user, optionally one broadcast segment. alerts_only=True also skips users who pressed
        'Stop Alerts'."""
        if segment and segment != "all":
            ids = await self.segment_user_ids(segment)
            if alerts_only:
                allowed = {u["tg_id"] for u in await self.users_basic(alerts_only=True)}
                ids = [i for i in ids if i in allowed]
            return ids
        ids, offset = [], 0
        while True:
            params = {"select": "tg_id", "is_banned": "eq.false", "tg_id": "gt.0", "limit": 1000, "offset": offset, "order": "tg_id"}
            if alerts_only:
                params["alerts_off"] = "eq.false"
            rows = await self._req("GET", "/users", params=params)
            ids += [r["tg_id"] for r in rows]
            if len(rows) < 1000:
                return ids
            offset += 1000

    # ---------- v30: fast bulk lookups for one-click sends ----------
    async def users_basic(self, alerts_only: bool = False) -> list:
        """[{tg_id, first_name}] for every non-banned user (one query per 1000 users)."""
        out, offset = [], 0
        while True:
            params = {"select": "tg_id,first_name", "is_banned": "eq.false", "tg_id": "gt.0", "limit": 1000, "offset": offset, "order": "tg_id"}
            if alerts_only:
                params["alerts_off"] = "eq.false"
            rows = await self._req("GET", "/users", params=params)
            out += rows
            if len(rows) < 1000:
                return out
            offset += 1000

    async def credited_user_ids(self) -> set:
        """tg_ids that have at least one credited deposit."""
        ids, offset = set(), 0
        while True:
            rows = await self._req("GET", "/deposits", params={"select": "tg_id", "credited": "eq.true", "limit": 1000, "offset": offset, "order": "payment_ref"})
            ids |= {r["tg_id"] for r in rows}
            if len(rows) < 1000:
                return ids
            offset += 1000

    # ---------- v27: alert opt-out + join-group reminders ----------
    async def set_alerts_off(self, tg_id, off: bool):
        await self._req("PATCH", "/users", params={"tg_id": f"eq.{tg_id}"}, body={"alerts_off": bool(off)})

    async def join_pending(self, limit=100, since: str | None = None, new: bool = True):
        """Users never asked about the community group yet (oldest first). new=True: created at/after `since`, else before."""
        params = {"select": "tg_id,first_name,username,created_at", "is_banned": "eq.false", "tg_id": "gt.0", "join_nudged_at": "is.null",
                  "order": "created_at.asc", "limit": limit}
        # Pending referrals already have their own membership prompt after CAPTCHA.
        params["or"] = "(invite_owner.is.null,verified_at.not.is.null)"
        if since:
            params["created_at"] = f"{'gte' if new else 'lt'}.{since}"
        return await self._req("GET", "/users", params=params)

    async def mark_join(self, tg_id):
        await self._req("PATCH", "/users", params={"tg_id": f"eq.{tg_id}"}, body={"join_nudged_at": datetime.now(timezone.utc).isoformat()})

    async def reset_join(self):
        await self._req("PATCH", "/users", params={"join_nudged_at": "not.is.null"}, body={"join_nudged_at": None})

    async def stats(self):
        return await self._req("POST", "/rpc/bot_stats", body={})

    # ---------- orders ----------
    async def reserve(self, uid, oid, idem, product, qty, held):
        return await self._req("POST", "/rpc/web_reserve_order", body={
            "p_uid": uid, "p_id": oid, "p_idem": idem, "p_key": product["key"],
            "p_name": product["name"], "p_qty": qty, "p_held": held})

    async def settle(self, oid, status, **fields):
        body = {"p_id": oid, "p_status": status, **{"p_"+k: v for k,v in fields.items()}}
        # The SQL function locks the order. A lost response can safely be replayed.
        for attempt in range(2):
            try:
                result = await self._req("POST", "/rpc/store_finish_order", body=body)
                if result["order"]["status"] != status:
                    raise DBError("Settlement needs review")
                return result
            except httpx.TransportError:
                if attempt:
                    raise

    async def create_order(self, row: dict):
        await self._req("POST", "/orders", body=row)

    async def update_order(self, order_id, patch: dict):
        await self._req("PATCH", "/orders", params={"order_id": f"eq.{order_id}"}, body=patch)

    async def get_order(self, order_id):
        rows = await self._req("GET", "/orders", params={"order_id": f"eq.{order_id}"})
        return rows[0] if rows else None

    async def list_orders(self, tg_id, limit, offset):
        return await self._req(
            "GET",
            "/orders",
            params={
                "tg_id": f"eq.{tg_id}",
                "select": "order_id,product_key,product_name,quantity,status,charged,held,created_at",
                "order": "created_at.desc",
                "limit": limit,
                "offset": offset,
            },
        )

    # ---------- deposits ----------
    async def create_deposit(self, row: dict):
        await self._req("POST", "/deposits", body=row)

    async def get_deposit(self, ref):
        rows = await self._req("GET", "/deposits", params={"payment_ref": f"eq.{ref}"})
        return rows[0] if rows else None

    async def get_deposit_by_invoice(self, invoice_id):
        rows = await self._req("GET", "/deposits", params={"invoice_id": f"eq.{invoice_id}"})
        return rows[0] if rows else None

    async def update_deposit(self, ref, patch: dict):
        await self._req("PATCH", "/deposits", params={"payment_ref": f"eq.{ref}"}, body=patch)

    async def claim_deposit(self, ref, extra: dict | None = None):
        """Atomically flips credited false→true. Returns the row only for the ONE caller that wins."""
        body = {"credited": True, "status": "finished", "credited_at": datetime.now(timezone.utc).isoformat()}
        body.update(extra or {})
        return await self._req(
            "PATCH", "/deposits",
            params={"payment_ref": f"eq.{ref}", "credited": "eq.false"},
            body=body,
            prefer="return=representation",
        )

    # ---------- UPI ----------
    async def expire_upi(self):
        await self._req(
            "PATCH", "/deposits",
            params={"method": "in.(upi,razorpay)", "status": "eq.waiting", "expires_at": f"lt.{datetime.now(timezone.utc).isoformat()}"},
            body={"status": "expired"},
        )

    async def find_upi(self, inr: Decimal):
        return await self._req("GET", "/deposits", params={"method": "eq.upi", "status": "eq.waiting", "inr_amount": f"eq.{inr}"})

    async def pending_crypto(self, since_iso: str, limit: int = 200):
        """CCPayment deposits that are not credited yet (for the scheduled reconciliation)."""
        return await self._req("GET", "/deposits", params={
            "method": "eq.crypto", "credited": "eq.false", "created_at": f"gt.{since_iso}",
            "status": "in.(waiting,confirming,expired,cancelled,partially_paid)",
            "select": "payment_ref", "order": "created_at.desc", "limit": limit})

    # ---------- lookups ----------
    async def get_deposit_by_utr(self, utr):
        rows = await self._req("GET", "/deposits", params={"utr": f"eq.{utr}"})
        return rows[0] if rows else None

    async def has_credited_deposit(self, tg_id) -> bool:
        rows = await self._req("GET", "/deposits", params={"tg_id": f"eq.{tg_id}", "credited": "eq.true", "select": "payment_ref", "limit": 1})
        return bool(rows)

    async def cancel_deposit(self, ref):
        await self._req("PATCH", "/deposits", params={"payment_ref": f"eq.{ref}", "status": "eq.waiting"}, body={"status": "cancelled"})

    # ---------- settings ----------
    async def get_setting(self, key):
        rows = await self._req("GET", "/settings", params={"key": f"eq.{key}"})
        return rows[0]["value"] if rows else None

    async def set_setting(self, key, value):
        await self._req("POST", "/settings", params={"on_conflict": "key"}, body={"key": key, "value": str(value)}, prefer="resolution=merge-duplicates")

    # ---------- markups ----------
    async def get_markups(self) -> dict:
        rows = await self._req("GET", "/product_markups")
        return {r["product_key"]: _dec(r["markup_percent"]) for r in rows}

    async def set_markup(self, key, pct: Decimal):
        await self._req(
            "POST", "/product_markups", params={"on_conflict": "product_key"},
            body={"product_key": key, "markup_percent": pct},
            prefer="resolution=merge-duplicates",
        )

    async def del_markup(self, key):
        await self._req("DELETE", "/product_markups", params={"product_key": f"eq.{key}"})

    # ---------- v13: admin / web panel ----------
    async def all_settings(self) -> dict:
        rows = await self._req("GET", "/settings")
        return {r["key"]: r["value"] for r in rows}

    async def audit(self, actor: str, action: str, target: str = "", detail: str = ""):
        try:
            await self._req("POST", "/audit_log", body={"actor": actor, "action": action, "target": str(target), "detail": str(detail)[:500]})
        except Exception:  # an audit failure must never block the real action
            pass

    async def list_audit(self, limit=50, offset=0):
        return await self._req("GET", "/audit_log", params={"order": "at.desc", "limit": limit, "offset": offset})

    async def list_audit_for(self, target, limit=10):
        return await self._req("GET", "/audit_log", params={"target": f"eq.{target}", "action": "in.(balance_add,balance_deduct)", "order": "at.desc", "limit": limit})

    async def search_users(self, q: str = "", limit=25, offset=0, banned: bool | None = None, order="created_at.desc"):
        params = {"select": "tg_id,username,first_name,balance,total_spent,is_banned,created_at,last_seen,referred_by",
                  "order": order, "limit": limit, "offset": offset}
        q = (q or "").strip().lstrip("@")
        if q.removeprefix("-").isdigit():
            params["tg_id"] = f"eq.{q}"
        elif q:
            safe = q.replace("*", "").replace(",", " ").replace("(", "").replace(")", "")
            params["or"] = f"(username.ilike.*{safe}*,first_name.ilike.*{safe}*)"
        if banned is not None:
            params["is_banned"] = f"eq.{'true' if banned else 'false'}"
        return await self._req("GET", "/users", params=params)

    async def list_orders_admin(self, status: str = "", q: str = "", limit=25, offset=0):
        params = {"select": "order_id,tg_id,product_name,quantity,status,charged,held,cost_usdt,created_at,completed_at,error",
                  "order": "created_at.desc", "limit": limit, "offset": offset}
        if status:
            params["status"] = f"eq.{status}"
        q = (q or "").strip()
        if q.removeprefix("-").isdigit():
            params["tg_id"] = f"eq.{q}"
        elif q:
            params["order_id"] = f"eq.{q}"
        return await self._req("GET", "/orders", params=params)

    async def list_deposits(self, limit=25, offset=0, status: str = ""):
        params = {"select": "payment_ref,tg_id,amount,inr_amount,method,status,credited,created_at,credited_at,utr",
                  "order": "created_at.desc", "limit": limit, "offset": offset}
        if status:
            params["status"] = f"eq.{status}"
        return await self._req("GET", "/deposits", params=params)

    async def user_signups(self, days, *, today=None, hourly=False):
        """All registered accounts by UTC creation date, including days with zero signups."""
        if today is None:
            today = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
        start = today - timedelta(days=days - 1)
        if hourly:
            counts = {(start + timedelta(hours=i)).strftime("%Y-%m-%dT%H"): 0 for i in range(24 * days)}
        else:
            counts = {(start + timedelta(days=i)).date().isoformat(): 0 for i in range(days)}
        params = {"select": "created_at"}
        if days:
            params["created_at"] = "gte." + start.isoformat()
        users = await self._fetch_all("/users", params, "created_at,tg_id")
        for user in users:
            day = str(user["created_at"])[:13 if hourly else 10]
            if not days or day in counts:
                counts[day] = counts.get(day, 0) + 1
        return counts

    async def series(self, days: int = 14):
        series, _ = await self.sales_report(days)
        return series

    async def sales_report(self, days: int, *, product_days: int | None = None, hourly=False):
        """Zero days selects all history. Omit product_days for a totals-only CSV."""
        products = {}
        now = datetime.now(timezone.utc)
        today = now.replace(hour=0, minute=0, second=0, microsecond=0)
        start = today - timedelta(days=days-1)
        fields = "created_at,charged,cost_usdt" + (",product_name,quantity" if product_days is not None else "")
        rank_from = (today - timedelta(days=product_days - 1)).date().isoformat() if product_days else ""
        params = {"select": fields, "status": "eq.completed"}
        if days:
            params["created_at"] = "gte." + start.isoformat()
        orders = await self._fetch_all("/orders", params, "created_at,id")
        counts = await self.user_signups(days, today=today, hourly=hourly)
        if not days:
            # Include quiet days, even when there are no orders or no users yet.
            first = min(counts, default=today.date().isoformat())
            if orders:  # fetched in chronological order
                first = min(first, str(orders[0]["created_at"])[:10])
            start_date = datetime.fromisoformat(first).date()
            dates = (start_date + timedelta(days=i) for i in range((today.date() - start_date).days + 1))
            counts = {d.isoformat(): counts.get(d.isoformat(), 0) for d in dates}
        if hourly:
            current = now.strftime("%Y-%m-%dT%H")
            counts = {hour: n for hour, n in counts.items() if hour <= current}
        out = {day: {"day": day, "revenue": Decimal(0), "profit": Decimal(0), "orders": 0, "users": count}
               for day, count in counts.items()}
        for o in orders:
            k = str(o["created_at"])[:13 if hourly else 10]
            if k in out:
                ch = _dec(o["charged"] or 0)
                out[k]["revenue"] += ch
                out[k]["profit"] += ch - _dec(o["cost_usdt"] or 0)
                out[k]["orders"] += 1
                if product_days is not None and k >= rank_from:
                    name = o["product_name"] or "Unknown product"
                    item = products.setdefault(name, dict(name=name, qty=0, revenue=Decimal(0)))
                    item["qty"] += int(o["quantity"] or 0)
                    item["revenue"] += ch
        return list(out.values()), list(products.values())

    async def top_products(self, limit=8):
        rows = await self._fetch_all("/orders", {"select": "product_name,quantity,charged",
            "status": "eq.completed"}, "id")
        agg = {}
        for r in rows:
            a = agg.setdefault(r["product_name"] or "?", {"name": r["product_name"] or "?", "qty": 0, "revenue": Decimal(0)})
            a["qty"] += int(r["quantity"] or 0)
            a["revenue"] += _dec(r["charged"] or 0)
        return sorted(agg.values(), key=lambda x: x["revenue"], reverse=True)[:limit]

    # ---------- v13: promo codes ----------
    async def create_promo(self, code: str, amount_usd: Decimal, max_uses: int, expires_at=None):
        await self._req("POST", "/promo_codes", body={"code": code.strip().upper(), "amount_usd": amount_usd, "max_uses": max_uses,
                                                      "expires_at": expires_at})

    async def list_promos(self, limit=50):
        return await self._req("GET", "/promo_codes", params={"order": "created_at.desc", "limit": limit})

    async def set_promo_active(self, code: str, active: bool):
        await self._req("PATCH", "/promo_codes", params={"code": f"eq.{code}"}, body={"active": active})

    async def delete_promo(self, code: str):
        await self._req("DELETE", "/promo_codes", params={"code": f"eq.{code}"})

    async def redeem_promo(self, code: str, tg_id: int) -> dict:
        res = await self._req("POST", "/rpc/redeem_promo", body={"p_code": code, "p_tg_id": tg_id})
        return {"amount": _dec(res["amount"]), "balance": _dec(res["balance"])}
