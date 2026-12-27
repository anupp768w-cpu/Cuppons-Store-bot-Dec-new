# Cuppon's Store v61 — Telegram bot and storefront

Manage your own digital products in **Admin → My products** or use /stock in a private Telegram chat. [V61 setup and inventory guide](V61.md) covers direct delivery, stock alerts and optional reseller access.

The dark storefront shows up to five in-stock subscriptions with their catalog prices. Select a card for details, or swipe to compare plans on mobile. The web wallet supports Razorpay UPI and Binance Pay. React and Motion add an animated storefront, cart feedback and payment transitions. The compiled browser assets are included.

| Current Supabase setup | Run in the SQL Editor before deploying |
| --- | --- |
| v60 | [upgrade_v61.sql](upgrade_v61.sql) |
| v58 or v59 | [upgrade_v60.sql](upgrade_v60.sql), then [upgrade_v61.sql](upgrade_v61.sql) |
| v56 or v57 | [upgrade_v58.sql](upgrade_v58.sql), then [upgrade_v60.sql](upgrade_v60.sql), then [upgrade_v61.sql](upgrade_v61.sql) |
| v55 | [upgrade_v56.sql](upgrade_v56.sql) followed by [upgrade_v58.sql](upgrade_v58.sql), then [upgrade_v60.sql](upgrade_v60.sql), then [upgrade_v61.sql](upgrade_v61.sql) |
| Fresh installation | [schema.sql](schema.sql) |

Read [V60 deployment and checks](V60.md) before switching versions. Deploy the full project with the updated Python requirements. See [payment settings, setup and local demo](DEPLOY.md).

Aiogram 3 · Supabase · Render (webhook) · Colored inline buttons

## Setup (5 steps)
1. **Supabase** → New project → SQL Editor → paste `schema.sql` → Run.
   Settings → API → copy `Project URL` and **service_role** key (server-only secret!).
2. **BotFather** → /newbot → copy token.
3. **GitHub** → push this folder to a *private* repo (never commit `.env`).
4. **Render** → New → Web Service → connect repo → add env vars from `DEPLOY.md`
   (or New → Blueprint, it reads `render.yaml`).
5. Open your bot → /start

## Admin commands
/addbal id amt · /deduct id amt · /user id · /ban id · /unban id · /broadcast text

## Notes
- Render free plan sleeps after 15 min idle. Add a free UptimeRobot monitor on your Render URL (`/`) every 5 min, or use a paid plan.
- Pricing = CupponHub price × (1 + MARKUP_PERCENT/100).
- Users pay from their bot wallet; you top it up with /addbal.

## v2 features
### Auto deposits (CCPayment V2 - the only crypto gateway)
See **CCPAYMENT_SETUP.md** for the full step-by-step guide.
Add Funds order: **UPI (INR) -> CCPayment · USDT**.

### Referral
See [V64 setup](V64.md) for six-character codes and bonus rules. Eligible orders over ₹100 use 2% and orders over ₹300 use 3%, capped by the available bonus. In Admin → Referral bonus, set the USDT amount and select the one product that accepts reward credit.

#### Free Gemini Plus 12M gift (V65)

1. Back up Supabase. On V64, apply [upgrade_v65.sql](upgrade_v65.sql) once in SQL Editor and deploy the bot. Fresh installs use [schema.sql](schema.sql). The gift starts **OFF**. Shopping credit continues in both modes.
2. Publish the existing Gemini Plus 12M listing in **My Products**. Use a name containing “Gemini”. Keep the 12-month items in that listing. Paid orders and gifts share this stock. The bot never buys supplier stock for a gift.
3. Set up the required chats, HTTPS invite verification and the announcement group with `/setfeed`. Open **Admin Panel → Referral bonus → Gemini Plus 12M**, select the exact listing, verify the plan and stock, then tap **Confirm & turn ON**. This also starts delivery to existing users with 15 active verified invites. To pause new gifts, tap **Turn OFF** in the same menu.
4. **Refer & Earn** shows the personal link, progress, shopping credit and gift. Pending and revoked referrals are excluded. Each eligible account gets one free order for life. Low stock, a paused listing or a changed name can hold up delivery. Refill or republish the original listing, or confirm the new listing in Admin. The bot retries automatically and checks eligibility again before delivery.

The bot sends the item privately and saves it in **My Orders**. The group announcement uses a masked name and links back to **Refer & Earn**. If Telegram delivery fails, the completed order is still available. Turning the gift off preserves existing orders, referral counts and credit.

### Per-product markup
`/setmarkup gemini_link 35` · `/delmarkup gemini_link` · `/markups`
Products without an override use `MARKUP_PERCENT`.

### Database
Run the full `schema.sql` again in Supabase (safe to re-run; it only adds new things).

## v3: Self-hosted UPI gateway (INR)
Paisa seedha **aapke bank/UPI account** me aata hai. Bot sirf matching + auto-credit karta hai.

How it works
1. User picks ₹ amount → bot assigns a **unique exact amount** (e.g. ₹250.37) + QR for your `UPI_ID`.
2. User pays that exact amount.
3. Your **credit-confirmation source** calls `POST /ipn/upi` (see `upi_feed_example.py`) with amount + UTR, signed with `UPI_WEBHOOK_SECRET`.
4. Bot matches the amount → credits `₹ / INR_PER_USD` dollars once (UTR is unique, replays are ignored).

⚠️ The bot cannot see your bank. Step 3 needs a *trusted* source:
- your bank's **API banking / credit notification webhook** (current account), or
- a provider's **virtual account / collect** webhook.
Do NOT feed it from SMS/notification-reader apps: fake messages can credit free balance.
If no feed is ready yet, use `/confirmupi <ref> <utr>` after checking your bank statement.

Admin: `/setrate 90` · `/confirmupi ref utr`. Re-run `schema.sql` in Supabase before deploying.
Test with: `UPI_WEBHOOK_SECRET=... python upi_feed_example.py https://app.onrender.com <amount> <utr>`


## v4: Razorpay UPI QR (auto-verified) — recommended
User ₹ amount chunta hai → bot Razorpay se **single-use fixed-amount UPI QR** banata hai → user scan karke pay karta hai → payment **auto-verify** hoti hai → balance (₹ ÷ `INR_PER_USD`) $ mein add.

Setup
1. Razorpay Dashboard → Settings → API Keys → **Key ID + Key Secret** generate karo (pehle Test mode me try karo).
2. Dashboard me **QR Codes / UPI QR** feature activate hona chahiye (account me na dikhe to Razorpay support se enable karwao).
3. Render env me daalo: `RAZORPAY_KEY_ID`, `RAZORPAY_KEY_SECRET`.
4. (Recommended) Webhook: Dashboard → Settings → Webhooks → URL `https://<your-app>.onrender.com/ipn/razorpay`, secret set karo, event **qr_code.credited** tick karo. Wahi secret `RAZORPAY_WEBHOOK_SECRET` me daalo.
5. Redeploy. `schema.sql` me koi naya change nahi hai.

Kaise verify hota hai (2 layers)
- **Polling**: QR dikhne ke baad bot har 4 sec Razorpay API se check karta hai — webhook na ho tab bhi chalega.
- **Webhook**: backup. Webhook ka payload kabhi trust nahi hota; wo sirf Razorpay API se dobara check trigger karta hai.
- Payment tabhi credit hoti hai jab status `captured` ho aur amount bilkul match kare. Ek payment ID sirf ek baar credit hota hai.

Payment QR ab sirf clean black-on-white QR hai (v7). Telegram message effects (🎉) welcome + payment success + delivery par.
`BOT_NAME` default ab **Cuppons Store** hai (env se badal sakte ho).

## v5: Animated premium emoji
Bot ke owner (jis account se BotFather me bot banaya) ke paas **Telegram Premium** hona chahiye.
1. Telegram me emoji keyboard kholo → koi animated emoji pack chuno → Share → link copy.
2. Bot me (admin) bhejo: `/emojipack https://t.me/addemoji/PackName`
3. Bot batayega kitne UI emoji animated ho gaye. Baaki ke liye aur pack links bhejte jao.
Commands: `/emojiadd <premium emoji>` · `/emojioff` · `/emojion` · `/emojireset`
Agar Telegram kisi emoji ko reject kare to bot khud normal emoji pe fallback kar leta hai.

## v6: Product logos
`/brand telegram <logo emoji> instagram <logo emoji> chatgpt <logo emoji>` — ek message me kai pairs.
Keyword = product name ka koi bhi word. Match hone par shop list, product page me logo dikhta hai.
`/brands` (kis product pe logo hai), `/branddel word`, `/rawproduct` (API kya fields bhejti hai).
`/emojipack` ab sirf bot ke UI emoji map karta hai. Galat mapping: `/emojilist`, `/emojidel 🛍`, `/emojireset`.

### Bulk logos from one pack: `/brandpack`
1. `/brandpack https://t.me/addemoji/PackName` → pack ke saare emoji numbered preview me.
2. `/brandpack https://t.me/addemoji/PackName telegram instagram chatgpt netflix` → emoji #1, #2, #3, #4 in order.
3. Beech se chunna ho: `/brandpack <link> telegram instagram:5 chatgpt` (`word:N` = emoji #N, agla word #N+1 se continue).
Check with `/brands`.

### One tap: `/brandall`
Dono packs (ApplicationEmoji, streaming_emojis) ke ~110 logos ek command me lag jate hain. Baaki brands ke liye `/brand` ya `/brandpack`.


## v7: Premium minimal redesign (fintech style)
Files: `main.py` (bot) · `theme.py` (emoji slots, buttons, logos, categories) · `fmt.py` (money / ₹ display).

- **Prices in ₹ everywhere** (₹ = USD x `/setrate`). Wallet and charging stay in USD; ₹ is display only. Receipts show `₹324 · $3.60`.
- **Catalog**: categories first, then products (in-stock first, sold out last). Category = supplier `category` field if present, else keyword match (Streaming, AI Tools, Music, Social, Gaming, Software, Other). Check with `/rawproduct`.
- **One message per flow**: every tap edits the same message. Product screen is a logo photo card; quantity, confirm and success edit its caption.
- **Admin → Emoji theme**: 12 slots (shop, wallet, orders, refer, support, back, home, success, warning, money, loading, gift). Tap a slot, pick from FinanceEmoji / NewsEmoji / EffectEmoji / VariousAnimations9 / TONEmoji / Taj_Mehyar / ZEROX_660_by_TgEmodziBot. Saved in DB (`settings.emoji_slots`). `Auto-fill all` = best match.
- **Admin → Logos**: Auto-match all, list of products without logo, pick animated emoji from ApplicationEmoji / streaming_emojis, or upload a photo (stored as Telegram file_id in DB, survives Render restarts).
- If Telegram rejects a custom emoji, the same request is resent with normal emoji automatically (3 rejections in a row switch animated emoji off).
- Old commands still work: /emojipack /emojitheme /emojiauto /emojiadd /emojilist /emojidel /emojioff /emojion /emojireset /brand /brandall /brandpack /brands /branddel /rawproduct. They now map to the 12 slots.
- No DB migration needed (new settings keys are created on first save).


## v9: CupponHub-style shop, clean UPI flow
Menu: **Buy Vouchers · Wallet · Refer & Earn · My Orders · Support** (no API / Language / Freebies / Reviews / Recover Codes). No DB migration needed.

- **Buy Vouchers**: category buttons (blue) on top, products below (green = in stock, red = sold out) as `Name (stock)`. Paging `1/3`, Grid / Linear toggle (Linear shows ₹ price), Search Products, Main Menu.
- **Razorpay QR**: only the white card (BHIM/UPI header + QR + "Scan & pay with any UPI app") is sent, not the full poster. If the crop ever fails, a plain QR is sent instead.
- **Deposit screens**: professional English, step-by-step payment instructions on the QR message.
- **Loading state**: an animated loading message appears while the QR is being generated.
- **Admin alert**: every credited deposit (Razorpay / UPI / crypto) sends all admins a message with user, amount (₹ and $), method, payment ID, reference and new balance, plus an "Open user" button.
- **Icons on every button**: each button gets an emoji slot automatically (24 slots: shop, wallet, cancel, search, next, prev, grid, list, pay, check, admin, category, share, copy ...). Set them in **Admin → Emoji theme** (`Auto-fill all` fills every slot). Unmapped slots show a normal emoji.


## v13: Customizable bot + Web admin panel
**Re-run `schema.sql` in Supabase first** (adds audit log + promo codes; safe to re-run). No new pip packages.

### Customize every screen (Admin → Customize bot)
Home, Shop, Product, Order review, Wallet, Add funds, Orders, Refer & Earn, Maintenance/Banned … each screen has:
- **Edit text** – send the new message; bold/italic/quote/links and premium emoji are kept as you format them. Placeholders like `{name}` `{balance}` `{price}` are filled by the bot; `{e_wallet}`, `{e_shop}` … insert the animated emoji of that slot.
- **Edit buttons** – rename any button (`Pay {total}`, `Buy 1 · {price}` keep working).
- **Banner photo** (Home, Shop, Wallet, Refer) · **Preview** · **Reset** to default.
A typo in a placeholder never breaks a screen; invalid HTML is rejected before saving.

### Settings (Admin → Settings) — no redeploy
Bot name, support username, default markup %, referral bonus (USDT), deposit limits, manual-deposit text, confetti effects, **Maintenance mode**.

### Promo codes (Admin → Promo codes)
Create `CODE ₹AMOUNT USES [DAYS]` (or `RANDOM`). Users redeem in **Wallet → Redeem code** — once per user, atomic in the database, wrong-code attempts are rate-limited.

### Web admin panel
Set `ADMIN_WEB_PASSWORD` (long random string) on Render and open `https://<your-app>.onrender.com/admin`.
- **Dashboard** opens on all-time revenue in INR and USDT. Select Today for elapsed UTC hours or 7, 14 or 30 calendar days to compare with the preceding period. Charts group histories longer than 90 days by month. The CSV always contains daily totals for the selected window. Completed orders are grouped by creation date. Profit deducts recorded product costs. INR uses the current exchange rate. Select a metric for its chart, switch to cumulative values or compare against the previous period. The tabs below show Orders, Products, Deposits and All time totals.
- **Users** shows the total account count, today’s signups and a daily or cumulative growth chart. Searching, filtering and paging the directory leave those totals unchanged.
- **Alerts** link to orders that need review and low or sold-out stock when present. Open order details to copy an ID or check costs. Delivery content stays private.
- **Quick search** (Ctrl/Cmd + K) finds users, orders, deposits or local products. **Quick actions** opens product creation, promo codes, broadcasts and order review.
- **Broadcast** inserts Telegram formatting and premium emoji from the bot theme. Use One user to check the actual Telegram rendering before sending to a larger audience.
- **Settings** supports search and undo before saving. Users, deposits, pricing, bot screens and the audit log remain available in the sidebar. Deploy the bundled `admin_ui/` and `web/assets/` folders with the app. No new SQL migration is required for this redesign.

Security: signed HttpOnly cookie, CSRF token on every action, login rate-limit, every change recorded in the audit log.
Web panel needs webhook mode (`RENDER_EXTERNAL_URL` / `WEBHOOK_BASE_URL`), not polling.


## v11: automatic alerts + quantity on the product page
**Automatic alerts (no buttons for users).** The bot checks the catalog every 3 minutes and messages **all users** (blocked users are skipped) when:
- a sold-out product is **back in stock**,
- a product's **price drops** by 3% or more (and it is in stock),
- a **new product** is added.

Safeguards: the very first run only records the catalog (no flood), the last-seen state is saved in the DB (restarts never re-send), the same alert for the same product is sent at most once per 6 hours, and at most 10 alerts per check.

**Admin on/off:** Admin → Settings (or the web admin Settings page): *Restock alerts*, *Price-drop alerts*, *New product alerts*. Changes apply instantly. Turning one off does not queue anything: nothing old is sent when you turn it back on.

**Edit the messages:** Admin → Customize (or web admin → Customize screens) → group **Alerts**: Restock, Price-drop and New-product alert. Text, premium emoji and button labels are editable. Optional emoji slots `{e_bell}` / `{e_tag}` can be set in Admin → Emoji theme.

**Quantity is on the product page itself:** `−  1  +` right under the product, quick picks (5 / 10 / 25 / Max) when stock is 10+, and one **Buy {qty} · {total}** button. No separate quantity page, nothing to type. Edit the label under Shop → Product card.

No schema change needed. If you ran the previous test version's `schema.sql`, the unused `stock_alerts` table can be dropped: `drop table if exists public.stock_alerts;`.


## v14: Professional redesign + full button control
**No DB migration, no new packages.** Deploy and open the bot.

- **New default design** for every screen: short, consistent English copy, one emoji in each title, clean `<blockquote>` details, neutral buttons with a single blue primary action. No generic folder icon on every button any more (a button only gets an icon when it has a real meaning).
- **Every button is controllable** (Admin → Customize bot → screen → *Buttons*): **Rename · Hide / Show · Icon on/off · Reset this button**. Buttons that would break the flow (Buy Vouchers, Buy/Confirm, Add Funds, Back, Home, Cancel, Admin) cannot be hidden, only renamed.
- **Web admin → Customize screens** has the same controls: label, *Show* checkbox, *Icon* checkbox per button.
- **Preview now shows the real buttons** (with sample data), hidden buttons are skipped.
- **More screens are editable now**: UPI payment QR caption + loading/error, stock-changed / product-unavailable notices, Back/Home labels (screen *Navigation*).
- **Customize bot → Reset everything to default** brings back the new default design in one tap (use this once after deploying, because old saved texts override new defaults).
- Animated emoji: set slots in Admin → Emoji theme as before; `{e_shop}`, `{e_wallet}` … work in any text.


## v15: Send any premium emoji + every message premium-styled
- **Emoji theme is no longer limited to 5 packs.** Admin → Emoji theme → tap a slot, then:
  - send **any premium emoji** in the chat: it is set for that slot instantly, or
  - send an **emoji pack link** (`t.me/addemoji/...`): the pack is added as a new tab (saved, survives restarts).
- **Send emojis (bulk):** one message with many premium emoji fills the slots in the listed order (Shop, Wallet, Orders ...).
- The slots screen now shows the current emoji of every slot.
- **More messages are editable** (Admin → Customize bot): order receipt, order failed / verifying / error, insufficient balance, search (prompt / results / none), store unavailable, wallet credited, payment received / cancelled / QR expired, custom amount. Each has text + button rename / hide / icon.
- **Admin pages restyled**: Admin panel, Dashboard, User card, Promo codes, Logos, Supplier. Clean text buttons, grouped `<blockquote>` details, English only.
- Run **Customize bot → Reset everything to default** once after deploying so the new defaults replace old saved texts.


## v16: New premium emoji packs
Default theme ab FinanceEmoji, NewsEmoji, EffectEmoji, VariousAnimations9, TONEmoji, Taj_Mehyar, ZEROX_660_by_TgEmodziBot se banti hai. Bot update ke baad pehli start pe theme apne aap ek baar re-apply hoti hai (`theme_ver`). Koi slot pasand na aaye: Admin -> Emoji theme -> slot -> pack tab se khud chuno.


## v17: Shop categories control + clean page arrows
- **Admin -> Categories**: har category ka button Show/Hide kar sakte ho aur Rename (sirf button ka naam). Hidden category ke products full list aur search me rehte hain. Saved in DB (`settings.cat_cfg`).
- Page buttons ab plain text: `‹ 1` · `1/6` · `2 ›` (animated emoji nahi).

- v17b: Restock alert me ab sirf **Buy Now** button aata hai (Browse Store hata diya). Price-drop aur New-product alerts me pehle jaisa.


## v20: Group feed (auto posts in your public group)
Bot aapke group me ye posts khud karta hai, premium animated emoji ke saath (`feed.py`):
**New Purchase!** · **Wallet Topped Up!** · **New member joined!** · **Stock Added!** · **Hourly Stock Status**.
Koi DB migration ya naya package nahi chahiye.

Setup (2 min)
1. Bot ko group me add karo aur **admin** banao (permission: *Post messages*).
2. Group ke andar admin account se `/setfeed` bhejo (bot message delete karke aapko private me confirm karega).
   Ya private me `/setfeed -100xxxxxxxxxx`. Ya Render env `FEED_CHAT_ID`.
3. Premium emoji lagao: `/feedemoji` (list dikhata hai). Ek message me `/feedemoji` ke baad 16 premium emoji, list ke order me, bhejo.
   Ek slot: `/feedemoji cart <premium emoji>`. Reset: `/feedemoji reset`. Bot owner ke paas Telegram Premium ho.
4. `/feed` = panel (har post type On/Off, **Send test**, **Post stock now**). `/feedtest` = har type ka sample group me.

Rules
- Purchase me buyer ka naam masked (`A•••••e`), wallet top-up me user id masked (`12***789`). "Buy Now" button product khol deta hai (`/start p_<id>`).
- Stock Added: har 2 min supplier stock check; badhne par post (pehli run sirf record karti hai). Min badhotri `min_add` (default 1).
- Hourly Stock Status har poore ghante par (default IST). Restart par dobara post nahi hota.
- Group me sirf admin ka `/setfeed` sunta hai, baaki group chat ignore hota hai.


## v21: Stock-status interval + Deposit offer
**Stock status interval** (`/feed` panel or commands): `/feedevery 3h` · `/feedevery 90m` · `/feedevery off` · `/feedevery on`.
Posts are aligned to the clock (IST). Title stays "Hourly Stock Status" only when the interval is 1h, otherwise "Stock Status".

**Deposit offer** (Admin → Deposit offer, or `/offer`):
1. User opens a UPI QR / crypto checkout and does not pay.
2. After N minutes (default 10) the bot sends ONE private message: "Deposit now and get <reward> free" with a **Deposit Now** button.
3. When that user's deposit is credited (inside the validity window, and at least the minimum ₹ if you set one), the bot sends the **reward message**
   with the user's own coupon + a **Redeem** button.
- **Two editable messages**: Admin → Customize bot → Offers → *Deposit offer* and *Offer reward* (text, premium emoji, button names/hide/icon, banner photo).
  Offer placeholders `{reward} {name} {min} {hours}`; reward placeholders `{coupon} {reward} {name}`; any `{e_<slot>}` emoji.
- **Coupons**: `/offer` → *Add coupons (bulk)*: comma-separated, one per line, or a .txt file. Each user gets a different coupon. If the pool is empty when someone qualifies,
  admins are told and the reward is sent automatically after you add coupons.
- **Redeem link**: `/offer` → *Redeem link* (may contain `{coupon}`). No link = Redeem button hidden. Any button can also be hidden in Customize.
- **OFF**: no new offers are sent (running timers are cleared). Users who already got an offer still receive their reward until it expires; *Cancel active offers* stops that too.
- Rules: offer once per user, never to admins, skipped if the user pays before the timer ends, optionally only for users who never deposited, new offers pause when the pool is empty. No DB migration.
- v23: offer copy rewritten (exclusive, time-limited, no "you did not finish" wording). New placeholder `{brand}` in both offer messages = the brand logo of the reward, found like product logos (keyword in the reward name, e.g. "Spotify" → logo set with /brand or Admin → Logos). The Redeem button also uses that logo as its icon. If you had already edited these two screens, tap *Reset* on them once to get the new default text.
- v24: reward message now contains the full Spotify activation steps and the auto-pay warning (Reset the 'Offer reward' screen once to load it).


## v26: Reseller API (docs at /api/docs)
Every bot user can create an API key (bot menu → **API → Generate API Key**) and order through a REST API from their own site, bot or script.
Price = normal bot price **− 15%** (never below supplier cost). Paid from the user's bot wallet. **No DB migration, no new packages.**
Needs webhook mode (a public URL), like the web admin panel.

- **Documentation**: `https://<your-app>.onrender.com/api/docs` (guide, every endpoint, errors, Python / Node / PHP examples). OpenAPI 3 spec: `/api/openapi.json`.
- **Endpoints** (`/api/v1`): `GET /ping` · `/me` · `/balance` · `/products` · `/products/{key}` · `POST /purchase` · `GET /orders/{id}` · `/orders`. Auth header: `X-API-Key`.
- **Safe retries**: `client_ref` (or `Idempotency-Key`) on purchases; the same ref never charges twice.
- **Admin → Settings** (instant, no redeploy): *Reseller API* On/Off · *API discount %* (15) · *API min margin %* (0, floor over supplier cost) · *API rate limit / min* (60).
- **Admin commands**: `/apiban <id>` · `/apiunban <id>` · `/apirevoke <id>` · `/apistats`.
- **Security**: keys are `chk_…`, only a SHA-256 hash is stored (shown once), one key per user, regenerate = old key dies, per-key rate limit, failed-key throttle per IP, max 5 orders in flight per user, banned users and maintenance mode are respected.
- API orders show up in the user's **My Orders** and (as "New Purchase") in your group feed.
- Env (optional defaults): `API_ENABLED`, `API_DISCOUNT_PERCENT`, `API_MIN_MARGIN_PERCENT`, `API_RATE_PER_MIN`.


### Reseller Web Panel

Open **API → Reseller Web Panel** in Telegram, or visit `/reseller/panel` on the store's HTTPS domain. Use the active key from this store. The panel is served alongside the existing API even if the retail website is off. No new packages or SQL changes are needed.

- **Products** lists the same catalog and unit prices as `GET /api/v1/products`. The supplier discount and margin rules apply. Private inventory requires reseller opt-in and uses its configured selling price.
- **Buy with wallet** shows a five-minute quote. Confirmation rechecks stock, quantity and the full API total before using the Telegram cash wallet. A changed total requires a new confirmation. Retries of the same quote use the same order reference.
- **Purchases** includes the signed-in account's panel and API orders. Open an order to check its status or copy a completed delivery. If a payment is interrupted, check here before starting another order.
- **Security** lets the reseller sign out, revoke other panel sessions or rotate their key. Rotation also affects connected bots and websites. Copy the replacement when shown and update those integrations.

Set `WEBHOOK_BASE_URL` to the public HTTPS origin or use Render's automatic URL. Each browser receives a random, HTTP-only cookie for 30 minutes. Sessions and quotes are held in the single bot process and end on restart. Key revocation and rotation invalidate access. The raw API key is never written to browser storage or a URL.

## v27: "Stock Alert!" + Stop Alerts, Join-group messages
**Pehle Supabase SQL Editor me `schema.sql` ka last block (v27) run karo** (2 naye column: `alerts_off`, `join_nudged_at`; safe to re-run). Naya package nahi chahiye.

### 1. Stock Alert! (CupponHub style) + Stop Alerts
```
🚨 Stock Alert!

Product: <logo> Picsart Pro 6 Months
New stock added: +25
Total available: 85

Tap below to buy now, or stop future alerts.
[ Buy Picsart Pro 6 Months ]  (green, product logo icon)
[ Stop Alerts ]               (red)
```
- **DM alert** (sab users ko): stock `+N` badhne par. Admin → Settings: *Stock alerts* On/Off · *min increase* · *cooldown (min)* (default 15: ek product ka alert 15 min me ek hi baar, beech ka stock jud jata hai). Sold-out product wapas aaye to cooldown skip hota hai.
- **Group post**: pehle jaisa hi hai (Stock Added!, sirf Buy Now button). Isme koi change nahi.
- **Stop Alerts** dabane par user ke saare alerts band (stock, restock, price drop, new product). Message me Stop badal kar **Turn Alerts On** ho jata hai. Commands: `/stopalerts`, `/startalerts`.
- Restock / Price-drop / New-product alerts me bhi Stop Alerts button aa gaya.
- **Edit**: Admin → Customize bot → **Alerts** → *Stock alert (DM)*, *Alerts stopped*, *Alerts turned on*. Text, premium emoji `{e_siren}`, button naam/hide/icon sab editable. Placeholders: `{brand} {name} {added} {total} {price} {max}`. Same web admin → Customize screens me.
- Naye emoji slots (Admin → Emoji theme): **Siren**, **Stop / mute**, **Group**. Jab tak set nahi, normal 🚨 🚫 👥 dikhte hain.

### 2. Join-group messages
- **Naya user**: `/start` ke ~1 min baad (Settings → *Join message delay*) "Welcome" message + **Join Group** button + **I've Joined** (membership check karta hai).
- **Purane / join na kiye hue users**: ek baar professional reminder (Settings → *Join-group reminder (old users)* se band kar sakte ho).
- Jo user group me pehle se hai usko kuch nahi jata (real membership check). Har user ko sirf ek baar. Background worker hai, restart par message na lose hota hai na repeat.
- **Setup**: bot ko group me **admin** banao aur group me `/setfeed` chalao (wahi group use hota hai). Invite link automatic (public group = t.me/username, private = bot ek invite link banata hai). Apna link dena ho: Admin → Settings → *Group invite link*.
- **Edit**: Customize bot → **Community** → *Join group (new user)*, *(reminder)*, *(thank you)*, *(popup)*. Placeholders: `{name} {group} {members} {bot_name}` + `{e_group} {e_siren} {e_star} ...` premium emoji.
- Admin commands: `/jointest` (dono message khud ko bhejo) · `/joinresend` (jo group me nahi hain unko dobara bhejo).
- Purane users ko reminder NAHI bhejna ho to schema.sql me comment wali line chalao: `update public.users set join_nudged_at = now() where join_nudged_at is null;`
- Deploy ke baad ek baar `/jointest` aur `/feedtest` chala ke dekh lo.


## v32/v33: Brand shop, amount-first deposits, wallet redesign, hide any button
- **Shop = brand buttons.** Blue brand buttons (supplier `category` as-is, else products sharing a brand), then standalone products (green in stock / red sold out). A brand opens all its products.
- **UPI**: type the ₹ amount (min/max/rate shown). `/cancel` stops any prompt.
- **Wallet**: My Wallet design (cash balance, ₹ value, referral rewards earned, conversion + instructions). Reset the Wallet screen once in Customize if you edited it before.
- **Hide any button**: Admin → Customize bot → screen → Buttons → Hide / Show. Only the purchase flow, Back/Home and the admin button are protected.

## v46: Admin panel upgrades
- Broadcast page: All users / One user (ID or @username) / Group or channel (feed group, force-join groups, or any chat ID). "Pin this message" option for all three.
- User page: "Message this user" box, wallet adjustment with reasons (Refund, Order failed, Deposit not credited, Bonus, ...), reason can be shown to the user, wallet adjustment history.
- `/addbal <id> <amount> [reason]` and `/deduct <id> <amount> [reason]` also accept a reason now.
- Settings → Clean group join/leave messages removes only Telegram notices for users joining or leaving the configured feed group themselves. It preserves pins, manual adds, removals, commands and chat messages. The bot needs Delete Messages permission.


## v59 website
Bot ke **usi server** par website chalti hai: `https://<your-app>.onrender.com/`. Wallet, prices (markup), live stock, supplier purchase, referral aur group feed sab bot jaisa hi hai.
Files: `website.py` (backend `/w/api/*`) · `web/index.html` aur `web/assets/` (storefront) · bot me **Open Website** button (ab normal link, browser me khulta hai, Mini App nahi).

**Setup**
1. Supabase setup ke hisaab se upar wali table mein diya SQL run karein.
2. Deploy karo. Webhook mode zaroori hai (`RENDER_EXTERNAL_URL` / `WEBHOOK_BASE_URL`, HTTPS). Updated `requirements.txt` install karein.
3. **Telegram login**: ab BotFather `/setdomain` ki zarurat nahi. Website "Continue with Telegram" par one-time link banati hai, bot me user **Start → Yes, it's me** dabata hai, aur website apne aap sign in ho jati hai.
4. **Bot ka website button**: HTTPS URL hote hi bot ke home me **Open Website** (green) aa jata hai. Site browser me khulti hai; wahan "Continue with Telegram" se login hota hai. Naam badalna / hide karna: Admin → Customize bot → Home → Buttons.
5. (Optional) **Email verification code**: `SMTP_HOST`, `SMTP_PORT` (465), `SMTP_USER`, `SMTP_PASS`, `SMTP_FROM`. Set na ho to sign-up bina code ke chalta hai.
6. (Optional) Custom domain: `WEBSITE_URL=https://shop.yourdomain.com`. `WEB_SECRET` = lamba random string (login cookie sign karta hai). `WEBSITE_ENABLED=0` se site band.

**Kaise chalta hai**
- **Email account** ka alag wallet hota hai (`users` table me negative id). Telegram connect karte hi wallet, orders aur deposits real Telegram id par move ho jate hain, aur bot me wahi balance dikhta hai.
- **Login ka tarika**: pehle email poochta hai. Email purani hai to sirf password, nayi hai to naam + password (SMTP set ho to 6-digit code). Ya **Continue with Telegram** (bot me confirm). Telegram login = bot wala hi account / wallet, seedha.
- Website par **Wallet → Add funds** mein UPI QR ya Binance Pay chunein. Checkout mein balance kam ho to wahin se add funds khulta hai. CCPayment bot mein available hai.
- Cart mein quantities check karke Checkout dabayein. Delivery **My orders** mein milegi. Telegram-linked accounts ko bot mein bhi delivery aati hai.
- Search, category filters, availability, sorting aur saved products storefront mein hain. Cart aur saved items isi browser mein rehte hain.
- Local brand icons ke saath admin-uploaded logos, supplier images aur `logos/` folder supported hain. Unknown logos ke liye fallback hai.
- Website checkout, account linking aur website UPI credits ke liye v56 database functions required hain.
- Email-only (negative id) users ko broadcast / alerts / join-reminder nahi jate (`db.py` me `tg_id > 0` filter).
- Reseller API (`/api/v1`) aur web admin (`/admin`) pehle jaise chalte hain.

**Dhyan rakho**
- Forgot password abhi nahi hai: user ko support se contact karna hota hai.
- Mobile par usi phone ka QR scan nahi hota: download button se QR save karke UPI app ke gallery-scan se pay kar sakte hain.
- Local verification ke steps [DEPLOY.md](DEPLOY.md) mein hain. Live integrations ko production se pehle staging mein verify karein.



## v51: CCPayment only
NOWPayments, Binance Pay, Binance on-chain (TRC20/BEP20/...) aur binance-relay hata diye gaye. Crypto ab sirf CCPayment V2 se:
Add Funds → CCPayment · USDT → amount type → "Pay with CCPayment" (Open Secure Checkout / I've Paid — Check Payment).
Setup: **CCPAYMENT_SETUP.md**. Admin: `/ccdebug`, `/ccrescan`.

## Managing Web Admin broadcasts

Open **Web Admin → Broadcast**. The live preview shows Telegram formatting with fallback emoji. Use **One user** to test the actual Telegram rendering before sending to a segment.

**View history** opens recent Web Admin sends. Expand a result to review its text, apply an edit, or confirm **Delete for everyone**. The bot uses the original delivery receipts even if the audience has changed. Telegram only allows deletion of messages less than 48 hours old. Check the counts after an operation. If some copies fail, a new deletion attempt skips copies already confirmed deleted.

For a pinned segment broadcast sent before this update, choose **Recover an older pinned broadcast**, select the original run, paste the full original HTML or exact Telegram text, then select **Scan pinned messages**. The scan only reads the latest private chat pin for current members of that segment. It requires a completed pinned send in the previous 48 hours, matching bot, recipient, text and send time. Edited messages are excluded. Review the **Pin scan** result in history. Deletion requires separate confirmation and the bot checks the pin again. Older unpinned sends without receipts cannot be recalled here.

Deploy the updated code including `broadcasts.py`. No SQL migration is needed. The existing Supabase settings table stores message text and delivery receipts by bot and broadcast. Keep one active bot worker. The worker saves progress in batches of 20. If interrupted, only committed receipts can be managed and the last batch may be incomplete. Review history before sending again.
