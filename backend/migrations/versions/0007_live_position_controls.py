"""Persist independent live controls, position targets and observed exit spread."""
from alembic import op
import sqlalchemy as sa

revision = "0007_live_position_controls"
down_revision = "0006_live_preflight"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("live_accounts", sa.Column("buying", sa.Boolean(), nullable=False, server_default=sa.true()))
    op.add_column("live_accounts", sa.Column("selling", sa.Boolean(), nullable=False, server_default=sa.true()))
    op.add_column("live_positions", sa.Column("custom_sell_target_ngn", sa.Numeric(14, 2)))
    op.add_column("live_orders", sa.Column("observed_spread_ngn", sa.Numeric(38, 18)))


def downgrade():
    raise RuntimeError("Keep saved live controls and trade details during application rollback.")
