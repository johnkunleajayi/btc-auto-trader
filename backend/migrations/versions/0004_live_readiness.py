"""Store per-owner dry-run audits and emergency-stop acknowledgements."""
import sqlalchemy as sa
from alembic import op

revision = "0004_live_readiness"
down_revision = "0003_exchange_accounts"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "live_readiness_events",
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id"), primary_key=True),
        sa.Column("event_key", sa.String(36), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("outcome", sa.String(40), nullable=False),
        sa.Column("rules", sa.JSON()),
        if_not_exists=True,
    )
    op.create_index("live_readiness_recent", "live_readiness_events",
                    ["user_id", "created_at"], if_not_exists=True)


def downgrade():
    raise RuntimeError("Keep readiness audit records during application rollback.")
