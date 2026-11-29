import logging
from datetime import UTC, datetime
from threading import Event

from sqlalchemy.exc import SQLAlchemyError

from .config import Settings
from .exchange import BTC_NGN, MarketDataError, MarketDataExchange, OrderBook
from .paper import PaperLedger

logger = logging.getLogger(__name__)


class PaperMonitor:
    def __init__(self, settings: Settings, exchange: MarketDataExchange, ledger: PaperLedger | None):
        self.settings = settings
        self.exchange = exchange
        self.ledger = ledger
        self.quote: OrderBook | None = None
        self.feed = "connecting"
        self.worker = "starting" if ledger else "inactive"
        self.stop = Event()
        self.reset_window = False

    def poll(self):
        try:
            book = self.exchange.order_book(BTC_NGN)
            now = datetime.now(UTC)
            if not book.fresh(now, self.settings.max_quote_age_seconds):
                raise MarketDataError("Stale Quidax depth")
            if self.quote and book.timestamp_ms < self.quote.timestamp_ms:
                raise MarketDataError("Out-of-order Quidax depth")
        except MarketDataError:
            self.feed = "unavailable"
            if self.ledger:
                self.ledger.interrupt()
                self.worker = "waiting_for_market"
            return

        self.quote = book
        self.feed = "fresh"
        if self.ledger:
            if self.reset_window:
                self.ledger.interrupt()
                self.reset_window = False
            self.ledger.tick(book)
            self.worker = "running" if (
                book.spread * 100 <= book.midpoint * self.settings.max_spread_percent
            ) else "waiting_for_market"

    def run(self):
        while not self.stop.is_set():
            try:
                self.poll()
            except SQLAlchemyError as error:
                self.reset_window = True
                if self.worker != "database_unavailable":
                    logger.warning("Paper database unavailable (%s)", type(error).__name__)
                self.worker = "database_unavailable"
            self.stop.wait(self.settings.lookback_poll_seconds)

    def market_status(self) -> dict:
        book = self.quote
        feed = self.feed
        if feed == "fresh" and book and not book.fresh(
            datetime.now(UTC), self.settings.max_quote_age_seconds + self.settings.lookback_poll_seconds
        ):
            feed = "stale"
        return {
            "status": feed,
            "as_of": book.time.isoformat() if book else None,
            "mid_ngn": format(book.midpoint, ".2f") if book else None,
            "bid_ngn": format(book.bids[0][0], ".2f") if book else None,
            "ask_ngn": format(book.asks[0][0], ".2f") if book else None,
            "spread_ngn": format(book.spread, ".2f") if book else None,
        }
