"""Money formatting. Wallet/charging stays in USD; USDT is the main currency, rupees are the converted display (USDT x admin rate)."""
from decimal import ROUND_DOWN, ROUND_UP, Decimal

import config as C

RATE = {"inr": C.INR_PER_USD}  # updated at runtime by /setrate and the admin panel


def money(d) -> str:
    s = f"{Decimal(d).quantize(Decimal('0.0001')):f}"
    whole, frac = s.split(".")
    return f"{whole}.{frac.rstrip('0').ljust(2, '0')}"


def inr(d) -> str:
    return f"{Decimal(d):,.2f}"


def usdt(d) -> str:
    """'1.33 USDT' (compact, for buttons)."""
    return f"{money(d)} USDT"


def inr_only(usd, up: bool = True) -> str:
    """USD -> '₹108' / '₹108.50'. Prices round up, balances round down (never show more than you have)."""
    v = (Decimal(str(usd)) * RATE["inr"]).quantize(Decimal("0.01"), rounding=ROUND_UP if up else ROUND_DOWN)
    return f"₹{v:,.0f}" if v == v.to_integral_value() else f"₹{v:,.2f}"


def both(usd, up: bool = True) -> str:
    """USDT first, rupee conversion second: '3.60 USDT · ₹324'."""
    return f"{usdt(usd)} · {inr_only(usd, up)}"


rs = both  # every price/balance shown to users is now USDT-first with the INR conversion after it


def credit_usdt(value):
    """Preserve all six credit decimals, with at least two visible."""
    whole, fraction = format(Decimal(str(value)), ".6f").split(".")
    return f"{whole}.{fraction.rstrip('0').ljust(2, '0')} USDT"
