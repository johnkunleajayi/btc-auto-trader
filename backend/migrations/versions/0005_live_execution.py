"""Create separate live execution tables without migrating paper records."""
from alembic import op

from app.live_models import LiveAccount, LiveExecution, LiveOrder, LivePosition

revision = "0005_live_execution"
down_revision = "0004_live_readiness"
branch_labels = None
depends_on = None


def upgrade():
    for model in (LiveAccount, LivePosition, LiveOrder, LiveExecution):
        model.__table__.create(op.get_bind(), checkfirst=not op.get_context().as_sql)


def downgrade():
    raise RuntimeError("Keep live execution records during application rollback.")
