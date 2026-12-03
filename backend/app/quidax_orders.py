"""Quidax spot limit orders and verified terminal fill parsing."""
import json
import re
from dataclasses import dataclass
from decimal import Decimal, DecimalException
from http.client import HTTPException
from urllib.request import Request, build_opener

from .exchange import BASE_URL
from .quidax_wallet import NoRedirect

ORDERS = BASE_URL + "/users/me/orders"
ACTIVE = {"wait", "pending", "partial_active", "pending_cancel"}
TERMINAL = {"done", "cancel", "expired", "partially_filled_before_cancelled", "rejected"}


class UncertainOrder(Exception):
    pass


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


class QuidaxOrders:
    def request(self, key, url, data=None, *, collection=False):
        request = Request(url, data=data, headers={
            "Authorization": "Bearer " + key, "Accept": "application/json",
            "Content-Type": "application/json", "User-Agent": "BTC-Auto-Trader/0.2",
            "Cache-Control": "no-store",
        })
        try:
            with build_opener(NoRedirect()).open(request, timeout=4) as response:
                payload = json.loads(response.read(262144), parse_float=Decimal)
            expected_type = list if collection else dict
            if payload["status"] != "success" or not isinstance(payload["data"], expected_type):
                raise ValueError
            return payload["data"]
        except (OSError, HTTPException, KeyError, TypeError, ValueError):
            raise UncertainOrder("Quidax order response unavailable or unverified") from None

    def verify_order_read(self, key):
        self.request(key, ORDERS + "?market=btcngn", collection=True)

    def submit(self, key, order):
        if order.side not in {"buy", "sell"} or order.quantity <= 0 or order.limit_price <= 0:
            raise UncertainOrder("Invalid order intent")
        payload = json.dumps({
            "market": "btcngn", "side": order.side, "ord_type": "limit",
            "price": format(order.limit_price.normalize(), "f"),
            "volume": format(order.quantity.normalize(), "f"),
        }).encode()
        return identifier(self.request(key, ORDERS, payload).get("id"))

    def terminal_fills(self, key, order):
        expected_id = identifier(order.exchange_id)
        data = self.request(key, f"{ORDERS}/{expected_id}")
        try:
            if (data["id"] != expected_id or data["market"]["id"] != "btcngn"
                    or data["side"] != order.side or amount(data["origin_volume"], "BTC") != order.quantity
                    or amount(data["price"], "NGN") != order.limit_price):
                raise ValueError
            status = data["status"]
            if status in ACTIVE:
                return None
            if status not in TERMINAL:
                raise ValueError
            executed = amount(data["executed_volume"], "BTC")
            if executed > order.quantity or (status == "done" and executed != order.quantity):
                raise ValueError
            rows = data.get("trades", []) if not executed else data["trades"]
            if not isinstance(rows, list) or type(data["trades_count"]) is not int or len(rows) != data["trades_count"]:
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
                fills.append(Fill(identifier(row["id"]), quantity, gross, amount(row["fee"], "NGN")))
            if len({fill.id for fill in fills}) != len(fills) or sum(fill.quantity for fill in fills) != executed:
                raise ValueError
            return fills
        except (KeyError, TypeError, ValueError, DecimalException):
            raise UncertainOrder("Terminal fill or fee evidence is incomplete") from None
