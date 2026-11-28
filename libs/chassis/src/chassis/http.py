"""A client for calls to other services: timeout, retries with backoff, circuit breaker, request id.

Which calls are retried:
- idempotent methods (GET, HEAD, PUT, DELETE), and requests carrying an Idempotency-Key:
  repeating them leaves the same state as running them once;
- on a transport error (refused, timed out, cut off) or a 502/503/504 reply.

A POST without an Idempotency-Key is never retried: after a timeout the client cannot tell whether
the server executed it (lecture 13, "a lost reply"), and repeating it could execute it twice.
A 4xx reply is an answer, not a failure: the dependency is healthy, and the call is not repeated.
"""

import logging
import random
import time
from collections.abc import Callable
from dataclasses import dataclass

import httpx

from chassis.circuit_breaker import CircuitBreaker, CircuitOpenError
from chassis.errors import DependencyUnavailable
from chassis.request_id import HEADER as REQUEST_ID_HEADER
from chassis.request_id import current_request_id

log = logging.getLogger(__name__)

IDEMPOTENT_METHODS = frozenset({"GET", "HEAD", "PUT", "DELETE", "OPTIONS"})
RETRYABLE_STATUS = frozenset({502, 503, 504})


@dataclass(frozen=True)
class RetryPolicy:
    attempts: int = 3
    base_delay: float = 0.2  # seconds before the 2nd attempt, doubled at each further attempt
    max_delay: float = 2.0
    budget: float = 10.0  # no new attempt once this many seconds have passed since the first

    def delay(self, attempt: int) -> float:
        """Exponential backoff with full jitter: replicas that failed together do not retry together."""
        return random.uniform(0, min(self.max_delay, self.base_delay * 2 ** (attempt - 1)))


class ResilientClient:
    def __init__(
        self,
        name: str,
        base_url: str,
        *,
        timeout: float = 2.0,
        retry: RetryPolicy = RetryPolicy(),
        breaker: CircuitBreaker | None = None,
        token: Callable[[], str] | None = None,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.name = name
        self.retry = retry
        self.breaker = breaker or CircuitBreaker(name)
        self._token = token
        self._sleep = sleep
        # One client per process: it keeps a pool of connections to the dependency.
        self._client = httpx.Client(base_url=base_url, timeout=timeout, transport=transport)

    def close(self) -> None:
        self._client.close()

    def request(self, method: str, path: str, *, headers: dict[str, str] | None = None, **kwargs) -> httpx.Response:
        method = method.upper()
        headers = dict(headers or {})
        if (request_id := current_request_id()) is not None:
            headers.setdefault(REQUEST_ID_HEADER, request_id)
        if self._token is not None:
            headers.setdefault("Authorization", f"Bearer {self._token()}")
        retryable = method in IDEMPOTENT_METHODS or "Idempotency-Key" in headers

        started = time.monotonic()
        attempt = 0
        while True:
            attempt += 1
            try:
                self.breaker.before_call()
            except CircuitOpenError as exc:
                raise DependencyUnavailable(f"{self.name} unavailable (circuit open)") from exc

            failure: str
            try:
                response = self._client.request(method, path, headers=headers, **kwargs)
            except httpx.TransportError as exc:
                failure = type(exc).__name__
            else:
                if response.status_code not in RETRYABLE_STATUS:
                    self.breaker.record_success()
                    return response
                failure = f"HTTP {response.status_code}"
            self.breaker.record_failure()

            delay = self.retry.delay(attempt)
            out_of_budget = time.monotonic() - started + delay > self.retry.budget
            if not retryable or attempt >= self.retry.attempts or out_of_budget:
                log.warning(
                    "call failed, giving up",
                    extra={"dependency": self.name, "method": method, "path": path, "attempt": attempt, "failure": failure},
                )
                raise DependencyUnavailable(f"{self.name} unavailable ({failure})")
            log.info(
                "call failed, retrying",
                extra={"dependency": self.name, "method": method, "path": path, "attempt": attempt,
                       "failure": failure, "delay_s": round(delay, 3)},
            )
            self._sleep(delay)

    def get(self, path: str, **kwargs) -> httpx.Response:
        return self.request("GET", path, **kwargs)

    def post(self, path: str, **kwargs) -> httpx.Response:
        return self.request("POST", path, **kwargs)

    def put(self, path: str, **kwargs) -> httpx.Response:
        return self.request("PUT", path, **kwargs)

    def delete(self, path: str, **kwargs) -> httpx.Response:
        return self.request("DELETE", path, **kwargs)
