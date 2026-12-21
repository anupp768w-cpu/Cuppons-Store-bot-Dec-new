# CCPayment Setup (v51) — Step by Step

Is version me **Binance Pay pehle jaisa hi chalu hai** (user Pay ID pe USDT bhejta hai -> Order ID submit karta hai -> bot Binance history se verify karke credit karta hai).
Crypto checkout **CCPayment V2 API** se hota hai (docs: https://ccpayment.com/api/doc). NOWPayments aur Binance on-chain (TRC20/BEP20...) is version me nahi hain.

## User ko kya dikhega
1. Wallet → **Add Funds**: "UPI (INR) — 1 USDT = ₹rate" aur "CCPayment hosted USDT checkout" ka text, buttons **UPI (INR)**, **CCPayment · USDT**, **Back to Wallet**.
2. **CCPayment · USDT** → "CCPayment Wallet Top-up — Send the USDT amount from MIN to MAX. Example: 25.5". User amount type karta hai (`/cancel` se band).
3. Bot **Pay with CCPayment** card bhejta hai: `Wallet top-up: WCC-20261210-D…`, Amount, Expires (India time) + buttons
   **Open Secure Checkout**, **I've Paid — Check Payment**, **Back to Wallet**.
4. Checkout page (`createInvoiceUrl`, USDT me priced) pe user token + network chunta hai aur pay karta hai.
5. Webhook / auto-check / "I've Paid" button se payment verify hote hi wallet credit.

## Step 1 — CCPayment account
1. https://console.ccpayment.com pe sign up karo, KYC/merchant setup complete karo.
2. **Dashboard → Developer** kholo, **APP ID** aur **APP Secret** copy karo.

## Step 2 — Coins enable karo
**Dashboard → Settings → Tokens for your business** me woh coins add karo jo lene hain (USDT, LTC, TRX, BTC, ETH ...).
**USDT zaroor enable karo** — invoice USDT me priced hota hai. Checkout page pe sirf yahi coins dikhte hain, aur sirf inhi ka webhook aata hai.

## Step 3 — Webhook URL
**Dashboard → Developer → Webhook URL** me daalo:
```
https://<your-app>.onrender.com/ipn/ccpayment
```
Server pe IP whitelist ho to CCPayment ka IP allow karo: `54.150.123.157` (aur `35.72.150.75`, `18.176.186.244`).
Dashboard → Developer me **IP whitelist** on hai to apne server ka IP bhi wahan add karo (Render ka IP badalta hai, isliye wahan whitelist off rakhna aasaan hai).

## Step 4 — Render environment variables
| Key | Value |
|---|---|
| `CCPAYMENT_APP_ID` | Step 1 ka APP ID |
| `CCPAYMENT_APP_SECRET` | Step 1 ka APP Secret |
| `WEBHOOK_BASE_URL` | `https://<your-app>.onrender.com` (Render me `RENDER_EXTERNAL_URL` apne aap hota hai) |
| `DISPLAY_TZ` | `Asia/Kolkata` (Expires time isi time zone me dikhta hai) |
| `CRYPTO_ORDER_MIN` | `30` (kitne minute rate lock rahe) |
| `CCPAYMENT_USE_NOTIFY_URL` | `0` (Dashboard wala webhook). `1` tabhi jab domain **notifyUrl Domain Whitelist** me ho |
| `BINANCE_API_KEY` | Binance API key (sirf **Enable Reading**, IP restriction off) |
| `BINANCE_API_SECRET` | us key ka secret |
| `BINANCE_PAY_ID` | aapka Binance Pay ID (customers ko dikhta hai) |
| `MIN_DEPOSIT_BINANCE` / `MAX_DEPOSIT_BINANCE` | optional, default `MIN_DEPOSIT` / `MAX_DEPOSIT` jaisa (Admin -> Settings se bhi) |
| `BINANCE_API_BASE` | optional: Binance 451 de to relay URL (`binance-relay/` folder, Vercel) |
| `MIN_DEPOSIT` / `MAX_DEPOSIT` | `5` / `500` (Admin → Settings se bhi badal sakte ho) |

**Ye keys ab use nahi hote** (hata sakte ho): `NOWPAYMENTS_API_KEY`, `NOWPAYMENTS_IPN_SECRET`, `NOWPAYMENTS_COINS`, `BINANCE_CHAIN`, `BINANCE_CHAIN_COINS`, `MIN/MAX_DEPOSIT_CHAIN`.
Binance keys (`BINANCE_API_KEY`, `BINANCE_API_SECRET`, `BINANCE_PAY_ID`, `BINANCE_API_BASE`) **rakhna** hai, Binance Pay inhi se chalta hai. Vercel pe `binance-relay` deploy hai to wo bhi chalne do.

## Step 5 — Deploy aur check
1. Naya code GitHub pe push karo → Render redeploy.
2. Bot me admin se `/ccdebug` bhejo. Dikhna chahiye: **CCPayment OK**, USDT coinId, enabled tokens, aur webhook URL.
   Error aaye to APP ID/Secret aur IP whitelist check karo.
3. Test: Dashboard → Merchant settings → **ETH test network** on karo,    Sepolia faucet se test karo, ya chhota asli USDT payment karke dekho. Test ke baad test network **off** kar do.

## Payment kaise verify hota hai (security)
1. Webhook aata hai → bot **HMAC-SHA256 signature** check karta hai (`Appid + Timestamp + body`, APP Secret se). Galat = 401.
2. Webhook body pe bharosa **nahi** — bot `getInvoiceOrderInfo` se asli status poochta hai.
3. Sirf `Success` + `isFlaggedAsRisky = false` payments gine jaate hain. Risky payment pe admin ko alert, auto-credit nahi.
4. 1% tak kam payment chal jata hai; usse kam = "Partially paid" + admin alert (`/addbal` se solve). 1% se zyada extra = jitna aaya utna credit.
5. Ek order sirf **ek baar** credit (DB me `credited` flag + recordId unique) — webhook retry se double nahi hota.
6. Backup: har order ke liye 30-sec polling (order expiry + 20 min tak), "Check payment" button, aur har 15 min pichhle 8 din ke
   uncredited orders ka reconciliation (CCPayment expiry ke 7 din baad tak payment accept karta hai).
7. Bot CCPayment ko `Success` (text/plain) reply karta hai, taaki woh retry band kare.

## Admin commands
- `/bpdebug` — Binance Pay history (last 7 din) aur last error.
- `/bpmark <order_id> <user_id> <amount>` — haath se credit kiye Binance Pay Order ID ko 'used' mark karo.
- `/ccdebug` — connection, enabled tokens, limits, webhook URL.
- `/ccrescan <chain> <address> <txid> [memo]` — user ne pay kiya par credit nahi hua to CCPayment se TxID rescan karwao.
- `/addbal` — partial/risky payment manually credit karna ho to.
