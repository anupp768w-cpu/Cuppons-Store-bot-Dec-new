# v53 changes (2026-12-11)

Prices stay **USDT-first** (users are mostly outside India). No INR-first change.

## What changed
1. **Traffic-source tracking**
   - Share a different link per group/channel: `t.me/TheCupponsStoreBot?start=src_<groupcode>`
     (letters, numbers, `-`, `_`; max 32 chars). Example: `?start=src_lootdeals`, `?start=src_channel2`.
   - First-touch: a user's source is saved once and never overwritten.
   - Admin command **`/sources`** shows per-source users, depositors, buyers, buyer %, orders, revenue.
   - Funnel events are logged to the new `funnel_events` table: `start`, `product_view`,
     `deposit_started`, `deposit_credited`, `order_completed`.

2. **Pending purchase resume**
   - If a user tries to buy with low balance, the product + quantity are remembered for 7 days.
   - Add Funds screen shows the pending order, the exact amount still needed, and a one-tap
     UPI button for the exact top-up (whole rupees, minimum deposit applies).
   - UPI screen also has quick amounts ₹50 / ₹100 / ₹200 / ₹500 + Custom amount.
   - After any deposit is credited, the success message has a **Complete order** button that
     returns to the same product's confirm screen (price/stock re-checked there).

3. **Segmented broadcast**
   - Bot: Admin → Broadcast → pick a segment (counts shown) → message → preview → send.
   - Command: `/broadcast segment:<key> <text>` (without `segment:` it goes to everyone).
   - Web admin: Broadcast → Users (segment) → dropdown with counts.
   - Segments: `all`, `balance` (wallet > 0), `never_deposited`, `buyers`, `no_orders`,
     `inactive7`, `inactive30`.

4. **Referral wording fixed**: the referral screen now says "% of our profit", matching the code.

## Deploy steps
1. Supabase → SQL Editor → run **only the v53 block at the end of `schema.sql`** (safe to re-run).
   Deploy the code after this; without the migration, source/pending features stay inactive
   (the bot keeps working, analytics writes are ignored).
2. Deploy this code the same way as before (same env vars, no new secrets).
3. Test: open `t.me/TheCupponsStoreBot?start=src_test1` from a second account, then run `/sources`.
4. Replace the bot link in each group/channel with its own `src_` link.

## Rollback
Redeploy the previous code. The new columns/table can stay; old code ignores them.
