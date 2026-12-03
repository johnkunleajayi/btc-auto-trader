"""Create per-user exchange settings without changing existing paper records."""
import sqlalchemy as sa
from alembic import op

revision = "0003_exchange_accounts"
down_revision = "0002_authorized_capital"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "exchange_accounts",
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id"), primary_key=True),
        sa.Column("credential", sa.LargeBinary()),
        sa.Column("balances", sa.JSON()),
        sa.Column("synced_at", sa.DateTime(timezone=True)),
        sa.Column("next_request_at", sa.DateTime(timezone=True)),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("live_capital_ngn", sa.Numeric(14, 2)),
        sa.CheckConstraint("live_capital_ngn >= 20000", name="exchange_min_live_capital"),
        if_not_exists=True,
    )


def downgrade():
    raise RuntimeError("Keep exchange records and credentials intact during application rollback.")
