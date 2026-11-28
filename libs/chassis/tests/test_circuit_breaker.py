import pytest

from chassis.circuit_breaker import CircuitBreaker, CircuitOpenError, State


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


def test_opens_after_consecutive_failures_and_fails_fast():
    clock = FakeClock()
    breaker = CircuitBreaker("dep", failure_threshold=3, reset_timeout=10, clock=clock)
    for _ in range(3):
        breaker.before_call()
        breaker.record_failure()
    assert breaker.state is State.OPEN
    with pytest.raises(CircuitOpenError):
        breaker.before_call()


def test_success_resets_the_count():
    breaker = CircuitBreaker("dep", failure_threshold=2)
    breaker.record_failure()
    breaker.record_success()
    breaker.record_failure()
    assert breaker.state is State.CLOSED


def test_half_open_allows_one_trial_then_closes_on_success():
    clock = FakeClock()
    breaker = CircuitBreaker("dep", failure_threshold=1, reset_timeout=10, clock=clock)
    breaker.record_failure()
    clock.now = 10
    assert breaker.state is State.HALF_OPEN
    breaker.before_call()  # the trial
    with pytest.raises(CircuitOpenError):
        breaker.before_call()  # a second caller during the trial fails fast
    breaker.record_success()
    assert breaker.state is State.CLOSED


def test_failed_trial_opens_again():
    clock = FakeClock()
    breaker = CircuitBreaker("dep", failure_threshold=5, reset_timeout=10, clock=clock)
    for _ in range(5):
        breaker.record_failure()
    clock.now = 10
    breaker.before_call()
    breaker.record_failure()
    assert breaker.state is State.OPEN
