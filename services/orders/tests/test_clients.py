"""The clients of orders: the real gRPC stack against an in-process server, HTTP with a mock transport."""

import threading
import time
import uuid
from concurrent import futures
from datetime import date
from decimal import Decimal

import grpc
import httpx
import pytest
from papertrading.portfolio.v1 import portfolio_pb2 as pb
from papertrading.portfolio.v1 import portfolio_pb2_grpc as pb_grpc

from app.clients import MarketDataClient, PortfolioClient, PortfolioRefused, PortfolioUnavailable
from chassis.circuit_breaker import CircuitBreaker
from chassis.errors import DependencyUnavailable
from chassis.grpc import from_money, to_money
from chassis.http import RetryPolicy
from chassis.logging import request_id_var

NO_WAIT = RetryPolicy(attempts=3, base_delay=0, max_delay=0, budget=10)


class ScriptedPortfolio(pb_grpc.PortfolioServiceServicer):
    """Answers with the next scripted reply: a status code to abort with, a delay, or a success."""

    def __init__(self):
        self.script: list = []
        self.requests: list = []
        self.metadata: list[dict] = []
        self.lock = threading.Lock()

    def ApplyOrder(self, request, context):
        with self.lock:
            self.requests.append(request)
            self.metadata.append(dict(context.invocation_metadata()))
            step = self.script.pop(0) if self.script else "ok"
        if isinstance(step, grpc.StatusCode):
            context.abort(step, "scripted failure")
        if isinstance(step, float):
            time.sleep(step)
        if step == "rejected":
            return pb.ApplyOrderResponse(order_id=request.order_id, outcome=pb.OUTCOME_REJECTED,
                                         reject_reason=pb.REJECT_REASON_INSUFFICIENT_CASH,
                                         cash=to_money(Decimal("5.00")), position_quantity=0)
        return pb.ApplyOrderResponse(order_id=request.order_id, outcome=pb.OUTCOME_APPLIED,
                                     cash=to_money(Decimal("8127.5")), position_quantity=10, replayed=step == "replayed")


@pytest.fixture
def server():
    servicer = ScriptedPortfolio()
    grpc_server = grpc.server(futures.ThreadPoolExecutor(4))
    pb_grpc.add_PortfolioServiceServicer_to_server(servicer, grpc_server)
    port = grpc_server.add_insecure_port("127.0.0.1:0")
    grpc_server.start()
    servicer.target = f"127.0.0.1:{port}"
    yield servicer
    grpc_server.stop(None)


def client(server, **kwargs) -> PortfolioClient:
    kwargs.setdefault("retry", NO_WAIT)
    return PortfolioClient(server.target, lambda: "service-token", **kwargs)


def apply(portfolio: PortfolioClient, order_id=None):
    return portfolio.apply_order(order_id or uuid.uuid4(), uuid.uuid4(), "AAPL", "BUY", 10, Decimal("187.25"))


def test_apply_order_sends_the_order_with_token_and_request_id(server):
    order_id = uuid.uuid4()
    token = request_id_var.set("req-42")
    try:
        result = apply(client(server), order_id)
    finally:
        request_id_var.reset(token)

    sent = server.requests[0]
    assert sent.order_id == str(order_id)
    assert sent.side == pb.SIDE_BUY
    assert from_money(sent.price) == Decimal("187.25")
    assert sent.price.currency_code == "USD"
    assert server.metadata[0]["authorization"] == "Bearer service-token"
    assert server.metadata[0]["x-request-id"] == "req-42"
    assert (result.applied, result.cash, result.position, result.replayed) == (True, Decimal("8127.5"), 10, False)


def test_a_rejection_is_an_answer(server):
    server.script = ["rejected"]
    result = apply(client(server))
    assert (result.applied, result.reject_reason, result.cash) == (False, "INSUFFICIENT_CASH", Decimal("5.00"))


@pytest.mark.parametrize("code", [grpc.StatusCode.UNAVAILABLE, grpc.StatusCode.DEADLINE_EXCEEDED])
def test_transient_failures_are_retried(server, code):
    server.script = [code, code, "replayed"]
    result = apply(client(server))
    assert len(server.requests) == 3
    assert len({r.order_id for r in server.requests}) == 1  # the same order every time
    assert result.replayed


def test_gives_up_after_the_attempts(server):
    server.script = [grpc.StatusCode.UNAVAILABLE] * 3
    with pytest.raises(PortfolioUnavailable):
        apply(client(server))
    assert len(server.requests) == 3


@pytest.mark.parametrize("code", [grpc.StatusCode.INVALID_ARGUMENT, grpc.StatusCode.FAILED_PRECONDITION])
def test_permanent_failures_are_not_retried(server, code):
    server.script = [code]
    with pytest.raises(PortfolioRefused):
        apply(client(server))
    assert len(server.requests) == 1


def test_a_slow_portfolio_hits_the_deadline(server):
    server.script = [1.0, 1.0]
    portfolio = client(server, deadline=0.2, retry=RetryPolicy(attempts=2, base_delay=0, max_delay=0, budget=10))
    started = time.monotonic()
    with pytest.raises(PortfolioUnavailable, match="DEADLINE_EXCEEDED"):
        apply(portfolio)
    assert time.monotonic() - started < 1.0  # did not wait for the slow replies


def test_an_unreachable_portfolio_opens_the_circuit():
    breaker = CircuitBreaker("portfolio", failure_threshold=2, reset_timeout=60)
    portfolio = PortfolioClient("127.0.0.1:1", lambda: "t", deadline=0.5, retry=NO_WAIT, breaker=breaker)
    with pytest.raises(PortfolioUnavailable):
        apply(portfolio)
    with pytest.raises(PortfolioUnavailable, match="circuit open"):
        apply(portfolio)  # fails at once, without a call


# --- market-data ----------------------------------------------------------------------------------


def market_data(handler) -> MarketDataClient:
    return MarketDataClient("http://market-data", lambda: "t", transport=httpx.MockTransport(handler), sleep=lambda _: None)


def test_latest_close():
    def handler(request):
        assert request.url.path == "/v1/prices/AAPL/latest"
        assert request.headers["Authorization"] == "Bearer t"
        return httpx.Response(200, json={"symbol": "AAPL", "trade_date": "2026-12-03", "close": "187.254999", "stale": False})

    quote = market_data(handler).latest_close("AAPL")
    assert (quote.close, quote.trade_date, quote.stale) == (Decimal("187.254999"), date(2026, 12, 3), False)


def test_no_price_is_none():
    assert market_data(lambda r: httpx.Response(404, json={"type": "price-not-available"})).latest_close("X") is None


def test_market_data_down_is_retried_then_unavailable():
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(503)

    with pytest.raises(DependencyUnavailable):
        market_data(handler).latest_close("AAPL")
    assert len(calls) == 3
