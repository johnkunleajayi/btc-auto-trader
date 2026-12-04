"""Keep the exchange fee in its original asset."""
from alembic import op
import sqlalchemy as sa

revision = "0008_live_fee_currency"
down_revision = "0007_live_position_controls"
branch_labels = depends_on = None


def upgrade():
    if op.get_context().dialect.name == "postgresql":
        op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column("live_executions", sa.Column("fee_currency", sa.String(3), server_default="NGN", nullable=False))


def downgrade():
    raise RuntimeError("Keep original fee currency in the live ledger.")
