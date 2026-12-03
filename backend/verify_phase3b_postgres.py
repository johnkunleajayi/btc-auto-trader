"""Verify Phase 3B on the explicitly approved disposable Neon branch only."""

import io
import os
import sys
import unittest
import warnings
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from time import sleep
from unittest.mock import patch
from uuid import uuid4

from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError, NoSuchTableError
from sqlalchemy.pool import NullPool

VARIABLE = "PHASE_3B_TEST_DATABASE_URL"
HOST = "ep-red-dream-bd3yv5wp-pooler.c-8.us-east-2.aws.neon.tech"
READINESS = "/api/exchange/readiness"
PAPER_TABLES = ("positions", "orders", "trade_history", "paper_state",
                "paper_fills", "paper_schedule", "trading_settings", "signal_decisions")


class VerificationError(Exception):
    """Only fixed, public messages may be reported from this exception."""


def require(condition, message):
    if not condition:
        raise VerificationError(message)


class StageFailure(Exception):
    pass


def error_category(error, default):
    if isinstance(error, NoSuchTableError):
        return "schema", "Expected database object is missing."
    driver_error = error.orig if isinstance(error, DBAPIError) else error
    code = getattr(driver_error, "sqlstate", None) or ""
    if code.startswith("28") or code == "42501":
        return "permissions", "Database authentication or privileges were rejected."
    if code in {"3D000", "3F000", "42P01", "42703"}:
        return "schema", "Database, schema, table, or column is missing."
    if code.startswith("08") or code in {"57P01", "57P02", "57P03"}:
        return "connectivity", "PostgreSQL connection was unavailable or interrupted."
    if code:
        return "SQL", "PostgreSQL rejected an operation."
    if isinstance(error, DBAPIError):
        # libpq often provides no SQLSTATE for connection failures. Inspect its
        # text privately and emit only fixed classifications.
        message = str(driver_error).lower()
        if any(token in message for token in (
            "certificate", "sslrootcert", "ssl error", "tls", "sslmode",
            "ssl off", "ssl is required", "ssl connection is required",
        )):
            return "TLS", "TLS negotiation or certificate trust verification failed."
        if any(token in message for token in (
            "authentication failed", "password authentication", "permission denied",
            "no password supplied", "role does not exist", "sasl", "channel binding",
        )):
            return "permissions", "Database authentication or privileges were rejected."
        if any(token in message for token in (
            "could not translate host", "connection refused", "timeout expired",
            "timed out", "network is unreachable", "server closed the connection",
            "connection to server", "connection is closed",
        )):
            return "connectivity", "Database host could not be reached or the connection was lost."
        return default, "Database driver failed without a recognized error code."
    if isinstance(error, VerificationError):
        return default, str(error)
    return default, "Unexpected verification error."


@contextmanager
def stage(name, default):
    try:
        yield
    except StageFailure:
        raise
    except Exception as error:
        category, explanation = error_category(error, default)
        raise StageFailure(f"{name} [{category}]. {explanation}") from None


def test_target():
    value = os.environ.get(VARIABLE)
    require(value, "PHASE_3B_TEST_DATABASE_URL is unavailable.")
    try:
        url = make_url(value)
        valid = (url.drivername in {"postgres", "postgresql", "postgresql+psycopg"}
                 and url.host == HOST and url.port in (None, 5432)
                 and bool(url.username and url.password and url.database)
                 and set(url.query) <= {"sslmode", "channel_binding"}
                 and url.query.get("sslmode", "require") in {"require", "verify-ca", "verify-full"}
                 and url.query.get("channel_binding", "require") in {"require", "prefer"})
    except Exception:
        raise VerificationError("The test connection string is invalid.") from None
    require(valid, "Connection rejected. A direct TLS URL for the exact disposable pooler hostname is required.")
    require(not any(name.upper().startswith("PG") for name in os.environ),
            "Unset PG-prefixed libpq environment overrides before running.")
    return url.set(drivername="postgresql+psycopg")


def guarded_engine(target):
    engine = create_engine(
        target, poolclass=NullPool, hide_parameters=True, echo=False,
        connect_args={"connect_timeout": 8, "sslmode": "verify-full", "sslrootcert": "system"},
    )

    def check_target():
        require(test_target() == target, "The disposable connection configuration changed during verification.")

    @event.listens_for(engine, "do_connect")
    def before_connect(_dialect, _record, _args, params):
        check_target()
        require(params.get("host") == HOST and not params.get("hostaddr"),
                "The effective connection target is not the approved pooler.")

    @event.listens_for(engine, "before_cursor_execute")
    def before_statement(_connection, _cursor, _statement, _params, _context, _many):
        # Includes every INSERT, UPDATE and DELETE issued by the app or fixture.
        check_target()

    return engine


def schema_checks(engine):
    with stage('Open PostgreSQL connection', 'connectivity'), engine.connect() as connection:
        with stage('Inspect Alembic revision and audit schema', 'schema'):
            require(connection.scalar(text("SELECT current_schema()")) == "public",
                    "The test database does not use the expected public schema.")
            revision = connection.scalars(text("SELECT version_num FROM public.alembic_version")).all()
            require(revision == ["0004_live_readiness"], "Alembic is not at revision 0004_live_readiness.")
            schema = inspect(connection)
            table = "live_readiness_events"
            columns = {item["name"] for item in schema.get_columns(table, schema="public")}
            require({"user_id", "event_key", "created_at", "outcome", "rules"} <= columns,
                    "Readiness audit columns are missing.")
            require(schema.get_pk_constraint(table, schema="public")["constrained_columns"] == ["user_id", "event_key"],
                    "The per-owner audit primary key is missing.")
            indexes = {entry["name"]: entry["column_names"] for entry in schema.get_indexes(table, schema="public")}
            require(indexes.get("live_readiness_recent") == ["user_id", "created_at"],
                    "The readiness history index is missing or has unexpected columns.")
            require(any(fk["constrained_columns"] == ["user_id"] and fk["referred_table"] == "users"
                        and fk["referred_columns"] == ["id"]
                        for fk in schema.get_foreign_keys(table, schema="public")),
                    "The readiness audit owner foreign key is missing.")


def paper_fingerprints(engine):
    result = {}
    with engine.begin() as connection:
        connection.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
        for table in PAPER_TABLES:
            # Names are fixed above. No paper payloads are returned to Python.
            query = text(f"""
                SELECT count(*), md5(coalesce(string_agg(digest, '' ORDER BY digest), ''))
                FROM (SELECT md5(to_jsonb(paper_row)::text) AS digest FROM public.{table} AS paper_row) AS fingerprinted
            """)
            result[table] = tuple(connection.execute(query).one())
    return result


def exercise_postgres(engine):
    from datetime import UTC, datetime
    from decimal import Decimal

    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.live_readiness import readiness_router
    from app.live_rules import TradingRules

    marker = uuid4()
    user_id = -((marker.int % 2147483647) + 1)
    owner = {"id": user_id, "email": f"phase-3b-{marker.hex}@example.invalid"}
    request_id = str(uuid4())
    body = {"quantity_btc": "0.00002"}
    headers = {"Idempotency-Key": request_id}

    class SyntheticAuth:
        def require(self, _request, *, csrf=False):
            return user_id

    def client():
        # Exercise the real router on PostgreSQL without using the real owner account.
        # Owner/CSRF enforcement is tested independently by the local regression suite.
        api = FastAPI()
        api.include_router(readiness_router(SyntheticAuth(), engine, None, None, lambda: datetime.now(UTC)))
        return TestClient(api)

    try:
        with stage('Insert synthetic account', 'SQL'), engine.begin() as connection:
            connection.execute(text("""
                INSERT INTO public.users (id, email, role, active)
                VALUES (:id, :email, 'trader', false)
            """), owner)

        with stage('Record emergency stop', 'test logic'), client() as first:
            initial = first.get(READINESS).json()
            require(initial.get("emergency_stopped") is True and initial.get("stop_recorded_at") is None,
                    "The synthetic account did not default to STOPPED.")
            stopped = first.post(READINESS + "/stop").json()
            require(stopped.get("stop_recorded_at") and stopped.get("live_trading_enabled") is False,
                    "Recording the emergency stop failed.")

        engine.dispose()
        with stage('Verify stop after restart', 'test logic'), client() as restarted:
            state = restarted.get(READINESS).json()
            require(state.get("stop_recorded_at") == stopped["stop_recorded_at"]
                    and state.get("emergency_stopped") is True and state.get("live_trading_enabled") is False,
                    "The emergency stop did not survive app reconstruction.")
            require(restarted.post(READINESS + "/activate").status_code == 404,
                    "An unexpected live readiness activation route exists.")

        ready = Barrier(2)
        rules = TradingRules(8, 2, 0, Decimal("1250"), False)

        def read_rules():
            sleep(0.2)
            return rules

        def dry_run():
            with client() as app:
                ready.wait(timeout=10)
                return app.post(READINESS + "/dry-run", headers=headers, json=body)

        with stage("Concurrent dry-run requests", "test logic"), patch(
            "app.live_readiness.fetch_trading_rules", side_effect=read_rules
        ) as market, patch(
            "app.live_readiness.fetch_balances", side_effect=VerificationError("Unexpected wallet access.")
        ), ThreadPoolExecutor(max_workers=2) as workers:
            futures = [workers.submit(dry_run) for _ in range(2)]
            responses = [future.result(timeout=30) for future in futures]
            require(sorted(response.status_code for response in responses) == [200, 409] and market.call_count == 1,
                    "Concurrent dry-runs did not produce one decision and one duplicate rejection.")
            accepted = next(response.json() for response in responses if response.status_code == 200)
            require(accepted.get("simulation_only") is True and accepted.get("live_trading_enabled") is False
                    and accepted.get("last_dry_run", {}).get("outcome") == "exchange_not_connected",
                    "The dry-run response did not fail closed for the unconnected test account.")

        with stage("Count duplicate audit records", "SQL"), engine.connect() as connection:
            count = connection.scalar(text("""
                SELECT count(*) FROM public.live_readiness_events WHERE user_id = :id AND event_key = :key
            """), {"id": user_id, "key": request_id})
            require(count == 1, "Expected exactly one audit row for the duplicate dry-run ID.")
    finally:
        with stage("Clean up synthetic fixture", "SQL"), engine.begin() as connection:
            connection.execute(text("""
                DELETE FROM public.live_readiness_events AS audit USING public.users AS account
                WHERE audit.user_id = account.id AND account.id = :id AND account.email = :email
              """), owner)
            connection.execute(text("DELETE FROM public.users WHERE id = :id AND email = :email"), owner)
            remaining = connection.scalar(text("""
                SELECT count(*) FROM public.users WHERE id = :id AND email = :email
            """), owner)
            require(remaining == 0, "The synthetic account remained after cleanup.")


def offline_regressions():
    from app.config import Settings

    # Prevent app import and test fixtures from consulting environment or dotenv settings.
    def explicit_only(_settings_cls, init_settings, **_sources):
        return (init_settings,)

    tests = Path(__file__).resolve().parent / "tests"
    with warnings.catch_warnings(), patch.object(Settings, "settings_customise_sources", side_effect=explicit_only):
        warnings.simplefilter("ignore")
        from contextlib import redirect_stderr, redirect_stdout

        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            suite = unittest.defaultTestLoader.discover(str(tests))
            result = unittest.TextTestRunner(stream=io.StringIO()).run(suite)
    require(result.testsRun > 0 and result.wasSuccessful(),
            "Offline owner, CSRF, live-disable or paper scheduler regression tests failed.")
    return result.testsRun


def main():
    engine = None
    try:
        if sys.argv[1:] == ["--offline"]:
            print(f"PASS {offline_regressions()} offline backend tests.")
            print("SKIP PostgreSQL checks in offline mode.")
            return 0
        require(not sys.argv[1:], "Use no arguments for PostgreSQL checks or --offline for local tests.")
        target = test_target()
        print("PASS Exact disposable hostname verified.")
        print(f"PASS {offline_regressions()} offline backend tests.")
        with stage("Configure PostgreSQL driver", "connectivity"):
            engine = guarded_engine(target)
        schema_checks(engine)
        print("PASS Alembic revision 0004_live_readiness, audit columns, primary key, owner FK and index.")
        with stage("Fingerprint paper records before test", "SQL"):
            before = paper_fingerprints(engine)
        if not any(count for count, _digest in before.values()):
            print("SKIP No existing paper records found for preservation comparison.")
        with stage("Exercise synthetic readiness fixture", "test logic"):
            exercise_postgres(engine)
        print("PASS Restarted stop state, disabled live trading, duplicate suppression and synthetic cleanup.")
        with stage("Compare paper fingerprints after test", "SQL"):
            require(before == paper_fingerprints(engine),
                    "Paper fingerprints changed during verification. Check for concurrent writes on the branch.")
        if any(count for count, _digest in before.values()):
            print("PASS Existing paper record counts and contents matched before and after verification.")
        print("SKIP Pre-migration baseline comparison. No pre-migration snapshot was supplied.")
        return 0
    except (VerificationError, StageFailure) as error:
        print(f"FAIL {error}")
    except KeyboardInterrupt:
        print("FAIL Verification interrupted.")
    except Exception:
        print("FAIL Verifier setup [test logic]. Unexpected verification error.")
    finally:
        if engine is not None:
            engine.dispose()
    return 1


if __name__ == "__main__":
    sys.exit(main())
