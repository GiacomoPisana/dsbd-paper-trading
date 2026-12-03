"""The contract of the REST API. Amounts are Decimal, written in JSON as strings."""

import uuid
from datetime import datetime
from decimal import Decimal

from pydantic import BaseModel


class PositionOut(BaseModel):
    symbol: str
    quantity: int


class PortfolioOut(BaseModel):
    user_id: uuid.UUID
    status: str
    currency: str
    initial_capital: Decimal
    cash: Decimal
    positions: list[PositionOut]
    opened_at: datetime
    closed_at: datetime | None


class AuditOut(BaseModel):
    """Invariant 3, recomputed from the stored orders."""

    initial_capital: Decimal
    executed_buys: Decimal
    executed_sells: Decimal
    orders_applied: int
    expected_cash: Decimal
    cash: Decimal
    consistent: bool
