"""The repository of users: the only code of the service that knows there is a database."""

import uuid

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models import User, UserStatus


class EmailTaken(Exception):
    """A live account already has this email (unique index uq_users_email_live)."""


class RegistrationKeyTaken(Exception):
    """A registration with this Idempotency-Key already exists (uq_users_registration_key)."""


class UserRepository:
    def __init__(self, session: Session):
        self.session = session

    def get(self, user_id: uuid.UUID) -> User | None:
        return self.session.get(User, user_id)

    def find_live_by_email(self, email: str) -> User | None:
        return self.session.scalar(select(User).where(User.email == email, User.status != UserStatus.DELETED))

    def find_by_registration_key(self, key: str) -> User | None:
        return self.session.scalar(select(User).where(User.registration_key == key))

    def add(self, user: User) -> User:
        """Insert in a local transaction; a unique constraint that fails is reported by name."""
        self.session.add(user)
        try:
            self.session.commit()
        except IntegrityError as exc:
            self.session.rollback()
            constraint = getattr(getattr(exc.orig, "diag", None), "constraint_name", None)
            if constraint == "uq_users_email_live":
                raise EmailTaken() from exc
            if constraint == "uq_users_registration_key":
                raise RegistrationKeyTaken() from exc
            raise
        return user

    def save(self, user: User) -> User:
        self.session.add(user)
        self.session.commit()
        return user
