"""Scheduled live execution with durable intent claims and fail-closed recovery."""
from decimal import Decimal, ROUND_CEILING, ROUND_DOWN, localcontext
from hashlib import sha256
from hmac import compare_digest
from uuid import uuid4

from cryptography.exceptions import InvalidTag
from fastapi import APIRouter, HTTPException, Request
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from .config import POSITION_LIMIT, SCHEDULE_SECONDS
from .exchange import MarketDataError
from .exchange_accounts import credential_cipher, field, fields, slot_budget, unseal
from .live_models import LiveAccount, LiveExecution, LiveOrder, LivePosition, LivePreflight
from .live_rules import MIN_CAPITAL, fetch_trading_rules
from .models import ExchangeAccount, OWNER_EMAIL, OWNER_ID, TradingSettings, User
from .paper import recovery_signal
from .quidax_orders import QuidaxOrders, UncertainOrder
from .quidax_wallet import WalletError, fetch_balances

PENDING = ("claimed", "submitted", "unknown")
ORDER_READ_ERRORS = {
    "unauthorized": "Quidax rejected the saved credential for order reads (401).",
    "forbidden": "Quidax denied order reads (403). Check the key scope and IP policy.",
    "rate_limited": "Quidax rate-limited the order check. Try again later.",
    "not_found": "Quidax did not find the order for this account.",
    "fee_unverified": "Quidax did not provide a verifiable NGN fee for every fill.",
}
LEDGER_STEP = Decimal("0.000000000000000001")


def pending_orders(user_id):
    return select(LiveOrder).where(LiveOrder.user_id == user_id, LiveOrder.state.in_(PENDING))


def locked_user(session, user_id):
    return session.scalar(select(User).where(User.id == user_id).with_for_update())


def reserve_fee(notional, fee_rate, quote_step):
    return (notional * fee_rate).quantize(quote_step, rounding=ROUND_CEILING)


def plan_order(positions, rules, book, balances, capital, fee_rate, settings, signal):
    btc_step = Decimal(1).scaleb(-rules.base_precision)
    quote_step = Decimal(1).scaleb(-rules.quote_precision)
    price_step = Decimal(1).scaleb(-rules.price_precision)
    bid, bid_quantity = book.bids[0]
    ask, ask_quantity = book.asks[0]
    if bid != bid.quantize(price_step) or ask != ask.quantize(price_step):
        return None
    available_btc = Decimal(balances["btc_available"])
    for position in positions:
        quantity = position.quantity.quantize(btc_step, rounding=ROUND_DOWN)
        if quantity != position.quantity or not 0 < quantity <= min(available_btc, bid_quantity):
            continue
        gross = bid * quantity
        required = position.cost * (1 + position.net_target_percent / 100)
        if gross >= rules.minimum_order_ngn and gross - reserve_fee(gross, fee_rate, quote_step) >= required:
            return position.slot, "sell", quantity, bid, Decimal(0), position.net_target_percent

    if not signal or len(positions) >= POSITION_LIMIT or book.spread / book.midpoint + 2 * fee_rate > Decimal("0.015"):
        return None
    budget = min(slot_budget(capital), capital - sum(position.cost for position in positions),
                 Decimal(balances["ngn_available"]))
    if budget <= quote_step:
        return None
    quantity = min((budget - quote_step) / (ask * (1 + fee_rate)), ask_quantity).quantize(
        btc_step, rounding=ROUND_DOWN,
    )
    gross = ask * quantity
    reserve = gross + reserve_fee(gross, fee_rate, quote_step)
    if quantity <= 0 or gross < rules.minimum_order_ngn or reserve > budget:
        return None
    occupied = {position.slot for position in positions}
    slot = next(slot for slot in range(1, POSITION_LIMIT + 1) if slot not in occupied)
    return slot, "buy", quantity, ask, reserve, settings.net_target_percent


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

    def current_preflight(self, session, user_id, account):
        record = session.get(LivePreflight, user_id)
        if record and account and account.credential and compare_digest(
            record.credential_digest, sha256(account.credential).hexdigest()
        ):
            return record
        return None

    def verified_fee(self, record):
        if (record and record.permission_attested_at and record.fee_verified_at
                and record.buy_evidence_id and record.sell_evidence_id and record.fee_percent is not None):
            return record.fee_percent / 100
        return None

    def activation_blockers(self, session, user_id, account, record):
        blockers = []
        if not account or account.status != "verified" or not self.credential(account):
            blockers.append("Verify the Quidax connection and check that the saved key can be decrypted.")
        if account is None or (account.live_capital_ngn or 0) < MIN_CAPITAL:
            blockers.append("Save at least ₦20,000 in authorized live capital.")
        if not record or not record.permission_attested_at:
            blockers.append("Attest that the saved key has BTC/NGN order-write permission confirmed outside this app.")
        if not record or not record.fee_verified_at or record.fee_percent is None:
            blockers.append("Save a confirmed maximum NGN spot fee and verify actual NGN fills from a buy and a sell.")
        if session.get(TradingSettings, user_id) is None:
            blockers.append("The owner's trading strategy settings are unavailable.")
        if session.scalar(pending_orders(user_id).limit(1)):
            blockers.append("Resolve the outstanding live order before activating.")
        return blockers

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
            order = session.scalar(pending_orders(OWNER_ID).order_by(LiveOrder.created_at).limit(1))
            account = session.get(ExchangeAccount, OWNER_ID)
            if order:
                return self.reconcile(session, state, order, self.credential(account))
            if not state.enabled or state.stopped:
                return "disabled"
            if schedule_slot <= state.last_slot:
                return "duplicate"
            if schedule_slot - state.last_slot != SCHEDULE_SECONDS:
                state.samples = []
            state.last_slot = schedule_slot
            key = self.credential(account)
            fee_rate = self.verified_fee(self.current_preflight(session, OWNER_ID, account))
            if fee_rate is None or account.status != "verified" or (account.live_capital_ngn or 0) < MIN_CAPITAL:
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
            signal = len(state.samples) >= 3 and recovery_signal(
                [Decimal(sample[1]) for sample in state.samples],
                strategy.pullback_percent / 100, strategy.recovery_percent / 100,
            )
            positions = list(session.scalars(select(LivePosition).where(
                LivePosition.user_id == OWNER_ID,
            ).order_by(LivePosition.slot)))
            if not signal and not positions:
                return "no_signal"
            try:
                rules = fetch_trading_rules()
                balances = fetch_balances(key)
            except (MarketDataError, WalletError):
                return "exchange_unavailable"
            if not self.fresh(book):
                return "unsuitable_quote"
            plan = plan_order(positions, rules, book, balances, account.live_capital_ngn, fee_rate, strategy, signal)
            if not plan:
                return "no_order"
            slot, side, quantity, price, reserve, target = plan
            claim = str(uuid4())
            session.add(LiveOrder(id=claim, user_id=OWNER_ID, schedule_slot=schedule_slot, slot=slot,
                                  side=side, state="claimed", quantity=quantity, limit_price=price,
                                  reserve=reserve, net_target_percent=target, fee_rate=fee_rate, created_at=self.clock()))
            if side == "buy":
                state.samples = [current]

        # The claim is committed before any request. Only this call can submit it.
        # A crash before obtaining the exchange ID leaves a blocked claim.
        with Session(self.engine) as session, session.begin():
            user = locked_user(session, OWNER_ID)
            state = session.get(LiveAccount, OWNER_ID)
            order = session.get(LiveOrder, claim)
            account = session.get(ExchangeAccount, OWNER_ID)
            if order is None or order.state != "claimed":
                return "claim_unavailable"
            committed = session.scalar(select(func.coalesce(func.sum(LivePosition.cost), 0)).where(
                LivePosition.user_id == OWNER_ID,
            ))
            if (not user or not user.active or user.role != "owner" or user.email != OWNER_EMAIL or not user.google_sub
                    or not state or not state.enabled or state.stopped or not self.fresh(book)
                    or self.credential(account) != key
                    or self.verified_fee(self.current_preflight(session, OWNER_ID, account)) != fee_rate
                    or account.status != "verified" or (account.live_capital_ngn or 0) < MIN_CAPITAL
                    or (order.side == "buy" and (order.reserve > slot_budget(account.live_capital_ngn)
                                              or committed + order.reserve > account.live_capital_ngn))):
                order.state = "abandoned"
                return "abandoned"
            try:
                order.exchange_id = self.orders.submit(key, order)
            except UncertainOrder:
                order.state = "unknown"
                state.stopped = True
                return "submission_uncertain"
            order.state = "submitted"
            return "submitted"

    def reconcile(self, session, state, order, key):
        if not order.exchange_id or not key:
            return "reconciliation_blocked"
        try:
            fills = self.orders.terminal_fills(key, order)
            if fills is None:
                return "open_at_exchange"
            if self.settle(session, order, fills):
                state.stopped = True
                return "reconciled_over_reserve"
        except UncertainOrder as error:
            state.stopped = True
            order.state = "unknown"
            return "fee_unverified" if error.category == "fee_unverified" else "reconciliation_blocked"
        return "reconciled"

    def settle(self, session, order, fills):
        quantity = sum(fill.quantity for fill in fills)
        gross = sum(fill.gross for fill in fills)
        fee = sum(fill.fee for fill in fills)
        position = session.get(LivePosition, (order.user_id, order.slot))
        if quantity:
            if order.side == "buy":
                if position is not None:
                    raise UncertainOrder("Buy position conflict")
                session.add(LivePosition(user_id=order.user_id, slot=order.slot,
                                         quantity=quantity, cost=gross + fee,
                                         net_target_percent=order.net_target_percent))
            elif position is None or quantity > position.quantity or fee > gross:
                raise UncertainOrder("Sell fills conflict with position")
            else:
                cost = position.cost if quantity == position.quantity else (
                    position.cost * quantity / position.quantity
                ).quantize(LEDGER_STEP, rounding=ROUND_CEILING)
                order.realized_profit = gross - fee - cost
                if quantity == position.quantity:
                    session.delete(position)
                else:
                    position.quantity -= quantity
                    position.cost -= cost
        for fill in fills:
            session.add(LiveExecution(order_id=order.id, exchange_trade_id=fill.id,
                                      quantity=fill.quantity, gross=fill.gross, fee=fill.fee))
        order.state, order.settled_at = "settled", self.clock()
        # An already executed fill remains part of the ledger even if it violated
        # the proposed reserve. Pause the engine after accounting for it.
        return order.side == "buy" and gross + fee > order.reserve


def live_router(auth, trader):
    router = APIRouter(prefix="/api/exchange/live")

    def change(user_id, enable):
        try:
            with Session(trader.engine) as session, session.begin():
                locked_user(session, user_id)
                state = session.get(LiveAccount, user_id)
                if state is None:
                    state = LiveAccount(user_id=user_id)
                    session.add(state)
                if enable:
                    account = session.get(ExchangeAccount, user_id)
                    record = trader.current_preflight(session, user_id, account)
                    blockers = trader.activation_blockers(session, user_id, account, record)
                    key = trader.credential(account)
                    if blockers or trader.verified_fee(record) is None:
                        raise HTTPException(409, " ".join(blockers) or "The saved key and fee ceiling are not verified.")
                    try:
                        trader.orders.verify_order_read(key)
                    except UncertainOrder as error:
                        raise HTTPException(409, ORDER_READ_ERRORS.get(
                            error.category, "Quidax order read failed or returned an unsupported response."
                        )) from None
                state.enabled = enable
                state.stopped = not enable
                state.samples = []
                return {"enabled": enable, "stopped": not enable}
        except SQLAlchemyError:
            raise HTTPException(503, "Live control unavailable") from None

    @router.get("")
    def status(request: Request):
        user_id = auth.require(request)
        try:
            with Session(trader.engine) as session:
                state = session.get(LiveAccount, user_id)
                positions = session.scalars(select(LivePosition).where(LivePosition.user_id == user_id)
                                            .order_by(LivePosition.slot)).all()
                recent = session.scalars(select(LiveOrder).where(LiveOrder.user_id == user_id)
                                         .order_by(LiveOrder.created_at.desc()).limit(20)).all()
                account = session.get(ExchangeAccount, user_id)
                capital = account.live_capital_ngn if account and account.live_capital_ngn is not None else Decimal(0)
                record = trader.current_preflight(session, user_id, account)
                blockers = trader.activation_blockers(session, user_id, account, record)
                return {
                    "mode": ("disabled" if state is None else "stopped") if not state or not state.enabled or state.stopped
                            else ("stopped" if trader.verified_fee(record) is None or not trader.credential(account) or account.status != "verified" else "active"),
                    "activation_blockers": blockers,
                    "permission_attested": bool(record and record.permission_attested_at),
                    "verified_max_fee_percent": (str(record.fee_percent.normalize())
                                                 if record and record.fee_verified_at and record.fee_percent is not None else None),
                    "authorized_capital_ngn": str(capital),
                    "slot_budget_ngn": str(slot_budget(capital)),
                    "enabled": bool(state and state.enabled), "stopped": not state or state.stopped or not state.enabled,
                    "positions": [{"slot": row.slot, "quantity": str(row.quantity), "cost": str(row.cost)}
                                  for row in positions],
                    "orders": [{"id": row.id, "exchange_id": row.exchange_id, "slot": row.slot,
                                "side": row.side, "state": row.state, "quantity": str(row.quantity),
                                "limit_price": str(row.limit_price),
                                "warning": ("Exchange order ID missing. Confirm the exact order in Quidax."
                                            if row.state in PENDING and not row.exchange_id else
                                            "Exchange settlement or fee evidence remains unverified."
                                            if row.state == "unknown" else None),
                                "realized_profit": str(row.realized_profit) if row.realized_profit is not None else None}
                               for row in recent],
                }
        except SQLAlchemyError:
            raise HTTPException(503, "Live status unavailable") from None

    def save_preflight(user_id, fee=None, buy_id=None, sell_id=None):
        try:
            with Session(trader.engine) as session, session.begin(), localcontext() as context:
                context.prec = 64
                locked_user(session, user_id)
                live = session.get(LiveAccount, user_id)
                if live and live.enabled and not live.stopped:
                    raise HTTPException(409, "Stop live trading before changing preflight settings.")
                account = session.get(ExchangeAccount, user_id)
                key = trader.credential(account)
                if not key or account.status != "verified":
                    raise HTTPException(409, "Verify the Quidax connection before running preflight.")
                record = session.get(LivePreflight, user_id)
                digest = sha256(account.credential).hexdigest()
                if record is None:
                    record = LivePreflight(user_id=user_id, credential_digest=digest)
                    session.add(record)
                elif not compare_digest(record.credential_digest, digest):
                    record.credential_digest = digest
                    record.permission_attested_at = record.fee_verified_at = record.fee_percent = None
                    record.buy_evidence_id = record.sell_evidence_id = None
                if fee is None:
                    record.permission_attested_at = trader.clock()
                    return {"permission": "owner_attested"}
                if buy_id == sell_id:
                    raise HTTPException(422, "Provide separate filled Quidax buy and sell order IDs.")
                try:
                    rules = fetch_trading_rules()
                except MarketDataError:
                    raise HTTPException(503, "Could not verify Quidax quote precision for fee accounting.") from None
                quote_step = Decimal(1).scaleb(-rules.quote_precision)
                for order_id, side in ((buy_id, "buy"), (sell_id, "sell")):
                    try:
                        fills = trader.orders.historic_fills(key, order_id, side)
                    except UncertainOrder as error:
                        raise HTTPException(409, f"{side.title()} evidence: " + ORDER_READ_ERRORS.get(
                            error.category, "A filled terminal BTC/NGN limit order with NGN fees is required."
                        )) from None
                    gross = sum(fill.gross for fill in fills)
                    if sum(fill.fee for fill in fills) > reserve_fee(gross, fee / 100, quote_step):
                        raise HTTPException(422, f"{side.title()} fees exceed the configured maximum, including quote rounding.")
                record.fee_percent = fee
                record.fee_verified_at = trader.clock()
                record.buy_evidence_id, record.sell_evidence_id = buy_id, sell_id
                return {"fee_evidence": "verified"}
        except SQLAlchemyError:
            raise HTTPException(503, "Live preflight unavailable") from None

    @router.post("/preflight/permission")
    async def attest_permission(request: Request):
        user_id = await run_in_threadpool(auth.require, request, csrf=True)
        await field(request, "confirmation", "I CONFIRMED BTC/NGN ORDER PERMISSION")
        return await run_in_threadpool(save_preflight, user_id)

    @router.put("/preflight/fees")
    async def verify_fees(request: Request):
        user_id = await run_in_threadpool(auth.require, request, csrf=True)
        _, amount, buy_id, sell_id = await fields(
            request, confirmation="I CONFIRMED THE MAXIMUM NGN SPOT FEE",
            fee_percent=r"[0-9]{1,2}(?:\.[0-9]{1,6})?",
            buy_order_id=r"[a-zA-Z0-9_-]{1,128}", sell_order_id=r"[a-zA-Z0-9_-]{1,128}",
        )
        return await run_in_threadpool(save_preflight, user_id, Decimal(amount), buy_id, sell_id)

    @router.post("/activate")
    async def activate(request: Request):
        user_id = await run_in_threadpool(auth.require, request, csrf=True)
        await field(request, "confirmation", "ENABLE REAL MONEY TRADING")
        return await run_in_threadpool(change, user_id, True)

    def recover(user_id, claim_id, exchange_id):
        try:
            with Session(trader.engine) as session, session.begin(), localcontext() as context:
                context.prec = 64
                locked_user(session, user_id)
                state = session.get(LiveAccount, user_id)
                order = session.get(LiveOrder, claim_id)
                if (not state or state.enabled and not state.stopped or not order
                        or order.user_id != user_id or order.state not in PENDING or order.exchange_id):
                    raise HTTPException(409, "Stop live trading and select an unresolved submission without an exchange ID.")
                if session.scalar(select(LiveOrder.id).where(LiveOrder.exchange_id == exchange_id)):
                    raise HTTPException(409, "This Quidax order is already linked to a live claim.")
                key = trader.credential(session.get(ExchangeAccount, user_id))
                if not key:
                    raise HTTPException(409, "The original Quidax credential is unavailable.")
                order.exchange_id = exchange_id
                try:
                    fills = trader.orders.terminal_fills(key, order, recovery_at=trader.clock())
                    if fills is None:
                        raise HTTPException(409, "The Quidax order is still open. Wait for a terminal status.")
                    trader.settle(session, order, fills)
                except UncertainOrder as error:
                    raise HTTPException(409, ORDER_READ_ERRORS.get(
                        error.category, "The Quidax order does not match the claim or settlement is unverified."
                    )) from None
                state.enabled, state.stopped = False, True
                return {"reconciled": True}
        except SQLAlchemyError:
            raise HTTPException(503, "Live reconciliation unavailable") from None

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
