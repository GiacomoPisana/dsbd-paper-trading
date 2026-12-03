"""Entities of portfolio: the portfolios, their positions, and every order applied to them.

The invariants of the platform are also constraints of the schema: if the code ever tried to make
cash or a position negative, the database would refuse the transaction.
"""

import uuid
from datetime import datetime
from decimal import Decimal
from enum import StrEnum

from sqlalchemy import BigInteger, CheckConstraint, DateTime, ForeignKey, MetaData, Numeric, String, Uuid, func
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

NAMING = {
    "ix": "ix_%(table_name)s_%(column_0_name)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}

MONEY = Numeric(19, 4)  # exact: 4 decimals cover the tick of every US stock, above and below 1 USD


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING)


class PortfolioStatus(StrEnum):
    OPEN = "OPEN"
    CLOSED = "CLOSED"  # the account was closed: kept as a record, no more orders


class Side(StrEnum):
    BUY = "BUY"
    SELL = "SELL"


class Outcome(StrEnum):
    APPLIED = "APPLIED"
    REJECTED = "REJECTED"


class RejectReason(StrEnum):
    INSUFFICIENT_CASH = "INSUFFICIENT_CASH"
    INSUFFICIENT_SHARES = "INSUFFICIENT_SHARES"
    PORTFOLIO_NOT_FOUND = "PORTFOLIO_NOT_FOUND"
    PORTFOLIO_CLOSED = "PORTFOLIO_CLOSED"


class Portfolio(Base):
    """One per user: the user id is the key, so a second portfolio for a user cannot exist."""

    __tablename__ = "portfolios"

    user_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    status: Mapped[str] = mapped_column(String(8), default=PortfolioStatus.OPEN)
    currency: Mapped[str] = mapped_column(String(3))
    initial_capital: Mapped[Decimal] = mapped_column(MONEY)
    cash: Mapped[Decimal] = mapped_column(MONEY)
    opened_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        CheckConstraint("cash >= 0", name="cash_not_negative"),  # invariant 1
        CheckConstraint("status IN ('OPEN', 'CLOSED')", name="status"),
    )


class Position(Base):
    """Whole shares of one symbol in one portfolio."""

    __tablename__ = "positions"

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("portfolios.user_id"), primary_key=True)
    symbol: Mapped[str] = mapped_column(String(16), primary_key=True)
    quantity: Mapped[int] = mapped_column(BigInteger, default=0)

    __table_args__ = (CheckConstraint("quantity >= 0", name="quantity_not_negative"),)  # invariant 1


class AppliedOrder(Base):
    """Every order portfolio was asked to apply, keyed by its id: the history of replies.

    A repeated call with the same order_id finds its row and gets the same outcome, without
    touching cash or positions again (invariant 2). Rejections are stored too, so that a retry of a
    rejected order stays rejected even if cash has grown in the meantime.
    """

    __tablename__ = "applied_orders"

    order_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    user_id: Mapped[uuid.UUID] = mapped_column(Uuid, index=True)
    symbol: Mapped[str] = mapped_column(String(16))
    side: Mapped[str] = mapped_column(String(4))
    quantity: Mapped[int] = mapped_column(BigInteger)
    price: Mapped[Decimal] = mapped_column(MONEY)
    amount: Mapped[Decimal] = mapped_column(MONEY)  # quantity x price
    outcome: Mapped[str] = mapped_column(String(8))
    reject_reason: Mapped[str | None] = mapped_column(String(32))
    cash_after: Mapped[Decimal | None] = mapped_column(MONEY)
    position_after: Mapped[int | None] = mapped_column(BigInteger)
    applied_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (
        CheckConstraint("side IN ('BUY', 'SELL')", name="side"),
        CheckConstraint("outcome IN ('APPLIED', 'REJECTED')", name="outcome"),
        CheckConstraint("quantity > 0 AND price > 0", name="positive"),
    )
