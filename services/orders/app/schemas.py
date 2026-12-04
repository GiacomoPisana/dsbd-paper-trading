"""The contract of the REST API. Amounts are Decimal, written in JSON as strings."""

import uuid
from datetime import date, datetime
from decimal import Decimal

from pydantic import BaseModel, Field

from app.models import Side


class OrderIn(BaseModel):
    symbol: str = Field(pattern=r"^[A-Za-z0-9.\-]{1,16}$", examples=["AAPL"])
    side: Side
    # Whole shares, as a JSON integer: "10" or 10.5 are refused rather than guessed.
    quantity: int = Field(ge=1, le=1_000_000, strict=True)


class OrderOut(BaseModel):
    id: uuid.UUID
    symbol: str
    side: Side
    quantity: int
    status: str  # PENDING, EXECUTED, REJECTED
    reject_reason: str | None
    price: Decimal | None  # the execution price: the last close, rounded to the tick
    price_date: date | None  # the session of that close
    amount: Decimal | None  # quantity x price
    cash_after: Decimal | None  # cash of the portfolio right after this order
    position_after: int | None  # shares of the symbol right after this order
    created_at: datetime
    completed_at: datetime | None
