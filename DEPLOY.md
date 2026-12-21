# Cuppon's Store v61

V60 ke baad Supabase mein [upgrade_v61.sql](upgrade_v61.sql) run karein. [My products setup](V61.md) mein direct delivery aur alert settings milengi. Fresh install ke liye schema.sql mein V61 included hai.

## Previous release notes · v60

**v59 se upgrade:** Pehle Supabase par `upgrade_v60.sql` run karein. Migration ke bina naya bot start nahi hoga. [V60 deployment steps](V60.md) dekhein. Fresh install ke liye updated `schema.sql` kaafi hai.

## Previous release notes · v59


## v58 se upgrade

Is release ke liye naya SQL ya environment variable required nahi hai. `website.py` aur poora `web/` folder ek saath deploy karein. Website ka naam Cuppon's Store hai. Telegram bot ka `BOT_NAME` apni existing setting use karta hai. Dark homepage ke featured cards catalog se 5 tak available plans, unki duration aur dono prices dikhate hain. Mobile par swipe karein ya desktop par arrow buttons use karein. Card select karne par product details khulti hain.

## v56 ya v57 se upgrade

1. Supabase SQL Editor mein **`upgrade_v58.sql`** poora run karein. Isse Binance Pay transfer aur wallet credit ek transaction mein save hote hain. Existing users aur balances preserve hote hain. SQL dobara chala sakte hain.
2. Poora project deploy karein. Build command `pip install -r requirements.txt` mein QR reader `zxing-cpp` included hai. Start command `python main.py` rakhein. Python 3.12 recommended hai.
3. Website reload karein. **Wallet → Add funds** aur kam balance wale checkout par configured payment methods check karein. Agar CDN use karte hain, HTML aur assets ka cache ek saath refresh karein.

## Payments

- **UPI** ke liye Razorpay QR Codes enable karein. Amount QR banane se pehle dikhta hai. Sirf payment QR aur save/close icons khulte hain. Website khud status check karti hai. Active QR ko wallet history se dobara khol sakte hain. Signed payment link ya verified QR payload na milne par naya QR banane ki request fail hogi.
- **Binance Pay** ke liye apna receiving `BINANCE_PAY_ID`, read-only `BINANCE_API_KEY` aur `BINANCE_API_SECRET` server par configure karein. Trading aur withdrawals ki permission zaroori nahi hai. Website par USDT supported hai. `BINANCE_PAY_ASSETS` mein USDT included hona chahiye. Limits `MIN_DEPOSIT_BINANCE`, `MAX_DEPOSIT_BINANCE` aur `BINANCE_ORDER_LOOKBACK_MIN` se set hoti hain.
- User Pay ID par USDT bhejkar Binance Pay history se exact Order ID enter karega. Amount aur Order ID ko private rakhein. Server incoming transfer ka asset, time, amount aur ID match karta hai. Transfer claim karne wale ki identity Binance Pay se independently verify nahi hoti. Bot aur website duplicate credit rokne ke liye ek hi transaction ID use karte hain.
- Binance verification pending ho to usi ID se retry karein. Dobara payment karne se pehle wallet history check karein. Agar Pay ID nahi khul rahi hai, server logs mein migration aur gateway settings check karein.
- React aur Motion ka compiled bundle ZIP mein included hai. Render par Node build ki zaroorat nahi hai. Frontend source edit karne ke baad `cd frontend`, `npm ci` aur `npm run build` chalakar `web/assets/bits.js` aur `web/assets/bits.css` bhi commit karein. Device ki reduced motion setting supported hai.

## v55 se upgrade

1. Existing code aur Supabase database ka backup rakhein. Render ki current environment settings preserve karein.
2. Agar v55 schema, including `web_accounts`, pehle se installed hai, Supabase SQL Editor mein pehle **`upgrade_v56.sql`**, phir **`upgrade_v58.sql`** run karein. Fresh ya incomplete database ke liye **`schema.sql`** run karein. Ismein upgrade pehle se included hai. SQL complete hone ke baad hi naya code deploy karein.
3. ZIP extract karke `Cuppons-Store-Bot/` ke contents apne project root mein rakhein. `main.py`, `website.py` aur poora `web/assets/` folder ek saath update karein. Existing custom `logos/` folder ko preserve karein.
4. Render build command `pip install -r requirements.txt` aur start command **`python main.py`** rakhein. Node.js ya frontend build ki zaroorat nahi hai. Python 3.12 recommended hai.
5. `WEBSITE_ENABLED=1` rakhein. Render ka HTTPS `RENDER_EXTERNAL_URL` ya apna `WEBHOOK_BASE_URL` required hai. Iske bina bot polling mode mein chalega aur website serve nahi hogi. Custom domain ke liye `WEBSITE_URL` set karein.
6. Deployment ke baad `/health`, `/`, `/w/api/products` aur bot ka **Open Website** button verify karein. Purani browser tab ko reload karein. Checkout ab displayed price aur request reference verify karta hai.
7. Pehle test settings mein Telegram confirmation, wallet, order history aur UPI webhook delivery verify karein. Live supplier order aur real UPI payment ke liye actual funds lag sakte hain.

## Server settings

- Required values are `BOT_TOKEN`, `SUPABASE_URL`, `SUPABASE_KEY` (server-side service role). Set `CUPPON_API_KEY` to keep supplier products enabled. Set `ADMIN_IDS` so review alerts reach the intended admins.
- Set `BOT_NAME`, `SUPPORT_USERNAME`, `MARKUP_PERCENT` and `INR_PER_USD` for your store. The admin's saved settings may override startup defaults. The price in USDT determines the charge. The rupee equivalent uses the current rate.
- Use a stable random `WEB_SECRET` on Render. Keep tokens and keys in server environment settings. Never put secrets in browser code or the ZIP.
- Email accounts support optional signup verification. Configure `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASS` and `SMTP_FROM` to enable it. Without SMTP, signup works without email verification. Password recovery still needs support.
- Keep one app process for Telegram confirmations, OTPs, throttling and the bot's in-memory state. Restarts clear outstanding confirmations and codes. Wallet and order data remain in Supabase.
- UPI uses `RAZORPAY_KEY_ID`, `RAZORPAY_KEY_SECRET`, `RAZORPAY_WEBHOOK_SECRET`, `MIN_DEPOSIT_INR`, `MAX_DEPOSIT_INR` and `RAZORPAY_EXPIRY_MIN`. Configure the Razorpay `qr_code.credited` event at `https://YOUR-HOST/ipn/razorpay` for payments that arrive after a browser closes. Polling also checks the payment while the QR is open.
- The admin panel and reseller API retain their existing configuration. See `render.yaml` and `README.md`.

## Order handling

The cart submits one supplier order per product. A completed line stays purchased if another fails. The site keeps unsent items in the cart. A lost receipt can be looked up by checkout reference before another payment is attempted. The database commits the wallet reservation and order together. A confirmed failure refunds the reservation once. A supplier timeout, ambiguous response, or missing delivery goes to review with funds still reserved.

Every five minutes the web process checks for website orders stuck in pending for over 15 minutes and flags them for admin review. Check the supplier record using the order reference before reconciling a review. Do not issue a second purchase or refund until you know the outcome. Keep the v56 payment handler running while new website QR payments are pending. Before rollback to v55, reconcile outstanding website orders and QR payments.

## Local demo

Use a clean virtual environment. From the extracted project directory run

```sh
python -m pip install -r requirements.txt
python demo.py
```

Open `http://127.0.0.1:3000/`. Create an account with made-up details, for example an address ending in `@example.invalid`. Each demo account starts with 50 test USDT. Products, wallet credits and deliveries are simulated. Restarting the demo clears its in-memory data. Browser carts and saved products stay on the device. The QR encodes a non-payment sample. Try 10 USDT with Order ID `DEMO-ORDER-10` once per demo process. This entry point is for local review only.

## Repeatable checks

- Run `python -m unittest discover -s tests -v` for offline API tests.
- Run `python tests/motion.py` to check the scroll effects, sticky filters, mobile header, back-to-top control and reduced motion.
- Run `python tests/payments.py` with a fresh demo process, Playwright and Chromium to check QR download and resume, Binance Pay, duplicate claims and returning to checkout.
- Run `python tests/browser.py` with the demo running, Python Playwright and Chromium installed. Use a fresh demo process if you hit the signup throttle.
- Run `tests/store.sql` only in an isolated test database after the schema is installed. It checks reservation, refunds, duplicate submissions, wallet linking, payment credit and review handling, then rolls back its test rows.

## Files

- `web/index.html`, `web/assets/store.css`, `web/assets/storefront.css`, `shop.js`, `cart.js`, `account.js` and `ui.js` contain the responsive storefront. The app loads its styles, scripts, plan artwork, fonts and common brand icons locally.
- `website.py` handles the web routes. `main.py` shares Telegram confirmation, delivery and Razorpay processing with the bot.
- `upgrade_v56.sql` and `upgrade_v58.sql` are included in `schema.sql`. They add database functions and permissions without replacing existing tables.
- The cup logo is a web adaptation of the supplied artwork. See `licenses/featured-photos.md` for the source photographs. DM Sans, Plus Jakarta Sans, Lucide and Simple Icons license files are in `licenses/`. Product names and marks belong to their respective owners.
