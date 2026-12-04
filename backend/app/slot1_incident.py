"""Read-only matching and exchange evidence for the December 4 Slot 1 incident."""
import json
import re
from datetime import UTC, datetime
from decimal import Decimal, ROUND_HALF_UP
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, build_opener

from sqlalchemy import select
from sqlalchemy.orm import load_only

from .exchange import BASE_URL
from .live_models import LiveAccount, LiveExecution, LiveOrder, LivePosition
from .models import LiveReadinessEvent, OWNER_ID, User
from .quidax_orders import ORDER_SCAN_STATES
from .quidax_wallet import NoRedirect, fetch_balances

INCIDENT_CLAIM_ID = "73b2a0a6-1347-4403-a109-ab2ce7e90043"
START = datetime(2026, 12, 4, 1, 12, tzinfo=UTC)
END = datetime(2026, 12, 4, 1, 15, tzinfo=UTC)
QUANTITY = Decimal("0.00005179")
PRICE = Decimal("77152267")
RESERVATION = Decimal("3999.72")
AUDIT = "live-incident-20261204-0213"
PAGE_LIMIT = 20


class Blocked(Exception):
    """Fixed public explanations for fail-closed checks."""


def require(condition, message):
    if not condition:
        raise Blocked(message)


def timestamp(value):
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            raise ValueError
        return parsed.astimezone(UTC)
    except (AttributeError, ValueError):
        raise Blocked("Exchange or case evidence contains an invalid timestamp.") from None


def claim_time(value):
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def exact_claim(order):
    return (order.user_id == OWNER_ID and order.slot == 1 and order.side == "buy"
            and order.quantity == QUANTITY and order.limit_price == PRICE
            and order.reserve.quantize(Decimal(".01"), rounding=ROUND_HALF_UP) == RESERVATION
            and START <= claim_time(order.created_at) < END)


def load_claim(session, requested_id, *, locking=False):
    owner = select(User.id).where(User.id == OWNER_ID)
    if locking:
        owner = owner.with_for_update()
    require(session.scalar(owner) == OWNER_ID, "The expected owner is missing.")
    incident_fields = load_only(
        LiveOrder.id, LiveOrder.user_id, LiveOrder.slot, LiveOrder.side, LiveOrder.quantity,
        LiveOrder.limit_price, LiveOrder.reserve, LiveOrder.created_at, LiveOrder.state,
        LiveOrder.exchange_id, LiveOrder.settled_at, LiveOrder.realized_profit, raiseload=True,
    )
    audit = session.get(LiveReadinessEvent, (OWNER_ID, AUDIT))
    if audit is not None:
        order = session.get(LiveOrder, (audit.rules or {}).get("claim_id"), options=(incident_fields,))
        require(order and exact_claim(order) and order.state == "abandoned" and not order.exchange_id
                and audit.outcome == "not_executed" and (not requested_id or order.id == requested_id),
                "Existing incident audit and claim do not agree.")
        return order, True
    candidates = session.scalars(select(LiveOrder).options(incident_fields).where(
        LiveOrder.user_id == OWNER_ID, LiveOrder.slot == 1, LiveOrder.side == "buy",
        LiveOrder.state == "unknown", LiveOrder.exchange_id.is_(None),
        LiveOrder.quantity == QUANTITY, LiveOrder.limit_price == PRICE,
        LiveOrder.created_at >= START, LiveOrder.created_at < END,
    )).all()
    require(len(candidates) == 1 and exact_claim(candidates[0]), "Exactly one matching unknown incident claim is required.")
    order = candidates[0]
    require(not requested_id or order.id == requested_id, "The supplied claim ID does not match this incident.")
    require(order.settled_at is None and order.realized_profit is None
            and session.scalar(select(LivePosition.slot).where(
                LivePosition.user_id == OWNER_ID, LivePosition.slot == 1,
            )) is None
            and session.scalar(select(LiveExecution.order_id).where(LiveExecution.order_id == order.id).limit(1)) is None,
            "Slot 1 has a position, fill, or prior settlement.")
    require(session.scalar(select(LiveOrder.id).where(
        LiveOrder.user_id == OWNER_ID, LiveOrder.slot == 1, LiveOrder.id != order.id,
        LiveOrder.state.in_(("claimed", "submitted", "unknown")),
    ).limit(1)) is None, "Slot 1 has another outstanding claim.")
    state = session.execute(
        select(LiveAccount.stopped, LiveAccount.enabled).where(LiveAccount.user_id == OWNER_ID)
    ).one_or_none()
    require(state and (state.stopped or not state.enabled), "Live trading must already be stopped.")
    return order, False


def read_page(key, path, query):
    request = Request(BASE_URL + path + "?" + urlencode(query), method="GET", headers={
        "Authorization": "Bearer " + key, "Accept": "application/json",
        "User-Agent": "BTC-Auto-Trader/0.2", "Cache-Control": "no-store",
    })
    try:
        with build_opener(NoRedirect()).open(request, timeout=8) as response:
            body = json.loads(response.read(1_048_576), parse_float=Decimal)
            if body["status"] != "success" or not isinstance(body["data"], list):
                raise ValueError
            return body["data"], response.headers
    except HTTPError as error:
        status = error.code
        error.close()
        if status in (401, 403):
            raise Blocked("Quidax rejected the saved credential or its history access permissions.") from None
        raise Blocked(f"Quidax history request failed with HTTP {status}. The claim remains unresolved.") from None
    except (OSError, KeyError, TypeError, ValueError):
        raise Blocked("Quidax history was unavailable or unreadable. The claim remains unresolved.") from None


def history(key, path, filters):
    page = 1
    seen = set()
    for _ in range(PAGE_LIMIT):
        rows, headers = read_page(key, path, {**filters, "page": page, "per_page": 100})
        current = headers.get("x-page")
        next_page = headers.get("x-next-page")
        total = headers.get("x-total-pages")
        label = "order history (" + filters["state"] + ")" if path.endswith("/orders") else "trade history"
        location = f"Quidax {label}, requested page {page}"
        require(isinstance(total, str) and re.fullmatch(r"[0-9]{1,8}", total),
                f"{location}: missing or invalid X-Total-Pages.")
        pages = int(total)
        if pages == 0:
            # An explicitly empty result set has no current page to echo.
            require(page == 1 and not rows and current in (None, "", "0", "1") and next_page in (None, ""),
                    f"{location}: inconsistent zero-page response.")
            return
        current_issue = "missing or blank" if current in (None, "") else "does not match"
        require(current == str(page), f"{location}: X-Page {current_issue}.")
        require(page <= pages and (rows or page == pages == 1),
                f"{location}: empty or out-of-range numbered page.")
        require(next_page in (None, "") if page == pages else next_page == str(page + 1),
                f"{location}: inconsistent X-Next-Page.")
        for row in rows:
            require(isinstance(row, dict) and isinstance(row.get("id"), str)
                    and row["id"] not in seen, f"{location}: repeated record or unsupported format.")
            seen.add(row["id"])
            yield row
        if page == pages:
            return
        page += 1
    raise Blocked("Quidax history exceeded the bounded page scan.")


def market(row):
    value = row.get("market")
    pair = value.get("id") if isinstance(value, dict) else value
    require(isinstance(pair, str) and bool(pair), "Exchange history omitted the market identifier.")
    return pair.lower()


def review_exchange(key):
    before = fetch_balances(key)
    states = {}
    suspected_orders = set()
    for state in ORDER_SCAN_STATES:
        rows = list(history(key, "/users/me/orders", {"market": "btcngn", "state": state, "order_by": "desc"}))
        states[state] = len(rows)
        for row in rows:
            if market(row) == "btcngn" and START <= timestamp(row.get("created_at")) < END:
                # Do not infer that an adjacent or partially filled order is unrelated.
                suspected_orders.add(row["id"])
    trade_count = 0
    suspected_fills = 0
    for row in history(key, "/users/me/trades", {}):
        trade_count += 1
        if market(row) == "btcngn" and timestamp(row.get("created_at")) >= START:
            # The documented account trade listing does not guarantee linkage
            # to the submitter's local claim. Later fills could be from this buy.
            suspected_fills += 1
    after = fetch_balances(key)
    stable = all(Decimal(before[name]) == Decimal(after[name]) for name in (
        "ngn_available", "ngn_locked", "btc_available", "btc_locked",
    ))
    unlocked = not Decimal(after["ngn_locked"]) and not Decimal(after["btc_locked"])
    return {"states": states, "trade_records": trade_count, "possible_orders": len(suspected_orders),
            "possible_fills": suspected_fills, "wallets_stable": stable, "wallets_unlocked": unlocked}
