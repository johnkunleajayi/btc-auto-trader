"""Create separate live execution tables without migrating paper records."""
from alembic import op

import sqlalchemy as sa

revision = "0005_live_execution"
down_revision = "0004_live_readiness"
branch_labels = None
depends_on = None


def upgrade():
    # Freeze this revision so a fresh replay does not import columns added later.
    amount = sa.Numeric(38, 18)
    op.create_table(
        "live_accounts",
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id"), primary_key=True),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("stopped", sa.Boolean(), nullable=False),
        sa.Column("last_slot", sa.BigInteger(), nullable=False),
        sa.Column("samples", sa.JSON(), nullable=False),
    )
    op.create_table(
        "live_positions",
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id"), primary_key=True),
        sa.Column("slot", sa.Integer(), primary_key=True),
        sa.Column("quantity", amount, nullable=False),
        sa.Column("cost", amount, nullable=False),
        sa.Column("net_target_percent", amount, nullable=False),
        sa.CheckConstraint("slot BETWEEN 1 AND 5"),
    )
    op.create_table(
        "live_orders",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("schedule_slot", sa.BigInteger(), nullable=False),
        sa.Column("slot", sa.Integer(), nullable=False),
        sa.Column("side", sa.String(4), nullable=False),
        sa.Column("state", sa.String(12), nullable=False),
        sa.Column("exchange_id", sa.String(128), unique=True),
        sa.Column("quantity", amount, nullable=False),
        sa.Column("limit_price", amount, nullable=False),
        sa.Column("reserve", amount, nullable=False),
        sa.Column("net_target_percent", amount, nullable=False),
        sa.Column("fee_rate", amount, nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("settled_at", sa.DateTime()),
        sa.Column("realized_profit", amount),
        sa.UniqueConstraint("user_id", "schedule_slot", name="one_live_intent_per_schedule"),
        sa.CheckConstraint("slot BETWEEN 1 AND 5"),
        sa.CheckConstraint("side IN ('buy', 'sell')"),
        sa.CheckConstraint("state IN ('claimed', 'submitted', 'unknown', 'settled', 'abandoned')"),
    )
    op.create_index("ix_live_orders_user_id", "live_orders", ["user_id"])
    op.create_table(
        "live_executions",
        sa.Column("order_id", sa.String(36), sa.ForeignKey("live_orders.id"), primary_key=True),
        sa.Column("exchange_trade_id", sa.String(128), primary_key=True),
        sa.Column("quantity", amount, nullable=False),
        sa.Column("gross", amount, nullable=False),
        sa.Column("fee", amount, nullable=False),
    )


def downgrade():
    raise RuntimeError("Keep live execution records during application rollback.")
