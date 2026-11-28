"""A circuit breaker: stop calling a dependency that keeps failing, and try again later.

closed     calls go through; consecutive failures are counted
open       after `failure_threshold` failures in a row, calls fail at once, without a request,
           for `reset_timeout` seconds: no thread waits for a timeout of a service known to be down
half-open  after the pause, one trial call goes through: success closes the circuit,
           failure opens it again

The state lives in the memory of the process: each replica learns on its own that a dependency
is down, which costs at most `failure_threshold` failed calls per replica.
"""

import logging
import threading
import time
from enum import StrEnum

log = logging.getLogger(__name__)


class State(StrEnum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half-open"


class CircuitOpenError(Exception):
    def __init__(self, name: str, retry_in: float):
        super().__init__(f"circuit '{name}' is open")
        self.name = name
        self.retry_in = retry_in


class CircuitBreaker:
    def __init__(self, name: str, failure_threshold: int = 5, reset_timeout: float = 30.0, clock=time.monotonic):
        self.name = name
        self.failure_threshold = failure_threshold
        self.reset_timeout = reset_timeout
        self._clock = clock
        self._lock = threading.Lock()
        self._state = State.CLOSED
        self._failures = 0
        self._opened_at = 0.0
        self._trial_in_flight = False

    @property
    def state(self) -> State:
        with self._lock:
            return self._current_state()

    def _current_state(self) -> State:
        if self._state is State.OPEN and self._clock() - self._opened_at >= self.reset_timeout:
            self._state = State.HALF_OPEN
            self._trial_in_flight = False
        return self._state

    def before_call(self) -> None:
        """Raise CircuitOpenError if the call must not be attempted."""
        with self._lock:
            state = self._current_state()
            if state is State.OPEN:
                raise CircuitOpenError(self.name, self.reset_timeout - (self._clock() - self._opened_at))
            if state is State.HALF_OPEN:
                if self._trial_in_flight:  # one trial at a time: the others fail fast
                    raise CircuitOpenError(self.name, 0.0)
                self._trial_in_flight = True

    def record_success(self) -> None:
        with self._lock:
            if self._state is not State.CLOSED:
                log.info("circuit closed", extra={"circuit": self.name})
            self._state = State.CLOSED
            self._failures = 0
            self._trial_in_flight = False

    def record_failure(self) -> None:
        with self._lock:
            self._failures += 1
            if self._state is State.HALF_OPEN or self._failures >= self.failure_threshold:
                if self._state is not State.OPEN:
                    log.warning("circuit opened", extra={"circuit": self.name, "failures": self._failures})
                self._state = State.OPEN
                self._opened_at = self._clock()
                self._trial_in_flight = False
