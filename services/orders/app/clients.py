"""The two services orders calls to execute an order: market-data for the price, portfolio to apply it.

Both calls carry the service token of orders and the request id. What each failure means for the
order is decided by the caller (service.py); here failures are only sorted into two kinds:
transient (try again later) and permanent (trying again gives the same answer).
"""

import logging
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

import grpc
import httpx
from papertrading.portfolio.v1 import portfolio_pb2 as pb
from papertrading.portfolio.v1 import portfolio_pb2_grpc as pb_grpc

from chassis.circuit_breaker import CircuitBreaker, CircuitOpenError
from chassis.errors import DependencyUnavailable
from chassis.grpc import ClientInterceptor, from_money, to_money
from chassis.http import ResilientClient, RetryPolicy

log = logging.getLogger(__name__)


# --- market-data --------------------------------------------------------------------------------


@dataclass(frozen=True)
class Quote:
    close: Decimal
    trade_date: date
    stale: bool  # the collection is behind: the close is older than the last session


class MarketDataClient:
    def __init__(self, base_url: str, token: Callable[[], str], timeout: float = 2.0, *,
                 transport: httpx.BaseTransport | None = None, sleep: Callable[[float], None] = time.sleep):
        self._http = ResilientClient(
            "market-data",
            base_url,
            timeout=timeout,
            retry=RetryPolicy(attempts=3, base_delay=0.2, budget=5.0),  # a GET: safe to repeat
            breaker=CircuitBreaker("market-data", failure_threshold=5, reset_timeout=30),
            token=token,
            transport=transport,
            sleep=sleep,
        )

    def latest_close(self, symbol: str) -> Quote | None:
        """The last close of the symbol, or None if market-data has no price for it.

        Raises DependencyUnavailable when market-data cannot answer now.
        """
        response = self._http.get(f"/v1/prices/{symbol}/latest")
        if response.status_code == 404:
            return None
        if response.status_code != 200:
            # 401/403/422: a configuration problem of this deployment, not of the order
            log.error("unexpected reply from market-data", extra={"status": response.status_code, "symbol": symbol})
            raise DependencyUnavailable(f"market-data replied {response.status_code}")
        body = response.json()
        return Quote(Decimal(body["close"]), date.fromisoformat(body["trade_date"]), bool(body["stale"]))

    def close(self) -> None:
        self._http.close()


# --- portfolio (gRPC) ---------------------------------------------------------------------------


class PortfolioUnavailable(Exception):
    """No answer from portfolio: the order may or may not have been applied. Retry it, same order_id."""


class PortfolioRefused(Exception):
    """portfolio refused the call itself (malformed request, order_id reused): retrying will not help."""


@dataclass(frozen=True)
class ApplyResult:
    applied: bool
    reject_reason: str | None  # INSUFFICIENT_CASH, INSUFFICIENT_SHARES, PORTFOLIO_NOT_FOUND, PORTFOLIO_CLOSED
    cash: Decimal | None
    position: int | None
    replayed: bool


SIDES = {"BUY": pb.SIDE_BUY, "SELL": pb.SIDE_SELL}
# Status codes worth another attempt: the call did not get an answer, or got one about a passing condition.
TRANSIENT = frozenset({
    grpc.StatusCode.UNAVAILABLE,
    grpc.StatusCode.DEADLINE_EXCEEDED,
    grpc.StatusCode.RESOURCE_EXHAUSTED,
    grpc.StatusCode.UNAUTHENTICATED,  # e.g. the token expired in flight: the next call gets a new one
    grpc.StatusCode.INTERNAL,
    grpc.StatusCode.UNKNOWN,
    grpc.StatusCode.CANCELLED,
})


class PortfolioClient:
    """ApplyOrder with a deadline, retries and a circuit breaker.

    Retrying is safe because ApplyOrder is idempotent on the order_id: if the first attempt was
    applied and only its reply was lost, the retry gets the stored outcome (replayed=true) and the
    portfolio is not touched again.
    """

    def __init__(self, target: str, token: Callable[[], str], *, deadline: float = 3.0,
                 retry: RetryPolicy = RetryPolicy(attempts=3, base_delay=0.2, budget=15.0),
                 breaker: CircuitBreaker | None = None, sleep: Callable[[float], None] = time.sleep):
        # One channel per process: it keeps one HTTP/2 connection, multiplexing every call.
        self._channel = grpc.intercept_channel(grpc.insecure_channel(target), ClientInterceptor(token))
        self._stub = pb_grpc.PortfolioServiceStub(self._channel)
        self._deadline = deadline
        self._retry = retry
        self._breaker = breaker or CircuitBreaker("portfolio", failure_threshold=5, reset_timeout=30)
        self._sleep = sleep

    def apply_order(self, order_id: uuid.UUID, user_id: uuid.UUID, symbol: str, side: str, quantity: int,
                    price: Decimal, currency: str = "USD") -> ApplyResult:
        request = pb.ApplyOrderRequest(
            order_id=str(order_id), user_id=str(user_id), symbol=symbol, side=SIDES[side],
            quantity=quantity, price=to_money(price, currency),
        )
        started = time.monotonic()
        attempt = 0
        while True:
            attempt += 1
            try:
                self._breaker.before_call()
            except CircuitOpenError as exc:
                raise PortfolioUnavailable("portfolio unavailable (circuit open)") from exc
            try:
                response = self._stub.ApplyOrder(request, timeout=self._deadline)
            except grpc.RpcError as exc:
                code = exc.code()
                if code not in TRANSIENT:
                    self._breaker.record_success()  # portfolio answered: it is up
                    raise PortfolioRefused(f"{code.name}: {exc.details()}") from exc
                failure = code.name
            except DependencyUnavailable as exc:  # no service token: users is down
                raise PortfolioUnavailable(str(exc)) from exc
            else:
                self._breaker.record_success()
                return _result(response)

            self._breaker.record_failure()
            delay = self._retry.delay(attempt)
            if attempt >= self._retry.attempts or time.monotonic() - started + delay > self._retry.budget:
                log.warning("ApplyOrder failed, giving up for now",
                            extra={"order_id": str(order_id), "attempt": attempt, "failure": failure})
                raise PortfolioUnavailable(f"portfolio unavailable ({failure})")
            log.info("ApplyOrder failed, retrying",
                     extra={"order_id": str(order_id), "attempt": attempt, "failure": failure, "delay_s": round(delay, 3)})
            self._sleep(delay)

    def close(self) -> None:
        self._channel.close()


def _result(response: pb.ApplyOrderResponse) -> ApplyResult:
    applied = response.outcome == pb.OUTCOME_APPLIED
    reason = None if applied else pb.RejectReason.Name(response.reject_reason).removeprefix("REJECT_REASON_")
    return ApplyResult(
        applied=applied,
        reject_reason=reason,
        cash=from_money(response.cash) if response.HasField("cash") else None,
        position=response.position_quantity,
        replayed=response.replayed,
    )
