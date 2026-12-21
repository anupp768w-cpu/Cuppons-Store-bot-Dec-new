"""
Example of the call YOUR credit-confirmation source must make to the bot.
Use it to TEST the gateway, and as the template for a real bank-API integration.

    python upi_feed_example.py https://your-app.onrender.com 250.37 412345678901
"""
import hashlib, hmac, json, os, sys
import httpx

base, amount, utr = sys.argv[1].rstrip("/"), sys.argv[2], sys.argv[3]
secret = os.environ["UPI_WEBHOOK_SECRET"]

body = json.dumps({"amount": amount, "utr": utr, "note": ""}).encode()
sig = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
r = httpx.post(base + "/ipn/upi", content=body, headers={"X-Signature": sig, "Content-Type": "application/json"})
print(r.status_code, r.text)
