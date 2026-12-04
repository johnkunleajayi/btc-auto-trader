"""Quidax spot limit orders and verified terminal fill parsing."""
import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal, DecimalException
from http.client import HTTPException
from time import sleep
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, build_opener

from .exchange import BASE_URL
from .quidax_wallet import NoRedirect

ORDERS = BASE_URL + "/users/me/orders"
ACTIVE = {"wait", "pending", "partial_active", "pending_cancel"}
ORDER_SCAN_STATES = ('wait', 'done', 'partial_active', 'cancel', 'partially_filled_before_cancelled', 'expired', 'pending_cancel')
READ_RETRY = {"overloaded", "network"}
TERMINAL = {"done", "cancel", "expired", "partially_filled_before_cancelled", "rejected"}


class UncertainOrder(Exception):
    def __init__(self, message="Quidax order status is uncertain", *, category="unverified", retry_after=0):
        super().__init__(message)
        self.category = category
        self.retry_after = retry_after


def identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", value):
        raise UncertainOrder("Invalid exchange order or trade identifier")
    return value


def amount(raw, unit):
    if raw["unit"] != unit or isinstance(raw["amount"], bool):
        raise ValueError
    value = Decimal(str(raw["amount"]))
    if not value.is_finite() or not 0 <= value < Decimal("1e18") or value.as_tuple().exponent < -18:
        raise ValueError
    return value


@dataclass(frozen=True)
class Fill:
    id: str
    quantity: Decimal
    gross: Decimal
    fee: Decimal


@dataclass(frozen=True)
class OpenOrder:
    status: str
    executed_quantity: Decimal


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

    def _request(self, key, url, data):
        request = Request(url, data=data, headers={
            "Authorization": "Bearer " + key, "Accept": "application/json",
            "Content-Type": "application/json", "User-Agent": "BTC-Auto-Trader/0.2",
            "Cache-Control": "no-store",
        })
        try:
            with build_opener(NoRedirect()).open(request, timeout=4) as response:
                payload = json.loads(response.read(262144), parse_float=Decimal)
            if payload["status"] != "success":
                raise ValueError
            rows = payload["data"]
            if not isinstance(rows, (dict, list)):
                raise ValueError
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
        if not isinstance(response, dict):
            raise UncertainOrder(category="unexpected_response")
        return identifier(response.get("id"))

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
        expected_id = identifier(order.exchange_id)
        try:
            if (data["id"] != expected_id or data["market"]["id"] != "btcngn"
                    or data["side"] != order.side or amount(data["origin_volume"], "BTC") != order.quantity
                    or amount(data["price"], "NGN") != order.limit_price):
                raise ValueError
            if recovery_at is not None:
                created = datetime.fromisoformat(data["created_at"].replace("Z", "+00:00"))
                claimed = order.created_at
                if claimed.tzinfo is None:
                    claimed = claimed.replace(tzinfo=UTC)
                latest = min(recovery_at, claimed + timedelta(seconds=60))
                if created.tzinfo is None or not claimed - timedelta(seconds=5) <= created <= latest:
                    raise ValueError
            status = data["status"]
            if status in ACTIVE:
                executed = amount(data["executed_volume"], "BTC")
                if executed > order.quantity:
                    raise ValueError
                return OpenOrder(status, executed)
            if status not in TERMINAL:
                raise ValueError
            executed = amount(data["executed_volume"], "BTC")
            if executed > order.quantity or (status == "done" and executed != order.quantity):
                raise ValueError
            rows = data.get("trades", []) if not executed else data["trades"]
            count = data["trades_count"]
            if isinstance(count, str) and re.fullmatch(r"[0-9]{1,8}", count):
                count = int(count)
            if not isinstance(rows, list) or type(count) is not int or len(rows) != count:
                raise ValueError
            fills = []
            for row in rows:
                if row["market"]["id"] != "btcngn":
                    raise ValueError
                quantity = amount(row["volume"], "BTC")
                gross = amount(row["total"], "NGN")
                price = amount(row["price"], "NGN")
                if (not quantity or not gross or price <= 0
                        or (order.side == "buy" and price > order.limit_price)
                        or (order.side == "sell" and price < order.limit_price)
                        or gross != quantity * price):
                    raise ValueError
                # Require explicit, verified NGN fee per fill. Never infer an actual fee.
                try:
                    fee = amount(row["fee"], "NGN")
                except (KeyError, TypeError, ValueError, DecimalException):
                    raise UncertainOrder("Verified NGN fill fee is unavailable", category="fee_unverified") from None
                fills.append(Fill(identifier(row["id"]), quantity, gross, fee))
            if len({fill.id for fill in fills}) != len(fills) or sum(fill.quantity for fill in fills) != executed:
                raise ValueError
            return fills
        except (AttributeError, KeyError, TypeError, ValueError, DecimalException):
            raise UncertainOrder("Terminal fill or fee evidence is incomplete") from None
