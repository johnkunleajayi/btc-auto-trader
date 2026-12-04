"""Read-only Quidax spot market rules and hypothetical buy validation."""
import json
from dataclasses import dataclass
from decimal import Decimal, DecimalException, ROUND_CEILING, localcontext
from http.client import HTTPException
from urllib.request import Request, build_opener

from .exact_amount import exact_scale
from .config import POSITION_LIMIT
from .exchange import BASE_URL, MarketDataError
from .quidax_wallet import NoRedirect

MIN_CAPITAL = Decimal("20000")
# Published Quidax BTC/NGN spot taker rate; account-specific fees are unverified.
TAKER_FEE = Decimal("0.001")


@dataclass(frozen=True)
class TradingRules:
    base_precision: int
    quote_precision: int
    price_precision: int
    minimum_order_ngn: Decimal
    is_visible: bool

    def display(self):
        return {
            "base_precision": self.base_precision,
            "quote_precision": self.quote_precision,
            "price_precision": self.price_precision,
            "minimum_order_ngn": format(self.minimum_order_ngn.normalize(), "f"),
            "taker_fee_percent": format((TAKER_FEE * 100).normalize(), "f"),
            "is_visible": self.is_visible,
        }

    def fee_reserve(self, notional):
        return (notional * TAKER_FEE).quantize(Decimal(1).scaleb(-self.quote_precision), rounding=ROUND_CEILING)


def parse_rules(payload):
    try:
        if payload["status"] != "success" or not isinstance(payload["data"], list):
            raise ValueError
        market, = [row for row in payload["data"] if row.get("id") == "btcngn"]
        if (market["base_unit"], market["quote_unit"]) != ("BTC", "NGN") or type(market["is_visible"]) is not bool:
            raise ValueError
        fields = market["trading_rules"]
        precision = [fields[key] for key in ("base_precision", "quote_precision", "price_precision")]
        if any(type(value) is not int or not 0 <= value <= 18 for value in precision):
            raise ValueError
        minimum = Decimal(str(fields["minimum_order_size"]))
        if (not minimum.is_finite() or not 0 < minimum < Decimal("1e12")
                or not exact_scale(minimum, 18)):
            raise ValueError
        return TradingRules(*precision, minimum, market["is_visible"])
    except (KeyError, TypeError, ValueError, AttributeError, DecimalException):
        raise MarketDataError("BTC/NGN rules unavailable") from None


def fetch_trading_rules():
    request = Request(f"{BASE_URL}/markets", headers={
        "Accept": "application/json", "User-Agent": "BTC-Auto-Trader/0.2", "Cache-Control": "no-cache",
    })
    try:
        with build_opener(NoRedirect()).open(request, timeout=4) as response:
            payload = json.loads(response.read(262144), parse_float=Decimal)
    except (OSError, ValueError, HTTPException):
        raise MarketDataError("BTC/NGN rules unavailable") from None
    return parse_rules(payload)


def validate_buy(rules, book, quantity, capital, slot_budget, available, now, settings):
    if not book.fresh(now, settings.max_quote_age_seconds):
        return "stale_quote", None
    if book.spread <= 0 or book.spread * 100 > book.midpoint * settings.max_spread_percent:
        return "spread_limit", None
    if quantity <= 0 or quantity != quantity.quantize(Decimal(1).scaleb(-rules.base_precision)):
        return "quantity_precision", None
    if capital < MIN_CAPITAL or slot_budget * POSITION_LIMIT > capital:
        return "capital_not_authorized", None

    with localcontext() as context:
        context.prec = 64
        return estimate_buy(rules, book, quantity, capital, slot_budget, available)


def estimate_buy(rules, book, quantity, capital, slot_budget, available):
    remaining, gross = quantity, Decimal(0)
    price_tick = Decimal(1).scaleb(-rules.price_precision)
    for price, depth in book.asks:
        if price != price.quantize(price_tick):
            return "price_precision", None
        fill = min(remaining, depth)
        gross += price * fill
        remaining -= fill
        if not remaining:
            break
    if remaining:
        return "insufficient_depth", None
    if gross < rules.minimum_order_ngn:
        return "below_minimum_notional", None

    # Reserve at the worst consumed ask, with fee and whole quote increments rounded up.
    worst_notional = (quantity * price).quantize(Decimal(1).scaleb(-rules.quote_precision), rounding=ROUND_CEILING)
    fee = rules.fee_reserve(worst_notional)
    reserve = worst_notional + fee
    if reserve > capital or reserve > slot_budget:
        return "capital_limit", None
    if reserve > available:
        return "insufficient_available_ngn", None
    return None, {
        "quantity_btc": str(quantity), "estimated_notional_ngn": str(gross),
        "worst_price_ngn": str(price), "estimated_fee_reserve_ngn": str(fee),
        "maximum_reserved_ngn": str(reserve),
    }
