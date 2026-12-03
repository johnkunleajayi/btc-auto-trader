"""Add a per-account authorization ceiling independent of paper cash."""

from alembic import op

revision = "0002_authorized_capital"
down_revision = "0001_custom_sell_target"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE trading_settings ADD COLUMN IF NOT EXISTS "
        "authorized_capital_ngn NUMERIC(14, 2) NOT NULL DEFAULT 100000 "
        "CHECK (authorized_capital_ngn > 0)"
    )


def downgrade() -> None:
    raise RuntimeError("Keep the additive column to preserve saved allocations.")
