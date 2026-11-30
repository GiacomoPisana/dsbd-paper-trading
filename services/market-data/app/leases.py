"""A lease on a job, kept in the database: at most one replica runs the job at a time.

The holder renews the lease while it works; if it crashes or hangs, the lease expires after its
time to live and another replica takes over. No connection or lock is held between two renewals,
so a holder waiting for the external source keeps nothing busy in the database. Times come from
the clock of the database, the same for every replica.
"""

from sqlalchemy import Engine, text


class Lease:
    def __init__(self, engine: Engine, name: str, owner: str, ttl_seconds: float):
        self._engine = engine
        self.name = name
        self.owner = owner
        self._ttl = ttl_seconds

    def acquire(self) -> bool:
        """Take the lease if it is free or expired, or extend it if we hold it already."""
        with self._engine.begin() as connection:
            row = connection.execute(
                text(
                    """
                    UPDATE job_leases
                    SET owner = :owner, expires_at = now() + make_interval(secs => :ttl)
                    WHERE name = :name AND (owner = :owner OR owner IS NULL OR expires_at < now())
                    RETURNING owner
                    """
                ),
                {"name": self.name, "owner": self.owner, "ttl": self._ttl},
            ).first()
        return row is not None

    renew = acquire  # renewing is taking it again while we hold it

    def release(self) -> None:
        with self._engine.begin() as connection:
            connection.execute(
                text("UPDATE job_leases SET owner = NULL, expires_at = 'epoch' WHERE name = :name AND owner = :owner"),
                {"name": self.name, "owner": self.owner},
            )
