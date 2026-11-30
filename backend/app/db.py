from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.pool import NullPool

from .config import Settings
from .models import OWNER_EMAIL, OWNER_ID, Base, User


def database_engine(database_url: str, *, scheduled: bool = False) -> Engine:
    url = make_url(database_url)
    if url.drivername not in {"postgres", "postgresql", "postgresql+psycopg"}:
        raise ValueError("DATABASE_URL must be a PostgreSQL connection string.")
    return create_engine(
        url.set(drivername="postgresql+psycopg"), pool_pre_ping=True,
        connect_args={"connect_timeout": 5},
        **({"poolclass": NullPool} if scheduled else {"pool_timeout": 5}),
    )


def migrate(engine: Engine) -> None:
    with engine.begin() as connection:
        connection.execute(text("SET LOCAL lock_timeout = '5s'"))
        connection.execute(text("SELECT pg_advisory_xact_lock(81755012)"))
        User.__table__.create(connection, checkfirst=True)
        connection.execute(text(
            "INSERT INTO users (id, email, role, active) VALUES (:id, :email, 'owner', true) "
            "ON CONFLICT (id) DO NOTHING"
        ), {"id": OWNER_ID, "email": OWNER_EMAIL})
        owner = connection.execute(text("SELECT email, role FROM users WHERE id = 1")).one()
        if tuple(owner) != (OWNER_EMAIL, "owner"):
            raise RuntimeError("Migration stopped because account 1 is not the expected owner.")

        schema = inspect(connection)
        if schema.has_table("positions"):
            if "user_id" not in {column["name"] for column in schema.get_columns("positions")}:
                connection.execute(text(
                    "ALTER TABLE positions ADD COLUMN user_id INTEGER NOT NULL DEFAULT 1 REFERENCES users(id), "
                    "ADD COLUMN net_target_percent NUMERIC(28, 10)"
                ))
                connection.execute(text("ALTER TABLE positions ALTER COLUMN user_id DROP DEFAULT"))
                connection.execute(text(
                    "CREATE UNIQUE INDEX one_active_position_per_user_slot ON positions (user_id, slot) "
                    "WHERE state IN ('pending', 'open', 'closing')"
                ))
                connection.execute(text("DROP INDEX IF EXISTS one_active_position_per_slot"))
        if schema.has_table("paper_state") and not any(
            fk["referred_table"] == "users" for fk in schema.get_foreign_keys("paper_state")
        ):
            connection.execute(text("ALTER TABLE paper_state ADD FOREIGN KEY (id) REFERENCES users(id)"))
            connection.execute(text("UPDATE paper_state SET samples = '[]'"))
        Base.metadata.create_all(connection)
        connection.execute(text(
            "INSERT INTO trading_settings (user_id) VALUES (:id) ON CONFLICT (user_id) DO NOTHING"
        ), {"id": OWNER_ID})


def initialize_schema() -> None:
    database_url = Settings().database_url.get_secret_value()
    if not database_url:
        raise SystemExit("Set DATABASE_URL before initializing the schema.")
    engine = database_engine(database_url)
    try:
        migrate(engine)
    finally:
        engine.dispose()


if __name__ == "__main__":
    initialize_schema()
