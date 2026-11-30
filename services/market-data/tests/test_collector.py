import uuid
from datetime import UTC, date, datetime, time
from decimal import Decimal

import pytest
from sqlalchemy import select, text
from sqlalchemy.orm import sessionmaker

from app.calendar import last_closed_session
from app.collector import Collector
from app.credits import CreditLimiter
from app.models import CollectionRun, Price, Symbol
from app.source import Bar, RateLimited, Series, SourceUnavailable, SymbolNotFound

NY = "America/New_York"


# --- calendar ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("now_utc", "expected"),
    [
        (datetime(2026, 11, 30, 15, 0, tzinfo=UTC), date(2026, 11, 27)),  # Monday 10:00 NY: Friday
        (datetime(2026, 11, 30, 21, 45, tzinfo=UTC), date(2026, 11, 30)),  # Monday 16:45 NY: Monday
        (datetime(2026, 11, 28, 18, 0, tzinfo=UTC), date(2026, 11, 27)),  # Saturday: Friday
        (datetime(2026, 11, 30, 3, 0, tzinfo=UTC), date(2026, 11, 27)),  # Sunday night in NY: Friday
        (datetime(2026, 7, 1, 20, 31, tzinfo=UTC), date(2026, 7, 1)),  # summer time: 16:31 NY
    ],
)
def test_last_closed_session(now_utc, expected):
    assert last_closed_session(now_utc, NY, time(16, 30)) == expected


# --- collection -------------------------------------------------------------------------------


class FakeSource:
    """Answers from a table of bars per symbol, or with the error set for that symbol."""

    def __init__(self):
        self.bars: dict[str, list[Bar]] = {}
        self.errors: dict[str, Exception] = {}
        self.calls: list[tuple[str, int]] = []

    def add(self, symbol: str, *days: date, close: str = "100"):
        price = Decimal(close)
        self.bars.setdefault(symbol, []).extend(Bar(d, price, price + 1, price - 1, price, 1000) for d in days)

    def daily_bars(self, symbol: str, *, days: int) -> Series:
        self.calls.append((symbol, days))
        if symbol in self.errors:
            raise self.errors[symbol]
        bars = sorted(self.bars.get(symbol, []), key=lambda b: b.trade_date)[-days:]
        return Series(symbol, "NASDAQ", "USD", bars)


class Clock:
    def __init__(self, now: datetime):
        self.now = now

    def __call__(self):
        return self.now


@pytest.fixture
def source():
    return FakeSource()


@pytest.fixture
def clock():
    return Clock(datetime(2026, 11, 30, 22, 0, tzinfo=UTC))  # Monday 17:00 NY: target Monday 30


def make_collector(engine, settings, source, clock, *, per_minute=8, owner="replica-a"):
    limiter = CreditLimiter(engine, per_minute=per_minute, per_day=800)
    sessions = sessionmaker(bind=engine, expire_on_commit=False)
    return Collector(sessions, engine, source, limiter, settings, owner=owner, clock=clock)


def watch(engine, *symbols):
    with engine.begin() as connection:
        for symbol in symbols:
            connection.execute(text("INSERT INTO symbols (symbol, status) VALUES (:s, 'PENDING') ON CONFLICT DO NOTHING"), {"s": symbol})
            connection.execute(text("INSERT INTO watchlist (user_id, symbol) VALUES (:u, :s)"), {"u": uuid.uuid4(), "s": symbol})


def stored_dates(engine, symbol):
    with engine.connect() as connection:
        return [r.trade_date for r in connection.execute(select(Price.trade_date).where(Price.symbol == symbol).order_by(Price.trade_date))]


def symbol_row(engine, symbol):
    with engine.connect() as connection:
        return connection.execute(select(Symbol).where(Symbol.symbol == symbol)).one()


def test_collects_watched_symbols_and_skips_the_partial_bar(engine, settings, source, clock):
    clock.now = datetime(2026, 11, 30, 15, 0, tzinfo=UTC)  # Monday 10:00 NY: the session is open
    source.add("AAPL", date(2026, 11, 26), date(2026, 11, 27), date(2026, 11, 30))  # the 30th is partial
    watch(engine, "AAPL")
    run = make_collector(engine, settings, source, clock).run_once()
    assert run.status == "SUCCEEDED" and run.target_date == date(2026, 11, 27) and run.credits_used == 1
    assert stored_dates(engine, "AAPL") == [date(2026, 11, 26), date(2026, 11, 27)]
    row = symbol_row(engine, "AAPL")
    assert row.status == "ACTIVE" and row.checked_through == date(2026, 11, 27) and row.exchange == "NASDAQ"


def test_first_collection_backfills_the_configured_days(engine, settings, source, clock):
    watch(engine, "AAPL")
    source.add("AAPL", date(2026, 11, 30))
    make_collector(engine, settings, source, clock).run_once()
    assert source.calls == [("AAPL", settings.backfill_days)]


def test_nothing_to_do_once_up_to_date(engine, settings, source, clock):
    watch(engine, "AAPL")
    source.add("AAPL", date(2026, 11, 30))
    collector = make_collector(engine, settings, source, clock)
    assert collector.run_once() is not None
    assert collector.run_once() is None
    assert len(source.calls) == 1


def test_a_skipped_day_is_recovered_by_the_next_pass(engine, settings, source, clock):
    watch(engine, "AAPL")
    source.add("AAPL", date(2026, 11, 24))
    clock.now = datetime(2026, 11, 24, 22, 0, tzinfo=UTC)  # Tuesday 24, after the close
    collector = make_collector(engine, settings, source, clock)
    collector.run_once()
    # The service is down Wednesday and Friday evening; it comes back on Monday 30 after the close.
    source.add("AAPL", date(2026, 11, 25), date(2026, 11, 27), date(2026, 11, 30))
    clock.now = datetime(2026, 11, 30, 22, 0, tzinfo=UTC)
    collector.run_once()
    assert stored_dates(engine, "AAPL") == [date(2026, 11, 24), date(2026, 11, 25), date(2026, 11, 27), date(2026, 11, 30)]
    assert source.calls[-1] == ("AAPL", (date(2026, 11, 30) - date(2026, 11, 24)).days + 5)


def test_a_holiday_does_not_make_the_symbol_behind(engine, settings, source, clock):
    # Thanksgiving, Thursday 26: no bar for the target session, and still no new call afterwards.
    watch(engine, "AAPL")
    source.add("AAPL", date(2026, 11, 25))
    clock.now = datetime(2026, 11, 26, 22, 0, tzinfo=UTC)
    collector = make_collector(engine, settings, source, clock)
    assert collector.run_once().status == "SUCCEEDED"
    assert symbol_row(engine, "AAPL").checked_through == date(2026, 11, 26)
    assert collector.run_once() is None


def test_unknown_symbol_becomes_invalid_and_is_not_asked_again(engine, settings, source, clock):
    watch(engine, "ZZZZ", "AAPL")
    source.add("AAPL", date(2026, 11, 30))
    source.errors["ZZZZ"] = SymbolNotFound("unknown")
    collector = make_collector(engine, settings, source, clock)
    run = collector.run_once()
    assert run.status == "PARTIAL" and run.symbols_updated == 1 and run.symbols_failed == 1
    assert symbol_row(engine, "ZZZZ").status == "INVALID"
    assert collector.run_once() is None


def test_the_pass_stops_at_the_credit_limit_and_the_next_one_resumes(engine, settings, source, clock):
    symbols = [f"S{i:02d}" for i in range(10)]
    watch(engine, *symbols)
    for symbol in symbols:
        source.add(symbol, date(2026, 11, 30))
    collector = make_collector(engine, settings, source, clock, per_minute=8)
    run = collector.run_once()
    assert run.status == "PARTIAL" and run.symbols_updated == 8 and run.note == "credits of the plan exhausted"
    assert len(source.calls) == 8
    with engine.begin() as connection:  # the next minute
        connection.execute(text("DELETE FROM api_credits WHERE scope = 'minute'"))
    assert collector.run_once().symbols_updated == 2


def test_a_429_closes_the_minute_for_every_replica(engine, settings, source, clock):
    watch(engine, "AAPL", "MSFT")
    source.errors["AAPL"] = RateLimited("too many")
    source.add("MSFT", date(2026, 11, 30))
    collector = make_collector(engine, settings, source, clock)
    run = collector.run_once()
    assert run.status == "FAILED" and run.note == "rate limited by the source"
    assert not CreditLimiter(engine, per_minute=8, per_day=800).try_acquire()


def test_unavailable_source_stops_the_pass_and_records_the_error(engine, settings, source, clock):
    watch(engine, "AAPL", "MSFT")
    source.errors["AAPL"] = SourceUnavailable("timeout")
    run = make_collector(engine, settings, source, clock).run_once()
    assert run.status == "FAILED" and run.note == "source unavailable"
    assert len(source.calls) == 1
    assert symbol_row(engine, "AAPL").last_error == "timeout"


def test_only_the_lease_holder_collects(engine, settings, source, clock):
    watch(engine, "AAPL")
    source.add("AAPL", date(2026, 11, 30))
    first = make_collector(engine, settings, source, clock, owner="replica-a")
    second = make_collector(engine, settings, source, clock, owner="replica-b")
    assert first.lease.acquire()
    assert second.run_once() is None  # replica-a holds the lease
    first.lease.release()
    assert second.run_once() is not None


def test_an_expired_lease_is_taken_over(engine, settings, source, clock):
    first = make_collector(engine, settings, source, clock, owner="replica-a")
    assert first.lease.acquire()
    with engine.begin() as connection:  # replica-a crashed and stopped renewing
        connection.execute(text("UPDATE job_leases SET expires_at = now() - interval '1 second'"))
    assert make_collector(engine, settings, source, clock, owner="replica-b").lease.acquire()


def test_run_is_recorded(engine, settings, source, clock):
    watch(engine, "AAPL")
    source.add("AAPL", date(2026, 11, 30))
    make_collector(engine, settings, source, clock).run_once()
    with engine.connect() as connection:
        run = connection.execute(select(CollectionRun)).one()
    assert run.status == "SUCCEEDED" and run.rows_upserted == 1 and run.finished_at is not None
