from sqlalchemy import create_engine
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.pool import NullPool

from .config import Settings
from .models import Base


def database_engine(database_url: str, *, scheduled: bool = False) -> Engine:
    url = make_url(database_url)
    if url.drivername not in {"postgres", "postgresql", "postgresql+psycopg"}:
        raise ValueError("DATABASE_URL must be a PostgreSQL connection string.")
    return create_engine(
        url.set(drivername="postgresql+psycopg"), pool_pre_ping=True,
        connect_args={"connect_timeout": 5},
        **({"poolclass": NullPool} if scheduled else {"pool_timeout": 5}),
    )


def initialize_schema() -> None:
    database_url = Settings().database_url.get_secret_value()
    if not database_url:
        raise SystemExit("Set DATABASE_URL before initializing the schema.")

    engine = database_engine(database_url)
    try:
        Base.metadata.create_all(engine)
    finally:
        engine.dispose()


if __name__ == "__main__":
    initialize_schema()
