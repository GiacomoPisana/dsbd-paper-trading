"""The entity User: a row of the table users."""

import uuid
from datetime import datetime
from enum import StrEnum

from sqlalchemy import CheckConstraint, DateTime, Index, Integer, MetaData, String, Uuid, func, text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

# Constraint names fixed by convention, so that migrations can refer to them.
NAMING = {
    "ix": "ix_%(table_name)s_%(column_0_name)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING)


class UserStatus(StrEnum):
    ACTIVE = "ACTIVE"
    DELETING = "DELETING"  # account closure started: the other services are being told
    DELETED = "DELETED"  # closed: the row stays, as a record; the email can be registered again


class User(Base):
    __tablename__ = "users"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    email: Mapped[str] = mapped_column(String(254))  # stored normalised: trimmed, lower case
    password_hash: Mapped[str] = mapped_column(String(255))
    status: Mapped[str] = mapped_column(String(16), default=UserStatus.ACTIVE)
    # The Idempotency-Key of the registration: a repeated request finds the user it created.
    registration_key: Mapped[str | None] = mapped_column(String(128), unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    # The account closure, while status is DELETING: when its next attempt is due (in the future while
    # a replica works on it, as a lease, and after a failure, as a backoff), how many failed, and why.
    closure_attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    closure_next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    closure_last_error: Mapped[str | None] = mapped_column(String(200))
    closure_request_id: Mapped[str | None] = mapped_column(String(128))  # of the DELETE: the worker logs under it

    __table_args__ = (
        CheckConstraint("status IN ('ACTIVE', 'DELETING', 'DELETED')", name="status"),
        # One live account per email. The database decides between two registrations that
        # arrive together, on any replica; closed accounts do not count.
        Index("uq_users_email_live", "email", unique=True, postgresql_where=text("status <> 'DELETED'")),
        # The query of the closure worker: only the accounts being closed are indexed.
        Index("ix_users_closure_due", "closure_next_attempt_at", postgresql_where=text("status = 'DELETING'")),
    )
