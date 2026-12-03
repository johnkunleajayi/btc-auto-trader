"""Add an independent custom target to existing positions."""

from alembic import op

revision = "0001_custom_sell_target"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE positions ADD COLUMN IF NOT EXISTS custom_sell_target_ngn NUMERIC(28, 10)")


def downgrade() -> None:
    raise RuntimeError("Keep the additive column when rolling back code to preserve custom targets.")
