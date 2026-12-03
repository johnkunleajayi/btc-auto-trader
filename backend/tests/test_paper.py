from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.config import Settings
from app.exchange import MarketDataError, OrderBook, parse_book
from app.models import OWNER_EMAIL, Base, TradingSettings, User, Order, PaperFill, Trade
from app.monitor import PaperMonitor
from app.paper import PaperLedger

D = Decimal


class PaperTests(TestCase):
    def setUp(self):
        cache = Path(__file__).resolve().parents[2] / ".cache"
        cache.mkdir(exist_ok=True)
        self.directory = TemporaryDirectory(dir=cache)
        self.addCleanup(self.directory.cleanup)
        self.url = "sqlite:///" + (Path(self.directory.name) / "paper.db").as_posix()
        self.settings = Settings(_env_file=None, trading_capital_ngn=10000, database_url="")
        self.now = datetime.now(UTC) - timedelta(seconds=10)
        self.connect()
        Base.metadata.create_all(self.engine)
        with Session(self.engine) as session, session.begin():
            session.add(User(id=1, email=OWNER_EMAIL, role="owner", active=True))
            session.flush()
            session.add(TradingSettings(user_id=1, authorized_capital_ngn=10000, buying=True, selling=True, pullback_percent=2, recovery_percent=0.5))

    def connect(self):
        self.engine = create_engine(self.url)
        self.addCleanup(self.engine.dispose)
        self.ledger = PaperLedger(self.engine, self.settings, lambda: self.now)

    def book(self, mid, volume="1", advance=1):
        self.now += timedelta(seconds=advance)
        timestamp = int(self.now.timestamp() * 1000)
        return OrderBook(timestamp, ((D(mid) - 10, D(volume)),), ((D(mid) + 10, D(volume)),))

    def tick(self, mid, volume="1", advance=1):
        book = self.book(mid, volume, advance)
        self.ledger.tick(book)
        return book

    def entry(self):
        self.tick("100000")
        self.tick("98000")
        return self.tick("98500")

    def test_trade_uses_executable_prices_depth_and_fees_then_reuses_slot(self):
        self.entry()
        account = self.ledger.dashboard()
        self.assertEqual(account["open_positions"][0]["entry_ngn"], "98510.00")
        self.assertGreater(Decimal(account["open_positions"][0]["target_ngn"]), Decimal("98510"))
        self.assertGreaterEqual(D(account["cash_ngn"]), D("8000"))
        self.tick("99000")  # Executable bid stays below the net target.
        self.tick("101000", volume="0.00001")
        self.assertEqual(len(self.ledger.dashboard()["open_positions"]), 1)
        self.tick("101000")
        account = self.ledger.dashboard()
        self.assertEqual(account["open_positions"], [])
        self.assertEqual(account["trades"][0]["exit_ngn"], "100990.00")
        self.assertEqual(account["trades"][0]["exit_spread_ngn"], "20.00")
        with Session(self.engine) as session:
            trade = session.scalars(select(Trade)).one()
            orders = list(session.scalars(select(Order).order_by(Order.id)))
            self.assertEqual(len(orders), 2)
            self.assertEqual(len(list(session.scalars(select(PaperFill)))), 2)
            self.assertEqual(
                trade.net_profit_ngn,
                orders[1].filled_quote_ngn - orders[0].filled_quote_ngn - sum(o.fee_amount for o in orders),
            )
        self.assertGreater(D(account["realized_profit_ngn"]), 0)
        self.entry()
        self.assertEqual(self.ledger.dashboard()["open_positions"][0]["slot"], 1)

    def test_five_slots_one_per_signal_and_replayed_books_do_not_buy(self):
        self.tick("100000")
        midpoint = D("100000")
        for count in range(1, 7):
            low = midpoint * D("0.975")
            self.tick(low)
            midpoint = low * D("1.006")
            book = self.tick(midpoint)
            self.ledger.tick(book)
            account = self.ledger.dashboard()
            self.assertEqual(len(account["open_positions"]), min(count, 5))
            self.assertGreaterEqual(D(account["cash_ngn"]), 0)
        self.assertEqual([p["slot"] for p in account["open_positions"]], list(range(1, 6)))

    def test_restart_preserves_signal_orders_cash_and_original_capital(self):
        self.tick("100000")
        self.tick("98000")
        self.engine.dispose()
        self.connect()
        book = self.tick("98500")
        snapshot = self.ledger.dashboard()
        self.assertEqual(len(snapshot["open_positions"]), 1)
        self.engine.dispose()
        self.settings = Settings(_env_file=None, trading_capital_ngn=1)
        self.connect()
        self.assertFalse(self.ledger.tick(book))
        self.assertEqual(self.ledger.dashboard(), snapshot)
        self.tick("101000")
        self.assertEqual(len(self.ledger.dashboard()["trades"]), 1)

    def test_feed_outage_breaks_signal_and_never_reuses_last_quote(self):
        high, low, recover, stale = (
            self.book("100000"), self.book("98000"), self.book("98500"),
            self.book("110000", advance=-600),
        )

        class Exchange:
            def order_book(self, _market):
                item = next(items)
                if item is None:
                    raise MarketDataError("timed out")
                return item

        self.now += timedelta(seconds=600)
        items = iter([high, low, None, recover, stale])
        monitor = PaperMonitor(self.settings, Exchange(), self.ledger)
        monitor.poll()
        monitor.poll()
        monitor.poll()
        self.assertEqual(monitor.market_status()["status"], "unavailable")
        self.assertEqual(monitor.worker, "waiting_for_market")
        monitor.poll()
        monitor.poll()
        self.assertEqual(self.ledger.dashboard()["open_positions"], [])
        self.assertEqual(monitor.market_status()["status"], "unavailable")

    def test_gap_or_insufficient_ask_depth_skips_entry(self):
        self.tick("100000")
        self.tick("98000")
        self.tick("98500", advance=126)
        self.assertEqual(self.ledger.dashboard()["open_positions"], [])
        self.tick("100000")
        self.tick("98000")
        self.tick("98500", volume="0.00001")
        self.assertEqual(self.ledger.dashboard()["open_positions"], [])

    def test_depth_parser_and_multilevel_fill(self):
        self.tick("100000")
        self.tick("98000")
        book = self.book("98500")
        data = {"timestamp": book.timestamp_ms,
                "bids": [["98490", "1"]],
                "asks": [["98600", "1"], ["98510", "0.001"]]}
        self.assertTrue(self.ledger.tick(parse_book({"status": "success", "data": data})))
        entry = D(self.ledger.dashboard()["open_positions"][0]["entry_ngn"])
        self.assertGreater(entry, D("98510"))
        self.assertLess(entry, D("98600"))
        data["bids"] = [["99000", "1"]]
        with self.assertRaises(MarketDataError):
            parse_book({"status": "success", "data": data})
