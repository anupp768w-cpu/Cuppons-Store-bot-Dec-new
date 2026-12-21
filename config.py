import os
from decimal import Decimal

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass


def _req(name: str) -> str:
    v = os.getenv(name, "").strip()
    if not v:
        raise RuntimeError(f"Missing required environment variable: {name}")
    return v


BOT_TOKEN = _req("BOT_TOKEN")
SUPABASE_URL = _req("SUPABASE_URL")
SUPABASE_KEY = _req("SUPABASE_KEY")
CUPPON_API_KEY = os.getenv("CUPPON_API_KEY", "").strip()  # optional for own-stock stores
CUPPON_API_BASE = os.getenv("CUPPON_API_BASE", "https://cupponhub.shop/reseller/api/").strip()

ADMIN_IDS = {int(x) for x in os.getenv("ADMIN_IDS", "").replace(" ", "").split(",") if x}
BOT_NAME = os.getenv("BOT_NAME", "Cuppons Store")
SUPPORT_USERNAME = os.getenv("SUPPORT_USERNAME", "").strip().lstrip("@")
MARKUP_PERCENT = Decimal(os.getenv("MARKUP_PERCENT", "20"))
DEPOSIT_INFO = os.getenv(
    "DEPOSIT_INFO", "Add funds by contacting support. Send your Telegram ID and payment proof."
)

RENDER_URL = os.getenv("RENDER_EXTERNAL_URL", "").strip().rstrip("/")
BASE_URL = os.getenv("WEBHOOK_BASE_URL", "").strip().rstrip("/") or RENDER_URL


def telegram_base_url():
    # Keep Telegram delivery independent of the storefront's DNS during migrations.
    return RENDER_URL or BASE_URL


PORT = int(os.getenv("PORT", "10000"))

# v2 features
# CCPayment (crypto): Dashboard -> Developer -> APP ID / APP Secret
CCPAYMENT_APP_ID = os.getenv("CCPAYMENT_APP_ID", "").strip()
CCPAYMENT_APP_SECRET = os.getenv("CCPAYMENT_APP_SECRET", "").strip()
CRYPTO_ORDER_MIN = int(os.getenv("CRYPTO_ORDER_MIN", "30"))  # minutes the checkout page stays valid (the coin rate is locked meanwhile)
# 1 = send <BASE_URL>/ipn/ccpayment as notifyUrl with every order (needs your domain in CCPayment -> Developer -> notifyUrl Domain Whitelist)
# 0 = use the Webhook URL saved in CCPayment -> Developer (default)
CCPAYMENT_USE_NOTIFY_URL = os.getenv("CCPAYMENT_USE_NOTIFY_URL", "0").strip() in ("1", "true", "True")
# Time zone used to show the checkout expiry time to users
DISPLAY_TZ = os.getenv("DISPLAY_TZ", "Asia/Kolkata").strip() or "UTC"
MIN_DEPOSIT = Decimal(os.getenv("MIN_DEPOSIT", "5"))
MAX_DEPOSIT = Decimal(os.getenv("MAX_DEPOSIT", "500"))
CRYPTOBOT_API_TOKEN = os.getenv("CRYPTOBOT_API_TOKEN", "").strip()
INVITE_PRESETS = (("0.01", "0.02"), ("0.05", "0.10"))
INVITE_REWARD = Decimal("0.02")

# Binance Pay (personal account + READ-ONLY API key; auto-verified by unique amount)
BINANCE_API_KEY = os.getenv("BINANCE_API_KEY", "").strip()
BINANCE_API_SECRET = os.getenv("BINANCE_API_SECRET", "").strip()
BINANCE_PAY_ID = os.getenv("BINANCE_PAY_ID", "").strip()          # your Binance Pay ID shown to customers
BINANCE_API_BASE = os.getenv("BINANCE_API_BASE", "https://api.binance.com").strip()
BINANCE_PAY_ASSETS = {a.strip().upper() for a in os.getenv("BINANCE_PAY_ASSETS", "USDT").split(",") if a.strip()}
BINANCE_ORDER_LOOKBACK_MIN = max(10, int(os.getenv("BINANCE_ORDER_LOOKBACK_MIN", "120")))  # a submitted Order ID must belong to a payment made within this many minutes
MIN_DEPOSIT_BINANCE = Decimal(os.getenv("MIN_DEPOSIT_BINANCE", os.getenv("MIN_DEPOSIT", "5")))
MAX_DEPOSIT_BINANCE = Decimal(os.getenv("MAX_DEPOSIT_BINANCE", os.getenv("MAX_DEPOSIT", "500")))


# Self-hosted UPI gateway (optional)
UPI_ID = os.getenv("UPI_ID", "").strip()
UPI_PAYEE_NAME = os.getenv("UPI_PAYEE_NAME", BOT_NAME).strip()
UPI_WEBHOOK_SECRET = os.getenv("UPI_WEBHOOK_SECRET", "").strip()
INR_PER_USD = Decimal(os.getenv("INR_PER_USD", "90"))
MIN_DEPOSIT_INR = Decimal(os.getenv("MIN_DEPOSIT_INR", "10"))
MAX_DEPOSIT_INR = Decimal(os.getenv("MAX_DEPOSIT_INR", "10000"))
UPI_EXPIRY_MIN = int(os.getenv("UPI_EXPIRY_MIN", "15"))

# Razorpay UPI QR (auto-verified)
RAZORPAY_KEY_ID = os.getenv("RAZORPAY_KEY_ID", "").strip()
RAZORPAY_KEY_SECRET = os.getenv("RAZORPAY_KEY_SECRET", "").strip()
RAZORPAY_WEBHOOK_SECRET = os.getenv("RAZORPAY_WEBHOOK_SECRET", "").strip()
RAZORPAY_EXPIRY_MIN = max(3, int(os.getenv("RAZORPAY_EXPIRY_MIN", "15")))  # Razorpay needs close_by >= 2 min

# ═══════════ v13: runtime-editable settings (Admin -> Settings, or the web admin panel) ═══════════
ADMIN_WEB_PASSWORD = os.getenv("ADMIN_WEB_PASSWORD", "").strip()   # web panel is enabled only when this is set
ADMIN_WEB_PATH = "/" + os.getenv("ADMIN_WEB_PATH", "admin").strip("/ ")

MAINTENANCE = False   # flag: only admins can use the bot
WELCOME_FX = True     # flag: confetti effect on /start and on delivery
ALERT_RESTOCK = True  # flag: tell all users when a sold-out product is back
ALERT_PRICE = True    # flag: tell all users when a product's price drops
ALERT_NEW = True      # flag: tell all users when a new product is added
ALERT_STOCK = True    # v27: "Stock Alert!" DM (+N added, total available) with Buy + Stop Alerts buttons
ALERT_STOCK_MIN = Decimal("1")        # v27: send a stock alert only when stock grew by at least this much
ALERT_STOCK_COOLDOWN = Decimal("15")  # v27: minutes between stock alerts of the SAME product (extra stock adds up meanwhile)
FORCE_JOIN = False    # v37: users MUST be in the group before they can use the bot (Admin -> Settings -> Force join)
CLEAN_GROUP_JOINS = True  # Only self-joins and voluntary leaves in the feed group
JOIN_NUDGE = True     # v27: ask users who are not in the community group to join (1 min after /start for new users)
JOIN_REMIND_OLD = True  # v27: also send the reminder once to existing users who have not joined
JOIN_DELAY = Decimal("1")  # v27: minutes after the first /start before a NEW user gets the join message
JOIN_LINK = os.getenv("JOIN_LINK", "").strip()  # v27: group invite link shown on the Join button (empty = auto from the feed group)

# Reseller REST API (resellerapi.py, docs at /api/docs). Needs webhook mode (a public URL).
API_ENABLED = os.getenv("API_ENABLED", "1").strip() not in ("0", "false", "False", "off")
API_DISCOUNT = Decimal(os.getenv("API_DISCOUNT_PERCENT", "15"))   # % below the normal bot price
API_MIN_MARGIN = Decimal(os.getenv("API_MIN_MARGIN_PERCENT", "0"))  # API price never goes below supplier cost + this %
API_RATE = Decimal(os.getenv("API_RATE_PER_MIN", "60"))           # requests per minute per key

# name -> (type, label, hint). type: str | dec | flag. Env values are the defaults; DB values override them live.
RUNTIME = {
    "BOT_NAME": ("str", "Bot name", "Shown in the welcome message"),
    "SUPPORT_USERNAME": ("str", "Support username", "Without @"),
    "MARKUP_PERCENT": ("dec", "Default markup %", "On top of the supplier price"),
    "INVITE_REWARD": ("dec", "Referral bonus (USDT)", "Shopping credit per verified invite, set at signup"),
    "MIN_DEPOSIT": ("dec", "Min crypto deposit ($)", "CCPayment"),
    "MAX_DEPOSIT": ("dec", "Max crypto deposit ($)", "CCPayment"),
    "MIN_DEPOSIT_BINANCE": ("dec", "Min Binance Pay deposit ($)", "Shown to users in Add Funds → Binance Pay"),
    "MAX_DEPOSIT_BINANCE": ("dec", "Max Binance Pay deposit ($)", ""),
    "MIN_DEPOSIT_INR": ("dec", "Min UPI deposit (₹)", ""),
    "MAX_DEPOSIT_INR": ("dec", "Max UPI deposit (₹)", ""),
    "DEPOSIT_INFO": ("str", "Manual deposit info", "Shown when no payment gateway is configured"),
    "ALERT_RESTOCK": ("flag", "Restock alerts", "Message all users when a sold-out product is back"),
    "ALERT_PRICE": ("flag", "Price-drop alerts", "Message all users when a price drops"),
    "ALERT_NEW": ("flag", "New product alerts", "Message all users when a new product is added"),
    "ALERT_STOCK": ("flag", "Stock alerts (+N added)", "Message users when stock of a product goes up (Buy + Stop Alerts buttons)"),
    "ALERT_STOCK_MIN": ("dec", "Stock alert: min increase", "Only alert when stock grew by at least this many items"),
    "ALERT_STOCK_COOLDOWN": ("dec", "Stock alert: cooldown (min)", "Minutes between alerts of the same product"),
    "FORCE_JOIN": ("flag", "Force join (must join group)", "Users cannot use the bot until they join the group. Group = the one set with /setfeed"),
    "CLEAN_GROUP_JOINS": ("flag", "Clean group join/leave messages", "Only delete notices when someone joins or leaves the feed group themselves. Requires Delete Messages permission."),
    "JOIN_NUDGE": ("flag", "Join-group message", "Ask users who are not in the group to join (new users: after the delay)"),
    "JOIN_REMIND_OLD": ("flag", "Join-group reminder (old users)", "Send the reminder once to existing users who have not joined"),
    "JOIN_DELAY": ("dec", "Join message delay (min)", "Minutes after /start before a new user gets the join message"),
    "JOIN_LINK": ("str", "Group invite link", "https://t.me/... (empty = detect automatically from the feed group)"),
    "WELCOME_FX": ("flag", "Confetti effects", "Animated effect on /start and delivery"),
    "MAINTENANCE": ("flag", "Maintenance mode", "Only admins can use the bot"),
    "API_ENABLED": ("flag", "Reseller API", "Users can create API keys and order through the API"),
    "API_DISCOUNT": ("dec", "API discount %", "Below the normal bot price (default 15)"),
    "API_MIN_MARGIN": ("dec", "API min margin %", "API price never below supplier cost + this % (default 0)"),
    "API_RATE": ("dec", "API rate limit / min", "Requests per minute per key (default 60)"),
}


def valid_reward(value):
    try:
        amount = Decimal(str(value))
        return (amount.is_finite() and Decimal("0.000001") <= amount < Decimal("1e12")
                and amount == amount.quantize(Decimal("0.000001")))
    except ArithmeticError:
        return False


def runtime_values() -> dict:
    out = {}
    for k, (t, _l, _h) in RUNTIME.items():
        v = globals()[k]
        out[k] = bool(v) if t == "flag" else (format(v.normalize(), "f") if hasattr(v, "normalize") else str(v))
    return out


def apply_runtime(values: dict):
    """Apply {NAME: value} from the DB onto this module (read everywhere as C.NAME at call time)."""
    for k, v in (values or {}).items():
        if k not in RUNTIME:
            continue
        t = RUNTIME[k][0]
        try:
            if t == "flag":
                globals()[k] = v in (True, "1", "true", "True", 1)
            elif t == "dec":
                d = Decimal(str(v))
                if d < 0 or (k == "INVITE_REWARD" and not valid_reward(v)):
                    continue
                globals()[k] = d
            else:
                sv = str(v).strip()
                globals()[k] = sv.lstrip("@") if k == "SUPPORT_USERNAME" else ("" if (k == "JOIN_LINK" and sv == "-") else sv)
        except Exception:
            continue
