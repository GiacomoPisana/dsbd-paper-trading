"""The account closure: a saga across users, portfolio and market-data, persisted in the users table.

    ACTIVE ──DELETE /v1/users/me──► DELETING ──► 1. portfolio closes the portfolio
                                                 2. market-data empties the watchlist
                                                 3. DELETED (the email can be registered again)

DELETING is visible at once to the rest of the platform: login is refused, users answers
"not active" to portfolio and market-data, so no new portfolio or watchlist entry can appear.

The saga only goes forward: no step is ever undone, and a step that fails is retried until it
succeeds (forward recovery). This works because every step is idempotent: closing a closed
portfolio or emptying an empty watchlist changes nothing. So the state to keep is small: the
status, and when to try next. A retry runs all the steps again from the first.

Who runs it: the request that closes the account tries at once; whatever is left (a service did
not answer, the replica stopped) is completed by the closure worker of any replica. Claims use the
same lease as the orders: closure_next_attempt_at, moved into the future in one UPDATE.
"""

import logging
import random
import threading
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from typing import Protocol

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session, sessionmaker

from app.models import User, UserStatus
from app.service import AccountNotFound
from chassis.circuit_breaker import CircuitBreaker
from chassis.errors import DependencyUnavailable
from chassis.http import ResilientClient, RetryPolicy
from chassis.logging import request_id_var
from chassis.request_id import current_request_id

log = logging.getLogger(__name__)


class ClosureSteps(Protocol):
    """The steps carried out by the other services; each must be idempotent."""

    def close_portfolio(self, user_id: uuid.UUID) -> None: ...

    def clear_watchlist(self, user_id: uuid.UUID) -> None: ...


class RemoteClosureSteps:
    """The steps as calls to the internal endpoints of portfolio and market-data."""

    def __init__(self, portfolio_url: str, market_data_url: str, token: Callable[[], str], timeout: float = 2.0):
        retry = RetryPolicy(attempts=3, base_delay=0.2, budget=5.0)
        self._portfolio = ResilientClient("portfolio", portfolio_url, timeout=timeout, retry=retry,
                                          breaker=CircuitBreaker("portfolio"), token=token)
        self._market_data = ResilientClient("market-data", market_data_url, timeout=timeout, retry=retry,
                                            breaker=CircuitBreaker("market-data"), token=token)

    def close_portfolio(self, user_id: uuid.UUID) -> None:
        # A POST, but idempotent by design: the Idempotency-Key tells the client it may be retried.
        response = self._portfolio.post(f"/internal/v1/portfolios/{user_id}/close",
                                        headers={"Idempotency-Key": f"close-account-{user_id}"})
        _expect_204("portfolio", response)

    def clear_watchlist(self, user_id: uuid.UUID) -> None:
        _expect_204("market-data", self._market_data.delete(f"/internal/v1/watchlists/{user_id}"))

    def close(self) -> None:
        self._portfolio.close()
        self._market_data.close()


def _expect_204(name: str, response) -> None:
    if response.status_code != 204:
        log.error("unexpected reply to a closure step", extra={"dependency": name, "status": response.status_code})
        raise DependencyUnavailable(f"{name} replied {response.status_code}")


@dataclass(frozen=True)
class ClosureTiming:
    lease: float = 30.0
    retry_max_delay: float = 300.0


class AccountClosure:
    def __init__(self, sessions: sessionmaker[Session], steps: ClosureSteps, timing: ClosureTiming = ClosureTiming()):
        self._sessions = sessions
        self._steps = steps
        self._timing = timing

    def request(self, user_id: uuid.UUID) -> User:
        """Start the closure of an account (or join the one in progress) and try to complete it now.

        Repeatable: on an account already closing it tries again if nobody else is on it; on a
        closed account it returns it as it is.
        """
        with self._sessions.begin() as session:
            started = session.execute(
                update(User)
                .where(User.id == user_id, User.status == UserStatus.ACTIVE)
                .values(status=UserStatus.DELETING, closure_attempts=0, closure_last_error=None,
                        closure_request_id=current_request_id(),
                        closure_next_attempt_at=self._lease(), updated_at=func.now())  # claimed by this request
                .returning(User.id)
            ).first() is not None
        if started:
            log.info("account closure started", extra={"user_id": str(user_id)})
            self.process(user_id)
        elif self.claim(user_id):
            self.process(user_id)

        with self._sessions() as session:
            user = session.get(User, user_id)
        if user is None:
            raise AccountNotFound("no such account")
        return user

    def claim(self, user_id: uuid.UUID) -> bool:
        with self._sessions.begin() as session:
            return session.execute(
                update(User)
                .where(User.id == user_id, User.status == UserStatus.DELETING, User.closure_next_attempt_at <= func.now())
                .values(closure_next_attempt_at=self._lease())
                .returning(User.id)
            ).first() is not None

    def claim_due(self, limit: int) -> list[tuple[uuid.UUID, str | None]]:
        """Take up to `limit` closures that are due, with the request id each was started under."""
        with self._sessions.begin() as session:
            claimed = [tuple(row) for row in session.execute(
                select(User.id, User.closure_request_id)
                .where(User.status == UserStatus.DELETING, User.closure_next_attempt_at <= func.now())
                .order_by(User.closure_next_attempt_at)
                .limit(limit)
                .with_for_update(skip_locked=True)
            )]
            if claimed:
                ids = [user_id for user_id, _ in claimed]
                session.execute(update(User).where(User.id.in_(ids)).values(closure_next_attempt_at=self._lease()))
        return claimed

    def run_pending(self, limit: int = 10) -> int:
        claimed = self.claim_due(limit)
        for user_id, request_id in claimed:
            token = request_id_var.set(request_id)  # logged, and sent to the other services, under the DELETE's id
            try:
                self.process(user_id)
            except Exception:
                log.exception("account closure failed", extra={"user_id": str(user_id)})
            finally:
                request_id_var.reset(token)
        return len(claimed)

    def process(self, user_id: uuid.UUID) -> None:
        """Run the steps of a claimed closure; no transaction is open during the remote calls."""
        try:
            self._steps.close_portfolio(user_id)  # first: no order can be applied any more
            self._steps.clear_watchlist(user_id)
        except DependencyUnavailable as exc:
            self._defer(user_id, str(exc))
            return
        with self._sessions.begin() as session:
            done = session.execute(
                update(User)
                .where(User.id == user_id, User.status == UserStatus.DELETING)
                .values(status=UserStatus.DELETED, deleted_at=func.now(), closure_next_attempt_at=None,
                        closure_last_error=None, updated_at=func.now())
                .returning(User.id)
            ).first() is not None
        if done:
            log.info("account closed", extra={"user_id": str(user_id)})

    def _defer(self, user_id: uuid.UUID, error: str) -> None:
        with self._sessions.begin() as session:
            attempts = session.execute(
                update(User)
                .where(User.id == user_id, User.status == UserStatus.DELETING)
                .values(closure_attempts=User.closure_attempts + 1, closure_last_error=error[:200])
                .returning(User.closure_attempts)
            ).scalar()
            if attempts is None:
                return
            delay = min(self._timing.retry_max_delay, 2.0 ** attempts) * random.uniform(0.5, 1.0)
            session.execute(update(User).where(User.id == user_id)
                            .values(closure_next_attempt_at=func.now() + timedelta(seconds=delay)))
        log.warning("account closure deferred", extra={"user_id": str(user_id), "attempts": attempts, "error": error})

    def _lease(self):
        return func.now() + timedelta(seconds=self._timing.lease)


class ClosureWorker:
    """Completes, in a background thread, the closures that could not finish in their request."""

    def __init__(self, closure: AccountClosure, interval: float, batch: int):
        self._closure = closure
        self._interval = interval
        self._batch = batch
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, name="account-closure", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=30)

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                processed = self._closure.run_pending(self._batch)
            except Exception:
                log.exception("account closure pass failed")
                processed = 0
            if processed < self._batch:
                self._stop.wait(self._interval)
