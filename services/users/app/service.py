"""The rules of the users service. They know neither HTTP status codes nor SQL."""

import logging
import uuid

from app.models import User, UserStatus
from app.repository import EmailTaken, RegistrationKeyTaken, UserRepository
from app.schemas import RegisterIn
from app.security import Passwords
from chassis.errors import Conflict, NotFound, ProblemError, Unauthorized

log = logging.getLogger(__name__)


class EmailAlreadyRegistered(Conflict):
    type, title = "email-taken", "Email Already Registered"


class IdempotencyKeyReused(ProblemError):
    status, type, title = 422, "idempotency-key-reused", "Idempotency Key Reused"


class InvalidCredentials(Unauthorized):
    type, title = "invalid-credentials", "Invalid Credentials"


class AccountNotFound(NotFound):
    type, title = "account-not-found", "Account Not Found"


def normalize_email(email: str) -> str:
    # One account per mailbox, whatever the case typed: Ada@Example.org is ada@example.org.
    return email.strip().lower()


def register(data: RegisterIn, idempotency_key: str | None, users: UserRepository, passwords: Passwords) -> tuple[User, bool]:
    """Create an account; returns the user and whether this request created it.

    With an Idempotency-Key, a repeated request (same key, same email) gets the account its first
    attempt created, even when the two attempts run at the same time on two replicas: the unique
    constraint on the key lets only one insert through, and the other reads the winner's row.
    """
    email = normalize_email(data.email)
    if idempotency_key is not None and (existing := users.find_by_registration_key(idempotency_key)):
        return _replay(existing, email), False

    user = User(
        id=uuid.uuid4(),
        email=email,
        password_hash=passwords.hash(data.password),
        status=UserStatus.ACTIVE,
        registration_key=idempotency_key,
    )
    try:
        created = users.add(user)
    except (RegistrationKeyTaken, EmailTaken) as exc:
        # Two attempts of the same registration raced: either constraint may fail first.
        if idempotency_key is not None and (existing := users.find_by_registration_key(idempotency_key)):
            return _replay(existing, email), False
        if isinstance(exc, EmailTaken):
            raise EmailAlreadyRegistered("an account with this email already exists") from exc
        raise
    log.info("user registered", extra={"user_id": str(created.id)})
    return created, True


def _replay(existing: User, email: str) -> User:
    if existing.email != email:
        raise IdempotencyKeyReused("this Idempotency-Key was used for a different registration")
    return existing


def authenticate(email: str, password: str, users: UserRepository, passwords: Passwords) -> User:
    """The same error, after the same work, for an unknown email, a wrong password or a closed account."""
    user = users.find_live_by_email(normalize_email(email))
    if user is None:
        passwords.burn_time(password)
        raise InvalidCredentials("invalid email or password")
    if not passwords.verify(user.password_hash, password) or user.status != UserStatus.ACTIVE:
        raise InvalidCredentials("invalid email or password")
    if passwords.needs_rehash(user.password_hash):
        user.password_hash = passwords.hash(password)
        users.save(user)
    return user


def get_active(user_id: uuid.UUID, users: UserRepository) -> User:
    user = users.get(user_id)
    if user is None or user.status != UserStatus.ACTIVE:
        raise AccountNotFound("no active account")
    return user


def begin_account_closure(user_id: uuid.UUID, users: UserRepository) -> User:
    """Mark the account as closing; repeating the request is harmless.

    The rest of the closure (closing the portfolio, emptying the watchlist, then DELETED) is
    carried out step by step by the closure worker, so that it survives a crash halfway.
    """
    user = users.get(user_id)
    if user is None or user.status == UserStatus.DELETED:
        raise AccountNotFound("no active account")
    if user.status == UserStatus.ACTIVE:
        user.status = UserStatus.DELETING
        users.save(user)
        log.info("account closure started", extra={"user_id": str(user.id)})
    return user
