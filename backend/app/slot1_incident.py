"""Read-only matching and exchange evidence for the December 4 Slot 1 incident."""
import json
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from decimal import Decimal, ROUND_HALF_UP
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, build_opener

from sqlalchemy import select
from sqlalchemy.orm import load_only

from .exchange import BASE_URL
from .live_models import LiveAccount, LiveExecution, LiveOrder, LivePosition
from .models import LiveReadinessEvent, OWNER_ID, User
from .quidax_orders import ORDER_SCAN_STATES
from .quidax_wallet import NoRedirect, WalletError, fetch_balances

ADMIN_EVENT = "slot1-admin-close-20261204"
ACTIVATION_OVERRIDE_EVENT = "slot1-activation-override"
INCIDENT_CLAIM_ID = "73b2a0a6-1347-4403-a109-ab2ce7e90043"
START = datetime(2026, 12, 4, 1, 12, tzinfo=UTC)
END = datetime(2026, 12, 4, 1, 15, tzinfo=UTC)
QUANTITY = Decimal("0.00005179")
PRICE = Decimal("77152267")
RESERVATION = Decimal("3999.72")
AUDIT = "live-incident-20261204-0213"
PAGE_LIMIT = 20
PAGE_BYTES = 1_048_576
ORDER_FILTERS = {"market": "btcngn", "state": ORDER_SCAN_STATES[0], "order_by": "desc"}
PAGINATION_HEADERS = ("x-page", "x-next-page", "x-prev-page", "x-per-page",
                      "x-total-pages", "x-total", "x-total-count", "link", "content-range")
PAGINATION_FIELDS = ("page", "current_page", "per_page", "next_page", "prev_page",
                      "total_pages", "total", "total_count", "has_next_page",
                     "currentPage", "nextPage", "totalPages", "pageSize", "totalCount",
                     "total_records", "pages", "cursor", "next_cursor", "has_more")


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


def history_request(key, path, query):
    return Request(BASE_URL + path + "?" + urlencode(query), method="GET", headers={
        "Authorization": "Bearer " + key, "Accept": "application/json",
        "User-Agent": "BTC-Auto-Trader/0.2", "Cache-Control": "no-store",
    })


def read_page(key, path, query):
    try:
        with build_opener(NoRedirect()).open(history_request(key, path, query), timeout=8) as response:
            raw = response.read(PAGE_BYTES + 1)
            if len(raw) > PAGE_BYTES:
                raise ValueError
            body = json.loads(raw, parse_float=Decimal)
            if body["status"] != "success" or not isinstance(body["data"], list):
                raise ValueError
            rows = body["data"]
            verified_empty_orders = (
                path == "/users/me/orders" and query["page"] == 1
                and response.status == 200 and not rows
                and body.keys() <= {"status", "message", "data"}
                and isinstance(body.get("message", ""), str)
                and not any(name.lower() in PAGINATION_HEADERS or "paginat" in name.lower()
                            for name in response.headers)
            )
            return rows, response.headers, verified_empty_orders
    except HTTPError as error:
        status = error.code
        error.close()
        if status in (401, 403):
            raise Blocked("Quidax rejected the saved credential or its history access permissions.") from None
        raise Blocked(f"Quidax history request failed with HTTP {status}. The claim remains unresolved.") from None
    except (OSError, KeyError, TypeError, ValueError):
        raise Blocked("Quidax history was unavailable or unreadable. The claim remains unresolved.") from None



def pagination_value(value):
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, (int, str)) and re.fullmatch(r"[0-9]{1,8}", str(value)):
        return int(value)
    return "blank" if value == "" else "redacted"


def describe_history_response(response, status):
    headers = {}
    for name in PAGINATION_HEADERS:
        values = response.headers.get_all(name, []) if response.headers is not None else []
        if values:
            headers[name] = [pagination_value(value) for value in values]

    raw = response.read(PAGE_BYTES + 1)
    shape = {"format": "too_large"}
    if len(raw) <= PAGE_BYTES:
        try:
            body = json.loads(raw, parse_float=Decimal)
        except (ValueError, RecursionError):
            shape = {"format": "empty_body" if not raw else "invalid_json"}
        else:
            shape = {"format": "json", "root_type": type(body).__name__}
            if isinstance(body, dict):
                safe_fields = ("status", "message", "data", "meta", "pagination", "links", *PAGINATION_FIELDS)
                shape["fields"] = {name: type(body[name]).__name__ for name in safe_fields if name in body}
                shape["other_field_count"] = len(body.keys() - set(safe_fields))
                shape["success_status"] = body.get("status") == "success"
                if isinstance(body.get("data"), list):
                    shape["data_item_count"] = len(body["data"])
                shape["pagination"] = {
                    name: {field: pagination_value(node[field]) for field in PAGINATION_FIELDS if field in node}
                    for name, node in (("root", body), ("meta", body.get("meta")),
                                       ("pagination", body.get("pagination")), ("data", body.get("data")))
                    if isinstance(node, dict)
                }
    return {"upstream_http_status": status, "pagination_headers": headers, "json_structure": shape}


def diagnose_history_page(key, path, filters, page):
    query = {**filters, "page": page, "per_page": 100}
    request = history_request(key, path, query)
    try:
        try:
            with build_opener(NoRedirect()).open(request, timeout=4) as response:
                evidence = describe_history_response(response, response.status)
        except HTTPError as response:
            with response:
                evidence = describe_history_response(response, response.code)
    except (OSError, HTTPException):
        return {"endpoint": path, "query": query, "transport_error": "upstream response unavailable"}
    return {"endpoint": path, "query": query, **evidence}


def diagnose_history_series(key, path, filters):
    first = diagnose_history_page(key, path, filters, 1)
    pages = [first]
    if first.get("upstream_http_status") == 200:
        headers = first["pagination_headers"]
        shape = first["json_structure"]
        terminal_header = (headers.get("x-page") == [1] and headers.get("x-total-pages") == [1]
                           and headers.get("x-next-page") in (None, ["blank"]))
        # Sample numeric page 2 even when a nonempty first page has ambiguous metadata.
        # This is evidence collection only. It neither follows opaque cursors nor validates completeness.
        if headers.get("x-next-page") == [2] or (
            not terminal_header and (shape.get("data_item_count", 0)
                                     or any(isinstance(total, int) and total > 1
                                            for total in headers.get("x-total-pages", [])))
        ):
            pages.append(diagnose_history_page(key, path, filters, 2))
    return pages


def diagnostic_balance_snapshot(key):
    try:
        return fetch_balances(key), "ok"
    except WalletError as error:
        code = str(error)
        allowed = {"invalid_credentials", "exchange_forbidden", "rate_limited",
                   "exchange_unavailable", "exchange_timeout", "invalid_response"}
        return None, code if code in allowed else "exchange_unavailable"


def diagnose_exchange_history(key):
    before, before_status = diagnostic_balance_snapshot(key)
    sources = [(state, "/users/me/orders", {**ORDER_FILTERS, "state": state})
               for state in ORDER_SCAN_STATES]
    sources.append(("trades", "/users/me/trades", {}))

    # Four workers and at most two page probes per source leave room for the
    # wallet snapshots within the deployed function's execution budget.
    with ThreadPoolExecutor(max_workers=4) as executor:
        pending = {name: executor.submit(diagnose_history_series, key, path, filters)
                   for name, path, filters in sources}
        histories = {name: task.result() for name, task in pending.items()}

    after, after_status = diagnostic_balance_snapshot(key)
    return {
        "order_history": {state: histories[state] for state in ORDER_SCAN_STATES},
        "trade_history": histories["trades"],
        "wallet_checks": {
            "before": before_status, "after": after_status,
            "stable": (all(Decimal(before[name]) == Decimal(after[name]) for name in before)
                       if before is not None and after is not None else None),
            "unlocked_after": (not Decimal(after["ngn_locked"]) and not Decimal(after["btc_locked"])
                               if after is not None else None),
        },
    }


def history(key, path, filters):
    page = 1
    seen = set()
    for _ in range(PAGE_LIMIT):
        rows, headers, verified_empty_orders = read_page(
            key, path, {**filters, "page": page, "per_page": 100},
        )
        if verified_empty_orders:
            return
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
        rows = list(history(key, "/users/me/orders", {**ORDER_FILTERS, "state": state}))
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
