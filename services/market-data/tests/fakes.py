"""Test doubles: a price source and a users service that answer from tables."""

from datetime import date, datetime
from decimal import Decimal

from app.source import Bar, Series


class FakeSource:
    """Answers from a table of bars per symbol, or with the error set for that symbol."""

    def __init__(self):
        self.bars: dict[str, list[Bar]] = {}
        self.errors: dict[str, Exception] = {}
        self.calls: list[tuple[str, int]] = []

    def add(self, symbol: str, *days: date, close: str = "100"):
        price = Decimal(close)
        self.bars.setdefault(symbol, []).extend(Bar(d, price, price + 1, price - 1, price, 1000) for d in days)

    def daily_bars(self, symbol: str, *, days: int) -> Series:
        self.calls.append((symbol, days))
        if symbol in self.errors:
            raise self.errors[symbol]
        bars = sorted(self.bars.get(symbol, []), key=lambda b: b.trade_date)[-days:]
        return Series(symbol, "NASDAQ", "USD", bars)


class Clock:
    def __init__(self, now: datetime):
        self.now = now

    def __call__(self):
        return self.now


class FakeUsers:
    def __init__(self):
        self.statuses: dict = {}
        self.calls = 0

    def account_status(self, user_id):
        self.calls += 1
        return self.statuses.get(user_id, "ACTIVE")
