import unittest
from decimal import Decimal

from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateIndex, CreateTable

from app.config import Settings
from app.exchange import BTC_NGN, MarketDataError, QuidaxMarketData
from app.main import create_app
from app.models import Base, Order, Position


class OfflineExchange:
    def order_book(self, market):
        raise MarketDataError("offline")


class FoundationTests(unittest.TestCase):
    def test_status_reports_paper_settings_without_credentials(self):
        settings = Settings(
            _env_file=None, trading_capital_ngn=Decimal("100000.03"), quidax_api_key="private"
        )
        with TestClient(create_app(settings, exchange=OfflineExchange())) as client:
            self.assertEqual(client.get("/api/health").json(), {"status": "ok", "mode": "paper"})
            response = client.get("/api/status")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["position_budget_ngn"], "20000.00")
        self.assertEqual(response.json()["position_limit"], 5)
        self.assertEqual(response.json()["target_percent"], "2")
        self.assertEqual(response.json()["engine"], "inactive")
        self.assertNotIn("private", response.text)

    def test_rejects_live_mode_and_invalid_dip(self):
        with self.assertRaises(ValidationError):
            Settings(_env_file=None, trading_mode="live")
        with self.assertRaises(ValidationError):
            Settings(_env_file=None, dip_percent=0)

    def test_postgres_schema_and_order_guards(self):
        self.assertEqual(set(Base.metadata.tables), {"positions", "orders", "trade_history", "paper_state", "paper_fills", "paper_schedule"})
        dialect = postgresql.dialect()
        for table in Base.metadata.sorted_tables:
            self.assertIn("CREATE TABLE", str(CreateTable(table).compile(dialect=dialect)))
        for table, name in (
            (Position.__table__, "one_active_position_per_slot"),
            (Order.__table__, "one_active_order_per_position_side"),
        ):
            index = next(index for index in table.indexes if index.name == name)
            self.assertIn("CREATE UNIQUE INDEX", str(CreateIndex(index).compile(dialect=dialect)))
            self.assertIn("WHERE", str(CreateIndex(index).compile(dialect=dialect)))
        self.assertTrue(Order.__table__.c.client_order_id.unique)

    def test_quidax_market_route(self):
        self.assertEqual(
            QuidaxMarketData().ticker_url(BTC_NGN),
            "https://openapi.quidax.io/exchange-open-api/api/v1/markets/tickers/btcngn",
        )
