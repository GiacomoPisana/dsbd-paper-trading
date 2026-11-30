"""The contract of the API. Prices are Decimal, which Pydantic writes in JSON as strings:
"358.54001" reaches the client exact, where a JSON number would be read as a float."""

import uuid
from datetime import date, datetime
from decimal import Decimal

from pydantic import BaseModel


class WatchlistItemOut(BaseModel):
    symbol: str
    status: str  # PENDING: the history is not fetched yet; ACTIVE; INVALID
    added_at: datetime
    last_trade_date: date | None


class LatestPriceOut(BaseModel):
    symbol: str
    trade_date: date
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: int
    # The last session that should be collected by now. stale = the collection has not reached it:
    # the price is older than it should be, and the client can see it (on a market holiday the
    # session has no bar, yet the symbol is not stale).
    expected_session: date
    checked_through: date | None
    stale: bool


class AverageOut(BaseModel):
    symbol: str
    days_requested: int
    days_available: int  # fewer than requested when the history is shorter
    from_date: date
    to_date: date
    average_close: Decimal


class BarOut(BaseModel):
    trade_date: date
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: int


class CollectionRunOut(BaseModel):
    id: uuid.UUID
    target_date: date
    status: str
    symbols_total: int
    symbols_updated: int
    symbols_failed: int
    rows_upserted: int
    credits_used: int
    note: str | None
    started_at: datetime
    finished_at: datetime | None


class CollectionStatusOut(BaseModel):
    expected_session: date
    symbols_behind: int
    credits_used: dict[str, int]
    last_run: CollectionRunOut | None
