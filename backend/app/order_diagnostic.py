"""Temporary read-only Quidax evidence for one already-recorded live buy."""
import re

from fastapi import HTTPException
from sqlalchemy import select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from .live_models import LiveOrder
from .models import ExchangeAccount, OWNER_ID
from .quidax_orders import UncertainOrder, WireNumber

CLAIM_ID = "97adb5cc-10de-47d0-abd7-962439e25928"
EXCHANGE_ID = "a5a0ff21e3f2475bbb54b4fca10de4ad1796380113537"

TRADE_ID = "49993995"

DECIMAL = r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?"
SYMBOL = r"[A-Za-z0-9]{1,16}"
IDENTIFIER = r"[a-zA-Z0-9_-]{1,128}"
TOKEN = r"[a-zA-Z_]{1,48}"
TIMESTAMP = r"[0-9TtZz:.+ -]{1,40}"
AMOUNT = {"amount": DECIMAL, "unit": SYMBOL, "currency": SYMBOL}
MARKET = {"id": SYMBOL, "base_unit": SYMBOL, "quote_unit": SYMBOL}
FEES = {
    "fee": AMOUNT, "fees": [AMOUNT], "fee_amount": AMOUNT, "fee_paid": AMOUNT,
    "fee_rate": DECIMAL, "fee_currency": SYMBOL, "fee_unit": SYMBOL, "total_fee": AMOUNT,
}
FILL = {"id": IDENTIFIER, "trade_id": IDENTIFIER, "market": MARKET, "side": TOKEN,
        "quantity": AMOUNT, "volume": AMOUNT, "price": AMOUNT, "total": AMOUNT,
        "funds": AMOUNT, "net_amount": AMOUNT, "gross_amount": AMOUNT, **FEES}
ORDER = {
    "id": IDENTIFIER, "market": MARKET, "status": TOKEN, "state": TOKEN,
    "side": TOKEN, "order_type": TOKEN, "created_at": TIMESTAMP, "done_at": TIMESTAMP, "trades_count": DECIMAL, "trades": [FILL],
    "price": AMOUNT, "avg_price": AMOUNT, "total": AMOUNT, "volume": AMOUNT,
    "origin_volume": AMOUNT, "executed_volume": AMOUNT, "executed_funds": AMOUNT,
    "remaining_volume": AMOUNT, "funds": AMOUNT, "net_amount": AMOUNT,
    "gross_amount": AMOUNT, **FEES,
}


TRADE_SETTLEMENT = {
    "id": IDENTIFIER, "trade_id": IDENTIFIER, "order_id": IDENTIFIER,
    "order": {"id": IDENTIFIER}, "market": MARKET, "side": TOKEN,
    "volume": AMOUNT, "quantity": AMOUNT, "price": AMOUNT, "total": AMOUNT,
    "funds": AMOUNT, "gross_amount": AMOUNT, "net_amount": AMOUNT,
    "credited": AMOUNT, "debited": AMOUNT, "credited_amount": AMOUNT, "debited_amount": AMOUNT,
    "credited_currency": SYMBOL, "debited_currency": SYMBOL,
    "fee_asset": SYMBOL, "fee_deducted_from": TOKEN, **FEES,
}


def project(value, schema):
    # Use the same evidence format for the expected type and unexpected types.
    # Absent keys are omitted. JSON null stays an explicit null node.
    if value is None:
        return {"type": "null", "value": None}
    if isinstance(value, WireNumber):
        return {"type": "number", "value": str(value)}
    if isinstance(value, dict):
        if isinstance(schema, list):
            schema = schema[0]
        fields = {key: project(value[key], spec) for key, spec in schema.items()
                  if key in value} if isinstance(schema, dict) else {}
        return {"type": "object", "fields": fields}
    if isinstance(value, list):
        if isinstance(schema, list):
            return {"type": "array", "items": [project(item, schema[0]) for item in value]}
        return {"type": "array", "count": len(value)}
    if isinstance(value, bool):
        return {"type": "boolean", "value": value}
    if isinstance(value, str):
        pattern = DECIMAL if schema is AMOUNT or isinstance(schema, list) and schema[0] is AMOUNT else (
            SYMBOL if schema is MARKET else schema
        )
        if isinstance(pattern, str) and len(value) <= 128 and re.fullmatch(pattern, value):
            return {"type": "string", "value": value}
        return {"type": "string", "redacted": True}
    return {"type": "unsupported"}


def inspect_trade_fee(trader, key, order):
    market = order.get("market")
    trades = order.get("trades")
    if (order.get("side") != "buy" or order.get("status") != "done"
            or not isinstance(market, dict) or market.get("id") != "btcngn"
            or not isinstance(trades, list)
            or sum(isinstance(row, dict) and row.get("id") == TRADE_ID for row in trades) != 1):
        raise HTTPException(409, "The order detail does not uniquely confirm the target fill.")

    try:
        rows = trader.orders.read_account_trade_evidence(key)
    except UncertainOrder as error:
        raise HTTPException(502, {"message": "Quidax account trade history could not be read.",
                                  "category": error.category}) from None
    if not isinstance(rows, list):
        raise HTTPException(502, "Quidax account trade history did not return a list.")

    matches = [row for row in rows if isinstance(row, dict)
               and TRADE_ID in (row.get("id"), row.get("trade_id"))]
    if not matches:
        raise HTTPException(404, "The target trade was not in the bounded account-history response.")
    if len(matches) != 1:
        raise HTTPException(409, "Quidax account history returned ambiguous matches.")
    match = matches[0]
    parent = match.get("order")
    parent_id = parent.get("id") if isinstance(parent, dict) else parent
    order_ids = [value for value in (match.get("order_id"), parent_id) if value is not None]
    side = match.get("side")
    market = match.get("market")
    if isinstance(market, dict):
        market_ok = (market.get("id") in (None, "btcngn")
                     and market.get("base_unit") in (None, "BTC")
                     and market.get("quote_unit") in (None, "NGN"))
    else:
        market_ok = market in (None, "btcngn")
    if (any(match.get(field) not in (None, TRADE_ID) for field in ("id", "trade_id"))
            or any(value != EXCHANGE_ID for value in order_ids)
            or side not in (None, "buy") or not market_ok or (not order_ids and side != "buy")):
        raise HTTPException(409, "Account trade evidence does not establish the target buy association.")

    return {"claim_id": CLAIM_ID, "exchange_order_id": EXCHANGE_ID,
            "trade_id": TRADE_ID, "trade": project(match, TRADE_SETTLEMENT)}


def inspect_recorded_order(trader, user_id, *, fee_evidence=False):
    if user_id != OWNER_ID:
        raise HTTPException(403, "Owner access required.")
    try:
        with Session(trader.engine) as session:
            if trader.engine.dialect.name == "postgresql":
                session.execute(text("SET TRANSACTION READ ONLY"))
            claim = session.scalar(select(LiveOrder.id).where(
                LiveOrder.id == CLAIM_ID, LiveOrder.user_id == user_id,
                LiveOrder.exchange_id == EXCHANGE_ID, LiveOrder.slot == 1, LiveOrder.side == "buy",
            ))
            if claim is None:
                raise HTTPException(404, "The allowlisted order is unavailable.")
            account = session.get(ExchangeAccount, user_id)
            key = trader.credential(account) if account and account.status == "verified" else None
    except SQLAlchemyError:
        raise HTTPException(503, "Order evidence lookup unavailable.") from None
    if not key:
        raise HTTPException(409, "The saved verified Quidax connection is unavailable.")

    try:
        data = trader.orders.read_order_evidence(key, EXCHANGE_ID)
    except UncertainOrder:
        raise HTTPException(502, "Quidax order detail could not be retrieved.") from None
    if not isinstance(data, dict) or data.get("id") != EXCHANGE_ID:
        raise HTTPException(502, "Quidax did not return the allowlisted order.")
    if fee_evidence:
        return inspect_trade_fee(trader, key, data)
    return {"claim_id": CLAIM_ID, "order": project(data, ORDER)}
