"""The rules of orders, against a real PostgreSQL, with fake market-data and portfolio."""

import logging
import uuid
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal

import pytest
from sqlalchemy import text

from app.models import OrderStatus, Side
from app.service import IdempotencyKeyReused, OrderRequest, execution_price
from chassis.logging import request_id_var

BUY_10 = OrderRequest("AAPL", Side.BUY, 10)


@pytest.fixture
def owner(portfolio):
    user_id = uuid.uuid4()
    portfolio.open(user_id)
    return user_id


def make_due(engine):
    """Fast-forward: every pending order is due now, as if its lease or backoff had expired."""
    with engine.begin() as connection:
        connection.execute(text("UPDATE orders SET next_attempt_at = now() - interval '1 second' WHERE status = 'PENDING'"))


# --- price --------------------------------------------------------------------------------------


@pytest.mark.parametrize("close, price", [
    ("187.254999", "187.25"),
    ("187.255000", "187.26"),  # half-even: to the even cent
    ("187.245000", "187.24"),
    ("1.000000", "1.00"),
    ("0.123456", "0.1235"),  # below 1 USD: 4 decimals
])
def test_execution_price_is_rounded_to_the_tick(close, price):
    assert execution_price(Decimal(close)) == Decimal(price)


# --- outcomes -----------------------------------------------------------------------------------


def test_a_buy_is_executed_at_the_last_close(orders, owner, portfolio, market_data):
    order, created = orders.place(owner, "k1", BUY_10)

    assert created
    assert order.status == OrderStatus.EXECUTED
    assert order.price == Decimal("187.25")
    assert order.price_date == market_data.trade_date
    assert order.amount == Decimal("1872.50")
    assert order.cash_after == Decimal("8127.50")
    assert order.position_after == 10
    assert portfolio.cash[owner] == Decimal("8127.50")


def test_a_sell_is_executed(orders, owner, portfolio):
    orders.place(owner, "buy", BUY_10)
    order, _ = orders.place(owner, "sell", OrderRequest("AAPL", Side.SELL, 4))

    assert order.status == OrderStatus.EXECUTED
    assert order.position_after == 6
    assert portfolio.cash[owner] == Decimal("10000") - 6 * Decimal("187.25")


def test_a_symbol_without_price_is_rejected_without_calling_portfolio(orders, owner, portfolio):
    order, _ = orders.place(owner, "k1", OrderRequest("NOPE", Side.BUY, 1))

    assert (order.status, order.reject_reason) == (OrderStatus.REJECTED, "NO_PRICE")
    assert order.price is None
    assert not portfolio.calls


@pytest.mark.parametrize("request_, reason", [
    (OrderRequest("AAPL", Side.BUY, 1000), "INSUFFICIENT_CASH"),
    (OrderRequest("AAPL", Side.SELL, 1), "INSUFFICIENT_SHARES"),
])
def test_portfolio_rejections_are_stored(orders, owner, request_, reason):
    order, _ = orders.place(owner, "k1", request_)

    assert (order.status, order.reject_reason) == (OrderStatus.REJECTED, reason)
    assert order.price == Decimal("187.25")  # the price it was evaluated at


def test_an_order_without_portfolio_is_rejected(orders):
    order, _ = orders.place(uuid.uuid4(), "k1", BUY_10)
    assert order.reject_reason == "PORTFOLIO_NOT_FOUND"


def test_an_order_refused_by_portfolio_is_rejected_as_invalid(orders, owner, portfolio):
    portfolio.refuse = True
    order, _ = orders.place(owner, "k1", BUY_10)
    assert (order.status, order.reject_reason) == (OrderStatus.REJECTED, "INVALID_ORDER")


# --- invariant 2: repeated requests ---------------------------------------------------------------


def test_a_repeated_request_returns_the_same_order(orders, owner, portfolio):
    first, created_first = orders.place(owner, "k1", BUY_10)
    again, created_again = orders.place(owner, "k1", BUY_10)

    assert (created_first, created_again) == (True, False)
    assert again.id == first.id
    assert portfolio.calls[first.id] == 1  # the repeat did not even reach portfolio
    assert portfolio.cash[owner] == Decimal("8127.50")


def test_the_same_key_for_a_different_order_is_refused(orders, owner):
    orders.place(owner, "k1", BUY_10)
    with pytest.raises(IdempotencyKeyReused):
        orders.place(owner, "k1", OrderRequest("AAPL", Side.BUY, 11))


def test_keys_are_per_user(orders, owner, portfolio):
    other = uuid.uuid4()
    portfolio.open(other)
    mine, _ = orders.place(owner, "same-key", BUY_10)
    theirs, created = orders.place(other, "same-key", BUY_10)
    assert created and theirs.id != mine.id


def test_concurrent_repeats_create_one_order_applied_once(orders, owner, portfolio):
    with ThreadPoolExecutor(10) as pool:
        results = list(pool.map(lambda _: orders.place(owner, "k1", BUY_10), range(10)))

    assert len({order.id for order, _ in results}) == 1
    assert sum(created for _, created in results) == 1
    assert portfolio.cash[owner] == Decimal("8127.50")  # 10 shares bought once, not 10 times


def test_concurrent_orders_never_overdraw(orders, owner, portfolio):
    # cash for 5 orders of 10 shares at 187.25 (1872.50 each), 12 placed at once
    with ThreadPoolExecutor(12) as pool:
        results = list(pool.map(lambda i: orders.place(owner, f"k{i}", BUY_10)[0], range(12)))

    executed = [o for o in results if o.status == OrderStatus.EXECUTED]
    assert len(executed) == 5
    assert all(o.reject_reason == "INSUFFICIENT_CASH" for o in results if o.status == OrderStatus.REJECTED)
    assert portfolio.cash[owner] == Decimal("10000") - 5 * Decimal("1872.50")


# --- failures and the worker --------------------------------------------------------------------


def test_market_data_down_leaves_the_order_pending_until_it_returns(orders, owner, portfolio, market_data, engine):
    market_data.down = True
    order, _ = orders.place(owner, "k1", BUY_10)
    assert order.status == OrderStatus.PENDING
    assert order.price is None
    assert not portfolio.calls

    market_data.down = False
    make_due(engine)
    assert orders.run_pending() == 1

    order = orders.get(owner, order.id)
    assert order.status == OrderStatus.EXECUTED


def test_an_order_unpriced_for_too_long_is_rejected(orders, owner, portfolio, market_data, engine):
    market_data.down = True
    order, _ = orders.place(owner, "k1", BUY_10)
    with engine.begin() as connection:
        connection.execute(text("UPDATE orders SET created_at = now() - interval '1 hour'"))
    make_due(engine)
    orders.run_pending()

    order = orders.get(owner, order.id)
    assert (order.status, order.reject_reason) == (OrderStatus.REJECTED, "PRICE_UNAVAILABLE")
    assert not portfolio.calls  # safe to reject: portfolio never saw it


def test_a_lost_reply_is_retried_with_the_same_price_and_applied_once(orders, owner, portfolio, market_data, engine):
    portfolio.lose_reply = 1  # applied by portfolio, but orders never hears back
    order, _ = orders.place(owner, "k1", BUY_10)
    assert order.status == OrderStatus.PENDING
    assert order.price == Decimal("187.25")  # fixed before the call
    assert portfolio.cash[owner] == Decimal("8127.50")  # it did happen

    market_data.closes["AAPL"] = Decimal("200")  # the market moved: the retry must not reprice
    make_due(engine)
    orders.run_pending()

    order = orders.get(owner, order.id)
    assert order.status == OrderStatus.EXECUTED
    assert order.price == Decimal("187.25")
    assert portfolio.calls[order.id] == 2
    assert portfolio.cash[owner] == Decimal("8127.50")  # applied once (invariant 2)


def test_portfolio_down_is_retried_with_backoff(orders, owner, portfolio, engine):
    portfolio.fail_before = 2
    order, _ = orders.place(owner, "k1", BUY_10)
    assert order.status == OrderStatus.PENDING

    make_due(engine)
    orders.run_pending()
    order = orders.get(owner, order.id)
    assert order.status == OrderStatus.PENDING

    make_due(engine)
    orders.run_pending()
    with engine.connect() as connection:
        attempts = connection.execute(text("SELECT attempts FROM orders")).scalar()
    assert orders.get(owner, order.id).status == OrderStatus.EXECUTED
    assert attempts == 2


def test_the_client_retry_pushes_a_pending_order(orders, owner, portfolio, engine):
    portfolio.fail_before = 1
    order, _ = orders.place(owner, "k1", BUY_10)
    assert order.status == OrderStatus.PENDING

    make_due(engine)
    again, created = orders.place(owner, "k1", BUY_10)
    assert not created
    assert again.status == OrderStatus.EXECUTED


def test_the_worker_logs_under_the_request_id_of_the_order(orders, owner, portfolio, engine):
    portfolio.fail_before = 1
    token = request_id_var.set("client-req-7")
    try:
        orders.place(owner, "k1", BUY_10)
    finally:
        request_id_var.reset(token)

    seen = []

    class Capture(logging.Handler):
        def emit(self, record):
            seen.append((record.getMessage(), request_id_var.get()))

    logger = logging.getLogger("app.service")
    handler, level = Capture(), logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    try:
        make_due(engine)
        orders.run_pending()  # a pass of the worker: no request of its own
    finally:
        logger.removeHandler(handler)
        logger.setLevel(level)

    assert ("order executed", "client-req-7") in seen


def test_an_order_being_processed_is_not_taken_by_the_worker(orders, owner, portfolio):
    portfolio.fail_before = 1
    orders.place(owner, "k1", BUY_10)  # pending, with its backoff in the future
    assert orders.run_pending() == 0


def test_an_order_left_half_way_by_a_crash_is_completed(orders, owner, portfolio, engine):
    # The replica that received it stopped right after writing it: PENDING, no price, lease expired.
    with engine.begin() as connection:
        connection.execute(text(
            "INSERT INTO orders (id, user_id, idempotency_key, request_hash, symbol, side, quantity, status, attempts,"
            " next_attempt_at) VALUES (:id, :user, 'k1', 'h', 'AAPL', 'BUY', 10, 'PENDING', 0, now() - interval '1 s')"
        ), {"id": uuid.uuid4(), "user": owner})

    assert orders.run_pending() == 1
    assert portfolio.cash[owner] == Decimal("8127.50")


def test_replicas_never_claim_the_same_order(orders, owner, portfolio, market_data, engine):
    market_data.down = True
    for i in range(20):
        orders.place(owner, f"k{i}", BUY_10)
    make_due(engine)

    with ThreadPoolExecutor(4) as pool:
        claimed = list(pool.map(lambda _: orders.claim_due(10), range(4)))

    ids = [order_id for batch in claimed for order_id, _ in batch]
    assert len(ids) == 20
    assert len(set(ids)) == 20
