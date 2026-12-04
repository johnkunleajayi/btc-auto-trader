"""Live ledger. No foreign keys into the paper ledger."""
from datetime import datetime
from decimal import Decimal

from sqlalchemy import or_, select, true, BigInteger, CheckConstraint, ForeignKey, JSON, Numeric, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from .models import Base, LiveReadinessEvent

AMOUNT = Numeric(38, 18)


class LiveAccount(Base):
    __tablename__ = "live_accounts"
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    enabled: Mapped[bool] = mapped_column(default=False)
    stopped: Mapped[bool] = mapped_column(default=True)
    last_slot: Mapped[int] = mapped_column(BigInteger, default=0)
    buying: Mapped[bool] = mapped_column(default=True, server_default=true())
    selling: Mapped[bool] = mapped_column(default=True, server_default=true())
    samples: Mapped[list] = mapped_column(JSON, default=list)


class LivePreflight(Base):
    __tablename__ = "live_preflights"
    __table_args__ = (CheckConstraint("fee_percent >= 0 AND fee_percent < 100"),)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    credential_digest: Mapped[str] = mapped_column(String(64))
    permission_attested_at: Mapped[datetime | None]
    fee_percent: Mapped[Decimal | None] = mapped_column(Numeric(8, 6))
    fee_verified_at: Mapped[datetime | None]
    buy_evidence_id: Mapped[str | None] = mapped_column(String(128))
    sell_evidence_id: Mapped[str | None] = mapped_column(String(128))


class LivePosition(Base):
    __tablename__ = "live_positions"
    __table_args__ = (CheckConstraint("slot BETWEEN 1 AND 5"),)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    slot: Mapped[int] = mapped_column(primary_key=True)
    quantity: Mapped[Decimal] = mapped_column(AMOUNT)
    cost: Mapped[Decimal] = mapped_column(AMOUNT)
    net_target_percent: Mapped[Decimal] = mapped_column(AMOUNT)


    custom_sell_target_ngn: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))


class LiveOrder(Base):
    __tablename__ = "live_orders"
    __table_args__ = (
        UniqueConstraint("user_id", "schedule_slot", name="one_live_intent_per_schedule"),
        CheckConstraint("slot BETWEEN 1 AND 5"),
        CheckConstraint("side IN ('buy', 'sell')"),
        CheckConstraint("state IN ('claimed', 'submitted', 'unknown', 'settled', 'abandoned')"),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    schedule_slot: Mapped[int] = mapped_column(BigInteger)
    slot: Mapped[int]
    side: Mapped[str] = mapped_column(String(4))
    state: Mapped[str] = mapped_column(String(12))
    exchange_id: Mapped[str | None] = mapped_column(String(128), unique=True)
    quantity: Mapped[Decimal] = mapped_column(AMOUNT)
    limit_price: Mapped[Decimal] = mapped_column(AMOUNT)
    observed_spread_ngn: Mapped[Decimal | None] = mapped_column(AMOUNT)
    reserve: Mapped[Decimal] = mapped_column(AMOUNT)
    net_target_percent: Mapped[Decimal] = mapped_column(AMOUNT)
    fee_rate: Mapped[Decimal] = mapped_column(AMOUNT)
    created_at: Mapped[datetime]
    settled_at: Mapped[datetime | None]
    realized_profit: Mapped[Decimal | None] = mapped_column(AMOUNT)


class LiveExecution(Base):
    __tablename__ = "live_executions"
    order_id: Mapped[str] = mapped_column(ForeignKey("live_orders.id"), primary_key=True)
    exchange_trade_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    quantity: Mapped[Decimal] = mapped_column(AMOUNT)
    gross: Mapped[Decimal] = mapped_column(AMOUNT)
    fee: Mapped[Decimal] = mapped_column(AMOUNT)
    fee_currency: Mapped[str] = mapped_column(String(3), server_default="NGN")


LIVE_CYCLE_RESET = "live-cycle-reset"


def current_cycle(user_id):
    reset_at = select(LiveReadinessEvent.created_at).where(
        LiveReadinessEvent.user_id == user_id, LiveReadinessEvent.event_key == LIVE_CYCLE_RESET,
    ).scalar_subquery()
    return or_(reset_at.is_(None), LiveOrder.created_at > reset_at)
