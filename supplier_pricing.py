"""Retail rules for supplier listings. Private stock keeps its database price."""
import asyncio
import json
from decimal import Decimal

import stock

FIXED = {}
_LOCK = asyncio.Lock()
_SETTING = "supplier_fixed_prices"


async def load(db):
    async with _LOCK:
        raw = await db.get_setting(_SETTING)
        values = {key: Decimal(value) for key, value in json.loads(raw or "{}").items()}
        FIXED.clear()
        FIXED.update(values)


async def save(db, markups, key, mode, value=None):
    """A fixed rule takes precedence until a new percentage or reset is saved."""
    async with _LOCK:
        if mode == "percent":
            await db.set_markup(key, value)
            markups[key] = value
        elif mode == "reset":
            await db.del_markup(key)
            markups.pop(key, None)
        elif mode != "fixed":
            raise ValueError("Unknown pricing mode")
        if mode == "fixed" or key in FIXED:
            updated = FIXED.copy()
            if mode == "fixed":
                updated[key] = value
            else:
                updated.pop(key, None)
            await db.set_setting(_SETTING, json.dumps(updated, default=str))
            FIXED.clear()
            FIXED.update(updated)


def total(p, qty, markup):
    source = stock.source(p)
    key = source["key"]
    if stock.local(key):
        return source["price"] * qty
    if key in FIXED:
        return FIXED[key] * qty
    return markup(source["price"] * qty, key)


def label(key, markups, default):
    if key in FIXED:
        return f"{FIXED[key].normalize():f} USDT fixed"
    return f"{markups.get(key, default).normalize():f}%"
