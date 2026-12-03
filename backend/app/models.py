from datetime import datetime
from decimal import Decimal

from sqlalchemy import LargeBinary, BigInteger, CheckConstraint, DateTime, ForeignKey, Index, JSON, Boolean, Numeric, String, func, text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    type_annotation_map = {Decimal: Numeric(28, 10), datetime: DateTime(timezone=True)}


OWNER_ID = 1
OWNER_EMAIL = "johnkunleajayi@gmail.com"


class User(Base):
    __tablename__ = "users"
    __table_args__ = (CheckConstraint("role IN ('owner', 'trader')"),)

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=False)
    email: Mapped[str] = mapped_column(String(254), unique=True)
    google_sub: Mapped[str | None] = mapped_column(String(255), unique=True)
    role: Mapped[str] = mapped_column(String(12))
    active: Mapped[bool] = mapped_column(Boolean, server_default="false")


class LoginSession(Base):
    __tablename__ = "login_sessions"

    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    expires_at: Mapped[int] = mapped_column(BigInteger, index=True)


class TradingSettings(Base):
    __tablename__ = "trading_settings"
    __table_args__ = (
        CheckConstraint("authorized_capital_ngn > 0"),
        CheckConstraint("pullback_percent > 0 AND pullback_percent < 100"),
        CheckConstraint("recovery_percent > 0 AND recovery_percent < 100"),
        CheckConstraint("net_target_percent > 0 AND net_target_percent < 100"),
    )

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    authorized_capital_ngn: Mapped[Decimal] = mapped_column(Numeric(14, 2), server_default="100000")
    buying: Mapped[bool] = mapped_column(Boolean, server_default="false")
    selling: Mapped[bool] = mapped_column(Boolean, server_default="false")
    pullback_percent: Mapped[Decimal] = mapped_column(server_default="0.6")
    recovery_percent: Mapped[Decimal] = mapped_column(server_default="0.2")
    net_target_percent: Mapped[Decimal] = mapped_column(server_default="0.35")


class SignalDecision(Base):
    __tablename__ = "signal_decisions"
    __table_args__ = (Index("signal_decisions_user_recent", "user_id", "id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    quote_timestamp_ms: Mapped[int] = mapped_column(BigInteger)
    buying: Mapped[str] = mapped_column(String(40))
    selling: Mapped[dict[str, str]] = mapped_column(JSON)


class Position(Base):
    __tablename__ = "positions"
    __table_args__ = (
        CheckConstraint("slot BETWEEN 1 AND 5", name="position_slot_range"),
        CheckConstraint("state IN ('pending', 'open', 'closing', 'closed', 'cancelled')"),
        CheckConstraint("budget_ngn > 0 AND reserved_ngn BETWEEN 0 AND budget_ngn"),
        Index(
            "one_active_position_per_user_slot", "user_id", "slot", unique=True,
            postgresql_where=text("state IN ('pending', 'open', 'closing')"),
            sqlite_where=text("state IN ('pending', 'open', 'closing')"),
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    net_target_percent: Mapped[Decimal | None]
    slot: Mapped[int]
    state: Mapped[str] = mapped_column(String(12))
    budget_ngn: Mapped[Decimal]
    reserved_ngn: Mapped[Decimal] = mapped_column(server_default="0")
    quantity_btc: Mapped[Decimal] = mapped_column(server_default="0")
    average_entry_ngn: Mapped[Decimal | None]
    target_price_ngn: Mapped[Decimal | None]
    custom_sell_target_ngn: Mapped[Decimal | None]

    @property
    def effective_target_ngn(self) -> Decimal | None:
        return self.custom_sell_target_ngn if self.custom_sell_target_ngn is not None else self.target_price_ngn
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    closed_at: Mapped[datetime | None]


class Order(Base):
    __tablename__ = "orders"
    __table_args__ = (
        CheckConstraint("side IN ('buy', 'sell')"),
        CheckConstraint("state IN ('pending', 'submitted', 'partial', 'filled', 'cancelled', 'rejected')"),
        CheckConstraint("filled_btc >= 0 AND filled_quote_ngn >= 0 AND fee_amount >= 0"),
        Index(
            "one_active_order_per_position_side", "position_id", "side", unique=True,
            postgresql_where=text("state IN ('pending', 'submitted', 'partial')"),
            sqlite_where=text("state IN ('pending', 'submitted', 'partial')"),
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    position_id: Mapped[int] = mapped_column(ForeignKey("positions.id"), index=True)
    client_order_id: Mapped[str] = mapped_column(String(64), unique=True)
    exchange_order_id: Mapped[str | None] = mapped_column(String(128), unique=True)
    side: Mapped[str] = mapped_column(String(4))
    state: Mapped[str] = mapped_column(String(12))
    requested_quote_ngn: Mapped[Decimal | None]
    requested_btc: Mapped[Decimal | None]
    filled_btc: Mapped[Decimal] = mapped_column(server_default="0")
    filled_quote_ngn: Mapped[Decimal] = mapped_column(server_default="0")
    average_fill_price_ngn: Mapped[Decimal | None]
    fee_amount: Mapped[Decimal] = mapped_column(server_default="0")
    fee_currency: Mapped[str | None] = mapped_column(String(12))
    fee_value_ngn: Mapped[Decimal | None]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(server_default=func.now(), onupdate=func.now())


class Trade(Base):
    __tablename__ = "trade_history"

    id: Mapped[int] = mapped_column(primary_key=True)
    position_id: Mapped[int] = mapped_column(ForeignKey("positions.id"), unique=True)
    quantity_btc: Mapped[Decimal]
    entry_cost_ngn: Mapped[Decimal]
    exit_proceeds_ngn: Mapped[Decimal]
    entry_fees_ngn: Mapped[Decimal]
    exit_fees_ngn: Mapped[Decimal]
    net_profit_ngn: Mapped[Decimal]
    closed_at: Mapped[datetime] = mapped_column(server_default=func.now())


class PaperState(Base):
    __tablename__ = "paper_state"

    id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    capital_ngn: Mapped[Decimal | None]
    last_timestamp_ms: Mapped[int] = mapped_column(BigInteger, default=0)
    samples: Mapped[list[list[int | str]]] = mapped_column(JSON, default=list)


class PaperFill(Base):
    __tablename__ = "paper_fills"

    order_id: Mapped[int] = mapped_column(ForeignKey("orders.id"), primary_key=True)
    timestamp_ms: Mapped[int] = mapped_column(BigInteger)
    best_bid_ngn: Mapped[Decimal]
    best_ask_ngn: Mapped[Decimal]
    spread_ngn: Mapped[Decimal]


class PaperSchedule(Base):
    __tablename__ = "paper_schedule"

    id: Mapped[int] = mapped_column(ForeignKey("paper_state.id"), primary_key=True)
    last_slot: Mapped[int] = mapped_column(BigInteger)
    result: Mapped[str] = mapped_column(String(24))
    checked_at_ms: Mapped[int | None] = mapped_column(BigInteger)
    quote: Mapped[dict[str, str] | None] = mapped_column(JSON)


class ExchangeAccount(Base):
    __tablename__ = "exchange_accounts"
    __table_args__ = (CheckConstraint("live_capital_ngn >= 20000", name="exchange_min_live_capital"),)

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    credential: Mapped[bytes | None] = mapped_column(LargeBinary)
    balances: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))
    synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    next_request_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(32), default="disconnected")
    live_capital_ngn: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))


class LiveReadinessEvent(Base):
    __tablename__ = "live_readiness_events"
    __table_args__ = (Index("live_readiness_recent", "user_id", "created_at"),)

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    event_key: Mapped[str] = mapped_column(String(36), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    outcome: Mapped[str] = mapped_column(String(40))
    rules: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))
