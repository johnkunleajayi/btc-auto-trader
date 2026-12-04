from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal, ROUND_DOWN, ROUND_UP

from sqlalchemy import func, select, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from .config import PILOT_CAPITAL, POSITION_LIMIT, SCHEDULE_SECONDS, Settings
from .exchange import Level, MarketDataError, OrderBook
from .models import OWNER_ID, Order, PaperFill, PaperSchedule, PaperState, Position, SignalDecision, Trade, TradingSettings, User

ZERO = Decimal("0")
KOBO = Decimal("0.01")
SATOSHI = Decimal("0.00000001")
PRICE_PRECISION = Decimal("0.0000000001")
ACTIVE = ("pending", "open", "closing")
MIN_ORDER_NGN = Decimal("1000")


def cash(value: Decimal, rounding: str = ROUND_DOWN) -> Decimal:
    return value.quantize(KOBO, rounding=rounding)


def minimum_allocation(fee_rate: Decimal) -> Decimal:
    return POSITION_LIMIT * (MIN_ORDER_NGN + cash(MIN_ORDER_NGN * fee_rate, ROUND_UP))


def allocation_details(authorized: Decimal, committed: Decimal) -> dict:
    return {
        "authorized_capital_ngn": format(authorized, ".2f"),
        "position_budget_ngn": format(cash(authorized / POSITION_LIMIT), ".2f"),
        "allocation_remaining_ngn": format(max(ZERO, authorized - committed), ".2f"),
        "allocation_overcommitted": committed > authorized,
    }


def recovery_signal(prices: list[Decimal], dip: Decimal, recovery: Decimal) -> bool:
    peak = prices[0]
    low = None
    for price in prices[1:-1]:
        peak = max(peak, price)
        if low is None and price <= peak * (1 - dip):
            low = price
        if low is not None:
            low = min(low, price)
    return low is not None and prices[-1] >= low * (1 + recovery)


def entry_signal(samples, strategy):
    return len(samples) >= 3 and recovery_signal(
        [Decimal(sample[1]) for sample in samples], strategy.pullback_percent / 100,
        strategy.recovery_percent / 100,
    )


def entry_cost_acceptable(book, fee_rate):
    return book.spread / book.midpoint + 2 * fee_rate <= Decimal("0.015")


def entry_decision(samples, strategy, enabled, book, fee_rate):
    if not enabled or strategy is None:
        return "buying_stopped"
    if len(samples) < 3:
        return "insufficient_observations"
    if not entry_signal(samples, strategy):
        return "awaiting_pullback_or_recovery"
    if not entry_cost_acceptable(book, fee_rate):
        return "execution_cost_too_high"
    return "eligible"


def minimum_net_proceeds(cost, target_percent):
    return cost + cash(cost * target_percent / 100, ROUND_UP)


def buy_fill(asks: tuple[Level, ...], gross_limit: Decimal) -> tuple[Decimal, Decimal] | None:
    quantity = cost = ZERO
    for price, available in asks:
        remaining = gross_limit - cost
        take = min(available, remaining / price).quantize(SATOSHI, rounding=ROUND_DOWN)
        quantity += take
        cost += take * price
        if gross_limit - cost < price * SATOSHI:
            return (quantity, cost) if cash(cost, ROUND_UP) > 0 and quantity > 0 else None
    return None


def position_targets(position: Position) -> dict:
    def price(value: Decimal | None) -> str | None:
        return format(value, ".2f") if value is not None else None

    return {
        "id": position.id,
        "target_ngn": price(position.target_price_ngn),
        "original_target_ngn": price(position.target_price_ngn),
        "custom_target_ngn": price(position.custom_sell_target_ngn),
        "effective_target_ngn": price(position.effective_target_ngn),
    }


class PositionNotOpen(Exception):
    pass


class PaperLedger:
    def __init__(self, engine: Engine, settings: Settings, clock=lambda: datetime.now(UTC), *, user_id: int = OWNER_ID):
        self.engine = engine
        self.settings = settings
        self.clock = clock
        self.user_id = user_id

    def _locked_state(self, session: Session) -> PaperState:
        if self.engine.dialect.name == "postgresql":
            session.execute(text("SET LOCAL statement_timeout = '8s'"))
            session.execute(text("SET LOCAL lock_timeout = '5s'"))
        session.execute(text(
            "INSERT INTO paper_state (id, last_timestamp_ms, samples) VALUES (:user_id, 0, '[]') "
            "ON CONFLICT (id) DO NOTHING"
        ), {"user_id": self.user_id})
        return session.scalars(select(PaperState).where(PaperState.id == self.user_id).with_for_update()).one()

    def interrupt(self) -> None:
        with Session(self.engine) as session, session.begin():
            self._locked_state(session).samples = []

    def tick(self, book: OrderBook) -> bool:
        with Session(self.engine) as session, session.begin():
            state = self._locked_state(session)
            gap_ms = (2 * self.settings.lookback_poll_seconds + 5) * 1000
            return self._apply_book(session, state, book, gap_ms, self.settings.trading_capital_ngn)

    def is_current_schedule_slot(self, slot):
        with Session(self.engine) as session:
            record = session.get(PaperSchedule, self.user_id)
            return bool(record and record.last_slot == slot)

    def scheduled_tick(self, slot: int, fetch_book: Callable[[], OrderBook]) -> str:
        # Lock before fetching so concurrent deliveries cannot run the cycle in parallel.
        with Session(self.engine) as session, session.begin():
            state = self._locked_state(session)
            schedule = session.get(PaperSchedule, state.id)
            if schedule is not None and slot <= schedule.last_slot:
                return "duplicate_or_old"
            if not 0 <= self.clock().timestamp() - slot < 2 * SCHEDULE_SECONDS:
                return "expired"
            if schedule is None or slot - schedule.last_slot > SCHEDULE_SECONDS:
                state.samples = []
            if schedule is None:
                schedule = PaperSchedule(id=state.id, result="market_unavailable")
                session.add(schedule)
            schedule.last_slot = slot
            try:
                book = fetch_book()
            except MarketDataError:
                book = None
            checked_at = self.clock()
            if (book is None or not book.fresh(checked_at, self.settings.max_quote_age_seconds)
                    or book.timestamp_ms <= state.last_timestamp_ms):
                state.samples = []
                schedule.result = "market_unavailable"
                self._decision(session, None, "market_unavailable", {})
                return schedule.result

            accepted = self._apply_book(
                session, state, book, 2 * SCHEDULE_SECONDS * 1000, PILOT_CAPITAL,
            )
            schedule.checked_at_ms = int(checked_at.timestamp() * 1000)
            schedule.quote = {
                "as_of": book.time.isoformat(),
                "mid_ngn": format(book.midpoint, ".2f"),
                "bid_ngn": format(book.bids[0][0], ".2f"),
                "ask_ngn": format(book.asks[0][0], ".2f"),
                "spread_ngn": format(book.spread, ".2f"),
            }
            schedule.result = "processed" if accepted else "unsuitable_market"
            return schedule.result

    def _apply_book(self, session, state, book, gap_ms, capital) -> bool:
        if not book.fresh(self.clock(), self.settings.max_quote_age_seconds):
            state.samples = []
            return False
        if book.timestamp_ms <= state.last_timestamp_ms:
            return False
        samples = state.samples
        if book.timestamp_ms - state.last_timestamp_ms > gap_ms:
            samples = []
        state.last_timestamp_ms = book.timestamp_ms
        if book.spread * 100 > book.midpoint * self.settings.max_spread_percent:
            state.samples = []
            self._decision(session, book, "spread_too_wide", {})
            return False

        cutoff = book.timestamp_ms - self.settings.lookback_minutes * 60_000
        samples = [sample for sample in samples if sample[0] >= cutoff]
        current = [book.timestamp_ms, str(book.midpoint)]
        samples.append(current)
        user = session.get(User, self.user_id)
        controls = session.get(TradingSettings, self.user_id) if user and user.active else None
        state.samples = samples
        if state.capital_ngn is None and capital > 0:
            state.capital_ngn = capital

        active = list(session.scalars(select(Position).where(
            Position.user_id == self.user_id, Position.state.in_(ACTIVE),
        ).order_by(Position.slot)))
        fee_rate = self.settings.paper_fee_percent / 100
        bids = list(book.bids)
        selling = {
            str(position.slot): (
                self._sell(session, book, position, bids, fee_rate)
                if controls and controls.selling else "selling_stopped"
            )
            for position in active if position.state == "open"
        }
        buying = entry_decision(samples, controls, bool(controls and controls.buying), book, fee_rate)
        if buying == "eligible":
            buying = self._buy(
                session, book, state.capital_ngn or ZERO, active, fee_rate,
                controls.net_target_percent, controls.authorized_capital_ngn,
            )
            if buying == "bought":
                state.samples = [current]
        self._decision(session, book, buying, selling)
        return True

    def _decision(self, session, book, buying, selling):
        session.add(SignalDecision(
            user_id=self.user_id,
            quote_timestamp_ms=book.timestamp_ms if book else int(self.clock().timestamp() * 1000),
            buying=buying, selling=selling,
        ))

    def set_control(self, side: str, enabled: bool) -> dict:
        with Session(self.engine) as session, session.begin():
            self._locked_state(session)
            user = session.get(User, self.user_id)
            if user is None or not user.active or user.role != "owner":
                raise PermissionError
            controls = session.get(TradingSettings, self.user_id)
            if controls is None:
                controls = TradingSettings(user_id=self.user_id, buying=False, selling=False)
                session.add(controls)
            setattr(controls, side, enabled)
            return {"buying": controls.buying, "selling": controls.selling}

    def set_allocation(self, authorized: Decimal) -> dict:
        with Session(self.engine) as session, session.begin():
            self._locked_state(session)
            user = session.get(User, self.user_id)
            if user is None or not user.active or user.role != "owner":
                raise PermissionError
            controls = session.get(TradingSettings, self.user_id)
            if controls is None:
                controls = TradingSettings(user_id=self.user_id, buying=False, selling=False)
                session.add(controls)
            controls.authorized_capital_ngn = authorized
            committed = session.scalar(select(func.coalesce(func.sum(Position.reserved_ngn), 0)).where(
                Position.user_id == self.user_id, Position.state.in_(ACTIVE),
            ))
            return allocation_details(authorized, committed)

    def set_position_target(self, position_id: int, target: Decimal | None) -> dict:
        with Session(self.engine) as session, session.begin():
            # The same tenant lock protects the state check, the edit and automatic fills.
            self._locked_state(session)
            position = session.scalar(select(Position).where(
                Position.id == position_id, Position.user_id == self.user_id,
            ))
            if position is None:
                raise LookupError
            if position.state != "open":
                raise PositionNotOpen
            position.custom_sell_target_ngn = target
            return position_targets(position)

    def _realized_profit(self, session):
        return session.scalar(select(func.coalesce(func.sum(Trade.net_profit_ngn), 0))
                              .join(Position).where(Position.user_id == self.user_id))

    def _record_fill(self, session, book, position, side, quantity, gross, average, fee):
        order = Order(
            position_id=position.id, client_order_id=f"paper-{position.id}-{side}",
            side=side, state="filled", requested_quote_ngn=position.budget_ngn if side == "buy" else None,
            requested_btc=quantity if side == "sell" else None, filled_btc=quantity,
            filled_quote_ngn=gross, average_fill_price_ngn=average, fee_amount=fee,
            fee_currency="NGN", fee_value_ngn=fee, created_at=book.time, updated_at=book.time,
        )
        session.add(order)
        session.flush()
        session.add(PaperFill(
            order_id=order.id, timestamp_ms=book.timestamp_ms, best_bid_ngn=book.bids[0][0],
            best_ask_ngn=book.asks[0][0], spread_ngn=book.spread,
        ))

    def _buy(self, session, book, capital, active, fee_rate, net_target_percent, authorized):
        used = {position.slot for position in active if position.state in ACTIVE}
        slot = next((slot for slot in range(1, POSITION_LIMIT + 1) if slot not in used), None)
        if slot is None:
            return "all_slots_occupied"
        budget = cash(authorized / POSITION_LIMIT)
        committed = sum((position.reserved_ngn for position in active), ZERO)
        available = capital + self._realized_profit(session) - committed
        if budget < MIN_ORDER_NGN + cash(MIN_ORDER_NGN * fee_rate, ROUND_UP):
            return "below_exchange_minimum"
        gross_limit = cash(budget / (1 + fee_rate))
        ask_limit = book.bids[0][0] + book.midpoint * self.settings.max_spread_percent / 100
        eligible_asks = tuple(level for level in book.asks if level[0] <= ask_limit)
        fill = buy_fill(eligible_asks, gross_limit)
        if fill is None:
            return "insufficient_ask_depth"
        quantity, raw_cost = fill
        gross = cash(raw_cost, ROUND_UP)
        fee = cash(gross * fee_rate, ROUND_UP)
        if raw_cost < MIN_ORDER_NGN:
            return "below_exchange_minimum"
        if gross + fee > budget or gross + fee > available:
            return "insufficient_cash"
        if committed + gross + fee > authorized:
            return "authorized_capital_exceeded"
        average = (raw_cost / quantity).quantize(PRICE_PRECISION)
        net_required = minimum_net_proceeds(gross + fee, net_target_percent)
        # One extra kobo covers rounding the exit fee upward.
        target = ((net_required + KOBO) / ((1 - fee_rate) * quantity)).quantize(
            PRICE_PRECISION, rounding=ROUND_UP,
        )
        position = Position(
            user_id=self.user_id, net_target_percent=net_target_percent, slot=slot, state="open", budget_ngn=budget, reserved_ngn=gross + fee,
            quantity_btc=quantity, average_entry_ngn=average, target_price_ngn=target, created_at=book.time,
        )
        session.add(position)
        session.flush()
        self._record_fill(session, book, position, "buy", quantity, gross, average, fee)
        return "bought"

    def _sell(self, session, book, position, bids, fee_rate):
        quantity = position.quantity_btc
        remaining, raw_proceeds = quantity, ZERO
        floor = position.effective_target_ngn
        if floor is None:
            return "missing_exit_target"
        if position.net_target_percent is not None:
            net_required = minimum_net_proceeds(position.reserved_ngn, position.net_target_percent)
            floor = max(floor, (net_required + KOBO) / ((1 - fee_rate) * quantity))
        if bids[0][0] < floor:
            return "below_exit_target"
        consumed = []
        for index, (price, volume) in enumerate(bids):
            if price < floor:
                break
            take = min(remaining, volume.quantize(SATOSHI, rounding=ROUND_DOWN))
            raw_proceeds += price * take
            remaining -= take
            consumed.append((index, price, volume - take))
            if remaining == 0:
                break
        if remaining > 0:
            return "insufficient_bid_depth"
        gross = cash(raw_proceeds)
        fee = cash(gross * fee_rate, ROUND_UP)
        profit = gross - fee - position.reserved_ngn
        minimum = cash(position.reserved_ngn * (position.net_target_percent or ZERO) / 100, ROUND_UP)
        if profit < minimum:
            return "net_profit_below_target"
        buy = session.scalars(select(Order).where(
            Order.client_order_id == f"paper-{position.id}-buy"
        )).one()
        for index, price, volume in consumed:
            bids[index] = (price, volume)
        self._record_fill(
            session, book, position, "sell", quantity, gross,
            (raw_proceeds / quantity).quantize(PRICE_PRECISION), fee,
        )
        session.add(Trade(
            position_id=position.id, quantity_btc=quantity, entry_cost_ngn=buy.filled_quote_ngn,
            exit_proceeds_ngn=gross, entry_fees_ngn=buy.fee_amount, exit_fees_ngn=fee,
            net_profit_ngn=profit, closed_at=book.time,
        ))
        position.state = "closed"
        position.reserved_ngn = ZERO
        position.closed_at = book.time
        return "sold"

    def dashboard(self) -> dict:
        with Session(self.engine) as session, session.begin():
            if self.engine.dialect.name == "postgresql":
                session.execute(text("SET LOCAL statement_timeout = '8s'"))
            state = session.scalars(
                select(PaperState).where(PaperState.id == self.user_id).with_for_update(read=True)
            ).first()
            capital = PILOT_CAPITAL if self.settings.scheduled else self.settings.trading_capital_ngn
            schedule = session.get(PaperSchedule, self.user_id) if self.settings.scheduled else None
            if state is not None and state.capital_ngn is not None:
                capital = state.capital_ngn
            positions = list(session.scalars(
                select(Position).where(Position.user_id == self.user_id, Position.state.in_(ACTIVE)).order_by(Position.slot)
            ))
            profit = self._realized_profit(session)
            reserved = sum((position.reserved_ngn for position in positions), ZERO)
            rows = session.execute(
                select(Trade, Position, Order, PaperFill)
                .join(Position, Position.id == Trade.position_id)
                .join(Order, (Order.position_id == Position.id) & (Order.side == "sell"))
                .join(PaperFill, PaperFill.order_id == Order.id)
                .where(Position.user_id == self.user_id)
                .order_by(Trade.closed_at.desc(), Trade.id.desc()).limit(50)
            )
            controls = session.get(TradingSettings, self.user_id)
            decision = session.scalar(select(SignalDecision).where(
                SignalDecision.user_id == self.user_id,
            ).order_by(SignalDecision.id.desc()).limit(1))
            return {
                "controls": {"buying": bool(controls and controls.buying), "selling": bool(controls and controls.selling)},
                "strategy": {
                    "pullback_percent": format(controls.pullback_percent.normalize(), "f"),
                    "recovery_percent": format(controls.recovery_percent.normalize(), "f"),
                    "net_target_percent": format(controls.net_target_percent.normalize(), "f"),
                } if controls else None,
                "decision": {"buying": decision.buying, "selling": decision.selling} if decision else None,
                **(self._scheduled_status(schedule) if self.settings.scheduled else {}),
                "capital_ngn": format(capital, ".2f"),
                **allocation_details(
                    controls.authorized_capital_ngn if controls else PILOT_CAPITAL, reserved,
                ),
                "minimum_allocation_ngn": format(minimum_allocation(self.settings.paper_fee_percent / 100), ".2f"),
                "cash_ngn": format(capital + profit - reserved, ".2f"),
                "reserved_ngn": format(reserved, ".2f"),
                "btc_balance": format(sum((p.quantity_btc for p in positions), ZERO), ".8f"),
                "realized_profit_ngn": format(profit, ".2f"),
                "open_positions": [
                    {"slot": p.slot, "quantity_btc": format(p.quantity_btc, ".8f"),
                     "entry_ngn": format(p.average_entry_ngn, ".2f") if p.average_entry_ngn else None,
                     **position_targets(p),
                     "cost_ngn": format(p.reserved_ngn, ".2f"), "state": p.state}
                    for p in positions
                ],
                "trades": [
                    {"id": t.id, "slot": p.slot, "quantity_btc": format(t.quantity_btc, ".8f"),
                     "entry_ngn": format(p.average_entry_ngn, ".2f"),
                     "exit_ngn": format(o.average_fill_price_ngn, ".2f"),
                     "fees_ngn": format(t.entry_fees_ngn + t.exit_fees_ngn, ".2f"),
                     "exit_spread_ngn": format(f.spread_ngn, ".2f"),
                     "profit_ngn": format(t.net_profit_ngn, ".2f"), "closed_at": t.closed_at.isoformat()}
                    for t, p, o, f in rows
                ],
            }

    def _scheduled_status(self, schedule: PaperSchedule | None) -> dict:
        quote = schedule.quote if schedule and schedule.quote else {}
        stale_after = self.settings.max_quote_age_seconds
        fresh = bool(quote) and (
            self.clock() - datetime.fromisoformat(quote["as_of"])
        ).total_seconds() <= stale_after
        result = schedule.result if schedule else None
        return {
            "engine": "waiting_for_market" if result in {"market_unavailable", "unsuitable_market"} else "scheduled",
            "last_successful_check": (
                datetime.fromtimestamp(schedule.checked_at_ms / 1000, UTC).isoformat()
                if schedule and schedule.checked_at_ms is not None else None
            ),
            "quote": {
                "status": "unavailable" if result == "market_unavailable" else
                          ("fresh" if fresh else "stale") if quote else "connecting",
                "stale_after_seconds": stale_after,
                **quote,
            },
        }
