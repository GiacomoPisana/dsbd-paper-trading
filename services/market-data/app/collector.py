"""The daily collection of prices.

A pass runs every minute on each replica, but only the holder of the "collector" lease works. It
finds the symbols someone watches that are behind the last closed session, and brings each up to
date with one call to the source, asking for every day missing since its last bar. So the same
pass is the daily collection, the recovery of a day that was skipped (the service was down, the
source failed) and the retry of a symbol that failed: there is no separate catch-up job.

Each symbol is stored in its own short transaction, and no transaction is open while the source
is called. A pass stops early when credits run out or the source is unavailable; the symbols left
are still behind, and the next pass takes them.
"""

import logging
import os
import socket
import threading
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

from sqlalchemy import Engine, exists, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session, sessionmaker

from app.calendar import last_closed_session
from app.config import Settings
from app.credits import CreditLimiter
from app.leases import Lease
from app.models import CollectionRun, Price, RunStatus, Symbol, SymbolStatus, WatchlistEntry
from app.source import RateLimited, SourceError, SourceRejected, SourceUnavailable, SymbolNotFound, TwelveDataClient

log = logging.getLogger(__name__)

CATCH_UP_MARGIN = 5  # extra days asked for: weekends and holidays inside the gap cost nothing more


class Outcome:
    UPDATED = "updated"
    INVALID = "invalid"
    NO_CREDITS = "no-credits"
    RATE_LIMITED = "rate-limited"
    UNAVAILABLE = "unavailable"
    REJECTED = "rejected"


@dataclass
class SymbolResult:
    outcome: str
    rows: int = 0
    called_source: bool = False


def instance_id() -> str:
    """Identifies this process as a lease holder: host (the container), pid, and a random suffix."""
    return f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"


class Collector:
    def __init__(
        self,
        sessions: sessionmaker[Session],
        engine: Engine,
        source: TwelveDataClient,
        limiter: CreditLimiter,
        settings: Settings,
        *,
        owner: str | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ):
        self._sessions = sessions
        self._source = source
        self._limiter = limiter
        self._settings = settings
        self._clock = clock
        self.lease = Lease(engine, "collector", owner or instance_id(), settings.lease_ttl)

    def target_session(self) -> date:
        return last_closed_session(self._clock(), self._settings.exchange_timezone, self._settings.collect_after)

    # --- one symbol -----------------------------------------------------------------------------

    def update_symbol(self, symbol: str, target: date) -> SymbolResult:
        """Bring one symbol up to `target`: one credit, one call, one transaction to store the bars."""
        if not getattr(self._source, "configured", True):  # no key: a configuration problem, not worth a credit
            self._mark(symbol, error="no Twelve Data API key configured")
            return SymbolResult(Outcome.REJECTED)
        if not self._limiter.try_acquire():
            return SymbolResult(Outcome.NO_CREDITS)

        last_bar = self._last_bar_date(symbol)
        days = self._settings.backfill_days if last_bar is None else (target - last_bar).days + CATCH_UP_MARGIN
        try:
            series = self._source.daily_bars(symbol, days=days)
        except SymbolNotFound:
            self._mark(symbol, status=SymbolStatus.INVALID, error="unknown to the source")
            return SymbolResult(Outcome.INVALID, called_source=True)
        except RateLimited:
            self._limiter.exhaust_minute()
            self._mark(symbol, error="rate limited by the source")
            return SymbolResult(Outcome.RATE_LIMITED, called_source=True)
        except SourceRejected as exc:
            self._mark(symbol, error=str(exc))
            return SymbolResult(Outcome.REJECTED, called_source=True)
        except SourceError as exc:
            self._mark(symbol, error=str(exc))
            return SymbolResult(Outcome.UNAVAILABLE, called_source=True)

        # Only final bars: during a session the source already returns today's bar, still moving.
        bars = [bar for bar in series.bars if bar.trade_date <= target]
        with self._sessions.begin() as session:
            if bars:
                statement = insert(Price).values(
                    [
                        {"symbol": symbol, "trade_date": b.trade_date, "open": b.open, "high": b.high,
                         "low": b.low, "close": b.close, "volume": b.volume}
                        for b in bars
                    ]
                )
                # The same bar collected twice (two passes, a backfill and a pass) is written once;
                # a value corrected by the source replaces the old one.
                session.execute(
                    statement.on_conflict_do_update(
                        index_elements=[Price.symbol, Price.trade_date],
                        set_={c: statement.excluded[c] for c in ("open", "high", "low", "close", "volume")}
                        | {"collected_at": func.now()},
                    )
                )
            row = session.get(Symbol, symbol, with_for_update=True)
            row.status = SymbolStatus.ACTIVE
            row.exchange = series.exchange or row.exchange
            row.currency = series.currency or row.currency
            row.checked_through = max(target, row.checked_through or target)
            row.last_attempt_at = func.now()
            row.last_error = None
        return SymbolResult(Outcome.UPDATED, rows=len(bars), called_source=True)

    def _last_bar_date(self, symbol: str) -> date | None:
        with self._sessions() as session:
            return session.scalar(select(func.max(Price.trade_date)).where(Price.symbol == symbol))

    def _mark(self, symbol: str, *, status: str | None = None, error: str) -> None:
        with self._sessions.begin() as session:
            row = session.get(Symbol, symbol, with_for_update=True)
            if status is not None:
                row.status = status
            row.last_attempt_at = func.now()
            row.last_error = error[:255]

    # --- one pass -------------------------------------------------------------------------------

    def due_symbols(self, target: date) -> list[str]:
        """Symbols at least one user watches, known or not yet checked, and behind `target`."""
        with self._sessions() as session:
            watched = exists().where(WatchlistEntry.symbol == Symbol.symbol)
            return list(
                session.scalars(
                    select(Symbol.symbol)
                    .where(
                        watched,
                        Symbol.status != SymbolStatus.INVALID,
                        (Symbol.checked_through.is_(None)) | (Symbol.checked_through < target),
                    )
                    .order_by(Symbol.checked_through.asc().nulls_first(), Symbol.symbol)
                )
            )

    def run_once(self) -> CollectionRun | None:
        """One pass, if this replica holds the lease and there is work; returns the run record."""
        if not self.lease.acquire():
            return None
        target = self.target_session()
        due = self.due_symbols(target)
        if not due:
            return None

        with self._sessions.begin() as session:
            run = CollectionRun(target_date=target, owner=self.lease.owner, symbols_total=len(due))
            session.add(run)
        log.info("collection started", extra={"target_date": str(target), "symbols": len(due), "run_id": str(run.id)})

        note = None
        for symbol in due:
            if not self.lease.renew():
                note = "lease lost"
                break
            result = self.update_symbol(symbol, target)
            run.credits_used += int(result.called_source)
            if result.outcome == Outcome.UPDATED:
                run.symbols_updated += 1
                run.rows_upserted += result.rows
            elif result.outcome == Outcome.INVALID:
                run.symbols_failed += 1
            elif result.outcome in (Outcome.NO_CREDITS, Outcome.RATE_LIMITED, Outcome.UNAVAILABLE, Outcome.REJECTED):
                # Stop the pass: calling again now would fail the same way, and could spend credits.
                run.symbols_failed += int(result.called_source)
                note = {
                    Outcome.NO_CREDITS: "credits of the plan exhausted",
                    Outcome.RATE_LIMITED: "rate limited by the source",
                    Outcome.UNAVAILABLE: "source unavailable",
                    Outcome.REJECTED: "source rejected the request: check the API key",
                }[result.outcome]
                break

        run.note = note
        if note is None and run.symbols_failed == 0:
            run.status = RunStatus.SUCCEEDED
        elif run.symbols_updated > 0:
            run.status = RunStatus.PARTIAL
        else:
            run.status = RunStatus.FAILED
        run.finished_at = datetime.now(UTC)
        with self._sessions.begin() as session:
            stored = session.get(CollectionRun, run.id)
            for field in ("status", "symbols_updated", "symbols_failed", "rows_upserted", "credits_used", "note", "finished_at"):
                setattr(stored, field, getattr(run, field))
        log.info(
            "collection finished",
            extra={"run_id": str(run.id), "status": run.status, "updated": run.symbols_updated,
                   "failed": run.symbols_failed, "credits": run.credits_used, "note": note},
        )
        return run


class CollectorWorker:
    """Runs a pass of the collector every `interval` seconds, in a background thread."""

    def __init__(self, collector: Collector, limiter: CreditLimiter, interval: float):
        self._collector = collector
        self._limiter = limiter
        self._interval = interval
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, name="collector", daemon=True)
        self._last_prune = datetime.min.replace(tzinfo=UTC)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=10)
        try:
            self._collector.lease.release()  # another replica can take over at once
        except Exception:
            log.warning("could not release the collector lease", exc_info=True)

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self._collector.run_once()
                if datetime.now(UTC) - self._last_prune > timedelta(hours=12):
                    self._limiter.prune()
                    self._last_prune = datetime.now(UTC)
            except Exception:  # a failed pass must not kill the worker: the next one tries again
                log.exception("collection pass failed")
            self._stop.wait(self._interval)
