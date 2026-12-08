import threading
from concurrent.futures import ThreadPoolExecutor

from app.credits import CreditLimiter


def test_no_more_than_the_minute_limit(engine, steady_minute):
    limiter = CreditLimiter(engine, per_minute=8, per_day=800)
    results = [limiter.try_acquire() for _ in range(10)]
    assert results.count(True) == 8
    assert limiter.used() == {"minute": 8, "day": 8}


def test_the_daily_limit_applies_too(engine, steady_minute):
    limiter = CreditLimiter(engine, per_minute=8, per_day=3)
    assert [limiter.try_acquire() for _ in range(5)] == [True, True, True, False, False]
    # a refused call takes nothing from the minute either
    assert limiter.used() == {"minute": 3, "day": 3}


def test_concurrent_replicas_never_exceed_the_limit(engine, steady_minute):
    # 30 calls at the same instant, as from several replicas: exactly 8 get a credit.
    limiter = CreditLimiter(engine, per_minute=8, per_day=800)
    barrier = threading.Barrier(30)

    def one(_):
        barrier.wait()
        return limiter.try_acquire()

    with ThreadPoolExecutor(30) as pool:
        results = list(pool.map(one, range(30)))
    assert results.count(True) == 8
    assert limiter.used()["minute"] == 8


def test_a_429_from_the_source_closes_the_current_minute(engine, steady_minute):
    limiter = CreditLimiter(engine, per_minute=8, per_day=800)
    assert limiter.try_acquire()
    limiter.exhaust_minute()
    assert not limiter.try_acquire()
