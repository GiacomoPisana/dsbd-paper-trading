"""The rules of portfolio. They know neither HTTP, nor gRPC, nor SQL strings.

How the three invariants hold, also with concurrent and repeated requests, on any replica:

1. Non-negative balances: every order of a user locks the row of their portfolio
   (SELECT ... FOR UPDATE) before reading cash and positions, so two orders of the same user are
   applied one after the other and the second sees the result of the first. CHECK constraints on
   cash and quantity are a second line of defence: the database refuses a negative balance.
2. One application per order: the order_id is the primary key of applied_orders, written in the
   same transaction as the change of cash. A repeated order_id finds its row (under the same lock)
   and gets the stored outcome; two attempts racing on an order of a user without a portfolio
   collide on the primary key, and the loser reads the winner's row.
3. Conservation of cash: cash changes only here, by exactly the amount stored with the order, in
   the same transaction; audit() recomputes it from the stored orders.
"""

import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal

from sqlalchemy import case, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models import AppliedOrder, Outcome, Portfolio, PortfolioStatus, Position, RejectReason, Side
from chassis.errors import NotFound

log = logging.getLogger(__name__)

PRECISION = Decimal("0.0001")  # 4 decimals, as stored


class InvalidOrder(ValueError):
    """The request is malformed: no point in retrying it."""


class OrderIdReused(Exception):
    """The order_id was already used for a different order."""


class PortfolioNotFound(NotFound):
    type, title = "portfolio-not-found", "Portfolio Not Found"


@dataclass(frozen=True)
class OrderRequest:
    order_id: uuid.UUID
    user_id: uuid.UUID
    symbol: str
    side: Side
    quantity: int
    price: Decimal

    def validate(self) -> None:
        if self.quantity <= 0:
            raise InvalidOrder("quantity must be a positive number of whole shares")
        if self.price <= 0:
            raise InvalidOrder("price must be positive")
        if self.price != self.price.quantize(PRECISION):
            raise InvalidOrder("price must have at most 4 decimals")
        if not self.symbol or len(self.symbol) > 16:
            raise InvalidOrder("invalid symbol")


@dataclass(frozen=True)
class OrderResult:
    order_id: uuid.UUID
    outcome: Outcome
    reject_reason: RejectReason | None
    cash_after: Decimal | None
    position_after: int | None
    replayed: bool


# --- portfolios ---------------------------------------------------------------------------------


def open_portfolio(user_id: uuid.UUID, capital: Decimal, currency: str, session: Session) -> tuple[Portfolio, bool]:
    """Open the portfolio of a user, once: a second request returns the same one (idempotent)."""
    created = session.execute(
        insert(Portfolio)
        .values(user_id=user_id, status=PortfolioStatus.OPEN, currency=currency, initial_capital=capital, cash=capital)
        .on_conflict_do_nothing(index_elements=[Portfolio.user_id])
        .returning(Portfolio.user_id)
    ).first() is not None
    session.commit()
    if created:
        log.info("portfolio opened", extra={"user_id": str(user_id)})
    return session.get(Portfolio, user_id), created


def get_portfolio(user_id: uuid.UUID, session: Session) -> tuple[Portfolio, list[Position]]:
    portfolio = session.get(Portfolio, user_id)
    if portfolio is None:
        raise PortfolioNotFound("no portfolio for this user")
    positions = list(
        session.scalars(select(Position).where(Position.user_id == user_id, Position.quantity > 0).order_by(Position.symbol))
    )
    return portfolio, positions


def close_portfolio(user_id: uuid.UUID, session: Session) -> Portfolio | None:
    """Close the portfolio when its account is closed; repeatable, and a no-op without a portfolio.

    The row and its history stay: the records of a closed account are kept, and orders arriving
    afterwards are rejected with PORTFOLIO_CLOSED.
    """
    portfolio = session.get(Portfolio, user_id, with_for_update=True)  # waits for an order in progress
    if portfolio is not None and portfolio.status == PortfolioStatus.OPEN:
        portfolio.status = PortfolioStatus.CLOSED
        portfolio.closed_at = datetime.now(UTC)
        log.info("portfolio closed", extra={"user_id": str(user_id)})
    session.commit()
    return portfolio


def audit(user_id: uuid.UUID, session: Session) -> dict:
    """Invariant 3: cash = initial capital - executed buys + executed sells."""
    portfolio = session.get(Portfolio, user_id)
    if portfolio is None:
        raise PortfolioNotFound("no portfolio for this user")
    applied = AppliedOrder.outcome == Outcome.APPLIED
    buys, sells, count = session.execute(
        select(
            func.coalesce(func.sum(case((applied & (AppliedOrder.side == Side.BUY), AppliedOrder.amount))), 0),
            func.coalesce(func.sum(case((applied & (AppliedOrder.side == Side.SELL), AppliedOrder.amount))), 0),
            func.count().filter(applied),
        ).where(AppliedOrder.user_id == user_id)
    ).one()
    expected = portfolio.initial_capital - buys + sells
    return {
        "initial_capital": portfolio.initial_capital,
        "executed_buys": buys,
        "executed_sells": sells,
        "orders_applied": count,
        "expected_cash": expected,
        "cash": portfolio.cash,
        "consistent": expected == portfolio.cash,
    }


# --- orders -------------------------------------------------------------------------------------


def apply_order(order: OrderRequest, session: Session) -> OrderResult:
    """Apply an order at most once; see the module docstring for why it is safe."""
    order.validate()
    try:
        return _apply(order, session)
    except IntegrityError:
        # Only reachable when two attempts of the same order raced without a portfolio row to lock:
        # the other attempt stored the outcome first. Its row is the answer.
        session.rollback()
        stored = session.get(AppliedOrder, order.order_id)
        if stored is None:
            raise
        return _replay(stored, order)


def _apply(order: OrderRequest, session: Session) -> OrderResult:
    # 1. Lock the portfolio: from here to the commit, no other order of this user runs.
    portfolio = session.scalar(select(Portfolio).where(Portfolio.user_id == order.user_id).with_for_update())

    # 2. Under the lock, a known order_id is a repeated request: answer as the first time.
    stored = session.get(AppliedOrder, order.order_id)
    if stored is not None:
        session.rollback()
        return _replay(stored, order)

    amount = (order.price * order.quantity).quantize(PRECISION)
    position = None
    reason = None
    if portfolio is None:
        reason = RejectReason.PORTFOLIO_NOT_FOUND
    else:
        # Read also when the order is rejected: the reply reports the shares actually held.
        position = session.get(Position, (order.user_id, order.symbol))
        held = position.quantity if position else 0
        if portfolio.status != PortfolioStatus.OPEN:
            reason = RejectReason.PORTFOLIO_CLOSED
        elif order.side == Side.BUY and portfolio.cash < amount:
            reason = RejectReason.INSUFFICIENT_CASH
        elif order.side == Side.SELL and held < order.quantity:
            reason = RejectReason.INSUFFICIENT_SHARES

    # 3. Apply, and record the outcome in the same transaction.
    if reason is None:
        if position is None:
            position = Position(user_id=order.user_id, symbol=order.symbol, quantity=0)
            session.add(position)
        if order.side == Side.BUY:
            portfolio.cash -= amount
            position.quantity += order.quantity
        else:
            portfolio.cash += amount
            position.quantity -= order.quantity

    record = AppliedOrder(
        order_id=order.order_id,
        user_id=order.user_id,
        symbol=order.symbol,
        side=order.side,
        quantity=order.quantity,
        price=order.price,
        amount=amount,
        outcome=Outcome.APPLIED if reason is None else Outcome.REJECTED,
        reject_reason=reason,
        cash_after=portfolio.cash if portfolio is not None else None,
        position_after=position.quantity if position is not None else (0 if portfolio is not None else None),
    )
    session.add(record)
    session.commit()
    log.info(
        "order applied" if reason is None else "order rejected",
        extra={"order_id": str(order.order_id), "user_id": str(order.user_id), "side": order.side,
               "symbol": order.symbol, "quantity": order.quantity, "amount": str(amount),
               "reason": reason and reason.value},
    )
    return _result(record, replayed=False)


def _replay(stored: AppliedOrder, order: OrderRequest) -> OrderResult:
    same = (
        stored.user_id == order.user_id
        and stored.symbol == order.symbol
        and stored.side == order.side
        and stored.quantity == order.quantity
        and stored.price == order.price
    )
    if not same:
        raise OrderIdReused(f"order {order.order_id} was already used for a different order")
    log.info("order replayed", extra={"order_id": str(order.order_id), "outcome": stored.outcome})
    return _result(stored, replayed=True)


def _result(record: AppliedOrder, *, replayed: bool) -> OrderResult:
    return OrderResult(
        order_id=record.order_id,
        outcome=Outcome(record.outcome),
        reject_reason=RejectReason(record.reject_reason) if record.reject_reason else None,
        cash_after=record.cash_after,
        position_after=record.position_after,
        replayed=replayed,
    )
