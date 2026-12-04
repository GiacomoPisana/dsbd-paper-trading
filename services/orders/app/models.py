"""The orders, with their state and their outcome.

An order is written PENDING before anything else happens, and then completed: EXECUTED or
REJECTED. Being in the database from the start is what makes it survive a crash of the replica
handling it: the worker finds it and finishes the job.
"""

import uuid
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum

from sqlalchemy import (BigInteger, CheckConstraint, Date, DateTime, Index, Integer, MetaData, Numeric, String,
                        UniqueConstraint, Uuid, func, text)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

NAMING = {
    "ix": "ix_%(table_name)s_%(column_0_name)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}

MONEY = Numeric(19, 4)


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING)


class Side(StrEnum):
    BUY = "BUY"
    SELL = "SELL"


class OrderStatus(StrEnum):
    PENDING = "PENDING"  # received; price or the reply of portfolio still to come
    EXECUTED = "EXECUTED"  # applied to the portfolio
    REJECTED = "REJECTED"  # not applied, with a reason


class RejectReason(StrEnum):
    NO_PRICE = "NO_PRICE"  # market-data has no price for the symbol
    PRICE_UNAVAILABLE = "PRICE_UNAVAILABLE"  # market-data could not be reached for too long
    INSUFFICIENT_CASH = "INSUFFICIENT_CASH"
    INSUFFICIENT_SHARES = "INSUFFICIENT_SHARES"
    PORTFOLIO_NOT_FOUND = "PORTFOLIO_NOT_FOUND"
    PORTFOLIO_CLOSED = "PORTFOLIO_CLOSED"
    INVALID_ORDER = "INVALID_ORDER"  # refused by portfolio as malformed: a bug, logged as an error


class Order(Base):
    __tablename__ = "orders"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)  # also the order_id sent to portfolio
    user_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    # The Idempotency-Key of the request that created the order, and a hash of its body: the same
    # key with a different order is a mistake of the client, not a retry.
    idempotency_key: Mapped[str] = mapped_column(String(128))
    request_hash: Mapped[str] = mapped_column(String(64))

    symbol: Mapped[str] = mapped_column(String(16))
    side: Mapped[str] = mapped_column(String(4))
    quantity: Mapped[int] = mapped_column(BigInteger)

    status: Mapped[str] = mapped_column(String(8), default=OrderStatus.PENDING)
    reject_reason: Mapped[str | None] = mapped_column(String(32))

    # Fixed once, before the first call to portfolio: every retry of ApplyOrder carries the same price.
    price: Mapped[Decimal | None] = mapped_column(MONEY)
    price_date: Mapped[date | None] = mapped_column(Date)  # the session whose close is the price
    amount: Mapped[Decimal | None] = mapped_column(MONEY)
    cash_after: Mapped[Decimal | None] = mapped_column(MONEY)
    position_after: Mapped[int | None] = mapped_column(BigInteger)

    # Processing: when the next attempt is due. Set in the future while a replica works on the order
    # (a lease), and after a failure (the backoff); the worker takes PENDING orders that are due.
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    next_attempt_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(String(200))
    # The X-Request-ID of the request that created the order: the worker logs its attempts under it,
    # so one search follows an order from the POST to its outcome, minutes later and on any replica.
    request_id: Mapped[str | None] = mapped_column(String(128))

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        UniqueConstraint("user_id", "idempotency_key", name="uq_orders_user_id_idempotency_key"),
        CheckConstraint("status IN ('PENDING', 'EXECUTED', 'REJECTED')", name="status"),
        CheckConstraint("side IN ('BUY', 'SELL')", name="side"),
        CheckConstraint("quantity > 0", name="quantity_positive"),
        CheckConstraint("status <> 'EXECUTED' OR price IS NOT NULL", name="executed_has_price"),
        # The listing of a user's orders, newest first
        Index("ix_orders_user_id_created_at", "user_id", text("created_at DESC")),
        # The worker's query: only pending orders are indexed, so the index stays small
        Index("ix_orders_due", "next_attempt_at", postgresql_where=text("status = 'PENDING'")),
    )
