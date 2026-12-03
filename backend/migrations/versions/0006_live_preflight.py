"""Store owner attestations and verified live fill evidence separately."""
from alembic import op

from app.live_models import LivePreflight

revision = "0006_live_preflight"
down_revision = "0005_live_execution"
branch_labels = None
depends_on = None


def upgrade():
    LivePreflight.__table__.create(op.get_bind(), checkfirst=not op.get_context().as_sql)


def downgrade():
    raise RuntimeError("Keep live preflight evidence during application rollback.")
