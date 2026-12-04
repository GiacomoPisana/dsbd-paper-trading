"""The rules of market-data. They know neither HTTP status codes nor where the source is."""

import logging
import uuid
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_EVEN, Decimal

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session, sessionmaker

from app.collector import Collector, Outcome
from app.models import CollectionRun, Price, Symbol, SymbolStatus, WatchlistEntry
from chassis.errors import Forbidden, NotFound, ProblemError
from chassis.users_client import UsersClient

log = logging.getLogger(__name__)


class UnknownSymbol(ProblemError):
    status, type, title = 422, "unknown-symbol", "Unknown Symbol"


class AccountNotActive(Forbidden):
    type, title = "account-not-active", "Account Not Active"


class PriceNotAvailable(NotFound):
    type, title = "price-not-available", "Price Not Available"


def normalize_symbol(symbol: str) -> str:
    return symbol.strip().upper()


@dataclass
class WatchResult:
    entry: WatchlistEntry
    status: str
    added: bool  # False when the symbol was already in the watchlist
    last_trade_date: date | None


def watch(user_id: uuid.UUID, symbol: str, *, sessions: sessionmaker[Session], users: UsersClient, collector: Collector) -> WatchResult:
    """Add a symbol to a user's watchlist; repeating it changes nothing (PUT semantics).

    A symbol nobody watched before has no history yet: it is fetched now, with one call, so that
    the user gets prices at once and an unknown symbol is reported at once. If the source cannot
    be called now (no credits left, outage), the symbol stays PENDING and the next pass of the
    collection fetches it: the request succeeds with 202 instead of failing because of the source.
    """
    # Remote call first, with no database session open: no connection is held while waiting.
    if users.account_status(user_id) != "ACTIVE":
        raise AccountNotActive("the account is not active")

    with sessions.begin() as session:
        session.execute(insert(Symbol).values(symbol=symbol, status=SymbolStatus.PENDING).on_conflict_do_nothing())
        status = session.scalar(select(Symbol.status).where(Symbol.symbol == symbol))
        if status == SymbolStatus.INVALID:
            raise UnknownSymbol(f"{symbol} is not known to the price source")
        added = session.execute(
            insert(WatchlistEntry).values(user_id=user_id, symbol=symbol).on_conflict_do_nothing().returning(WatchlistEntry.symbol)
        ).first() is not None

    if status == SymbolStatus.PENDING:
        result = collector.update_symbol(symbol, collector.target_session())
        if result.outcome == Outcome.INVALID:
            with sessions.begin() as session:
                session.execute(delete(WatchlistEntry).where(WatchlistEntry.user_id == user_id, WatchlistEntry.symbol == symbol))
            raise UnknownSymbol(f"{symbol} is not known to the price source")
        if result.outcome == Outcome.UPDATED:
            status = SymbolStatus.ACTIVE
        else:
            log.info("history deferred to the collection", extra={"symbol": symbol, "outcome": result.outcome})

    with sessions() as session:
        entry = session.get(WatchlistEntry, (user_id, symbol))
        last = session.scalar(select(func.max(Price.trade_date)).where(Price.symbol == symbol))
    return WatchResult(entry, status, added, last)


def unwatch(user_id: uuid.UUID, symbol: str, session: Session) -> None:
    """Remove a symbol from the watchlist; removing one that is not there is not an error (DELETE)."""
    session.execute(delete(WatchlistEntry).where(WatchlistEntry.user_id == user_id, WatchlistEntry.symbol == symbol))
    session.commit()


def clear_watchlist(user_id: uuid.UUID, session: Session) -> int:
    """Step of the account closure: forget what the user watched. Repeatable; returns the entries removed.

    The symbols and their prices stay: they are shared with the other users, and a symbol nobody
    watches any more is simply no longer collected.
    """
    removed = session.execute(delete(WatchlistEntry).where(WatchlistEntry.user_id == user_id)).rowcount
    session.commit()
    if removed:
        log.info("watchlist cleared", extra={"user_id": str(user_id), "entries": removed})
    return removed


def watchlist(user_id: uuid.UUID, session: Session) -> list[dict]:
    last_bar = select(func.max(Price.trade_date)).where(Price.symbol == WatchlistEntry.symbol).scalar_subquery()
    rows = session.execute(
        select(WatchlistEntry.symbol, Symbol.status, WatchlistEntry.added_at, last_bar.label("last_trade_date"))
        .join(Symbol, Symbol.symbol == WatchlistEntry.symbol)
        .where(WatchlistEntry.user_id == user_id)
        .order_by(WatchlistEntry.symbol)
    ).all()
    return [row._asdict() for row in rows]


def latest_price(symbol: str, expected_session: date, session: Session) -> dict:
    """The last close with its date, and whether the collection is behind the expected session."""
    price = session.scalar(select(Price).where(Price.symbol == symbol).order_by(Price.trade_date.desc()).limit(1))
    if price is None:
        raise PriceNotAvailable(f"no price collected yet for {symbol}")
    checked_through = session.scalar(select(Symbol.checked_through).where(Symbol.symbol == symbol))
    return {
        "symbol": symbol,
        "trade_date": price.trade_date,
        "open": price.open,
        "high": price.high,
        "low": price.low,
        "close": price.close,
        "volume": price.volume,
        "expected_session": expected_session,
        "checked_through": checked_through,
        "stale": checked_through is None or checked_through < expected_session,
    }


def average_close(symbol: str, days: int, session: Session) -> dict:
    """Mean close of the last `days` trading days that have a bar."""
    closes = session.execute(
        select(Price.trade_date, Price.close).where(Price.symbol == symbol).order_by(Price.trade_date.desc()).limit(days)
    ).all()
    if not closes:
        raise PriceNotAvailable(f"no price collected yet for {symbol}")
    mean = sum((row.close for row in closes), Decimal(0)) / len(closes)
    return {
        "symbol": symbol,
        "days_requested": days,
        "days_available": len(closes),
        "from_date": closes[-1].trade_date,
        "to_date": closes[0].trade_date,
        "average_close": mean.quantize(Decimal("0.000001"), rounding=ROUND_HALF_EVEN),
    }


def history(symbol: str, limit: int, session: Session) -> list[Price]:
    bars = list(session.scalars(select(Price).where(Price.symbol == symbol).order_by(Price.trade_date.desc()).limit(limit)))
    if not bars:
        raise PriceNotAvailable(f"no price collected yet for {symbol}")
    return bars


def collection_status(collector: Collector, credits: dict[str, int], session: Session) -> dict:
    expected = collector.target_session()
    last_run = session.scalar(select(CollectionRun).order_by(CollectionRun.started_at.desc()).limit(1))
    return {
        "expected_session": expected,
        "symbols_behind": len(collector.due_symbols(expected)),
        "credits_used": credits,
        "last_run": last_run,
    }
