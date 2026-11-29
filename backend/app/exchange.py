import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal, DecimalException
from http.client import HTTPException
from typing import Protocol
from urllib.parse import quote
from urllib.request import Request, urlopen

BASE_URL = "https://openapi.quidax.io/exchange-open-api/api/v1"


@dataclass(frozen=True)
class Market:
    base: str
    quote: str

    @property
    def symbol(self) -> str:
        return quote((self.base + self.quote).lower(), safe="")


BTC_NGN = Market(base="BTC", quote="NGN")
Level = tuple[Decimal, Decimal]


@dataclass(frozen=True)
class OrderBook:
    timestamp_ms: int
    bids: tuple[Level, ...]
    asks: tuple[Level, ...]

    @property
    def time(self) -> datetime:
        return datetime(1970, 1, 1, tzinfo=UTC) + timedelta(milliseconds=self.timestamp_ms)

    @property
    def midpoint(self) -> Decimal:
        return (self.bids[0][0] + self.asks[0][0]) / 2

    @property
    def spread(self) -> Decimal:
        return self.asks[0][0] - self.bids[0][0]

    def fresh(self, now: datetime, max_age_seconds: int) -> bool:
        age = (now - self.time).total_seconds()
        return -5 <= age <= max_age_seconds


class MarketDataError(Exception):
    pass


class MarketDataExchange(Protocol):
    def order_book(self, market: Market) -> OrderBook: ...


def parse_book(payload: dict) -> OrderBook:
    def levels(rows: list, *, descending: bool) -> tuple[Level, ...]:
        result = []
        for price, quantity in rows:
            price, quantity = Decimal(str(price)), Decimal(str(quantity))
            if not (0 < price < Decimal("1e12") and 0 < quantity < 21000000):
                raise ValueError("Invalid depth level")
            result.append((price, quantity))
        return tuple(sorted(result, reverse=descending))

    try:
        data = payload["data"]
        timestamp = data["timestamp"]
        if payload["status"] != "success" or type(timestamp) is not int or not 0 < timestamp < 253402300799000:
            raise ValueError("Invalid depth timestamp")
        book = OrderBook(timestamp, levels(data["bids"], descending=True),
                         levels(data["asks"], descending=False))
        if not book.bids or not book.asks or book.spread <= 0:
            raise ValueError("Empty or crossed book")
        return book
    except (KeyError, TypeError, ValueError, DecimalException) as error:
        raise MarketDataError("Unsuitable Quidax order book") from error


class QuidaxMarketData:
    def ticker_url(self, market: Market) -> str:
        return f"{BASE_URL}/markets/tickers/{market.symbol}"

    def order_book(self, market: Market) -> OrderBook:
        request = Request(
            f"{BASE_URL}/markets/{market.symbol}/depth",
            headers={
                "Accept": "application/json", "Cache-Control": "no-cache",
                "User-Agent": "BTC-Auto-Trader/0.2 (public market data)",
            },
        )
        try:
            with urlopen(request, timeout=8) as response:
                payload = json.loads(response.read(131072), parse_float=Decimal)
        except (OSError, ValueError, HTTPException) as error:
            raise MarketDataError("Quidax market data unavailable") from error
        return parse_book(payload)
