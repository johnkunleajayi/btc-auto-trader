from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from threading import Event
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.config import Settings
from app.exchange import MarketDataError, OrderBook
from app.main import create_app
from app.models import OWNER_EMAIL, Base, TradingSettings, User, Order
from app.paper import PaperLedger, PositionNotOpen


class ScheduledTests(TestCase):
    def setUp(self):
        cache = Path(__file__).resolve().parents[2] / ".cache"
        cache.mkdir(exist_ok=True)
        directory = TemporaryDirectory(dir=cache)
        self.addCleanup(directory.cleanup)
        self.url = "sqlite:///" + (Path(directory.name) / "scheduled.db").as_posix()
        self.slot = datetime(2026, 11, 29, 12, tzinfo=UTC)
        self.now = self.slot + timedelta(minutes=2)
        self.mid = Decimal("100000")
        self.failure = False
        self.calls = 0
        self.engine = self.new_engine()
        Base.metadata.create_all(self.engine)
        with Session(self.engine) as session, session.begin():
            session.add(User(id=1, email=OWNER_EMAIL, role="owner", active=True))
            session.flush()
            session.add(TradingSettings(user_id=1, buying=True, selling=True, pullback_percent=2, recovery_percent=0.5))

    def new_engine(self):
        engine = create_engine(self.url)
        self.addCleanup(engine.dispose)
        return engine

    def order_book(self, _market):
        self.calls += 1
        if self.failure:
            raise MarketDataError("unavailable")
        return OrderBook(int(self.now.timestamp() * 1000),
                         ((self.mid - 10, Decimal(1)),), ((self.mid + 10, Decimal(1)),))

    def client(self, engine, *, secret="test-schedule-secret"):
        settings = Settings(_env_file=None, database_url="postgresql://unused/local", cron_secret=secret)
        with patch("app.main.database_engine", return_value=engine):
            app = create_app(settings, exchange=self, clock=lambda: self.now)
        return TestClient(app)

    def snapshot(self, client):
        with patch("app.auth.OwnerAuth.require", return_value=1):
            client.cookies.set("btc-session", "test-status-cookie")
            return client.get("/api/status").json()

    def headers(self, slot=None):
        return {
            "Authorization": "Bearer test-schedule-secret",
            "ce-vssschedulename": "paper-trading",
            "ce-vssscheduledat": (slot or self.slot).isoformat(),
        }

    def tick(self, client, slot=None):
        return client.post("/api/paper/tick", headers=self.headers(slot))

    def advance(self, mid, slots=1):
        self.slot += timedelta(minutes=15 * slots)
        self.now = self.slot + timedelta(minutes=2)
        self.mid = Decimal(mid)

    def test_authentication_timing_and_no_background_poll(self):
        with self.client(self.engine) as client:
            self.assertEqual(client.post("/api/paper/tick").status_code, 401)
            bad = {**self.headers(), "Authorization": "Bearer incorrect"}
            self.assertEqual(client.post("/api/paper/tick", headers=bad).status_code, 401)
            bad = {**self.headers(), "ce-vssscheduledat": "2026-11-29T12:00:00"}
            self.assertEqual(client.post("/api/paper/tick", headers=bad).status_code, 400)
            self.assertEqual(self.tick(client, self.slot - timedelta(minutes=30)).json()["status"], "expired")
            self.assertEqual(self.tick(client, self.slot + timedelta(minutes=15)).json()["status"], "expired")
            with patch.dict("os.environ", {"VERCEL_ENV": "preview"}):
                self.assertEqual(self.tick(client).status_code, 401)
            self.assertEqual(self.calls, 0)

    def test_overlap_restart_sale_and_balance_reconciliation(self):
        with self.client(self.engine) as client, self.client(self.new_engine()) as peer:
            self.assertEqual(self.tick(client).json()["status"], "processed")
            self.advance("98000")
            self.assertEqual(self.tick(client).json()["status"], "processed")
            self.advance("98500")
            with ThreadPoolExecutor(max_workers=2) as workers:
                results = list(workers.map(lambda c: self.tick(c).json()["status"], (client, peer)))
            self.assertCountEqual(results, ["processed", "duplicate_or_old"])
            self.assertEqual(self.calls, 3)
            state = self.snapshot(client)
            self.assertEqual(state["capital_ngn"], "100000.00")
            self.assertEqual(state["position_budget_ngn"], "20000.00")
            self.assertEqual(len(state["open_positions"]), 1)
            self.assertEqual(state["last_successful_check"], self.now.isoformat())
        with self.client(self.new_engine()) as restarted:
            self.assertEqual(self.tick(restarted).json()["status"], "duplicate_or_old")
            self.now += timedelta(seconds=21)
            self.assertEqual(self.snapshot(restarted)["quote"]["status"], "stale")
            self.advance("102000", slots=2)
            self.assertEqual(self.tick(restarted).json()["status"], "processed")
            self.assertEqual(self.tick(restarted, self.slot - timedelta(minutes=15)).json()["status"], "duplicate_or_old")
            state = self.snapshot(restarted)
            self.assertEqual(state["open_positions"], [])
            self.assertEqual(len(state["trades"]), 1)
            self.assertEqual(Decimal(state["cash_ngn"]), 100000 + Decimal(state["realized_profit_ngn"]))
        with Session(self.engine) as session:
            self.assertEqual(len(list(session.scalars(select(Order)))), 2)

    def test_failed_cycle_discards_signal_and_transaction_failure_rolls_back_slot(self):
        with self.client(self.engine) as client:
            self.assertEqual(self.tick(client).status_code, 200)
            self.advance("98000")
            self.assertEqual(self.tick(client).status_code, 200)
            self.advance("98500")
            self.failure = True
            self.assertEqual(self.tick(client).status_code, 503)
            state = self.snapshot(client)
            self.assertEqual(state["quote"]["status"], "unavailable")
            self.assertEqual(state["open_positions"], [])
            self.failure = False
            self.advance("98900")
            with patch.object(PaperLedger, "_apply_book", side_effect=SQLAlchemyError("rollback")):
                self.assertEqual(self.tick(client).status_code, 503)
            self.assertEqual(self.snapshot(client), state)
            self.assertEqual(self.tick(client).json()["status"], "processed")
            self.assertEqual(self.snapshot(client)["open_positions"], [])

    def test_custom_targets_survive_restart_and_sell_independently_at_bid(self):
        settings = Settings(_env_file=None, cron_secret="test-schedule-secret")
        ledger = PaperLedger(self.engine, settings, lambda: self.now)
        with self.client(self.engine) as client:
            for mid in ("100000", "98000", "98500", "95800", "96400"):
                self.advance(mid)
                self.assertEqual(self.tick(client).status_code, 200)
            first, second = self.snapshot(client)["open_positions"]
            ledger.set_position_target(first["id"], Decimal("110000"))
            ledger.set_position_target(second["id"], Decimal("105000"))
            ledger.set_control("selling", False)
            self.advance("110010")
            self.assertEqual(self.tick(client).status_code, 200)
            self.assertEqual(len(self.snapshot(client)["open_positions"]), 2)

        with self.client(self.new_engine()) as restarted:
            ledger.set_control("selling", True)
            self.assertEqual([p["custom_target_ngn"] for p in self.snapshot(restarted)["open_positions"]],
                             ["110000.00", "105000.00"])
            self.advance("105009")
            self.tick(restarted)
            self.assertEqual(len(self.snapshot(restarted)["open_positions"]), 2)
            self.advance("105010")
            self.tick(restarted)
            self.assertEqual(self.tick(restarted).json()["status"], "duplicate_or_old")
            self.assertEqual([p["slot"] for p in self.snapshot(restarted)["open_positions"]], [1])
            self.advance("110010")
            self.tick(restarted)
            self.assertEqual(len(self.snapshot(restarted)["trades"]), 2)

    def test_sell_commit_precedes_concurrent_target_update(self):
        settings = Settings(_env_file=None, cron_secret="test-schedule-secret")
        ledger = PaperLedger(self.engine, settings, lambda: self.now)
        peer = PaperLedger(self.new_engine(), settings, lambda: self.now)
        with self.client(self.engine) as client:
            for mid in ("100000", "98000", "98500"):
                self.advance(mid)
                self.tick(client)
            position = self.snapshot(client)["open_positions"][0]
            ledger.set_position_target(position["id"], Decimal("101000"))
            self.advance("101010")
            visit, release, edit_started = Event(), Event(), Event()

            def fetch():
                visit.set()
                if not release.wait(3):
                    raise AssertionError("Concurrent edit was not started")
                return self.order_book(None)

            def edit():
                edit_started.set()
                peer.set_position_target(position["id"], Decimal("105000"))

            with ThreadPoolExecutor(max_workers=2) as workers:
                tick = workers.submit(ledger.scheduled_tick, int(self.slot.timestamp()), fetch)
                try:
                    self.assertTrue(visit.wait(3))
                    change = workers.submit(edit)
                    self.assertTrue(edit_started.wait(3))
                finally:
                    release.set()
                self.assertEqual(tick.result(timeout=5), "processed")
                with self.assertRaises(PositionNotOpen):
                    change.result(timeout=5)
            self.assertEqual(len(self.snapshot(client)["trades"]), 1)

    def test_capital_decrease_serializes_with_buy_and_blocks_future_exposure(self):
        settings = Settings(_env_file=None, cron_secret="test-schedule-secret")
        ledger = PaperLedger(self.engine, settings, lambda: self.now)
        peer = PaperLedger(self.new_engine(), settings, lambda: self.now)
        with self.client(self.engine) as client:
            for mid in ("100000", "98000"):
                self.advance(mid)
                self.assertEqual(self.tick(client).status_code, 200)
            self.advance("98500")
            engine_locked, edit_started = Event(), Event()

            def fetch():
                engine_locked.set()
                if not edit_started.wait(3):
                    raise AssertionError("Concurrent edit was not started")
                return self.order_book(None)

            def reduce():
                edit_started.set()
                return peer.set_allocation(Decimal("10000"))

            with ThreadPoolExecutor(max_workers=2) as workers:
                tick = workers.submit(ledger.scheduled_tick, int(self.slot.timestamp()), fetch)
                self.assertTrue(engine_locked.wait(3))
                change = workers.submit(reduce)
                self.assertEqual(tick.result(timeout=5), "processed")
                self.assertTrue(change.result(timeout=5)["allocation_overcommitted"])

            first = self.snapshot(client)["open_positions"][0]
            ledger.set_position_target(first["id"], Decimal("110000"))
            for mid in ("95800", "96400"):
                self.advance(mid)
                self.tick(client)
            status = self.snapshot(client)
            self.assertEqual(status["decision"]["buying"], "authorized_capital_exceeded")
            self.assertEqual(len(status["open_positions"]), 1)
            self.assertEqual(status["open_positions"][0]["custom_target_ngn"], "110000.00")
            with Session(self.engine) as session:
                from app.models import Position
                self.assertEqual(session.get(Position, first["id"]).budget_ngn, 20000)

        with self.client(self.new_engine()) as restarted:
            status = self.snapshot(restarted)
            self.assertEqual(status["authorized_capital_ngn"], "10000.00")
            self.assertEqual(status["position_budget_ngn"], "2000.00")
            self.assertEqual(status["allocation_remaining_ngn"], "0.00")
