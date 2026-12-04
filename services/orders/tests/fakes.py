"""Stand-ins for market-data and portfolio, with the same contract as the real clients.

FakePortfolio keeps the semantics of the real service (one application per order_id, cash and
shares never negative, replays) and can be told to fail like a network does: before applying, or
after applying with the reply lost.
"""

import threading
import uuid
from collections import Counter
from datetime import date
from decimal import Decimal

from app.clients import ApplyResult, PortfolioRefused, PortfolioUnavailable, Quote
from chassis.errors import DependencyUnavailable

CAPITAL = Decimal("10000.0000")


class FakeMarketData:
    def __init__(self):
        self.closes: dict[str, Decimal] = {"AAPL": Decimal("187.254999"), "PENNY": Decimal("0.123456")}
        self.trade_date = date(2026, 12, 3)
        self.down = False
        self.calls = 0

    def latest_close(self, symbol: str) -> Quote | None:
        self.calls += 1
        if self.down:
            raise DependencyUnavailable("market-data unavailable (ConnectError)")
        close = self.closes.get(symbol)
        return None if close is None else Quote(close, self.trade_date, stale=False)

    def close(self) -> None:
        pass


class FakePortfolio:
    def __init__(self):
        self._lock = threading.Lock()
        self.cash: dict[uuid.UUID, Decimal] = {}
        self.shares: dict[tuple[uuid.UUID, str], int] = {}
        self.applied: dict[uuid.UUID, tuple] = {}  # order_id -> (request, result)
        self.calls: Counter = Counter()  # order_id -> calls received
        self.fail_before = 0  # the next N calls fail without reaching the portfolio
        self.lose_reply = 0  # the next N calls are applied, but the reply is lost
        self.refuse = False

    def open(self, user_id: uuid.UUID, cash: Decimal = CAPITAL) -> None:
        self.cash[user_id] = cash

    def apply_order(self, order_id, user_id, symbol, side, quantity, price, currency="USD") -> ApplyResult:
        with self._lock:
            self.calls[order_id] += 1
            if self.refuse:
                raise PortfolioRefused("INVALID_ARGUMENT: bad request")
            if self.fail_before:
                self.fail_before -= 1
                raise PortfolioUnavailable("portfolio unavailable (UNAVAILABLE)")
            request = (user_id, symbol, side, quantity, price)
            if order_id in self.applied:
                stored, result = self.applied[order_id]
                if stored != request:
                    raise PortfolioRefused("FAILED_PRECONDITION: order_id reused")
                result = ApplyResult(result.applied, result.reject_reason, result.cash, result.position, True)
            else:
                result = self._apply(user_id, symbol, side, quantity, price)
                self.applied[order_id] = (request, result)
            if self.lose_reply:
                self.lose_reply -= 1
                raise PortfolioUnavailable("portfolio unavailable (DEADLINE_EXCEEDED)")
            return result

    def _apply(self, user_id, symbol, side, quantity, price) -> ApplyResult:
        if user_id not in self.cash:
            return ApplyResult(False, "PORTFOLIO_NOT_FOUND", None, None, False)
        amount = price * quantity
        held = self.shares.get((user_id, symbol), 0)
        if side == "BUY" and self.cash[user_id] < amount:
            return ApplyResult(False, "INSUFFICIENT_CASH", self.cash[user_id], held, False)
        if side == "SELL" and held < quantity:
            return ApplyResult(False, "INSUFFICIENT_SHARES", self.cash[user_id], held, False)
        sign = -1 if side == "BUY" else 1
        self.cash[user_id] += sign * amount
        self.shares[(user_id, symbol)] = held - sign * quantity
        return ApplyResult(True, None, self.cash[user_id], self.shares[(user_id, symbol)], False)

    def times_applied(self, order_id) -> int:
        return 1 if order_id in self.applied else 0

    def close(self) -> None:
        pass
