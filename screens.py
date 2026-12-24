"""Editable screens.

Every user-facing screen is a *template* (Telegram-HTML + {placeholders}) plus named button labels and an optional
banner photo. Defaults live here; admin overrides are stored in the DB (settings key ``screens``) and can be edited from
the bot (Admin -> Customize) or from the web admin panel. Unknown {placeholders} are left as typed, so a typo never
crashes a screen.

Always-available placeholders: {bot_name} and {e_<slot>} (e.g. {e_wallet}) which expands to the animated emoji for that
slot when one is mapped (plain emoji otherwise).
"""
import contextvars
import json
import re
from html.parser import HTMLParser

try:
    from i18n_tr import TR  # translations of the buyer screens (hi, hg, zh, ru, bn, ja)
except Exception:  # a broken / missing translation file must never take the bot down
    TR = {}
LANG = contextvars.ContextVar("lang", default="en")  # language of the user whose update is being handled (set by the middleware)


def _tr(sid: str) -> dict:
    lg = LANG.get()
    return TR.get(lg, {}).get(sid, {}) if lg != "en" else {}


# ─────────────────────────── registry ───────────────────────────
# id -> title, group, vars (name -> meaning), text (default template), buttons (key -> (label, meaning))
REG: dict[str, dict] = {
    "home": {
        "title": "Home (main menu)", "group": "Main",
        "vars": {"name": "user's first name", "balance": "wallet balance", "spent": "total spent"},
        "text": (
            "{e_shop} <b>{bot_name}</b>\n"
            "Digital vouchers and subscriptions, delivered instantly.\n\n"
            "<blockquote>Welcome, <b>{name}</b>\n"
            "Balance  <b>{balance}</b>\n"
            "Total spent  {spent}</blockquote>\n\n"
            "Choose an option to continue."
        ),
        "buttons": {"shop": ("Buy Vouchers", "Shop button"), "wallet": ("Wallet", "Wallet button"),
                    "refer": ("Refer & Earn", "Referral button"), "orders": ("My Orders", "Orders button"),
                    "support": ("Support", "Support button"), "api": ("Reseller API", "API access button"),
                    "admin": ("Admin Panel", "Admin button (admins only)"),
                    "language": ("Language", "Opens the language picker"),
                    "website": ("Open Website", "Opens the website in the browser (needs HTTPS)")},
    },
    "shop": {
        "title": "Shop (category / product list)", "group": "Shop",
        "vars": {"title": "category name", "view": "Grid / Linear", "count": "products in this list"},
        "text": "{e_shop} <b>{title}</b>\n{count} products · live stock\n\nSelect a category or a product.",
        "buttons": {"grid": ("Grid", "Grid view toggle"), "linear": ("List", "List view toggle"),
                    "search": ("Search", "Search button"), "menu": ("Main Menu", "Back to home"),
                    "all": ("‹ All Products", "Back to all products (inside a brand)")},
    },
    "shop_empty": {
        "title": "Shop (no products)", "group": "Shop", "vars": {},
        "text": "{e_warning} <b>Catalog updating</b>\nNo products are available right now. Please check back shortly.", "buttons": {},
    },
    "product": {
        "title": "Product card", "group": "Shop",
        "vars": {"brand": "logo emoji", "name": "product name", "tiers": "price lines per quantity range", "price": "price per item", "usdt": "price per item in USDT", "stock": "items in stock", "max": "max per order", "qty": "selected quantity", "total": "total for that quantity"},
        "text": (
            "{brand} <b>{name}</b>\n\n"
            "{e_orders} Status: 🟢 <b>{stock} in stock</b>\n"
            "{e_check} Quantity: <b>1–{max}</b>\n\n"
            "{e_tag} <b>Bot prices</b>\n"
            "{tiers}\n\n"
            "{e_shop} <b>Select a quantity:</b>"
        ),
        "buttons": {"howto": ("How to Use", "Shown only for products that have a how-to guide"),
                    "custom": ("Custom Quantity", "Lets the buyer type any quantity"),
                    "alerts_on": ("Start Alerts", "Shown while the buyer's alerts are off"),
                    "alerts_off": ("Stop Alerts", "Shown while the buyer's alerts are on")},
    },
    "qty_ask": {
        "title": "Custom quantity (ask)", "group": "Shop", "vars": {"name": "product name", "max": "max per order"},
        "text": "{e_check} <b>Send quantity</b> for <b>{name}</b>\nExample: <code>12</code>\n\n<i>Max {max} per order.</i>", "buttons": {},
    },
    "qty_over": {
        "title": "Popup: quantity above stock", "group": "Shop", "vars": {"n": "items available"},
        "text": "Only {n} item(s) are available", "buttons": {},
    },
    "qty_max": {
        "title": "Popup: quantity above the per-order limit", "group": "Shop", "vars": {"n": "max per order"},
        "text": "Maximum {n} per order", "buttons": {},
    },
    "language": {
        "title": "Language picker", "group": "Main", "vars": {},
        "text": "{e_globe} <b>Choose your language</b>\nThe whole bot will switch to the language you pick.", "buttons": {},
    },
    "confirm": {
        "title": "Order review (enough balance)", "group": "Shop",
        "vars": {"brand": "logo emoji", "name": "product name", "qty": "quantity", "total": "order total", "balance": "balance now", "after": "balance after payment"},
        "text": (
            "{e_check} <b>Order summary</b>\n\n"
            "<blockquote>{brand} {name} × {qty}\n"
            "Total  <b>{total}</b>\n"
            "Balance  {balance} → {after}</blockquote>\n\n"
            "Confirm to complete your purchase."
        ),
        "buttons": {"pay": ("Confirm · {total}", "Pay button ({total} works)")},
    },
    "confirm_short": {
        "title": "Order review (balance too low)", "group": "Shop",
        "vars": {"brand": "logo emoji", "name": "product name", "qty": "quantity", "total": "order total", "balance": "balance now", "short": "missing amount"},
        "text": (
            "{e_warning} <b>Insufficient balance</b>\n\n"
            "<blockquote>{brand} {name} × {qty}\n"
            "Total  <b>{total}</b>\n"
            "Balance  {balance}\n"
            "Required top-up  <b>{short}</b></blockquote>\n\n"
            "Add funds to complete this order."
        ),
        "buttons": {"add": ("Add Funds", "Add funds button")},
    },
    "delivered": {
        "title": "Delivery message (header)", "group": "Shop",
        "vars": {"name": "product name", "qty": "items (e.g. × 2, empty for 1)", "order_id": "order id"},
        "text": "{e_success} <b>Order delivered</b>\n{name}{qty}\nOrder ID  <code>{order_id}</code>",
        "buttons": {},
    },
    "stock_changed": {
        "title": "Stock changed notice", "group": "Shop", "vars": {},
        "text": "{e_warning} <b>Stock updated</b>\nAvailability changed while you were ordering. Please select again.",
        "buttons": {"shop": ("Back to Shop", "Shop button")},
    },
    "unavailable": {
        "title": "Product unavailable notice", "group": "Shop", "vars": {},
        "text": "{e_warning} <b>Product unavailable</b>\nThis product is no longer listed.", "buttons": {},
    },
    "alert_restock": {
        "title": "Restock alert (sent to all users)", "group": "Alerts",
        "vars": {"brand": "logo emoji", "name": "product name", "price": "current price", "stock": "items in stock", "max": "max per order"},
        "text": (
            "{e_bell} <b>Back in stock</b>\n\n"
            "<blockquote>{brand} <b>{name}</b>\n"
            "Price  <b>{price}</b>\n"
            "Available  {stock}</blockquote>\n\n"
            "This item has just been restocked."
        ),
        "buttons": {"buy": ("Buy Now", "Opens the product"), "stop": ("Stop Alerts", "Mutes all alerts for this user")},
    },
    "alert_price": {
        "title": "Price-drop alert (sent to all users)", "group": "Alerts",
        "vars": {"brand": "logo emoji", "name": "product name", "old": "previous price", "new": "price now",
                 "drop": "percent saved (e.g. 12)", "stock": "items in stock", "max": "max per order"},
        "text": (
            "{e_tag} <b>Price drop</b>\n\n"
            "<blockquote>{brand} <b>{name}</b>\n"
            "Previous  <s>{old}</s>\n"
            "Now  <b>{new}</b>  ({drop}% off)\n"
            "Available  {stock}</blockquote>"
        ),
        "buttons": {"buy": ("Buy Now", "Opens the product"), "shop": ("Browse Store", "Opens the shop"), "stop": ("Stop Alerts", "Mutes all alerts for this user")},
    },
    "alert_new": {
        "title": "New product alert (sent to all users)", "group": "Alerts",
        "vars": {"brand": "logo emoji", "name": "product name", "price": "price", "stock": "items in stock", "max": "max per order"},
        "text": (
            "{e_gift} <b>New in store</b>\n\n"
            "<blockquote>{brand} <b>{name}</b>\n"
            "Price  <b>{price}</b>\n"
            "Available  {stock}</blockquote>"
        ),
        "buttons": {"buy": ("View Product", "Opens the product"), "shop": ("Browse Store", "Opens the shop"), "stop": ("Stop Alerts", "Mutes all alerts for this user")},
    },
    "alert_stock": {
        "title": "Stock alert (DM to users: +N added)", "group": "Alerts",
        "vars": {"brand": "logo emoji", "name": "product name", "added": "items just added (e.g. 25)", "total": "total available now",
                 "price": "current price", "max": "max per order"},
        "text": (
            "{e_siren} <b>Stock Alert!</b>\n\n"
            "Product: {brand} <b>{name}</b>\n"
            "New stock added: <b>+{added}</b>\n"
            "Total available: <b>{total}</b>\n\n"
            "Tap below to buy now, or stop future alerts."
        ),
        "buttons": {"buy": ("Buy {name}", "Opens the product ({name}, {price}, {total} work)"),
                    "stop": ("Stop Alerts", "Mutes alerts for this user (they can turn them back on)")},
    },
    "alerts_stopped": {
        "title": "Alerts stopped (confirmation)", "group": "Alerts", "vars": {"name": "user's first name"},
        "text": "{e_stop} <b>Alerts stopped</b>\nYou will no longer receive stock, restock, price-drop or new-product alerts. You can turn them back on any time.",
        "buttons": {"on": ("Turn Alerts On", "Turns alerts back on")},
    },
    "alerts_resumed": {
        "title": "Alerts turned on (confirmation)", "group": "Alerts", "vars": {"name": "user's first name"},
        "text": "{e_bell} <b>Alerts are back on</b>\nYou will be notified about new stock, restocks and price drops.",
        "buttons": {"off": ("Stop Alerts", "Mutes alerts again")},
    },
    "join_welcome": {
        "title": "Join group (new user, 1 min after /start)", "group": "Community",
        "vars": {"name": "user's first name", "group": "group name", "members": "member count (e.g. 6,498)"},
        "text": (
            "{e_group} <b>Welcome to {bot_name}, {name}</b>\n\n"
            "Your account is ready. Join our official community to stay ahead of every drop:\n\n"
            "<blockquote>{e_siren} Instant stock and restock alerts\n"
            "{e_tag} Price drops and exclusive offers\n"
            "{e_check} Live order proofs from real buyers\n"
            "{e_support} Fast help from our team</blockquote>\n\n"
            "{e_star} <b>{members}</b> members are already inside. Tap <b>Join Group</b>, it takes five seconds."
        ),
        "buttons": {"join": ("Join Group", "Opens the group invite link"), "check": ("I've Joined", "Checks the membership")},
    },
    "join_reminder": {
        "title": "Join group (reminder for existing users)", "group": "Community",
        "vars": {"name": "user's first name", "group": "group name", "members": "member count (e.g. 6,498)"},
        "text": (
            "{e_bell} <b>{name}, don't miss the next drop</b>\n\n"
            "Stock updates, price changes and member-only offers are announced first in the official <b>{bot_name}</b> group, "
            "often before they reach the bot.\n\n"
            "<blockquote>{e_siren} Restock alerts in real time\n"
            "{e_gift} Exclusive offers for members\n"
            "{e_support} Direct support from our team</blockquote>\n\n"
            "Join <b>{members}</b> members and never miss a restock."
        ),
        "buttons": {"join": ("Join Group", "Opens the group invite link"), "check": ("I've Joined", "Checks the membership")},
    },
    "force_join": {
        "title": "Force join (users must join before using the bot)", "group": "Community",
        "vars": {"name": "user's first name", "group": "group name", "members": "member count (e.g. 6,498)"},
        "text": (
            "{e_lock} <b>Join our group to continue, {name}</b>\n\n"
            "To use <b>{bot_name}</b> you need to be a member of our official group first.\n\n"
            "<blockquote>{e_siren} Live stock and restock alerts\n"
            "{e_tag} Member-only offers\n"
            "{e_support} Fast help from our team</blockquote>\n\n"
            "{e_star} <b>{members}</b> members are already inside.\n"
            "1. Tap <b>Join Group</b>\n2. Come back and tap <b>I've Joined</b>"
        ),
        "buttons": {"join": ("Join Group", "Opens the group invite link"), "check": ("I've Joined", "Checks the membership, then opens the store")},
    },
    "join_thanks": {
        "title": "Join group (thank you after joining)", "group": "Community",
        "vars": {"name": "user's first name", "group": "group name"},
        "text": "{e_success} <b>You're in, {name}</b>\nThank you for joining <b>{group}</b>. Watch the group for live stock updates and offers.",
        "buttons": {"home": ("Open Store", "Opens the main menu")},
    },
    "join_not_yet": {
        "title": "Join group (membership retry)", "group": "Community", "vars": {},
        "text": "We couldn’t confirm membership in all required chats. Check the links below. If you just joined, wait a few seconds and try again.", "buttons": {},
    },
    "wallet": {
        "title": "Wallet", "group": "Wallet",
        "vars": {"balance": "balance (USDT · ₹)", "usdt": "balance in USDT", "inr": "balance in ₹ (e.g. ₹20.00)", "referral": "legacy referral earnings (USDT)",
                 "reward_balance": "available referral credit (USDT)",
                 "spent": "total spent", "rate": "USDT → ₹ rate", "id": "Telegram id"},
        "text": (
            "{e_wallet} <b>My Wallet</b>\n\n"
            "<blockquote>Cash balance: <b>{usdt}</b>\n"
            "Approx. INR value: <b>{inr}</b>\n"
            "Available referral credit: <b>{reward_balance}</b></blockquote>\n\n"
            "{e_money} Conversion: <b>{rate}</b>\n\n"
            "<b>UPI</b> top-ups are converted once, at this rate. "
            "<b>Binance Pay</b>: send the exact USDT amount shown and it is verified automatically, then credited in full. "
            "Pay in USDT with <b>CryptoBot</b>. Your wallet is credited automatically once payment is confirmed.\n\n"
            "<i>This is closed-loop shopping credit: no transfer or withdrawal.</i>"
        ),
        "buttons": {"add": ("Add Funds", "Add funds button"), "orders": ("Order History", "Orders button"),
                    "redeem": ("Redeem Code", "Promo-code button"), "shop": ("Buy Products", "Shop button"), "back": ("Back", "Back button")},
    },
    "deposit_menu": {
        "title": "Add funds (choose method)", "group": "Wallet", "vars": {},
        "text": "{e_money} <b>Add funds</b>\nSelect a payment method. Your balance is updated automatically once the payment is confirmed.",
        "buttons": {"upi": ("UPI · Instant", "UPI button"), "binance": ("Binance Pay", "Binance Pay button"),
                    "cryptobot": ("CryptoBot · USDT", "CryptoBot button"), "crypto": ("CC Payment", "CC Payment button"),
                    "chain": ("Crypto", "Crypto button 2 (Binance wallet)")},
    },
    "binance_amount": {
        "title": "Binance Pay amount (prompt)", "group": "Wallet", "vars": {"min": "minimum USDT", "max": "maximum USDT"},
        "text": "{e_pay} <b>Binance Pay Wallet Deposit</b>\n\nSend the exact USDT amount you want to add.\n\n<blockquote>Minimum: <b>{min} USDT</b>\nMaximum: <b>{max} USDT</b></blockquote>\n\nExample: <code>25.5</code>\nSend /cancel to stop.", "buttons": {},
    },
    "binance_pay": {
        "title": "Binance Pay instructions", "group": "Wallet", "vars": {"payid": "your Binance Pay ID", "amount": "amount in USDT"},
        "text": ("{e_pay} <b>Binance Pay Wallet Deposit</b>\n\n"
                 "<blockquote>1. Open Binance → Pay → Send\n2. Choose <b>Pay ID</b> and enter <code>{payid}</code>\n3. Send exactly <b>{amount} USDT</b>\n"
                 "4. Open that payment's details and copy the <b>Order ID</b>\n5. Tap <b>Submit Order ID</b> below and send it here</blockquote>\n\n"
                 "Your wallet is credited right after the Order ID is verified."),
        "buttons": {"copy": ("Copy Pay ID", "Copy Pay ID button"), "submit": ("Submit Order ID", "Submit Order ID button"), "back": ("Back", "Back button")},
    },
    "deposit_manual": {
        "title": "Add funds (no gateway: manual)", "group": "Wallet",
        "vars": {"info": "DEPOSIT_INFO text", "id": "Telegram id"},
        "text": "{e_money} <b>Add funds</b>\n{info}\n\nYour ID  <code>{id}</code>",
        "buttons": {"support": ("Contact Support", "Support button")},
    },
    "upi_loading": {
        "title": "UPI QR (generating)", "group": "Wallet", "vars": {},
        "text": "{e_loading} <b>Preparing your payment</b>\nGenerating a secure QR code. This takes a few seconds.", "buttons": {},
    },
    "upi_qr": {
        "title": "UPI QR (payment screen)", "group": "Wallet",
        "vars": {"amount": "amount to pay (e.g. 250)", "credit": "wallet credit in USD", "minutes": "QR validity (min)", "ref": "payment reference"},
        "text": (
            "<b>Pay ₹{amount}</b> · {minutes} min\n"
            "Wallet credit: {credit} USDT\n"
            "Ref: <code>{ref}</code>"
        ),
        "buttons": {"check": ("Check Payment", "Manual check button"), "cancel": ("Cancel", "Cancel payment"), "home": ("Home", "Back to home")},
    },
    "upi_error": {
        "title": "UPI QR (error)", "group": "Wallet", "vars": {},
        "text": "{e_warning} <b>QR could not be generated</b>\nPlease try again in a moment.", "buttons": {},
    },
    "redeem_ask": {
        "title": "Redeem code (prompt)", "group": "Wallet", "vars": {},
        "text": "{e_gift} <b>Redeem code</b>\nEnter your promo code.", "buttons": {},
    },
    "redeem_ok": {
        "title": "Redeem code (success)", "group": "Wallet", "vars": {"amount": "bonus credited", "balance": "new balance"},
        "text": "{e_success} <b>Code redeemed</b>\n<blockquote>Credited  <b>{amount}</b>\nNew balance  {balance}</blockquote>", "buttons": {},
    },
    "orders": {
        "title": "My orders (list)", "group": "Orders", "vars": {"page": "page number"},
        "text": "{e_orders} <b>My orders</b>\nPage {page} · select an order to view details.",
        "buttons": {"prev": ("Previous", "Previous page"), "next": ("Next", "Next page")},
    },
    "orders_empty": {
        "title": "My orders (empty)", "group": "Orders", "vars": {},
        "text": "{e_orders} <b>No orders yet</b>\nYour purchases will appear here.",
        "buttons": {"shop": ("Browse Store", "Shop button")},
    },
    "order": {
        "title": "Order details", "group": "Orders",
        "vars": {"order_id": "order id", "product": "product", "qty": "quantity", "paid_label": "Paid / Amount", "paid": "amount",
                 "status": "status", "when": "date"},
        "text": (
            "{e_orders} <b>Order</b>  <code>{order_id}</code>\n\n"
            "<blockquote>{product} × {qty}\n"
            "{paid_label}  <b>{paid}</b>\n"
            "Status  {status}\n"
            "Date  {when}</blockquote>"
        ),
        "buttons": {"items": ("View Items", "Re-send items button"), "support": ("Contact Support", "Support button")},
    },
    "store_unavailable": {
        "title": "Store unavailable (catalog)", "group": "Shop", "vars": {},
        "text": "{e_warning} <b>Store temporarily unavailable</b>\nPlease try again in a moment.",
        "buttons": {"retry": ("Try Again", "Retry button")},
    },
    "store_unavailable_buy": {
        "title": "Store unavailable (during purchase)", "group": "Shop", "vars": {},
        "text": "{e_warning} <b>Store temporarily unavailable</b>\nYou were not charged. Please try again.",
        "buttons": {"shop": ("Back to Shop", "Shop button")},
    },
    "search_ask": {
        "title": "Search (prompt)", "group": "Shop", "vars": {},
        "text": "{e_search} <b>Search products</b>\nType a product name, for example <i>gemini</i> or <i>canva</i>.", "buttons": {},
    },
    "search_results": {
        "title": "Search (results)", "group": "Shop", "vars": {"q": "search text", "n": "results found", "more": "' · showing 15' when more exist"},
        "text": "{e_search} <b>Results for “{q}”</b>\n{n} found{more}",
        "buttons": {"search": ("New Search", "Search again"), "shop": ("Browse Store", "Shop button"), "menu": ("Main Menu", "Home button")},
    },
    "search_none": {
        "title": "Search (no results)", "group": "Shop", "vars": {"q": "search text"},
        "text": "{e_search} <b>No results for “{q}”</b>\nTry a shorter or different name.",
        "buttons": {"search": ("New Search", "Search again"), "shop": ("Browse Store", "Shop button"), "menu": ("Main Menu", "Home button")},
    },
    "order_processing": {
        "title": "Order (processing)", "group": "Shop", "vars": {},
        "text": "{e_loading} <b>Processing your order</b>\n{e_lock} Securing your payment\n{e_bolt} Preparing instant delivery", "buttons": {},
    },
    "order_complete": {
        "title": "Order complete (receipt)", "group": "Shop",
        "vars": {"brand": "logo emoji", "name": "product name", "qty": "quantity", "paid": "amount paid", "balance": "balance left", "order_id": "order id"},
        "text": (
            "{e_party} <b>Payment successful</b>\n\n"
            "<blockquote>{brand} {name} × {qty}\n"
            "{e_money} Paid  <b>{paid}</b>\n"
            "{e_wallet} Balance  {balance}\n"
            "{e_orders} Order ID  <code>{order_id}</code></blockquote>\n\n"
            "{e_rocket} Your items are on the way below."
        ),
        "buttons": {"more": ("Continue Shopping", "Shop button"), "details": ("Order Details", "Opens the order"), "home": ("Main Menu", "Home button")},
    },
    "order_failed": {
        "title": "Order failed (refunded)", "group": "Shop", "vars": {"reason": "reason shown to the user"},
        "text": "{e_warning} <b>Order could not be completed</b>\n{reason}\nYour balance has been restored.",
        "buttons": {"shop": ("Back to Shop", "Shop button")},
    },
    "order_verifying": {
        "title": "Order under verification", "group": "Shop", "vars": {"order_id": "order id"},
        "text": "{e_loading} <b>Verifying your order</b>\n<blockquote>Order ID  <code>{order_id}</code></blockquote>\nYou will not be charged twice. We will notify you as soon as it is confirmed.",
        "buttons": {"support": ("Contact Support", "Support button")},
    },
    "order_error": {
        "title": "Order error (not charged)", "group": "Shop", "vars": {},
        "text": "{e_warning} <b>Something went wrong</b>\nYou were not charged. Please try again.",
        "buttons": {"shop": ("Back to Shop", "Shop button")},
    },
    "insufficient": {
        "title": "Insufficient balance (at payment)", "group": "Shop", "vars": {},
        "text": "{e_warning} <b>Insufficient balance</b>\nAdd funds to your wallet and try again.",
        "buttons": {"add": ("Add Funds", "Add funds button")},
    },
    "wallet_credited": {
        "title": "Wallet credited by admin (to user)", "group": "Wallet", "vars": {"added": "amount added", "balance": "new balance"},
        "text": "{e_party} <b>Wallet credited</b>\n<blockquote>{e_money} Added  <b>{added}</b>\n{e_wallet} Balance  <b>{balance}</b></blockquote>",
        "buttons": {"shop": ("Browse Store", "Shop button")},
    },
    "payment_received": {
        "title": "Payment received (deposit success)", "group": "Wallet", "vars": {"added": "amount added", "balance": "new balance"},
        "text": "{e_party} <b>Payment received</b>\n<blockquote>{e_money} Added  <b>{added}</b>\n{e_wallet} Balance  <b>{balance}</b></blockquote>\n{e_star} Thank you. Your wallet is ready to use.",
        "buttons": {"shop": ("Browse Store", "Shop button")},
    },
    "payment_cancelled": {
        "title": "Payment cancelled", "group": "Wallet", "vars": {},
        "text": "{e_warning} <b>Payment cancelled</b>\nPlease do not pay using that QR code anymore.",
        "buttons": {"add": ("Add Funds", "Add funds button")},
    },
    "qr_expired": {
        "title": "QR expired", "group": "Wallet", "vars": {},
        "text": "{e_warning} <b>QR code expired</b>\nPlease do not use this QR code. Generate a new one to continue.",
        "buttons": {"add": ("Add Funds", "Add funds button")},
    },
    "custom_amount": {
        "title": "UPI amount (prompt)", "group": "Wallet", "vars": {"min": "minimum ₹", "max": "maximum ₹", "rate": "₹ per 1 USDT"},
        "text": "{e_money} <b>Add Funds</b>\n\nSend the INR amount from ₹{min} to ₹{max}. It will be converted at 1 USDT = ₹{rate}.\n\nExample: <code>100</code>\nSend /cancel to stop.", "buttons": {},
    },
    "deposit_offer": {
        "title": "Deposit offer (sent after an unpaid QR)", "group": "Offers",
        "vars": {"brand": "reward's brand logo (from the product logo you set)", "reward": "reward name set in /offer", "name": "user's first name",
                 "min": "minimum deposit in ₹ ('any amount' if none)", "hours": "how long the offer is valid"},
        "text": (
            "{e_gift} <b>An exclusive reward, reserved for you</b>\n\n"
            "{brand} <b>{reward}</b>  ·  complimentary\n\n"
            "{name}, we have set aside a <b>{reward}</b> for you. Add funds to your wallet within the next <b>{hours} hours</b> "
            "and it is delivered here instantly, at no extra cost.\n\n"
            "<blockquote>{e_bell} Members-only reward · limited coupons\n"
            "{e_check} Qualifying deposit  <b>{min}</b>\n"
            "{e_loading} Offer closes in <b>{hours} hours</b></blockquote>\n\n"
            "Tap <b>Deposit Now</b> to claim it before it is gone."
        ),
        "buttons": {"deposit": ("Deposit Now", "Opens Add Funds")},
    },
    "bonus_offer": {
        "title": "Deposit bonus message", "group": "Offers",
        "vars": {"bonus": "tiers on one line, e.g. ₹10 + ₹1 = ₹11 | ₹50 + ₹5 = ₹55", "tiers": "tiers one per line", "name": "user's first name"},
        "text": (
            "{e_gift} <b>DEPOSIT BONUS</b>\n"
            "<i>Add funds and receive extra balance</i>\n\n"
            "{tiers}\n\n"
            "{e_check} One-time offer on your <b>next deposit</b>\n"
            "{e_money} Credited instantly · use on any purchase"
        ),
        "buttons": {"deposit": ("Deposit Now", "Opens Add Funds")},
    },
    "offer_reward": {
        "title": "Offer reward (sent after the deposit)", "group": "Offers",
        "vars": {"brand": "reward's brand logo (from the product logo you set)", "coupon": "this user's own coupon (different for every user)",
                 "reward": "reward name set in /offer", "name": "user's first name"},
        "text": (
            "{e_success} <b>Reward unlocked, {name}</b>\n\n"
            "{brand} <b>{reward}</b>\n\n"
            "<i>Thank you for your deposit. Your complimentary {reward} is ready. Please follow the steps below carefully.</i>\n\n"
            "<blockquote><i>Your personal coupon (tap to copy)</i>\n{coupon}</blockquote>\n\n"
            "<b>How to activate</b>\n"
            "1. <i>Copy your coupon above.</i>\n"
            "2. Tap <b>Redeem</b> below. <i>The Spotify page opens.</i>\n"
            "3. Tap <b>Start trial</b> and log in with a <b>fresh, new Spotify account</b>. <i>An account that has already used Premium will not work.</i>\n"
            "4. Enter your coupon and tap <b>Continue</b>.\n"
            "5. <i>On the payment page, select any one payment method and complete the setup.</i> Keep <b>₹1-2</b> in that account for verification.\n"
            "6. <i>Auto-pay is set up and your</i> <b>{reward}</b> <i>becomes active.</i>\n\n"
            "<blockquote>{e_warning} <b>Important: switch off auto-pay</b>\n"
            "<i>Once Premium is active, open your UPI app and</i> <b>delete the auto-pay (mandate)</b> <i>for Spotify. "
            "If you skip this, money may be debited from your account later.</i></blockquote>\n\n"
            "<i>This coupon is yours alone. Please do not share it.</i>"
        ),
        "buttons": {"redeem": ("Redeem", "Opens your Redeem link (hidden when no link is set)")},
    },
    "nav": {
        "title": "Navigation (Back / Home)", "group": "System", "vars": {},
        "text": "Back and Home buttons are shared by every screen. Only their labels can be edited.",
        "buttons": {"back": ("Back", "Back button"), "home": ("Home", "Home button")},
    },
    "maintenance": {
        "title": "Maintenance message", "group": "System", "vars": {},
        "text": "{e_warning} <b>Scheduled maintenance</b>\nWe will be back shortly. Thank you for your patience.", "buttons": {},
    },
    "banned": {
        "title": "Banned message", "group": "System", "vars": {},
        "text": "<b>Access restricted</b>\nYour account has been restricted. Contact support if you think this is a mistake.", "buttons": {},
    },
}
# default icon slot for each button (admin can switch the icon off per button; '' = no icon by default)
ICONS: dict[tuple, str] = {
    ("home", "shop"): "shop", ("home", "wallet"): "wallet", ("home", "refer"): "refer", ("home", "orders"): "orders",
    ("home", "support"): "support", ("home", "admin"): "admin", ("home", "api"): "list",
    ("shop", "grid"): "", ("shop", "linear"): "", ("shop", "search"): "search", ("shop", "menu"): "home",
    ("product", "custom"): "orders", ("product", "alerts_on"): "bell", ("product", "alerts_off"): "stop", ("home", "language"): "globe", ("confirm", "pay"): "check", ("confirm_short", "add"): "money",
    ("stock_changed", "shop"): "shop",
    ("alert_restock", "buy"): "shop", ("alert_restock", "shop"): "", ("alert_price", "buy"): "shop", ("alert_price", "shop"): "",
    ("alert_new", "buy"): "shop", ("alert_new", "shop"): "",
    ("alert_restock", "stop"): "stop", ("alert_price", "stop"): "stop", ("alert_new", "stop"): "stop",
    ("alert_stock", "buy"): "shop", ("alert_stock", "stop"): "stop",
    ("alerts_stopped", "on"): "bell", ("alerts_resumed", "off"): "stop",
    ("join_welcome", "join"): "diamond", ("join_welcome", "check"): "check", ("join_reminder", "join"): "diamond", ("join_reminder", "check"): "check",
    ("join_thanks", "home"): "home", ("force_join", "join"): "diamond", ("force_join", "check"): "check",
    ("wallet", "add"): "money", ("wallet", "redeem"): "gift", ("wallet", "orders"): "orders", ("wallet", "shop"): "shop", ("wallet", "back"): "back", ("shop", "all"): "", ("binance_pay", "copy"): "copy", ("binance_pay", "submit"): "check", ("binance_pay", "back"): "back",
    ("deposit_menu", "upi"): "upi", ("deposit_menu", "binance"): "binance", ("deposit_menu", "cryptobot"): "cryptobot",
    ("deposit_menu", "crypto"): "crypto", ("deposit_menu", "chain"): "crypto", ("deposit_manual", "support"): "support",
    ("upi_qr", "check"): "check", ("upi_qr", "cancel"): "cancel", ("upi_qr", "home"): "home",
    ("orders", "prev"): "prev", ("orders", "next"): "next", ("orders_empty", "shop"): "shop",
    ("product", "howto"): "copy", ("order", "items"): "orders", ("order", "support"): "support",
    ("refer", "share"): "share", ("refer", "copy"): "copy",
    ("nav", "back"): "back", ("nav", "home"): "home",
    ("store_unavailable", "retry"): "check", ("store_unavailable_buy", "shop"): "shop",
    ("search_results", "search"): "search", ("search_results", "shop"): "shop", ("search_results", "menu"): "home",
    ("search_none", "search"): "search", ("search_none", "shop"): "shop", ("search_none", "menu"): "home",
    ("order_complete", "more"): "shop", ("order_complete", "details"): "orders", ("order_complete", "home"): "home",
    ("order_failed", "shop"): "shop", ("order_verifying", "support"): "support", ("order_error", "shop"): "shop",
    ("insufficient", "add"): "money", ("wallet_credited", "shop"): "shop", ("payment_received", "shop"): "shop",
    ("payment_cancelled", "add"): "money", ("qr_expired", "add"): "money", ("deposit_offer", "deposit"): "money", ("bonus_offer", "deposit"): "money", ("offer_reward", "redeem"): "gift",
}
# buttons that must always stay (hiding them would break navigation or the purchase flow)
FIXED: set[tuple] = {
    ("home", "admin"), ("confirm", "pay"), ("confirm_short", "add"),
    ("nav", "back"), ("nav", "home"), ("insufficient", "add"),
}
GROUPS = ["Main", "Shop", "Alerts", "Community", "Wallet", "Orders", "Refer", "Offers", "System"]

OVR: dict[str, dict] = {}  # id -> {"text": str, "buttons": {key: label}, "photo": file_id}
_EMO_HOOK = {"fn": None}  # theme.E set by main (slot -> inline emoji)


def set_emoji_hook(fn):
    _EMO_HOOK["fn"] = fn


# ─────────────────────────── button controls (hide / icon) ───────────────────────────
def default_icon(sid: str, key: str) -> str:
    return ICONS.get((sid, key), "")


def can_hide(sid: str, key: str) -> bool:
    return (sid, key) not in FIXED


def visible(sid: str, key: str) -> bool:
    """False when the admin hid this button (protected buttons are always visible)."""
    if not can_hide(sid, key):
        return True
    return key not in (OVR.get(sid, {}).get("hidden") or [])


def toggle_hidden(sid: str, key: str) -> bool:
    """Returns the new 'hidden' state."""
    if not can_hide(sid, key):
        return False
    o = OVR.setdefault(sid, {})
    hid = list(o.get("hidden") or [])
    if key in hid:
        hid.remove(key)
    else:
        hid.append(key)
    if hid:
        o["hidden"] = hid
    else:
        o.pop("hidden", None)
    return key in hid


def icon_for(sid: str, key: str) -> str:
    """Slot name to use, '' for no icon. Admin choice wins over the default."""
    ic = (OVR.get(sid, {}).get("icons") or {})
    if key in ic:
        return ic[key]
    return default_icon(sid, key)


def icon_is_on(sid: str, key: str) -> bool:
    return bool(icon_for(sid, key))


def toggle_icon(sid: str, key: str) -> bool:
    """Switch a button's icon on/off. Returns the new 'on' state."""
    o = OVR.setdefault(sid, {})
    ic = dict(o.get("icons") or {})
    on_now = icon_is_on(sid, key)
    dflt = default_icon(sid, key)
    if on_now:
        ic[key] = ""
    else:
        ic[key] = dflt or "category"
    if ic.get(key) == dflt:
        ic.pop(key, None)
    if ic:
        o["icons"] = ic
    else:
        o.pop("icons", None)
    return icon_is_on(sid, key)


def reset_button(sid: str, key: str):
    o = OVR.get(sid)
    if not o:
        return
    (o.get("buttons") or {}).pop(key, None)
    (o.get("icons") or {}).pop(key, None)
    if key in (o.get("hidden") or []):
        o["hidden"].remove(key)
    for f in ("buttons", "icons", "hidden"):
        if f in o and not o[f]:
            o.pop(f)
    if not o:
        OVR.pop(sid, None)


def reset_all():
    OVR.clear()


SAMPLE = {
    "name": "Rahul", "balance": "6.00 USDT · ₹540", "spent": "14.00 USDT · ₹1,260", "title": "Streaming", "view": "Grid", "count": "24",
    "brand": "🔹", "price": "₹120", "usdt": "1.33 USDT", "tiers": "1–19: 1.33 USDT · ₹120\n20–49: 1.33 USDT · ₹120", "stock": "48", "max": "10", "qty": "2", "total": "2.67 USDT · ₹240", "after": "3.33 USDT · ₹300", "short": "2.00 USDT · ₹180",
    "order_id": "OD240611A1B2", "old": "1.67 USDT · ₹150", "new": "1.33 USDT · ₹120", "drop": "20", "rate": "1 USDT = ₹90", "id": "123456789",
    "info": "Contact support to add funds.", "amount": "₹250", "credit": "2.78", "minutes": "15", "ref": "DP240611ABC123",
    "payid": "123456789", "usdt": "6.00 USDT", "inr": "₹600.00", "referral": "0.50 USDT", "reward_balance": "0.05 USDT", "page": "1", "product": "Netflix Premium", "paid_label": "Paid", "paid": "2.67 USDT · ₹240", "status": "Completed",
    "q": "netflix", "n": "3", "more": "", "reason": "This product is temporarily unavailable.", "added": "2.78 USDT (₹250)", "min": "10", "max": "10,000",
    "group": "Cuppons Store Community", "members": "6,498",
    "coupon": "SPOT-3M-AB12-CD34", "hours": "24", "reward": "Spotify Premium 3 Months", "when": "11 Jun 2026, 14:30 UTC", "percent": "10", "invited": "5", "earned": "1.33 USDT · ₹120", "link": "https://t.me/yourbot?start=ref_c4af8e976391b4fdbaa46d15903c99b87",
}


# ─────────────────────────── persistence ───────────────────────────
async def load(db):
    raw = await db.get_setting("screens")
    OVR.clear()
    if raw:
        try:
            OVR.update(json.loads(raw))
        except Exception:
            pass


async def save(db):
    await db.set_setting("screens", json.dumps(OVR, ensure_ascii=False))


# ─────────────────────────── rendering ───────────────────────────
_PH = re.compile(r"\{(\w+)\}")


def fmt(template: str, **vars) -> str:
    """Safe {placeholder} substitution: unknown names stay as typed, no attribute access / format specs."""
    return _PH.sub(lambda m: str(vars[m.group(1)]) if m.group(1) in vars else m.group(0), template)


def _slots(template: str) -> dict:
    fn = _EMO_HOOK["fn"]
    out = {}
    for name in set(_PH.findall(template)):
        if name.startswith("e_") and fn:
            out[name] = fn(name[2:])
    return out


def default_text(sid: str) -> str:
    return REG[sid]["text"]


def current_text(sid: str) -> str:
    return OVR.get(sid, {}).get("text") or REG[sid]["text"]


def render(sid: str, bot_name: str = "", **vars) -> str:
    t = OVR.get(sid, {}).get("text") or _tr(sid).get("text") or REG[sid]["text"]  # admin's own text > translation > default
    vars = {**_slots(t), "bot_name": bot_name, **vars}
    return fmt(t, **vars)


def label(sid: str, key: str, **vars) -> str:
    base = OVR.get(sid, {}).get("buttons", {}).get(key) or (_tr(sid).get("buttons") or {}).get(key) or REG[sid]["buttons"][key][0]
    return fmt(base, **vars)


def default_label(sid: str, key: str) -> str:
    return REG[sid]["buttons"][key][0]


def current_label(sid: str, key: str) -> str:
    return OVR.get(sid, {}).get("buttons", {}).get(key) or REG[sid]["buttons"][key][0]


def photo(sid: str):
    return OVR.get(sid, {}).get("photo") or None


def is_custom(sid: str) -> bool:
    o = OVR.get(sid)
    return bool(o and (o.get("text") or o.get("buttons") or o.get("photo") or o.get("hidden") or o.get("icons")))


def set_text(sid: str, text: str):
    OVR.setdefault(sid, {})["text"] = text


def set_label(sid: str, key: str, value: str):
    OVR.setdefault(sid, {}).setdefault("buttons", {})[key] = value


def set_photo(sid: str, file_id: str | None):
    o = OVR.setdefault(sid, {})
    if file_id:
        o["photo"] = file_id
    else:
        o.pop("photo", None)


def reset(sid: str):
    OVR.pop(sid, None)


# per-screen sample values where a name (added / total) means something different from the global sample
SAMPLE_BY_SCREEN = {"alert_stock": {"name": "Picsart Pro 6 Months", "added": "25", "total": "85"},
                     "bonus_offer": {"bonus": "₹10 + ₹1 = ₹11  |  ₹50 + ₹5 = ₹55", "tiers": "💳 <b>₹10</b>  +  🎁 <b>₹1</b>  =  💰 <b>₹11</b>\n💳 <b>₹50</b>  +  🎁 <b>₹5</b>  =  💰 <b>₹55</b>"}}


def sample_vars(sid: str) -> dict:
    out = {k: SAMPLE.get(k, f"‹{k}›") for k in REG[sid]["vars"]}
    out.update(SAMPLE_BY_SCREEN.get(sid, {}))
    if sid == "bonus_offer":  # preview with the same (premium) emoji the real message uses
        e = _EMO_HOOK["fn"] or (lambda slot: {"wallet": "👛", "gift": "🎁", "money": "💰"}[slot])
        out["tiers"] = "\n".join(f"{e('wallet')} <b>₹{a}</b>  +  {e('gift')} <b>₹{b}</b>  =  {e('money')} <b>₹{a + b}</b>" for a, b in ((10, 1), (50, 5), (100, 10)))
    return out


# ─────────────────────────── validation ───────────────────────────
_ALLOWED = {"b", "strong", "i", "em", "u", "ins", "s", "strike", "del", "code", "pre", "a", "blockquote", "tg-spoiler", "tg-emoji", "span"}
_VOID = set()


class _Check(HTMLParser):
    def __init__(self):
        super().__init__()
        self.stack, self.err = [], None

    def handle_starttag(self, tag, attrs):
        if tag not in _ALLOWED:
            self.err = f"Tag <{tag}> is not allowed in Telegram HTML"
        elif tag not in _VOID:
            self.stack.append(tag)

    def handle_endtag(self, tag):
        if not self.stack or self.stack[-1] != tag:
            self.err = self.err or f"Closing tag </{tag}> does not match"
        else:
            self.stack.pop()


def check_html(text: str) -> str | None:
    """Returns an error string, or None when the template is safe to send."""
    if not text.strip():
        return "Text is empty"
    if len(text) > 3500:
        return "Text is too long (max ~3500 characters)"
    p = _Check()
    try:
        p.feed(text)
        p.close()
    except Exception as e:  # pragma: no cover
        return f"Invalid HTML: {e}"
    if p.err:
        return p.err
    if p.stack:
        return f"Tag <{p.stack[-1]}> is never closed"
    return None


def unknown_vars(sid: str, text: str) -> list[str]:
    ok = set(REG[sid]["vars"]) | {"bot_name"}
    return sorted(n for n in set(_PH.findall(text)) if n not in ok and not n.startswith("e_"))
