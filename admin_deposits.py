"""Read-only deposit reports. Wallet balances are current snapshots, independent of deposit filters."""
import csv
import io
from collections import Counter
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import config as C
from db import DBError

try:
    TZ = ZoneInfo(C.DISPLAY_TZ)
except (ZoneInfoNotFoundError, ValueError):
    TZ = timezone.utc

METHODS = {"razorpay": "UPI · Razorpay", "upi": "UPI", "binancepay": "Binance Pay",
           "cryptobot": "CryptoBot", "crypto": "CCPayment", "binancechain": "Binance on-chain"}
PERIODS = {"": "All time", "1": "Today", "7": "Last 7 days", "30": "Last 30 days", "90": "Last 90 days"}
STATES = {"": "All statuses", "credited": "Credited", "pending": "Pending", "partially_paid": "Partially paid",
          "expired": "Expired", "failed": "Failed", "cancelled": "Cancelled", "refunded": "Refunded"}
PENDING = ("waiting", "creating", "confirming", "confirmed", "sending")
SORTS = {"": "Most recent", "amount": "Highest amount", "count": "Most deposits"}
COLUMNS = "payment_ref,tg_id,amount,inr_amount,method,status,credited,created_at,credited_at,utr"


def user(row):
    return row.get("users") or {}


def name(row):
    u = user(row)
    return u.get("first_name") or u.get("username") or ("Web user" if row["tg_id"] < 0 else "Telegram user")


def method(row):
    return METHODS.get(row["method"], row["method"] or "Other")


def timestamp(row):
    raw = (row["credited_at"] if row["credited"] else None) or row["created_at"]
    return datetime.fromisoformat(raw.replace("Z", "+00:00")).astimezone(TZ)


def search_match(row, text):
    u = user(row)
    return (str(row["tg_id"]) == text or any(text in (v or "").casefold() for v in
            (u.get("first_name"), u.get("username"), row.get("payment_ref"), row.get("utr"))))


def options(query):
    status = query.get("status", "")
    # Older links specified a payment status without a view.
    payments = query.get("view") == "payments" or ("view" not in query and bool(status))
    if status == "finished":
        status = "credited"
    elif status in PENDING:
        status = "pending"
    out = {"view": "payments" if payments else "people"}
    if payments and status in STATES and status:
        out["status"] = status
    for key, choices in (("period", PERIODS), ("method", METHODS), ("sort", SORTS)):
        value = query.get(key)
        if value and value in choices and not (payments and value == "count"):
            out[key] = value
    uid = query.get("uid", "")
    if uid and uid.removeprefix("-").isascii() and uid.removeprefix("-").isdigit() and len(uid) <= 19:
        out["uid"] = str(int(uid))
    if q := query.get("q", "").strip()[:100]:
        out["q"] = q
    return out


def filters(opts, now=None):
    params = {}
    if opts.get("uid"):
        params["tg_id"] = "eq." + opts["uid"]
    if opts.get("method"):
        params["method"] = "eq." + opts["method"]
    state = opts.get("status", "")
    if opts["view"] == "people" or state == "credited":
        params["credited"] = "eq.true"
    elif state == "pending":
        params.update(credited="eq.false", status=f"in.({','.join(PENDING)})")
    elif state:
        params["status"] = "eq." + state
    if opts.get("period"):
        day = (now or datetime.now(TZ)).astimezone(TZ).replace(hour=0, minute=0, second=0, microsecond=0)
        start = day - timedelta(days=int(opts["period"]) - 1)
        since = start.astimezone(timezone.utc).isoformat()
        # Include late confirmations and legacy credits that have no credited_at.
        params["or"] = (f"(and(credited.eq.true,credited_at.gte.{since}),"
                        f"and(credited_at.is.null,created_at.gte.{since}),"
                        f"and(credited.eq.false,created_at.gte.{since}))")
    return params


async def read_rows(db, params, *, include_balance=False):
    user_fields = "first_name,username,balance" if include_balance else "first_name,username"

    async def fetch(select):
        query = {**params, "select": select}
        if "limit" in query:
            return await db._req("GET", "/deposits", params=query)
        return await db._fetch_all("/deposits", query, "payment_ref")

    try:
        return await fetch(f"{COLUMNS},users({user_fields})")
    except DBError as exc:
        # An older PostgREST schema cache may not resolve the users relationship.
        if not any(code in str(exc) for code in ("PGRST200", "PGRST201")):
            raise
    rows = await fetch(COLUMNS)
    ids = list({row["tg_id"] for row in rows})
    names = {}
    for i in range(0, len(ids), 100):
        batch = ",".join(map(str, ids[i:i + 100]))
        users = await db._req("GET", "/users", params={"select": f"tg_id,{user_fields}", "tg_id": f"in.({batch})"})
        names.update({u["tg_id"]: u for u in users})
    return [{**row, "users": names.get(row["tg_id"])} for row in rows]


class Report:
    def __init__(self, records, opts):
        self.opts = opts
        self.people = opts["view"] == "people"
        self.amount = Decimal(0)
        self.count = 0
        self.methods = Counter()
        groups = {}
        rows = []
        text = opts.get("q", "").lstrip("@").casefold()
        for row in records:
            if self.people and not row["credited"]:
                continue
            if text and not search_match(row, text):
                continue
            rows.append(row)
            if not row["credited"]:
                continue
            value = Decimal(str(row["amount"]))
            self.amount += value
            self.count += 1
            self.methods[method(row)] += value
            group = groups.setdefault(row["tg_id"], {"latest": row, "count": 0, "total": Decimal(0)})
            group["count"] += 1
            group["total"] += value
            if timestamp(row) > timestamp(group["latest"]):
                group["latest"] = row
        self.unique = len(groups)
        self.repeat = sum(g["count"] > 1 for g in groups.values())
        self.rows = list(groups.values()) if self.people else rows
        sort = opts.get("sort")
        def key(item):
            row = item["latest"] if self.people else item
            first = 0
            if sort == "amount":
                first = item["total"] if self.people else Decimal(str(row["amount"]))
            elif sort == "count" and self.people:
                first = item["count"]
            return first, timestamp(row), row["payment_ref"]
        self.rows.sort(key=key, reverse=True)

    @classmethod
    async def load(cls, db, query):
        opts = options(query)
        records = await read_rows(db, filters(opts), include_balance=opts["view"] == "people")
        return cls(records, opts)

    def csv(self):
        buf = io.StringIO(newline="")
        writer = csv.writer(buf)
        base = ["User ID", "Name", "Username"]
        if self.people:
            writer.writerow(base + ["Credits", "Total USDT", "Latest method", "Latest credit (local)", "Wallet balance USDT"])
        else:
            writer.writerow(base + ["Amount USDT", "Amount INR", "Method", "Status", "Credited", "Reference",
                                    "UTR", "Created (UTC)", "Credited at (UTC)"])
        for item in self.rows:
            row = item["latest"] if self.people else item
            data = [row["tg_id"], safe_cell(name(row)), safe_cell(user(row).get("username"))]
            if self.people:
                data += [item["count"], format(item["total"], "f"), safe_cell(method(row)),
                         timestamp(row).isoformat(), user(row).get("balance")]
            else:
                data += [row["amount"], row["inr_amount"], safe_cell(method(row)), safe_cell(row["status"]),
                         row["credited"], safe_cell(row["payment_ref"]), safe_cell(row.get("utr")),
                         row["created_at"], row["credited_at"]]
            writer.writerow(data)
        return buf.getvalue().encode("utf-8-sig")


def safe_cell(value):
    text = str(value or "")
    return "'" + text if text.lstrip().startswith(("=", "+", "-", "@")) or text.startswith(("\r","\n","\t")) else text


async def recent(db):
    return await read_rows(db, {"credited": "eq.true",
        "order": "credited_at.desc.nullslast,created_at.desc,payment_ref", "limit": 5})
