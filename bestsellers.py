"""Storefront ranking. Only public catalog keys leave the server."""
import asyncio
import logging
import time
from collections import Counter


class Bestsellers:
    def __init__(self):
        self.lock = asyncio.Lock()
        self.expires = 0
        self.keys = []

    def invalidate(self):
        self.expires = 0

    async def available(self, db, products):
        async with self.lock:
            if time.monotonic() >= self.expires:
                self.expires = time.monotonic() + 60
                try:
                    rows = await asyncio.wait_for(db._req("GET", "/orders", params={
                        "select": "product_key,quantity",
                        "status": "eq.completed",
                        "order": "created_at.desc",
                        "limit": 500,
                    }), timeout=1.5)
                    totals = Counter()
                    for row in rows[:500]:
                        totals[row["product_key"]] += int(row["quantity"])
                    # Counter preserves most recent purchase first on ties.
                    self.keys = [key for key, qty in totals.most_common() if qty > 0]
                except Exception:
                    logging.getLogger(__name__).warning("Could not refresh storefront bestsellers", exc_info=True)
        active = {p["key"] for p in products if min(p["max"], p["stock"], p["usd"]) > 0}
        return [key for key in self.keys if key in active][:5]
