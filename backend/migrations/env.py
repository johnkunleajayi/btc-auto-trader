from alembic import context
from sqlalchemy import text

from app.config import Settings
from app.db import database_engine
from app.models import Base

if context.is_offline_mode():
    context.configure(dialect_name="postgresql", target_metadata=Base.metadata)
    with context.begin_transaction():
        context.run_migrations()
else:
    url = Settings().database_url.get_secret_value()
    if not url:
        raise SystemExit("Set DATABASE_URL to the intended database.")
    engine = database_engine(url, scheduled=True)
    try:
        with engine.connect() as connection:
            context.configure(connection=connection, target_metadata=Base.metadata)
            with context.begin_transaction():
                connection.execute(text("SET LOCAL lock_timeout = '5s'"))
                connection.execute(text("SELECT pg_advisory_xact_lock(81755012)"))
                context.run_migrations()
    finally:
        engine.dispose()
