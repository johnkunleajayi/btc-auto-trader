from base64 import b64encode
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from importlib import import_module
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings
from app.exchange import MarketDataError, OrderBook
from app.exchange_accounts import credential_cipher, seal, slot_budget
from app.live_rules import TradingRules, parse_rules, validate_buy
from app.models import ExchangeAccount, LiveReadinessEvent
import test_owner

RULES = TradingRules(8, 2, 0, Decimal("1250"), True)
CAPITAL = Decimal("20000")
NOW = datetime(2026, 12, 3, tzinfo=UTC)
PATH = "/api/exchange/readiness"


def book(now=NOW, bid="99900000", ask="100000000", depth="1"):
    return OrderBook(int(now.timestamp() * 1000), ((Decimal(bid), Decimal(1)),),
                     ((Decimal(ask), Decimal(depth)),))


class RulesTests(TestCase):
    def test_rules_use_market_payload_and_reject_missing_fields(self):
        row = {"id": "btcngn", "base_unit": "BTC", "quote_unit": "NGN", "is_visible": True,
               "trading_rules": {"base_precision": 8, "quote_precision": 2, "price_precision": 0,
                                 "minimum_order_size": "1250"}}
        payload = {"status": "success", "data": [row]}
        self.assertEqual(parse_rules(payload), RULES)
        for invalid in (None, "NaN", 0, True):
            row["trading_rules"]["minimum_order_size"] = invalid
            with self.assertRaises(MarketDataError):
                parse_rules(payload)

    def test_buy_checks_precision_capital_depth_spread_and_freshness(self):
        settings = Settings(_env_file=None)
        for market, qty, balance, expected in (
            (book(), "0.00004", "10000", "capital_limit"),
            (book(), "0.00002", "2001.99", "insufficient_available_ngn"),
            (book(), "0.00001", "10000", "below_minimum_notional"),
            (book(), "0.000020001", "10000", "quantity_precision"),
            (book(ask="100000000.1"), "0.00002", "10000", "price_precision"),
            (book(depth="0.00001"), "0.00002", "10000", "insufficient_depth"),
            (book(bid="97000000"), "0.00002", "10000", "spread_limit"),
            (book(NOW - timedelta(minutes=1)), "0.00002", "10000", "stale_quote"),
        ):
            with self.subTest(expected=expected):
                self.assertEqual(validate_buy(RULES, market, Decimal(qty), CAPITAL, slot_budget(CAPITAL),
                                              Decimal(balance), NOW, settings), (expected, None))
        reason, estimate = validate_buy(RULES, book(), Decimal("0.00002"), CAPITAL, slot_budget(CAPITAL),
                                        Decimal("2002.00"), NOW, settings)
        self.assertIsNone(reason)
        self.assertEqual(estimate["estimated_fee_reserve_ngn"], "2.00")
        self.assertEqual(estimate["maximum_reserved_ngn"], "2002.00")


class ReadinessTests(TestCase):
    setUp = test_owner.OwnerTests.setUp
    client = test_owner.OwnerTests.client
    login = test_owner.OwnerTests.login

    def test_owner_csrf_stop_audit_and_duplicate_protection(self):
        key = b64encode(b"a" * 32).decode()
        self.settings.quidax_credential_key = type(self.settings.quidax_credential_key)(key)
        with Session(self.engine) as session, session.begin():
            session.add(ExchangeAccount(user_id=1, credential=seal(credential_cipher(key), 1, "fixture-key"),
                                        status="verified", live_capital_ngn=CAPITAL))
        with self.client() as client:
            self.assertEqual(client.get(PATH).status_code, 401)
            self.login(client)
            initial = client.get(PATH).json()
            self.assertTrue(initial["emergency_stopped"])
            self.assertIsNone(initial["stop_recorded_at"])
            self.assertEqual(client.post(PATH + "/stop").status_code, 403)
            headers = {"Origin": test_owner.ORIGIN, "X-CSRF-Token": client.get("/api/status").json()["csrf_token"],
                       "Idempotency-Key": str(uuid4())}
            stop = client.post(PATH + "/stop", headers=headers).json()
            self.assertEqual(client.post(PATH + "/stop", headers=headers).json(), stop)
            self.assertEqual(client.get(PATH).json()["stop_recorded_at"], stop["stop_recorded_at"])
            self.assertEqual(client.post(PATH + "/activate", headers=headers).status_code, 404)
            with patch("app.live_readiness.fetch_trading_rules", return_value=RULES) as rules, patch(
                "app.live_readiness.fetch_balances", return_value={"ngn_available": "5000"}
            ), patch("app.exchange.QuidaxMarketData.order_book", return_value=book(self.now)):
                body = {"quantity_btc": "0.00002"}
                self.assertEqual(client.post(PATH + "/dry-run", json=body).status_code, 403)
                response = client.post(PATH + "/dry-run", headers=headers, json=body)
                self.assertEqual(response.status_code, 200)
                result = response.json()
                self.assertFalse(result["live_trading_enabled"])
                self.assertTrue(result["emergency_stopped"])
                self.assertEqual(result["last_dry_run"]["outcome"], "simulation_passed")
                self.assertEqual(client.post(PATH + "/dry-run", headers=headers, json=body).status_code, 409)
                rules.assert_called_once()
            with Session(self.engine) as session:
                events = session.scalars(select(LiveReadinessEvent)).all()
                self.assertEqual({e.outcome for e in events}, {"stopped", "simulation_passed"})
                self.assertNotIn("fixture-key", str([e.rules for e in events]))
                self.assertNotIn("0.00002", str([e.rules for e in events]))
            self.now += timedelta(seconds=20)
            hidden = TradingRules(8, 2, 0, Decimal("1250"), False)
            with patch("app.live_readiness.fetch_trading_rules", return_value=hidden), patch(
                "app.live_readiness.fetch_balances", return_value={"ngn_available": "5000"}
            ), patch("app.exchange.QuidaxMarketData.order_book", return_value=book(self.now)):
                headers["Idempotency-Key"] = str(uuid4())
                result = client.post(PATH + "/dry-run", headers=headers, json=body).json()
                self.assertEqual(result["last_dry_run"]["outcome"], "simulation_passed")
                self.assertFalse(result["last_dry_run"]["rules"]["is_visible"])
                self.assertFalse(result["order_eligibility_verified"])
                self.assertFalse(result["live_trading_enabled"])
                self.assertTrue(result["emergency_stopped"])

    def test_additive_migration_retains_existing_paper_positions(self):
        from app.models import Position
        with Session(self.engine) as session, session.begin():
            session.add(Position(user_id=1, slot=1, state="open", budget_ngn=20000,
                                 target_price_ngn=Decimal("90000000")))
        with self.engine.begin() as connection:
            LiveReadinessEvent.__table__.drop(connection)
            migration = import_module("migrations.versions.0004_live_readiness")
            with Operations.context(MigrationContext.configure(connection)):
                migration.upgrade()
        with Session(self.engine) as session:
            self.assertEqual(session.scalar(select(Position)).budget_ngn, Decimal("20000"))
            self.assertEqual(session.scalars(select(LiveReadinessEvent)).all(), [])
