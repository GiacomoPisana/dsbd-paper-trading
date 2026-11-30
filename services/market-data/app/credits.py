"""The credits of the external source, counted in the database and shared by every replica.

Each call to Twelve Data first takes a credit from the current minute and from the current day.
Taking one is a single atomic statement per window: an INSERT that, on conflict, increments the
counter only while it stays within the limit. Two replicas that ask at the same instant are
serialised by the row lock PostgreSQL takes for the update: together they never exceed the plan.
The windows are computed with the clock of the database, the same for every replica.
"""

import logging

from sqlalchemy import Engine, text

log = logging.getLogger(__name__)

_TAKE = text(
    """
    INSERT INTO api_credits (scope, window_start, used)
    VALUES (:scope, date_trunc(:unit, now(), 'UTC'), :n)
    ON CONFLICT (scope, window_start)
    DO UPDATE SET used = api_credits.used + :n
    WHERE api_credits.used + :n <= :limit
    RETURNING used
    """
)


class CreditLimiter:
    def __init__(self, engine: Engine, *, per_minute: int, per_day: int):
        self._engine = engine
        self._windows = (("minute", "minute", per_minute), ("day", "day", per_day))

    def try_acquire(self, n: int = 1) -> bool:
        """Take n credits from both windows, or none: False when either limit would be exceeded."""
        with self._engine.connect() as connection:
            transaction = connection.begin()
            for scope, unit, limit in self._windows:
                if n > limit:
                    transaction.rollback()
                    return False
                taken = connection.execute(_TAKE, {"scope": scope, "unit": unit, "n": n, "limit": limit}).first()
                if taken is None:  # the window is full: undo what this call took from the others
                    transaction.rollback()
                    log.info("source credits exhausted", extra={"window": scope, "limit": limit})
                    return False
            transaction.commit()
            return True

    def exhaust_minute(self) -> None:
        """The source answered 429 although we counted credits left (the key is used elsewhere too):
        mark the current minute as full, so that no replica calls again before the next one."""
        limit = self._windows[0][2]
        with self._engine.begin() as connection:
            connection.execute(
                text(
                    """
                    INSERT INTO api_credits (scope, window_start, used)
                    VALUES ('minute', date_trunc('minute', now(), 'UTC'), :limit)
                    ON CONFLICT (scope, window_start) DO UPDATE SET used = :limit
                    """
                ),
                {"limit": limit},
            )

    def used(self) -> dict[str, int]:
        """Credits used in the current minute and day, for monitoring."""
        with self._engine.connect() as connection:
            rows = connection.execute(
                text(
                    """
                    SELECT scope, used FROM api_credits
                    WHERE (scope = 'minute' AND window_start = date_trunc('minute', now(), 'UTC'))
                       OR (scope = 'day' AND window_start = date_trunc('day', now(), 'UTC'))
                    """
                )
            ).all()
        return {"minute": 0, "day": 0} | {row.scope: row.used for row in rows}

    def prune(self) -> None:
        """Drop the windows older than two days: they are no longer needed."""
        with self._engine.begin() as connection:
            connection.execute(text("DELETE FROM api_credits WHERE window_start < now() - interval '2 days'"))
