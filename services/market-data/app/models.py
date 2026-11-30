"""Entities of market-data: watchlists, the symbols they name, daily prices, and the bookkeeping
the collection needs to run safely on several replicas."""

import uuid
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Integer,
    MetaData,
    Numeric,
    String,
    Uuid,
    func,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

NAMING = {
    "ix": "ix_%(table_name)s_%(column_0_name)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}

PRICE = Numeric(20, 6)  # exact decimals, as the source publishes them


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING)


class SymbolStatus(StrEnum):
    PENDING = "PENDING"  # watched, but its history has not been fetched yet
    ACTIVE = "ACTIVE"  # known to the source, collected every day
    INVALID = "INVALID"  # the source does not know it


class Symbol(Base):
    """A symbol at least one user has watched: the registry the collection works from."""

    __tablename__ = "symbols"

    symbol: Mapped[str] = mapped_column(String(16), primary_key=True)
    status: Mapped[str] = mapped_column(String(16), default=SymbolStatus.PENDING)
    exchange: Mapped[str | None] = mapped_column(String(32))
    currency: Mapped[str | None] = mapped_column(String(8))
    # The last trading session this symbol was checked for with success, with or without a bar:
    # on a market holiday the source has no bar, and the symbol is still up to date.
    checked_through: Mapped[date | None] = mapped_column(Date)
    last_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (CheckConstraint("status IN ('PENDING', 'ACTIVE', 'INVALID')", name="status"),)


class WatchlistEntry(Base):
    __tablename__ = "watchlist"

    user_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    symbol: Mapped[str] = mapped_column(ForeignKey("symbols.symbol"), primary_key=True)
    added_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Price(Base):
    """One daily bar (OHLCV) of one symbol: one row per symbol and trading day."""

    __tablename__ = "prices"

    symbol: Mapped[str] = mapped_column(ForeignKey("symbols.symbol"), primary_key=True)
    trade_date: Mapped[date] = mapped_column(Date, primary_key=True)
    open: Mapped[Decimal] = mapped_column(PRICE)
    high: Mapped[Decimal] = mapped_column(PRICE)
    low: Mapped[Decimal] = mapped_column(PRICE)
    close: Mapped[Decimal] = mapped_column(PRICE)
    volume: Mapped[int] = mapped_column(BigInteger)
    collected_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (
        CheckConstraint("low <= high AND low > 0", name="range"),
        CheckConstraint("volume >= 0", name="volume"),
    )


class ApiCredit(Base):
    """Credits of the external source spent in one window (a minute, or a day).

    Every replica counts in the same rows, with an atomic update: together they never exceed the
    limits of the plan, which a counter in the memory of each process could not guarantee.
    """

    __tablename__ = "api_credits"

    scope: Mapped[str] = mapped_column(String(8), primary_key=True)  # "minute" or "day"
    window_start: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    used: Mapped[int] = mapped_column(Integer)


class JobLease(Base):
    """A lease: the replica that holds it runs the job; it expires if the holder stops renewing it."""

    __tablename__ = "job_leases"

    name: Mapped[str] = mapped_column(String(64), primary_key=True)
    owner: Mapped[str | None] = mapped_column(String(128))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class RunStatus(StrEnum):
    RUNNING = "RUNNING"
    SUCCEEDED = "SUCCEEDED"  # every symbol is up to date
    PARTIAL = "PARTIAL"  # some symbols are still behind: the next pass resumes them
    FAILED = "FAILED"


class CollectionRun(Base):
    """One pass of the collection: what it aimed at, and how far it got."""

    __tablename__ = "collection_runs"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    target_date: Mapped[date] = mapped_column(Date)
    owner: Mapped[str] = mapped_column(String(128))
    status: Mapped[str] = mapped_column(String(16), default=RunStatus.RUNNING)
    symbols_total: Mapped[int] = mapped_column(Integer, default=0)
    symbols_updated: Mapped[int] = mapped_column(Integer, default=0)
    symbols_failed: Mapped[int] = mapped_column(Integer, default=0)
    rows_upserted: Mapped[int] = mapped_column(Integer, default=0)
    credits_used: Mapped[int] = mapped_column(Integer, default=0)
    note: Mapped[str | None] = mapped_column(String(255))
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), index=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        CheckConstraint("status IN ('RUNNING', 'SUCCEEDED', 'PARTIAL', 'FAILED')", name="status"),
    )
