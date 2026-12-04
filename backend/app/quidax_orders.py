"""Quidax spot limit orders and verified terminal fill parsing."""
import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal, DecimalException, localcontext
from http.client import HTTPException
from time import sleep
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, build_opener

from .exact_amount import exact_scale
from .exchange import BASE_URL
from .quidax_wallet import NoRedirect

ORDERS = BASE_URL + "/users/me/orders"
ACTIVE = {"wait", "pending", "partial_active", "pending_cancel"}
ORDER_SCAN_STATES = ('wait', 'done', 'partial_active', 'cancel', 'partially_filled_before_cancelled', 'expired', 'pending_cancel')
READ_RETRY = {"overloaded", "network"}
TERMINAL = {"done", "cancel", "expired", "partially_filled_before_cancelled", "rejected"}


class UncertainOrder(Exception):
    def __init__(self, message="Quidax order status is uncertain", *, category="unverified", retry_after=0, field=None):
        super().__init__(message)
        self.category = category
        self.retry_after = retry_after
        self.field = field


def identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", value):
        raise UncertainOrder("Invalid exchange order or trade identifier")
    return value


def amount(raw, unit):
    if not isinstance(raw, dict) or raw.get("unit") != unit or type(raw.get("amount")) not in (str, int, Decimal):
        raise ValueError
    value = Decimal(str(raw["amount"]))
    if not value.is_finite() or not 0 <= value < Decimal("1e18") or not exact_scale(value, 18):
        raise ValueError
    return value


@dataclass(frozen=True)
class Fill:
    id: str
    quantity: Decimal
    gross: Decimal
    fee: Decimal
    fee_currency: str = "NGN"

    def btc_movement(self, side):
        sign = -1 if side == "buy" else 1
        return self.quantity + (sign * self.fee if self.fee_currency == "BTC" else 0)

    def ngn_movement(self, side):
        sign = 1 if side == "buy" else -1
        return self.gross + (sign * self.fee if self.fee_currency == "NGN" else 0)


@dataclass(frozen=True)
class OpenOrder:
    status: str
    executed_quantity: Decimal


class WireNumber(str):
    """A JSON number token kept verbatim for the read-only diagnostic."""


def verified_fill_fee(row, side, quantity, gross):
    # Only movement amounts explicitly attributed to this fill can prove a fee.
    # Account snapshots and the published fee rate are not settlement evidence.
    credit_unit, debit_unit = ("BTC", "NGN") if side == "buy" else ("NGN", "BTC")
    credited = amount(row["credited"], credit_unit) if row.get("credited") is not None else None
    debited = amount(row["debited"], debit_unit) if row.get("debited") is not None else None
    reported = row.get("fee")
    if reported is not None:
        unit = reported["unit"]
        if unit not in ("BTC", "NGN"):
            raise ValueError
        fee = amount(reported, unit)
    elif credited is not None and debited is not None:
        credit_delta = (quantity if side == "buy" else gross) - credited
        debit_delta = debited - (gross if side == "buy" else quantity)
        if min(credit_delta, debit_delta) < 0 or credit_delta and debit_delta:
            raise ValueError
        fee, unit = (credit_delta, credit_unit) if credit_delta else (debit_delta, debit_unit)
    else:
        raise ValueError
    # An explicit BTC amount alone does not establish whether this position paid it.
    if unit == "BTC" and fee and (credited if side == "buy" else debited) is None:
        raise ValueError
    fill = Fill("", quantity, gross, fee, unit)
    btc, ngn = fill.btc_movement(side), fill.ngn_movement(side)
    if (btc <= 0 or ngn < 0
            or credited is not None and credited != (btc if side == "buy" else ngn)
            or debited is not None and debited != (ngn if side == "buy" else btc)):
        raise ValueError
    return fee, unit


class QuidaxOrders:
    def request(self, key, url, data=None):
        # A POST is sent once. Only GET may be retried.
        try:
            return self._request(key, url, data)
        except UncertainOrder as error:
            if data is not None or error.category not in READ_RETRY or error.retry_after:
                raise
        sleep(0.25)
        return self._request(key, url, None)

    def read_order_evidence(self, key, exchange_id):
        return self._request(key, f"{ORDERS}/{identifier(exchange_id)}", None, preserve_numbers=True)

    def read_account_trade_evidence(self, key):
        return self._request(key, BASE_URL + "/users/me/trades", None, preserve_numbers=True)

    def _request(self, key, url, data, *, preserve_numbers=False):
        request = Request(url, data=data, headers={
            "Authorization": "Bearer " + key, "Accept": "application/json",
            "Content-Type": "application/json", "User-Agent": "BTC-Auto-Trader/0.2",
            "Cache-Control": "no-store",
        })
        try:
            with build_opener(NoRedirect()).open(request, timeout=4) as response:
                raw = response.read(262145)
            if len(raw) > 262144:
                raise UncertainOrder(category="unexpected_response", field="body_size")
            try:
                if preserve_numbers:
                    payload = json.loads(raw, parse_int=WireNumber, parse_float=WireNumber)
                else:
                    payload = json.loads(raw, parse_float=Decimal)
            except (ValueError, RecursionError):
                raise UncertainOrder(category="unexpected_response", field="json") from None
            if not isinstance(payload, dict) or payload.get("status") != "success":
                raise UncertainOrder(category="unexpected_response", field="status")
            rows = payload.get("data")
            if not isinstance(rows, (dict, list)):
                raise UncertainOrder(category="unexpected_response", field="data")
            return rows
        except HTTPError as error:
            status = error.code
            raw_retry_after = error.headers.get("Retry-After", "") if error.headers else ""
            retry_after = min(int(raw_retry_after), 3600) if re.fullmatch(r"[0-9]{1,8}", raw_retry_after) else 0
            error.close()
            category = {401: "unauthorized", 403: "forbidden", 429: "rate_limited",
                        444: "rate_limited", 404: "not_found"}.get(
                            status, "overloaded" if status >= 500 else f"http_{status}"
                        )
            raise UncertainOrder(category=category, retry_after=retry_after) from None
        except (OSError, HTTPException):
            raise UncertainOrder(category="network") from None
        except (KeyError, TypeError, ValueError):
            raise UncertainOrder(category="unexpected_response") from None

    def submit(self, key, order):
        if order.side not in {"buy", "sell"} or order.quantity <= 0 or order.limit_price <= 0:
            raise UncertainOrder("Invalid order intent")
        payload = json.dumps({
            "market": "btcngn", "side": order.side, "ord_type": "limit",
            "price": format(order.limit_price.normalize(), "f"),
            "volume": format(order.quantity.normalize(), "f"),
        }).encode()
        response = self.request(key, ORDERS, payload)
        try:
            return identifier(response["id"])
        except (KeyError, TypeError, UncertainOrder):
            raise UncertainOrder(category="acknowledgement_unverified", field="id") from None

    def find_candidate(self, key, order, scan_index):
        """Search one documented state per invocation. A match is a lead only."""
        query = urlencode({"market": "btcngn", "state": ORDER_SCAN_STATES[scan_index],
                           "order_by": "desc", "per_page": 100})
        rows = self.request(key, f"{ORDERS}?{query}")
        if not isinstance(rows, list):
            raise UncertainOrder(category="unexpected_response")
        claim_time = order.created_at
        if claim_time.tzinfo is None:
            claim_time = claim_time.replace(tzinfo=UTC)
        matches = []
        for row in rows:
            try:
                created = datetime.fromisoformat(row["created_at"].replace("Z", "+00:00"))
                if (row["market"]["id"] == "btcngn" and row["side"] == order.side
                        and row["order_type"] == "limit" and amount(row["origin_volume"], "BTC") == order.quantity
                        and amount(row["price"], "NGN") == order.limit_price
                        and claim_time - timedelta(seconds=5) <= created <= claim_time + timedelta(seconds=60)):
                    matches.append(identifier(row["id"]))
            except (AttributeError, KeyError, TypeError, ValueError, DecimalException, UncertainOrder):
                continue
        return matches[0] if len(set(matches)) == 1 else None

    def cancel(self, key, order_id):
        self.request(key, f"{ORDERS}/{identifier(order_id)}/cancel", b"{}")

    def terminal_fills(self, key, order, *, recovery_at=None):
        expected_id = identifier(order.exchange_id)
        data = self.request(key, f"{ORDERS}/{expected_id}")
        return self.parse_terminal_fills(data, order, recovery_at=recovery_at)

    def parse_terminal_fills(self, data, order, *, recovery_at=None):
        """Normalize one authenticated order-detail response before touching the ledger."""
        expected_id = identifier(order.exchange_id)
        category, field = "order_identity_mismatch", "id"
        try:
            if data["id"] != expected_id:
                raise ValueError
            field = "market.id"
            if data["market"]["id"] != "btcngn":
                raise ValueError
            field = "side"
            if data["side"] != order.side:
                raise ValueError
            field = "origin_volume"
            if amount(data["origin_volume"], "BTC") != order.quantity:
                raise ValueError
            field = "price"
            if amount(data["price"], "NGN") != order.limit_price:
                raise ValueError
            if recovery_at is not None:
                field = "created_at"
                created = datetime.fromisoformat(data[field].replace("Z", "+00:00"))
                claimed = order.created_at
                if claimed.tzinfo is None:
                    claimed = claimed.replace(tzinfo=UTC)
                latest = min(recovery_at, claimed + timedelta(seconds=60))
                if created.tzinfo is None or not claimed - timedelta(seconds=5) <= created <= latest:
                    raise ValueError

            category, field = "order_status_invalid", "status"
            status = data[field]
            if status not in ACTIVE and status not in TERMINAL:
                raise ValueError
            category, field = "execution_volume_invalid", "executed_volume"
            executed = amount(data[field], "BTC")
            if executed > order.quantity or (status == "done" and executed != order.quantity):
                raise ValueError
            if status in ACTIVE:
                return OpenOrder(status, executed)

            category, field = "fill_evidence_incomplete", "trades"
            rows = data.get(field, []) if not executed else data[field]
            if rows is None and executed == 0:
                rows = []
            if not isinstance(rows, list):
                raise ValueError
            field = "trades_count"
            count = data[field]
            if isinstance(count, str) and re.fullmatch(r"[0-9]{1,8}", count):
                count = int(count)
            if type(count) is not int or len(rows) != count:
                raise ValueError

            fills = []
            seen = set()
            with localcontext() as context:
                context.prec = 64
                for row in rows:
                    category, field = "fill_values_invalid", "trades.id"
                    fill_id = identifier(row["id"])
                    if fill_id in seen:
                        raise ValueError
                    seen.add(fill_id)
                    field = "trades.market.id"
                    # The authenticated parent order already establishes BTC/NGN.
                    # Treat fill-level market metadata as a cross-check when supplied.
                    fill_market = row.get("market")
                    if isinstance(fill_market, dict):
                        if (fill_market.get("id") not in (None, "btcngn")
                                or fill_market.get("base_unit") not in (None, "BTC")
                                or fill_market.get("quote_unit") not in (None, "NGN")):
                            raise ValueError
                    elif fill_market not in (None, "btcngn"):
                        raise ValueError
                    field = "trades.volume"
                    quantity = amount(row["volume"], "BTC")
                    if quantity <= 0:
                        raise ValueError
                    field = "trades.price"
                    price = amount(row["price"], "NGN")
                    if (price <= 0 or (order.side == "buy" and price > order.limit_price)
                            or (order.side == "sell" and price < order.limit_price)):
                        raise ValueError
                    field = "trades.total"
                    gross = amount(row["total"], "NGN")
                    if gross != quantity * price:
                        raise ValueError
                    fills.append((fill_id, quantity, gross, row))
                category, field = "fill_totals_mismatch", "executed_volume"
                if sum(fill[1] for fill in fills) != executed:
                    raise ValueError
                category, field = "fee_unverified", "trades.fee"
                return [Fill(fill_id, quantity, gross, *verified_fill_fee(row, order.side, quantity, gross))
                        for fill_id, quantity, gross, row in fills]
        except (AttributeError, KeyError, TypeError, ValueError, DecimalException, UncertainOrder):
            raise UncertainOrder(category=category, field=field) from None
