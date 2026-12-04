"""Scheduled live execution with durable intent claims and fail-closed recovery."""
from datetime import UTC, datetime, timedelta
from decimal import Decimal, ROUND_CEILING, ROUND_DOWN, localcontext
from uuid import uuid4

from cryptography.exceptions import InvalidTag
from fastapi import APIRouter, HTTPException, Request
from sqlalchemy import case, func, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from .config import POSITION_LIMIT, SCHEDULE_SECONDS
from .exchange import MarketDataError
from .exchange_accounts import credential_cipher, fields, slot_budget, unseal
from .live_models import LiveAccount, LiveExecution, LiveOrder, LivePosition, LIVE_CYCLE_RESET, current_cycle
from .live_rules import MIN_CAPITAL, TAKER_FEE, fetch_trading_rules
from .models import ExchangeAccount, LiveReadinessEvent, OWNER_EMAIL, OWNER_ID, TradingSettings, User
from .order_diagnostic import CLAIM_ID as DIAGNOSTIC_CLAIM_ID, inspect_recorded_order
from .paper import entry_cost_acceptable, entry_decision, minimum_net_proceeds
from .quidax_orders import ORDER_SCAN_STATES, OpenOrder, QuidaxOrders, UncertainOrder
from .quidax_wallet import WalletError, fetch_balances
from .slot1_incident import (
    ACTIVATION_OVERRIDE_EVENT, ADMIN_EVENT, INCIDENT_CLAIM_ID, Blocked as IncidentBlocked,
    diagnose_exchange_history, exact_claim, load_claim, review_exchange,
)

PENDING = ("claimed", "submitted", "unknown")
ORDER_READ_ERRORS = {
    "unauthorized": "Quidax rejected the saved credential for order reads (401).",
    "forbidden": "Quidax denied order reads (403). Check the key scope and IP policy.",
    "rate_limited": "Quidax rate-limited the order check. Try again later.",
    "not_found": "Quidax did not find the order for this account.",
    "fee_unverified": "Quidax did not provide attributable fee and asset-movement evidence for every fill.",
}
LIVE_ORDER_ERROR = "live-order-error"
LIVE_RECOVERY_EVENT = "live-order-recovery"
LIVE_MARKET_SYNC = "live-market-sync"
LIVE_SCHEDULE_EVENT = "live-schedule-check"
LEDGER_STEP = Decimal("0.000000000000000001")


def slot1_activation_status(session, user_id):
    if session.get(LiveReadinessEvent, (user_id, LIVE_CYCLE_RESET)):
        return "clear"
    close = session.get(LiveReadinessEvent, (user_id, ADMIN_EVENT))
    if close is None:
        return "clear"
    details = close.rules or {}
    claim = session.get(LiveOrder, INCIDENT_CLAIM_ID)
    if (user_id != OWNER_ID or close.outcome != "administratively_closed"
            or details.get("claim_id") != INCIDENT_CLAIM_ID
            or details.get("exchange_outcome") != "not_independently_established"
            or not claim or not exact_claim(claim) or claim.state != "abandoned"
            or claim.exchange_id is not None or claim.settled_at is None or claim.realized_profit is not None
            or session.scalar(select(LiveExecution.order_id).where(
                LiveExecution.order_id == INCIDENT_CLAIM_ID).limit(1)) is not None):
        return "blocked"
    authorization = session.get(LiveReadinessEvent, (user_id, ACTIVATION_OVERRIDE_EVENT))
    if authorization is None:
        return "acknowledgement_required"
    if (authorization.outcome == "owner_authorized" and authorization.rules == {
        "claim_id": INCIDENT_CLAIM_ID, "exchange_outcome": "not_independently_established",
    }):
        return "authorized"
    return "blocked"


def unresolved_slot1_exposure(session, user_id):
    return slot1_activation_status(session, user_id) in ("blocked", "acknowledgement_required")


def recovery_key(order):
    return "lr-" + order.id.replace("-", "")


def order_in_current_cycle(session, order):
    return session.scalar(select(LiveOrder.id).where(
        LiveOrder.id == order.id, current_cycle(order.user_id),
    )) is not None


def pending_orders(user_id):
    return select(LiveOrder).where(LiveOrder.user_id == user_id, current_cycle(user_id), LiveOrder.state.in_(PENDING))


def locked_user(session, user_id):
    return session.scalar(select(User).where(User.id == user_id).with_for_update())


def reserve_fee(notional, fee_rate, quote_step):
    return (notional * fee_rate).quantize(quote_step, rounding=ROUND_CEILING)


def plan_order(positions, rules, book, balances, capital, fee_rate, settings, signal, max_spread_percent, *, selling=True, excluded_slots=()):
    btc_step = Decimal(1).scaleb(-rules.base_precision)
    quote_step = Decimal(1).scaleb(-rules.quote_precision)
    price_step = Decimal(1).scaleb(-rules.price_precision)
    bid = book.bids[0][0]
    ask = book.asks[0][0]
    if bid != bid.quantize(price_step) or ask != ask.quantize(price_step):
        return None
    available_btc = Decimal(balances["btc_available"])
    for position in positions if selling else ():
        if position.slot in excluded_slots:
            continue
        # Allow for a BTC fee in addition to the order quantity, without spending dust.
        quantity = (min(position.quantity, available_btc) / (1 + fee_rate)).quantize(btc_step, rounding=ROUND_DOWN)
        if quantity <= 0:
            continue
        cost = position.cost * quantity / position.quantity
        required = minimum_net_proceeds(cost, position.net_target_percent)
        required_if_btc_fee = minimum_net_proceeds(cost * (1 + fee_rate), position.net_target_percent)
        depth = Decimal(0)
        for price, available in book.bids:
            gross = price * quantity
            if (gross < rules.minimum_order_ngn or gross - reserve_fee(gross, fee_rate, quote_step) < required
                    or gross < required_if_btc_fee
                    or price != price.quantize(price_step)
                    or (getattr(position, "custom_sell_target_ngn", None) and price < position.custom_sell_target_ngn)):
                break
            depth += available
            if depth >= quantity:
                return position.slot, "sell", quantity, price, Decimal(0), position.net_target_percent

    if not signal or len(positions) >= POSITION_LIMIT or not entry_cost_acceptable(book, fee_rate):
        return None
    budget = min(slot_budget(capital), capital - sum(position.cost for position in positions),
                 Decimal(balances["ngn_available"]))
    if budget <= quote_step:
        return None
    occupied = {position.slot for position in positions}
    slot = next(slot for slot in range(1, POSITION_LIMIT + 1) if slot not in occupied)
    depth = Decimal(0)
    best = None
    maximum_ask = bid + book.midpoint * max_spread_percent / 100
    for price, available in book.asks:
        if price > maximum_ask or price != price.quantize(price_step):
            break
        depth += available
        quantity = min((budget - quote_step) / (price * (1 + fee_rate)), depth).quantize(
            btc_step, rounding=ROUND_DOWN,
        )
        gross = price * quantity
        reserve = gross + reserve_fee(gross, fee_rate, quote_step)
        if (quantity > 0 and gross >= rules.minimum_order_ngn and reserve <= budget
                and (best is None or quantity > best[2])):
            best = slot, "buy", quantity, price, reserve, settings.net_target_percent
    return best



class LiveTrader:
    def __init__(self, engine, settings, clock, *, orders=None):
        self.engine, self.settings, self.clock = engine, settings, clock
        self.orders = orders if orders is not None else QuidaxOrders()

    def credential(self, account):
        if account is None or not account.credential:
            return None
        try:
            cipher = credential_cipher(self.settings.quidax_credential_key.get_secret_value())
            return unseal(cipher, account.user_id, account.credential)
        except (InvalidTag, HTTPException, ValueError):
            return None

    def estimated_fee_rate(self):
        fee = self.settings.quidax_live_fee_percent
        return TAKER_FEE if fee is None else fee / 100

    def activation_blockers(self, session, user_id, account, incident_status):
        blockers = []
        if not account or account.status != "verified" or not self.credential(account):
            blockers.append("Verify the Quidax connection and check that the saved key can be decrypted.")
        if account is None or (account.live_capital_ngn or 0) < MIN_CAPITAL:
            blockers.append("Save at least ₦20,000 in authorized live capital.")
        if session.get(TradingSettings, user_id) is None:
            blockers.append("The owner's trading strategy settings are unavailable.")
        if incident_status == "blocked":
            blockers.append("The Slot 1 closure record does not match the eligible incident.")
        if session.scalar(pending_orders(user_id).limit(1)):
            blockers.append("Resolve the outstanding live order before activating.")
        return blockers

    def needs_schedule_retry(self, slot):
        with Session(self.engine) as session:
            state = session.get(LiveAccount, OWNER_ID)
            if not state:
                return False
            if (not state.enabled or state.stopped or state.last_slot >= slot) and not session.scalar(
                pending_orders(OWNER_ID).with_only_columns(LiveOrder.id).limit(1)
            ):
                return False
            event = session.get(LiveReadinessEvent, (OWNER_ID, LIVE_SCHEDULE_EVENT))
            return (event is None or (event.rules or {}).get("slot", 0) < slot
                    or ((event.rules or {}).get("slot") == slot
                        and event.outcome in {"database_unavailable", "evaluation_failed"}))

    def record_schedule(self, slot, paper_result, live_result, book=None, observed_at=None):
        with Session(self.engine) as session, session.begin():
            locked_user(session, OWNER_ID)
            if session.get(LiveAccount, OWNER_ID) is None:
                return
            event = session.get(LiveReadinessEvent, (OWNER_ID, LIVE_SCHEDULE_EVENT))
            if event and event.rules["slot"] > slot:
                return
            if event is None:
                event = LiveReadinessEvent(user_id=OWNER_ID, event_key=LIVE_SCHEDULE_EVENT)
                session.add(event)
            event.created_at, event.outcome = self.clock(), live_result
            last_success = (event.rules or {}).get("last_success")
            if live_result in {"no_signal", "no_order", "submitted", "reconciled", "open_at_exchange", "cancellation_requested",
                               "buying_stopped", "insufficient_observations", "execution_cost_too_high"}:
                last_success = event.created_at.isoformat()
            quote = (event.rules or {}).get("quote")
            if book and observed_at and book.fresh(observed_at, self.settings.max_quote_age_seconds):
                quote = {"as_of": book.time.isoformat(), "mid_ngn": format(book.midpoint, ".2f"),
                         "bid_ngn": format(book.bids[0][0], ".2f"), "ask_ngn": format(book.asks[0][0], ".2f"),
                         "spread_ngn": format(book.spread, ".2f")}
            event.rules = {"slot": slot, "paper_result": paper_result, "last_success": last_success, "quote": quote}

    def fresh(self, book):
        return bool(book and book.fresh(self.clock(), self.settings.max_quote_age_seconds)
                    and 0 < book.spread * 100 <= book.midpoint * self.settings.max_spread_percent)

    def cycle(self, schedule_slot, book):
        with localcontext() as context:
            context.prec = 64
            return self._cycle(schedule_slot, book)

    def _cycle(self, schedule_slot, book):
        with Session(self.engine) as session, session.begin():
            user = locked_user(session, OWNER_ID)
            if not user or not user.active or user.role != "owner" or user.email != OWNER_EMAIL or not user.google_sub:
                return "disabled"
            state = session.get(LiveAccount, OWNER_ID)
            if state is None:
                return "disabled"
            pending = session.scalars(pending_orders(OWNER_ID).order_by(
                (LiveOrder.side == "sell").desc(), LiveOrder.created_at,
            )).all()
            account = session.get(ExchangeAccount, OWNER_ID)
            if pending:
                order = pending[0]
                result = self.reconcile(session, state, order, self.credential(account))
                if order.state == "settled":
                    state.last_slot = max(state.last_slot, schedule_slot)
                    return result
                previous = session.get(LiveReadinessEvent, (OWNER_ID, recovery_key(order)))
                progress = (previous.rules or {}) if previous else {}
                # A terminal, authenticated buy awaiting fees cannot sell BTC or
                # execute again. Only other slots may sell while it is pending.
                if (len(pending) != 1 or order.side != "buy" or not order.exchange_id
                        or progress.get("error_category") != "fee_unverified"):
                    return result
            if not state.enabled or state.stopped or unresolved_slot1_exposure(session, OWNER_ID):
                return "disabled"
            if schedule_slot <= state.last_slot:
                return "duplicate"
            if schedule_slot - state.last_slot != SCHEDULE_SECONDS:
                state.samples = []
            state.last_slot = schedule_slot
            key = self.credential(account)
            fee_rate = self.estimated_fee_rate()
            if not key or account.status != "verified" or (account.live_capital_ngn or 0) < MIN_CAPITAL:
                state.stopped = True
                return "account_unverified"
            if not self.fresh(book):
                state.samples = []
                return "unsuitable_quote"
            cutoff = book.timestamp_ms - self.settings.lookback_minutes * 60_000
            samples = [sample for sample in state.samples if cutoff <= sample[0] < book.timestamp_ms]
            current = [book.timestamp_ms, str(book.midpoint)]
            state.samples = samples + [current]
            strategy = session.get(TradingSettings, OWNER_ID)
            if strategy is None:
                return "strategy_unavailable"
            buying_decision = entry_decision(state.samples, strategy, state.buying, book, fee_rate)
            signal = not pending and buying_decision == "eligible"
            positions = list(session.scalars(select(LivePosition).where(
                LivePosition.user_id == OWNER_ID,
            ).order_by(LivePosition.slot)))
            if not signal and not positions:
                return "no_signal" if buying_decision == "awaiting_pullback_or_recovery" else buying_decision
            try:
                rules = fetch_trading_rules()
                balances = fetch_balances(key)
            except (MarketDataError, WalletError):
                return "exchange_unavailable"
            sync = session.get(LiveReadinessEvent, (OWNER_ID, LIVE_MARKET_SYNC))
            if sync is None:
                sync = LiveReadinessEvent(user_id=OWNER_ID, event_key=LIVE_MARKET_SYNC)
                session.add(sync)
            sync.created_at, sync.outcome = self.clock(), "verified"
            sync.rules = {"ngn_available": balances["ngn_available"]}
            if not self.fresh(book):
                return "unsuitable_quote"
            reset = session.get(LiveReadinessEvent, (OWNER_ID, LIVE_CYCLE_RESET))
            if reset:
                external_btc = Decimal(reset.rules["external_btc"])
                balances = {**balances, "btc_available": str(max(
                    Decimal(0), Decimal(balances["btc_available"]) - external_btc,
                ))}
            plan = plan_order(positions, rules, book, balances, account.live_capital_ngn, fee_rate, strategy, signal, self.settings.max_spread_percent, selling=state.selling,
                              excluded_slots={order.slot for order in pending})
            if not plan:
                return "no_order"
            slot, side, quantity, price, reserve, target = plan
            claim = str(uuid4())
            session.add(LiveOrder(id=claim, user_id=OWNER_ID, schedule_slot=schedule_slot, slot=slot,
                                  side=side, state="claimed", quantity=quantity, limit_price=price,
                                  reserve=reserve, net_target_percent=target, fee_rate=fee_rate,
                                  observed_spread_ngn=book.spread, created_at=self.clock()))
            if side == "buy":
                state.samples = [current]

        # The claim is committed before any request. Only this call can submit it.
        # A crash before obtaining the exchange ID leaves a blocked claim.
        with Session(self.engine) as session, session.begin():
            user = locked_user(session, OWNER_ID)
            state = session.get(LiveAccount, OWNER_ID)
            order = session.get(LiveOrder, claim)
            account = session.get(ExchangeAccount, OWNER_ID)
            if order is None or order.state != "claimed" or not order_in_current_cycle(session, order):
                return "claim_unavailable"
            committed = session.scalar(select(func.coalesce(func.sum(LivePosition.cost), 0)).where(
                LivePosition.user_id == OWNER_ID,
            ))
            if (not user or not user.active or user.role != "owner" or user.email != OWNER_EMAIL or not user.google_sub
                    or not state or not state.enabled or state.stopped or not self.fresh(book)
                    or unresolved_slot1_exposure(session, OWNER_ID)
                    or not (state.buying if order.side == "buy" else state.selling)
                    or self.credential(account) != key
                    or self.estimated_fee_rate() != fee_rate
                    or account.status != "verified" or (account.live_capital_ngn or 0) < MIN_CAPITAL
                    or (order.side == "buy" and (order.reserve > slot_budget(account.live_capital_ngn)
                                              or committed + order.reserve > account.live_capital_ngn))):
                order.state = "abandoned"
                return "abandoned"
            try:
                exchange_id = self.orders.submit(key, order)
                if session.scalar(select(LiveOrder.id).where(LiveOrder.exchange_id == exchange_id)):
                    raise UncertainOrder(category="duplicate_order_id", field="id")
                order.exchange_id = exchange_id
            except UncertainOrder as error:
                if error.category in {"unauthorized", "forbidden"}:
                    state.stopped = True
                    order.state = "abandoned"
                    self.record_error(session, order, "order_" + error.category)
                    return "order_rejected"
                order.state = "unknown"
                state.stopped = True
                self.record_error(session, order, "submission_uncertain", category=error.category, field=error.field)
                return "submission_uncertain"
            order.state = "submitted"
            return "submitted"

    def record_error(self, session, order, code, *, category=None, field=None):
        event = session.get(LiveReadinessEvent, (order.user_id, LIVE_ORDER_ERROR))
        if event is None:
            event = LiveReadinessEvent(user_id=order.user_id, event_key=LIVE_ORDER_ERROR)
            session.add(event)
        event.created_at, event.outcome = self.clock(), code
        event.rules = {"order_id": order.id, "category": category}
        if field is not None:
            event.rules["field"] = field

    def reconcile(self, session, state, order, key):
        now = self.clock()
        event_key = recovery_key(order)
        recovery = session.get(LiveReadinessEvent, (order.user_id, event_key))
        if recovery is None:
            legacy = session.get(LiveReadinessEvent, (order.user_id, LIVE_RECOVERY_EVENT))
            previous = (legacy.rules or {}) if legacy else {}
            recovery = LiveReadinessEvent(user_id=order.user_id, event_key=event_key, created_at=now,
                                          outcome="checking", rules=previous if previous.get("order_id") == order.id else {})
            session.add(recovery)
        progress = dict(recovery.rules or {})
        if progress.get("order_id") != order.id:
            progress = {"order_id": order.id}
        last_error = session.get(LiveReadinessEvent, (order.user_id, LIVE_ORDER_ERROR))

        def checkpoint(code, **data):
            recovery.created_at, recovery.outcome = now, code
            progress.update(data)
            recovery.rules = progress

        def defer(error, code):
            count = progress.get("attempts", 0) + 1
            delay = max(error.retry_after, min(2 ** min(count - 1, 5) * 60, 1800))
            checkpoint(code, attempts=count, retry_at=(now + timedelta(seconds=delay)).timestamp(),
                       error_category=error.category, error_field=error.field)
            self.record_error(session, order, code, category=error.category, field=error.field)
            return code

        if progress.get("retry_at", 0) > now.timestamp():
            return "recovery_backoff"
        if not key:
            return defer(UncertainOrder(category="credential_unavailable"), "reconciliation_blocked")
        if not order.exchange_id:
            cursor = progress.get("scan", 0)
            try:
                candidate = self.orders.find_candidate(key, order, cursor)
            except UncertainOrder as error:
                return defer(error, "reconciliation_blocked")
            # An order with similar details can belong to a different submitter.
            # Persist it as a lead and retain the entire reservation.
            checkpoint("identity_unverified", scan=(cursor + 1) % len(ORDER_SCAN_STATES),
                       candidate_id=candidate or progress.get("candidate_id"), attempts=0,
                       retry_at=(now + timedelta(minutes=1)).timestamp())
            return "reconciliation_blocked"
        try:
            fills = self.orders.terminal_fills(key, order)
            if fills is None or isinstance(fills, OpenOrder):
                executed = str(fills.executed_quantity) if fills is not None else None
                if fills is not None:
                    order.state = "submitted"
                age = now.timestamp() - datetime.fromisoformat(utc_string(order.created_at)).timestamp()
                if (isinstance(fills, OpenOrder) and fills.status != "pending_cancel"
                        and age >= self.settings.live_order_timeout_minutes * 60
                        and progress.get("cancel_attempts", 0) < 3):
                    # Every cancellation retry follows a fresh GET proving that
                    # this exact exchange order is still open.
                    checkpoint("cancellation_requested", cancel_attempts=progress.get("cancel_attempts", 0) + 1,
                               executed_quantity=executed)
                    try:
                        self.orders.cancel(key, order.exchange_id)
                    except UncertainOrder as error:
                        return defer(error, "cancellation_unconfirmed")
                    return "cancellation_requested"
                checkpoint("open_at_exchange", attempts=0, retry_at=0, executed_quantity=executed)
                return "open_at_exchange"
            if self.settle(session, order, fills):
                state.stopped = True
                checkpoint("reconciled_over_reserve", retry_at=0)
                self.record_error(session, order, "reconciled_over_reserve")
                return "reconciled_over_reserve"
        except UncertainOrder as error:
            order.state = "unknown"
            code = "fee_unverified" if error.category == "fee_unverified" else "reconciliation_blocked"
            if error.category in {"unauthorized", "forbidden"} or (order.side == "sell" and code == "fee_unverified"):
                state.stopped = True
            return defer(error, code)
        checkpoint("reconciled", attempts=0, retry_at=0, executed_quantity=str(sum(fill.quantity for fill in fills)))
        if last_error and last_error.rules and last_error.rules.get("order_id") == order.id:
            if state.enabled and not unresolved_slot1_exposure(session, order.user_id) and last_error.outcome in {"submission_uncertain", "fee_unverified", "reconciliation_blocked"}:
                state.stopped = False
            session.delete(last_error)
        state.samples = []
        return "reconciled"

    def settle(self, session, order, fills):
        executions = {fill.exchange_trade_id: (fill.quantity, fill.gross, fill.fee, fill.fee_currency)
                      for fill in session.scalars(select(LiveExecution).where(LiveExecution.order_id == order.id))}
        incoming = {fill.id: (fill.quantity, fill.gross, fill.fee, fill.fee_currency) for fill in fills}
        if len(incoming) != len(fills):
            raise UncertainOrder(category="duplicate_fill", field="trades.id")
        if order.state == "settled":
            if executions != incoming:
                raise UncertainOrder(category="settlement_conflict", field="trades")
            return order.side == "buy" and sum(fill.ngn_movement(order.side) for fill in fills) > order.reserve
        if executions or order.state not in PENDING or not order_in_current_cycle(session, order):
            raise UncertainOrder(category="settlement_conflict", field="trades")
        if incoming and session.scalar(
            select(LiveExecution.order_id).join(LiveOrder, LiveOrder.id == LiveExecution.order_id).where(
                LiveOrder.user_id == order.user_id, LiveOrder.side == order.side,
                LiveExecution.exchange_trade_id.in_(incoming),
            ).limit(1)
        ) is not None:
            raise UncertainOrder(category="duplicate_fill", field="trades.id")
        quantity = sum(fill.btc_movement(order.side) for fill in fills)
        ngn = sum(fill.ngn_movement(order.side) for fill in fills)
        position = session.get(LivePosition, (order.user_id, order.slot))
        if quantity:
            if order.side == "buy":
                if position is not None:
                    raise UncertainOrder(category="position_conflict", field="position")
                session.add(LivePosition(user_id=order.user_id, slot=order.slot,
                                         quantity=quantity, cost=ngn,
                                         net_target_percent=order.net_target_percent))
            elif position is None or quantity > position.quantity or ngn < 0:
                raise UncertainOrder(category="position_conflict", field="position")
            else:
                cost = position.cost if quantity == position.quantity else (
                    position.cost * quantity / position.quantity
                ).quantize(LEDGER_STEP, rounding=ROUND_CEILING)
                order.realized_profit = ngn - cost
                if quantity == position.quantity:
                    session.delete(position)
                else:
                    position.quantity -= quantity
                    position.cost -= cost
        for fill in fills:
            session.add(LiveExecution(order_id=order.id, exchange_trade_id=fill.id,
                                      quantity=fill.quantity, gross=fill.gross, fee=fill.fee, fee_currency=fill.fee_currency))
        order.state, order.settled_at = "settled", self.clock()
        # An already executed fill remains part of the ledger even if it violated
        # the proposed reserve. Pause the engine after accounting for it.
        return order.side == "buy" and ngn > order.reserve


def utc_string(value):
    return (value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)).isoformat()


def live_position_summary(position, estimated_fee, entry_price, opening_id=None, entry_fees=None):
    with localcontext() as context:
        context.prec = 64
        target = (minimum_net_proceeds(position.cost, position.net_target_percent)
                  / ((1 - estimated_fee) * position.quantity)).quantize(
            Decimal(".01"), rounding=ROUND_CEILING,
        ) if position.quantity > 0 else None
        custom = position.custom_sell_target_ngn
        return {
            "slot": position.slot, "quantity": str(position.quantity), "cost": format(position.cost, ".2f"),
            "opening_order_id": opening_id, "entry_fees": entry_fees,
            "average_entry_ngn": format(entry_price, ".2f") if entry_price is not None else None,
            "indicative_sell_target_ngn": str(target) if target is not None else None,
            "original_target_ngn": str(target) if target is not None else None,
            "custom_target_ngn": str(custom) if custom is not None else None,
            "effective_target_ngn": str(max(target, custom) if custom is not None else target)
                                    if target is not None else None,
        }


def opening_buy(user_id, slot):
    return select(LiveOrder).where(
        LiveOrder.user_id == user_id, current_cycle(user_id), LiveOrder.slot == slot, LiveOrder.side == "buy",
        LiveOrder.state == "settled",
        select(LiveExecution.order_id).where(LiveExecution.order_id == LiveOrder.id).exists(),
    )


def fill_totals(session, order_id):
    return session.execute(select(func.sum(LiveExecution.quantity), func.sum(LiveExecution.gross),
                                  func.sum(case((LiveExecution.fee_currency == "NGN", LiveExecution.fee), else_=0)),
                                  func.sum(case((LiveExecution.fee_currency == "BTC", LiveExecution.fee), else_=0))
                                  ).where(LiveExecution.order_id == order_id)).one()


def closed_trade(session, row):
    if row.side != "sell" or row.realized_profit is None:
        return None
    qty, gross, sell_fee, sell_btc_fee = fill_totals(session, row.id)
    if not qty:
        return None
    prior = session.scalar(opening_buy(row.user_id, row.slot).where(
        LiveOrder.created_at <= row.created_at,
    ).order_by(LiveOrder.created_at.desc()).limit(1))
    with localcontext() as context:
        context.prec = 64
        entry = fees = btc_fees = None
        if prior:
            buy_qty, buy_gross, buy_fee, buy_btc_fee = fill_totals(session, prior.id)
            if buy_qty and buy_qty > buy_btc_fee:
                entry = buy_gross / buy_qty
                share = (qty + sell_btc_fee) / (buy_qty - buy_btc_fee)
                fees = sell_fee + buy_fee * share
                btc_fees = sell_btc_fee + buy_btc_fee * share
        return {"id": row.id, "slot": row.slot, "quantity_btc": str(qty),
                "fees_btc": format(btc_fees, ".18f").rstrip("0").rstrip(".") if btc_fees else None,
                "entry_ngn": format(entry, ".2f") if entry is not None else None,
                "exit_ngn": format(gross / qty, ".2f"),
                "fees_ngn": format(fees, ".2f") if fees is not None else None,
                "exit_spread_ngn": format(row.observed_spread_ngn, ".2f") if row.observed_spread_ngn is not None else None,
                "profit_ngn": format(row.realized_profit, ".2f"), "closed_at": utc_string(row.settled_at)}


def live_router(auth, trader):
    router = APIRouter(prefix="/api/exchange/live")

    def change(user_id, enable, acknowledged_claim=None):
        try:
            with Session(trader.engine) as session, session.begin():
                locked_user(session, user_id)
                state = session.get(LiveAccount, user_id)
                if state is None:
                    state = LiveAccount(user_id=user_id)
                    session.add(state)
                if enable:
                    account = session.get(ExchangeAccount, user_id)
                    incident_status = slot1_activation_status(session, user_id)
                    blockers = trader.activation_blockers(session, user_id, account, incident_status)
                    if blockers:
                        raise HTTPException(409, " ".join(blockers))
                    if incident_status == "acknowledgement_required":
                        if acknowledged_claim != INCIDENT_CLAIM_ID:
                            raise HTTPException(409, "Acknowledge the prior Slot 1 exchange uncertainty to activate.")
                        session.add(LiveReadinessEvent(
                            user_id=user_id, event_key=ACTIVATION_OVERRIDE_EVENT, created_at=trader.clock(),
                            outcome="owner_authorized", rules={
                                "claim_id": INCIDENT_CLAIM_ID, "exchange_outcome": "not_independently_established",
                            },
                        ))
                    elif acknowledged_claim and incident_status != "authorized":
                        raise HTTPException(409, "The Slot 1 acknowledgement is unavailable.")
                    event = session.get(LiveReadinessEvent, (user_id, LIVE_ORDER_ERROR))
                    if event:
                        session.delete(event)
                state.enabled = enable
                state.stopped = not enable
                state.samples = []
                return {"enabled": enable, "stopped": not enable}
        except SQLAlchemyError:
            raise HTTPException(503, "Live control unavailable") from None

    @router.post("/fresh-start")
    async def fresh_start(request: Request):
        user_id = await run_in_threadpool(auth.require, request, csrf=True)
        if user_id != OWNER_ID:
            raise HTTPException(403, "Owner access required.")
        await fields(request, confirm="retire-live-cycle")

        def reset():
            try:
                with Session(trader.engine) as session, session.begin(), localcontext() as context:
                    context.prec = 64
                    locked_user(session, user_id)
                    previous = session.get(LiveReadinessEvent, (user_id, LIVE_CYCLE_RESET))
                    if previous:
                        return {"reset": "already_applied"}
                    state = session.get(LiveAccount, user_id)
                    if not state or not state.stopped:
                        raise HTTPException(409, "Stop live trading before retiring the old cycle.")
                    account = session.get(ExchangeAccount, user_id)
                    key = trader.credential(account)
                    if not key or account.status != "verified":
                        raise HTTPException(409, "The verified Quidax connection is unavailable.")
                    balances = fetch_balances(key)
                    if any(Decimal(balances[f"{asset}_locked"]) for asset in ("btc", "ngn")):
                        raise HTTPException(409, "Quidax reports locked funds. The cycle was left intact.")
                    positions = session.scalars(select(LivePosition).where(LivePosition.user_id == user_id)).all()
                    audit = [{field: str(value) if isinstance(value, Decimal) else value
                              for field in ("slot", "quantity", "cost", "net_target_percent", "custom_sell_target_ngn")
                              for value in (getattr(position, field),)} for position in positions]
                    for position in positions:
                        session.delete(position)
                    now = trader.clock()
                    latest_order = session.scalar(select(func.max(LiveOrder.created_at)).where(LiveOrder.user_id == user_id))
                    if latest_order and utc_string(latest_order) >= utc_string(now):
                        raise HTTPException(409, "The live ledger clock has not advanced beyond its newest order.")
                    events = {}
                    for event_key in (LIVE_ORDER_ERROR, LIVE_RECOVERY_EVENT, LIVE_SCHEDULE_EVENT, LIVE_MARKET_SYNC):
                        event = session.get(LiveReadinessEvent, (user_id, event_key))
                        if event:
                            events[event_key] = {"at": utc_string(event.created_at), "outcome": event.outcome, "rules": event.rules}
                            session.delete(event)
                    account.balances, account.synced_at = balances, now
                    state.enabled, state.stopped, state.samples = False, True, []
                    session.add(LiveReadinessEvent(
                        user_id=user_id, event_key=LIVE_CYCLE_RESET, created_at=now,
                        outcome="retired", rules={"positions": audit, "events": events, "external_btc": balances["btc_available"],
                                                  "exchange_outcome": "not_independently_established"},
                    ))
                    return {"reset": "applied", "enabled": False}
            except (SQLAlchemyError, WalletError):
                raise HTTPException(503, "Fresh start could not verify the ledger and Quidax balances.") from None

        return await run_in_threadpool(reset)

    @router.get("")
    def status(request: Request):
        user_id = auth.require(request)
        try:
            with Session(trader.engine) as session:
                state = session.get(LiveAccount, user_id)
                positions = session.scalars(select(LivePosition).where(LivePosition.user_id == user_id)
                                            .order_by(LivePosition.slot)).all()
                recent = session.scalars(select(LiveOrder).where(LiveOrder.user_id == user_id, current_cycle(user_id))
                                         .order_by(LiveOrder.created_at.desc()).limit(20)).all()
                account = session.get(ExchangeAccount, user_id)
                capital = account.live_capital_ngn if account and account.live_capital_ngn is not None else Decimal(0)
                incident_status = slot1_activation_status(session, user_id)
                blockers = trader.activation_blockers(session, user_id, account, incident_status)
                event = session.get(LiveReadinessEvent, (user_id, LIVE_ORDER_ERROR))
                recovery = None
                closed_incident = session.get(LiveReadinessEvent, (user_id, ADMIN_EVENT))
                if closed_incident and event and (event.rules or {}).get("order_id") == INCIDENT_CLAIM_ID:
                    event = None
                sync = session.get(LiveReadinessEvent, (user_id, LIVE_MARKET_SYNC))
                pending = session.scalar(pending_orders(user_id).limit(1))
                if pending:
                    recovery = (session.get(LiveReadinessEvent, (user_id, recovery_key(pending)))
                                or session.get(LiveReadinessEvent, (user_id, LIVE_RECOVERY_EVENT)))
                reserved = session.scalar(select(func.coalesce(func.sum(LiveOrder.reserve), 0)).where(
                    LiveOrder.user_id == user_id, current_cycle(user_id), LiveOrder.state.in_(PENDING),
                ))
                quantity, committed = session.execute(
                    select(func.coalesce(func.sum(LivePosition.quantity), 0),
                           func.coalesce(func.sum(LivePosition.cost), 0)).where(LivePosition.user_id == user_id)
                ).one()
                realized = session.scalar(select(func.coalesce(func.sum(LiveOrder.realized_profit), 0)).where(
                    LiveOrder.user_id == user_id, current_cycle(user_id), LiveOrder.state == "settled", LiveOrder.side == "sell",
                ))
                schedule = session.get(LiveReadinessEvent, (user_id, LIVE_SCHEDULE_EVENT))
                estimated_fee = trader.estimated_fee_rate()
                entries = {}
                with localcontext() as context:
                    context.prec = 64
                    for position in positions:
                        opening = session.scalar(opening_buy(user_id, position.slot)
                                                 .order_by(LiveOrder.created_at.desc()).limit(1))
                        if opening:
                            filled, gross, fee_ngn, fee_btc = fill_totals(session, opening.id)
                            if filled:
                                entries[position.slot] = (gross / filled, opening.id, {
                                    unit: format(fee, "f").rstrip("0").rstrip(".") if fee.as_tuple().exponent < 0 else format(fee, "f")
                                    for unit, fee in (("NGN", fee_ngn), ("BTC", fee_btc)) if fee
                                })
                strategy = session.get(TradingSettings, user_id)
                last_price = (schedule.rules or {}).get("quote") if schedule else None
                if last_price:
                    last_price = {**last_price, "status": "fresh", "stale_after_seconds": trader.settings.max_quote_age_seconds}
                trades = [trade for row in recent if (trade := closed_trade(session, row))]
                cash = account.balances.get("ngn_available") if account and account.balances else None
                if (account and sync and sync.rules and (not account.synced_at
                        or utc_string(sync.created_at) >= utc_string(account.synced_at))):
                    cash = sync.rules.get("ngn_available", cash)
                cycle_reset = session.get(LiveReadinessEvent, (user_id, LIVE_CYCLE_RESET))
                return {
                    "mode": "disabled" if not state or not state.enabled else
                            "recovering" if pending else "stopped" if state.stopped else
                            "degraded" if not trader.credential(account) or account.status != "verified" or (
                                schedule and schedule.outcome in {"database_unavailable", "evaluation_failed",
                                                                  "exchange_unavailable", "unsuitable_quote", "paper_failed"}
                            ) else "active",
                    "reserved_capital_ngn": str(reserved),
                    "available_capital_ngn": str(max(Decimal(0), min(capital - committed - reserved,
                            Decimal(cash) - reserved if cash is not None and account and account.status == "verified"
                            else Decimal(0)))) if cycle_reset else str(max(Decimal(0), capital - committed - reserved)),
                    "last_quidax_sync_at": utc_string(sync.created_at) if sync else None,
                    "recovery": {
                        "outcome": recovery.outcome,
                        "candidate_id": recovery.rules.get("candidate_id"),
                        "executed_quantity": recovery.rules.get("executed_quantity"),
                        "order_id": recovery.rules.get("order_id"),
                    } if recovery and pending and recovery.rules else None,
                    "activation_blockers": blockers,
                    "activation_acknowledgement_claim_id": INCIDENT_CLAIM_ID
                    if incident_status == "acknowledgement_required" else None,
                    "estimated_fee_percent": format((trader.estimated_fee_rate() * 100).normalize(), "f"),
                    "last_order_error": event.outcome if event else None,
                    "last_order_error_category": (event.rules or {}).get("category") if event else None,
                    "last_order_error_field": (event.rules or {}).get("field") if event else None,
                    "authorized_capital_ngn": str(capital),
                    "slot_budget_ngn": str(slot_budget(capital)),
                    "enabled": bool(state and state.enabled), "stopped": not state or state.stopped or not state.enabled,
                    "position_limit": POSITION_LIMIT,
                    "btc_held": format(quantity, "f"),
                    "committed_capital_ngn": format(committed, ".2f"),
                    "realized_profit_ngn": format(realized, ".2f"),
                    "last_schedule_check": {
                        "scheduled_at": datetime.fromtimestamp(schedule.rules["slot"], UTC).isoformat(),
                        "checked_at": utc_string(schedule.created_at),
                        "paper_result": schedule.rules["paper_result"],
                        "last_success_at": schedule.rules.get("last_success"),
                        "live_result": schedule.outcome,
                    } if schedule else None,
                    "last_live_schedule_slot": datetime.fromtimestamp(state.last_slot, UTC).isoformat()
                                               if state and state.last_slot else None,
                    "positions": [live_position_summary(row, estimated_fee, *entries.get(row.slot, (None, None, None))) for row in positions],
                    "trades": trades,
                    "quote": last_price,
                    "controls": {"buying": bool(state and state.buying), "selling": bool(state and state.selling)},
                    "strategy": {"pullback_percent": str(strategy.pullback_percent.normalize()),
                                 "recovery_percent": str(strategy.recovery_percent.normalize()),
                                 "net_target_percent": str(strategy.net_target_percent.normalize())} if strategy else None,
                    "lookback_minutes": trader.settings.lookback_minutes,
                    "cash_ngn": str(cash) if account and account.status == "verified" and cash is not None else None,
                    "orders": [{"id": row.id, "exchange_id": row.exchange_id, "slot": row.slot,
                                "side": row.side, "state": row.state, "quantity": str(row.quantity),
                                "execution_verified": bool(row.state in PENDING and recovery and recovery.rules
                                                           and recovery.rules.get("order_id") == row.id
                                                           and recovery.rules.get("error_category") == "fee_unverified"),
                                "limit_price": str(row.limit_price),
                                "created_at": row.created_at.isoformat(),
                                "settled_at": row.settled_at.isoformat() if row.settled_at else None,
                                "warning": ("Exchange order ID missing. Confirm the exact order in Quidax."
                                            if row.state in PENDING and not row.exchange_id else
                                            "Exchange settlement or fee evidence remains unverified."
                                            if row.state == "unknown" else None),
                                "realized_profit": str(row.realized_profit) if row.realized_profit is not None else None}
                               for row in recent],
                }
        except SQLAlchemyError:
            raise HTTPException(503, "Live status unavailable") from None

    @router.post("/controls")
    async def controls(request: Request):
        user_id = await run_in_threadpool(auth.require, request, csrf=True)
        side, value = await fields(request, side="buying|selling", enabled="true|false")

        def save():
            with Session(trader.engine) as session, session.begin():
                locked_user(session, user_id)
                state = session.get(LiveAccount, user_id)
                if not state:
                    raise HTTPException(409, "Activate live trading before changing its controls.")
                setattr(state, side, value == "true")
                return {"buying": state.buying, "selling": state.selling}

        return await run_in_threadpool(save)

    def set_target(user_id, slot, opening_id, value):
        with Session(trader.engine) as session, session.begin():
            locked_user(session, user_id)
            position = session.get(LivePosition, (user_id, slot))
            opening = session.scalar(opening_buy(user_id, slot).order_by(LiveOrder.created_at.desc()).limit(1))
            if not position or not opening or opening.id != opening_id:
                raise HTTPException(409, "This live position has changed. Refresh to update its target.")
            if session.scalar(pending_orders(user_id).where(LiveOrder.slot == slot).limit(1)):
                raise HTTPException(409, "This position has an outstanding live order.")
            position.custom_sell_target_ngn = value
            return live_position_summary(position, trader.estimated_fee_rate(), None, opening.id)

    @router.put("/positions/{slot}/sell-target")
    async def update_target(slot: int, request: Request):
        user_id = await run_in_threadpool(auth.require, request, csrf=True)
        target, = await fields(request, target_ngn=r"[0-9]{1,12}(?:\.[0-9]{1,2})?")
        value = Decimal(target)
        if value <= 0:
            raise HTTPException(422, "Sell target must be positive.")
        return await run_in_threadpool(set_target, user_id, slot, request.query_params.get("opening_id"), value)

    @router.delete("/positions/{slot}/sell-target")
    def reset_target(slot: int, request: Request):
        return set_target(auth.require(request, csrf=True), slot, request.query_params.get("opening_id"), None)

    @router.post("/activate")
    async def activate(request: Request):
        user_id = await run_in_threadpool(auth.require, request, csrf=True)
        _, acknowledged_claim = await fields(
            request, optional=("acknowledged_claim",), confirmation="ENABLE REAL MONEY TRADING",
            acknowledged_claim=INCIDENT_CLAIM_ID,
        )
        return await run_in_threadpool(change, user_id, True, acknowledged_claim)

    def recover(user_id, claim_id, exchange_id):
        try:
            with Session(trader.engine) as session, session.begin(), localcontext() as context:
                context.prec = 64
                locked_user(session, user_id)
                state = session.get(LiveAccount, user_id)
                order = session.get(LiveOrder, claim_id)
                if (not state or state.enabled and not state.stopped or not order
                        or order.user_id != user_id or not order_in_current_cycle(session, order) or order.state not in PENDING or order.exchange_id):
                    raise HTTPException(409, "Stop live trading and select an unresolved submission without an exchange ID.")
                if session.scalar(select(LiveOrder.id).where(LiveOrder.exchange_id == exchange_id)):
                    raise HTTPException(409, "This Quidax order is already linked to a live claim.")
                key = trader.credential(session.get(ExchangeAccount, user_id))
                if not key:
                    raise HTTPException(409, "The original Quidax credential is unavailable.")
                order.exchange_id = exchange_id
                try:
                    fills = trader.orders.terminal_fills(key, order, recovery_at=trader.clock())
                    if fills is None or isinstance(fills, OpenOrder):
                        raise HTTPException(409, "The Quidax order is still open. Wait for a terminal status.")
                    exceeded = trader.settle(session, order, fills)
                    event = session.get(LiveReadinessEvent, (user_id, LIVE_ORDER_ERROR))
                    if exceeded:
                        trader.record_error(session, order, "reconciled_over_reserve")
                    elif event and event.rules and event.rules.get("order_id") == order.id:
                        session.delete(event)
                except UncertainOrder as error:
                    raise HTTPException(409, ORDER_READ_ERRORS.get(
                        error.category, "The Quidax order does not match the claim or settlement is unverified."
                    )) from None
                state.stopped = exceeded or not state.enabled
                return {"reconciled": True}
        except SQLAlchemyError:
            raise HTTPException(503, "Live reconciliation unavailable") from None

    @router.post("/incidents/" + INCIDENT_CLAIM_ID + "/inspect")
    def inspect_slot1(request: Request):
        user_id = auth.require(request, csrf=True)
        try:
            with Session(trader.engine) as session:
                if trader.engine.dialect.name == "postgresql":
                    session.execute(text("SET TRANSACTION READ ONLY"))
                _, already = load_claim(session, INCIDENT_CLAIM_ID)
                if already:
                    return {"claim_id": INCIDENT_CLAIM_ID, "status": "already_resolved"}
                account = session.get(ExchangeAccount, user_id)
                key = trader.credential(account) if account and account.status == "verified" else None
            if not key:
                raise HTTPException(409, "The saved verified Quidax connection is unavailable.")
            if request.query_params.get("diagnostic") == "1":
                return {"claim_id": INCIDENT_CLAIM_ID, "status": "unresolved",
                        "diagnostic": diagnose_exchange_history(key)}
            review = review_exchange(key)
        except IncidentBlocked as error:
            raise HTTPException(409, str(error)) from None
        except WalletError:
            raise HTTPException(502, "Quidax wallet evidence could not be verified.") from None
        except SQLAlchemyError:
            raise HTTPException(503, "Incident lookup unavailable.") from None
        return {
            "claim_id": INCIDENT_CLAIM_ID, "status": "unresolved",
            "possible_orders": review["possible_orders"], "possible_fills": review["possible_fills"],
            "wallets_stable": review["wallets_stable"], "wallets_unlocked": review["wallets_unlocked"],
        }

    @router.post("/incidents/" + DIAGNOSTIC_CLAIM_ID + "/order-detail", include_in_schema=False)
    def inspect_quidax_order_detail(request: Request):
        return inspect_recorded_order(
            trader, auth.require(request, csrf=True), fee_evidence=request.query_params.get("fee_evidence") == "1",
        )

    @router.post("/recover")
    async def recover_order(request: Request):
        user_id = await run_in_threadpool(auth.require, request, csrf=True)
        _, claim, exchange_id = await fields(
            request, confirmation="I VERIFIED THIS EXACT ORDER IN QUIDAX",
            claim_id=r"[0-9a-f-]{36}", exchange_id=r"[a-zA-Z0-9_-]{1,128}",
        )
        return await run_in_threadpool(recover, user_id, claim, exchange_id)

    @router.post("/stop")
    def stop(request: Request):
        return change(auth.require(request, csrf=True), False)

    return router
