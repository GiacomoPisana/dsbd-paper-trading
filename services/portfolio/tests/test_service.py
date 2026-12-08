"""The rules of portfolio, and the three invariants under concurrent and repeated orders."""

import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal

import pytest

from app import service
from app.models import Outcome, RejectReason, Side

CAPITAL = Decimal("10000")


def order(user_id, side=Side.BUY, quantity=10, price="100", symbol="AAPL", order_id=None):
    return service.OrderRequest(order_id or uuid.uuid4(), user_id, symbol, side, quantity, Decimal(price))


def apply(sessions, request):
    with sessions() as session:
        return service.apply_order(request, session)


@pytest.fixture
def portfolio(sessions):
    user_id = uuid.uuid4()
    with sessions() as session:
        service.open_portfolio(user_id, CAPITAL, "USD", session)
    return user_id


def state(sessions, user_id):
    with sessions() as session:
        p, positions = service.get_portfolio(user_id, session)
        return p.cash, {x.symbol: x.quantity for x in positions}, service.audit(user_id, session)["consistent"]


def test_opening_twice_returns_the_same_portfolio(sessions, portfolio):
    with sessions() as session:
        p, created = service.open_portfolio(portfolio, CAPITAL, "USD", session)
    assert not created and p.cash == CAPITAL


def test_buy_then_sell(sessions, portfolio):
    assert apply(sessions, order(portfolio, quantity=10, price="355.58")).outcome == Outcome.APPLIED
    sold = apply(sessions, order(portfolio, Side.SELL, quantity=4, price="360"))
    assert sold.outcome == Outcome.APPLIED and sold.position_after == 6
    assert state(sessions, portfolio) == (Decimal("10000") - Decimal("3555.80") + Decimal("1440"), {"AAPL": 6}, True)


def test_rejections(sessions, portfolio):
    assert apply(sessions, order(portfolio, quantity=101, price="100")).reject_reason == RejectReason.INSUFFICIENT_CASH
    assert apply(sessions, order(portfolio, Side.SELL, quantity=1)).reject_reason == RejectReason.INSUFFICIENT_SHARES
    assert apply(sessions, order(uuid.uuid4())).reject_reason == RejectReason.PORTFOLIO_NOT_FOUND
    assert state(sessions, portfolio) == (CAPITAL, {}, True)


def test_exactly_all_the_cash_can_be_spent(sessions, portfolio):
    assert apply(sessions, order(portfolio, quantity=100, price="100")).cash_after == Decimal("0")


def test_a_repeated_order_is_applied_once(sessions, portfolio):
    request = order(portfolio, quantity=10, price="100")
    first = apply(sessions, request)
    second = apply(sessions, request)
    assert not first.replayed and second.replayed and second.cash_after == first.cash_after
    assert state(sessions, portfolio)[0] == Decimal("9000")


def test_a_rejected_order_stays_rejected_on_retry(sessions, portfolio):
    request = order(portfolio, quantity=200, price="100")
    assert apply(sessions, request).outcome == Outcome.REJECTED
    apply(sessions, order(portfolio, Side.SELL, quantity=1))  # unrelated
    assert apply(sessions, request).outcome == Outcome.REJECTED


def test_order_id_reused_for_another_order(sessions, portfolio):
    request = order(portfolio)
    apply(sessions, request)
    with pytest.raises(service.OrderIdReused):
        apply(sessions, order(portfolio, quantity=11, order_id=request.order_id))


@pytest.mark.parametrize(("quantity", "price"), [(0, "1"), (-1, "1"), (1, "0"), (1, "1.00001")])
def test_invalid_orders(sessions, portfolio, quantity, price):
    with pytest.raises(service.InvalidOrder):
        apply(sessions, order(portfolio, quantity=quantity, price=price))


def test_closed_portfolio_rejects_orders(sessions, portfolio):
    with sessions() as session:
        service.close_portfolio(portfolio, session)
        service.close_portfolio(portfolio, session)  # repeatable
    assert apply(sessions, order(portfolio)).reject_reason == RejectReason.PORTFOLIO_CLOSED


def test_a_rejection_by_a_closed_portfolio_reports_the_shares_held(sessions, portfolio):
    apply(sessions, order(portfolio, quantity=6))
    with sessions() as session:
        service.close_portfolio(portfolio, session)

    result = apply(sessions, order(portfolio, quantity=10))
    assert result.reject_reason == RejectReason.PORTFOLIO_CLOSED
    assert result.position_after == 6  # what the user holds, not 0
    assert result.cash_after == CAPITAL - 600


# --- concurrency --------------------------------------------------------------------------------


def race(n, fn):
    barrier = threading.Barrier(n)

    def one(i):
        barrier.wait()
        return fn(i)

    with ThreadPoolExecutor(n) as pool:
        return list(pool.map(one, range(n)))


def test_concurrent_buys_never_overdraw(sessions, portfolio):
    # 20 different orders of 1000 USD each, at the same instant, with 10000 USD of cash.
    results = race(20, lambda i: apply(sessions, order(portfolio, quantity=10, price="100")))
    assert [r.outcome for r in results].count(Outcome.APPLIED) == 10
    assert state(sessions, portfolio) == (Decimal("0"), {"AAPL": 100}, True)


def test_concurrent_sells_never_go_below_zero_shares(sessions, portfolio):
    apply(sessions, order(portfolio, quantity=10, price="100"))
    results = race(15, lambda i: apply(sessions, order(portfolio, Side.SELL, quantity=1, price="100")))
    assert [r.outcome for r in results].count(Outcome.APPLIED) == 10
    assert state(sessions, portfolio) == (CAPITAL, {}, True)


def test_concurrent_retries_of_one_order_apply_it_once(sessions, portfolio):
    request = order(portfolio, quantity=10, price="100")
    results = race(10, lambda i: apply(sessions, request))
    assert sum(not r.replayed for r in results) == 1
    assert {r.cash_after for r in results} == {Decimal("9000")}
    assert state(sessions, portfolio)[0] == Decimal("9000")


def test_concurrent_retries_without_a_portfolio_store_one_outcome(sessions):
    request = order(uuid.uuid4())
    results = race(10, lambda i: apply(sessions, request))
    assert {r.reject_reason for r in results} == {RejectReason.PORTFOLIO_NOT_FOUND}
    assert sum(not r.replayed for r in results) == 1
