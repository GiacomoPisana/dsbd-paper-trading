"""The rules of orders: receive an order once, price it, have portfolio apply it, store the outcome.

The life of an order:

    POST /v1/orders ──► PENDING ──► price fixed ──► ApplyOrder ──► EXECUTED / REJECTED
                           │             │                │
                           │             │                └─ no answer: stays PENDING, retried
                           │             └─ no price for the symbol: REJECTED (NO_PRICE)
                           └─ market-data unreachable: stays PENDING, retried; REJECTED after a while

Why an order is applied at most once (invariant 2), even with retries and several replicas:
- the client's Idempotency-Key is unique per user: a repeated request finds the order it created;
- the price is fixed in the order before the first call to portfolio, so every attempt of
  ApplyOrder is the same request, and portfolio applies an order_id only once;
- an order may be rejected here only while it has no price, i.e. before portfolio could have seen
  it; once the price is fixed, the only way out is the answer of portfolio. An order whose answer
  was lost stays PENDING and is retried until portfolio answers: delivered at least once, applied
  at most once.

Who works on a pending order: whoever claims it. Claiming moves next_attempt_at into the future
(a lease) in one UPDATE, so two replicas never process the same order at the same time; if the
claimer dies, the lease expires and the worker of any replica takes the order over.
All times come from the clock of the database, the same for every replica.
"""

import hashlib
import logging
import random
import uuid
from dataclasses import dataclass
from datetime import timedelta
from decimal import ROUND_HALF_EVEN, Decimal

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session, sessionmaker

from app.clients import MarketDataClient, PortfolioClient, PortfolioRefused, PortfolioUnavailable
from app.models import Order, OrderStatus, RejectReason, Side
from chassis.errors import DependencyUnavailable, NotFound, ProblemError
from chassis.logging import request_id_var
from chassis.request_id import current_request_id

log = logging.getLogger(__name__)


class OrderNotFound(NotFound):
    type, title = "order-not-found", "Order Not Found"


class IdempotencyKeyReused(ProblemError):
    status, type, title = 422, "idempotency-key-reused", "Idempotency Key Reused"


@dataclass(frozen=True)
class OrderRequest:
    symbol: str
    side: Side
    quantity: int

    def fingerprint(self) -> str:
        return hashlib.sha256(f"{self.symbol}|{self.side}|{self.quantity}".encode()).hexdigest()


def execution_price(close: Decimal) -> Decimal:
    """The close, rounded as US stocks are quoted (SEC Rule 612): to the cent from 1 USD up,
    to 4 decimals below. Half-even rounding has no bias up or down over many orders."""
    step = Decimal("0.01") if close >= 1 else Decimal("0.0001")
    return close.quantize(step, rounding=ROUND_HALF_EVEN)


@dataclass(frozen=True)
class Timing:
    processing_lease: float = 30.0
    retry_max_delay: float = 300.0
    price_timeout: float = 900.0


class OrderService:
    def __init__(self, sessions: sessionmaker[Session], market_data: MarketDataClient, portfolio: PortfolioClient,
                 timing: Timing = Timing()):
        self._sessions = sessions
        self._market_data = market_data
        self._portfolio = portfolio
        self._timing = timing

    # --- receiving ------------------------------------------------------------------------------

    def place(self, user_id: uuid.UUID, idempotency_key: str, request: OrderRequest) -> tuple[Order, bool]:
        """Create the order and execute it now; a repeated request returns the order it created.

        Returns the order and whether this request created it.
        """
        lease = self._lease()
        with self._sessions.begin() as session:
            created_id = session.execute(
                insert(Order)
                .values(id=uuid.uuid4(), user_id=user_id, idempotency_key=idempotency_key,
                        request_hash=request.fingerprint(), symbol=request.symbol, side=request.side,
                        quantity=request.quantity, status=OrderStatus.PENDING, attempts=0,
                        request_id=current_request_id(),
                        next_attempt_at=lease)  # claimed by this request from the start
                .on_conflict_do_nothing(index_elements=[Order.user_id, Order.idempotency_key])
                .returning(Order.id)
            ).scalar()

        if created_id is not None:
            log.info("order received", extra={"order_id": str(created_id), "user_id": str(user_id),
                                              "side": request.side, "symbol": request.symbol, "quantity": request.quantity})
            self.process(created_id)
            return self._get(created_id), True

        # A repeated request: the same key must carry the same order.
        with self._sessions() as session:
            order = session.scalar(select(Order).where(Order.user_id == user_id, Order.idempotency_key == idempotency_key))
        if order.request_hash != request.fingerprint():
            raise IdempotencyKeyReused("this Idempotency-Key was already used for a different order")
        log.info("order request replayed", extra={"order_id": str(order.id), "status": order.status})
        if order.status == OrderStatus.PENDING and self.claim(order.id):
            self.process(order.id)  # the retry of the client also pushes a stuck order forward
            order = self._get(order.id)
        return order, False

    # --- reading --------------------------------------------------------------------------------

    def get(self, user_id: uuid.UUID, order_id: uuid.UUID) -> Order:
        order = self._get(order_id)
        if order is None or order.user_id != user_id:  # another user's order does not exist for you
            raise OrderNotFound(f"no order {order_id}")
        return order

    def list_orders(self, user_id: uuid.UUID, status: OrderStatus | None, limit: int) -> list[Order]:
        query = select(Order).where(Order.user_id == user_id)
        if status is not None:
            query = query.where(Order.status == status)
        with self._sessions() as session:
            return list(session.scalars(query.order_by(Order.created_at.desc(), Order.id.desc()).limit(limit)))

    def _get(self, order_id: uuid.UUID) -> Order | None:
        with self._sessions() as session:
            return session.get(Order, order_id)

    # --- claiming -------------------------------------------------------------------------------

    def claim(self, order_id: uuid.UUID) -> bool:
        """Take a pending order that nobody is working on; False if it is taken or completed."""
        with self._sessions.begin() as session:
            return session.execute(
                update(Order)
                .where(Order.id == order_id, Order.status == OrderStatus.PENDING, Order.next_attempt_at <= func.now())
                .values(next_attempt_at=self._lease())
                .returning(Order.id)
            ).first() is not None

    def claim_due(self, limit: int) -> list[tuple[uuid.UUID, str | None]]:
        """Take up to `limit` pending orders that are due, skipping those another replica is claiming.

        Returns their ids, with the request id each was created under.
        """
        with self._sessions.begin() as session:
            claimed = [tuple(row) for row in session.execute(
                select(Order.id, Order.request_id)
                .where(Order.status == OrderStatus.PENDING, Order.next_attempt_at <= func.now())
                .order_by(Order.next_attempt_at)
                .limit(limit)
                .with_for_update(skip_locked=True)
            )]
            if claimed:
                ids = [order_id for order_id, _ in claimed]
                session.execute(update(Order).where(Order.id.in_(ids)).values(next_attempt_at=self._lease()))
        return claimed

    def run_pending(self, limit: int = 10) -> int:
        """One pass of the worker: process the pending orders that are due."""
        ids = self.claim_due(limit)
        for order_id, request_id in ids:
            token = request_id_var.set(request_id)  # the logs of this attempt carry the id of the original request
            try:
                self.process(order_id)
            except Exception:  # one broken order must not stop the others; its lease expires and it is retried
                log.exception("processing failed", extra={"order_id": str(order_id)})
            finally:
                request_id_var.reset(token)
        return len(ids)

    # --- executing ------------------------------------------------------------------------------

    def process(self, order_id: uuid.UUID) -> None:
        """Bring a claimed order as far as possible. No transaction is open during the remote calls."""
        order = self._get(order_id)
        if order is None or order.status != OrderStatus.PENDING:
            return

        if order.price is None:
            try:
                quote = self._market_data.latest_close(order.symbol)
            except DependencyUnavailable as exc:
                if not self._reject_unpriced(order_id, RejectReason.PRICE_UNAVAILABLE, older_than=self._timing.price_timeout):
                    self._defer(order_id, str(exc))
                return
            if quote is None:
                self._reject_unpriced(order_id, RejectReason.NO_PRICE)
                return
            order = self._fix_price(order_id, execution_price(quote.close), quote.trade_date)
            if order is None or order.status != OrderStatus.PENDING:
                return

        try:
            result = self._portfolio.apply_order(order.id, order.user_id, order.symbol, order.side, order.quantity,
                                                 order.price)
        except PortfolioUnavailable as exc:
            self._defer(order_id, str(exc))  # maybe applied, maybe not: only portfolio can tell, so ask again
            return
        except PortfolioRefused as exc:
            log.error("portfolio refused the order", extra={"order_id": str(order_id), "error": str(exc)})
            self._complete(order_id, OrderStatus.REJECTED, reason=RejectReason.INVALID_ORDER)
            return

        if result.applied:
            self._complete(order_id, OrderStatus.EXECUTED, cash_after=result.cash, position_after=result.position)
        else:
            self._complete(order_id, OrderStatus.REJECTED, reason=RejectReason(result.reject_reason),
                           cash_after=result.cash, position_after=result.position)

    def _fix_price(self, order_id: uuid.UUID, price: Decimal, price_date) -> Order | None:
        """Write the price once: if another processor fixed it first, its price is the one used."""
        with self._sessions.begin() as session:
            session.execute(
                update(Order)
                .where(Order.id == order_id, Order.status == OrderStatus.PENDING, Order.price.is_(None))
                .values(price=price, price_date=price_date, updated_at=func.now())
            )
        order = self._get(order_id)
        log.info("order priced", extra={"order_id": str(order_id), "price": str(order.price), "price_date": str(order.price_date)})
        return order

    def _reject_unpriced(self, order_id: uuid.UUID, reason: RejectReason, *, older_than: float | None = None) -> bool:
        """Reject an order that has no price yet, hence was never sent to portfolio."""
        conditions = [Order.id == order_id, Order.status == OrderStatus.PENDING, Order.price.is_(None)]
        if older_than is not None:
            conditions.append(Order.created_at <= func.now() - timedelta(seconds=older_than))
        with self._sessions.begin() as session:
            done = session.execute(
                update(Order).where(*conditions)
                .values(status=OrderStatus.REJECTED, reject_reason=reason, completed_at=func.now(), updated_at=func.now())
                .returning(Order.id)
            ).first() is not None
        if done:
            log.info("order rejected", extra={"order_id": str(order_id), "reason": reason.value})
        return done

    def _complete(self, order_id: uuid.UUID, status: OrderStatus, *, reason: RejectReason | None = None,
                  cash_after: Decimal | None = None, position_after: int | None = None) -> None:
        with self._sessions.begin() as session:
            session.execute(
                update(Order)
                .where(Order.id == order_id, Order.status == OrderStatus.PENDING)
                .values(status=status, reject_reason=reason, amount=Order.price * Order.quantity,
                        cash_after=cash_after, position_after=position_after, last_error=None,
                        completed_at=func.now(), updated_at=func.now())
            )
        log.info("order executed" if status == OrderStatus.EXECUTED else "order rejected",
                 extra={"order_id": str(order_id), "reason": reason and reason.value})

    def _defer(self, order_id: uuid.UUID, error: str) -> None:
        """Leave the order pending and schedule the next attempt, further away after each failure."""
        with self._sessions.begin() as session:
            attempts = session.execute(
                update(Order)
                .where(Order.id == order_id, Order.status == OrderStatus.PENDING)
                .values(attempts=Order.attempts + 1, last_error=error[:200], updated_at=func.now())
                .returning(Order.attempts)
            ).scalar()
            if attempts is None:
                return
            session.execute(update(Order).where(Order.id == order_id).values(next_attempt_at=self._backoff(attempts)))
        log.warning("order deferred", extra={"order_id": str(order_id), "attempts": attempts, "error": error})

    # --- timing ---------------------------------------------------------------------------------

    def _lease(self):
        return func.now() + timedelta(seconds=self._timing.processing_lease)

    def _backoff(self, attempts: int):
        """Exponential (2, 4, 8 ... s) up to the cap, with jitter so that retries do not bunch up."""
        delay = min(self._timing.retry_max_delay, 2.0 ** attempts) * random.uniform(0.5, 1.0)
        return func.now() + timedelta(seconds=delay)
