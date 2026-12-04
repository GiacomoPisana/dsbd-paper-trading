"""The users service: accounts, login, and the tokens of the whole platform.

Started with `uvicorn --factory app.main:create_app`: the app is built from its settings when the
process starts, and the tests build their own with other settings.
"""

import base64
import binascii
import uuid
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Form, Header, Request, Response
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from app import service
from app.closure import AccountClosure, ClosureSteps, ClosureTiming, ClosureWorker, RemoteClosureSteps
from app.config import Settings
from app.db import build_engine
from app.repository import UserRepository
from app.schemas import InternalUserOut, LoginIn, RegisterIn, TokenOut, UserOut
from app.security import JwtIssuer, Passwords, ServiceClients
from chassis.app import create_service_app
from chassis.auth import INTERNAL_SCOPE, Principal, TokenVerifier, get_principal, require_service
from chassis.config import read_secret_file
from chassis.db import database_check, make_session_factory, session_dependency
from chassis.errors import Forbidden, Unauthorized
from chassis.logging import configure_logging

# RFC 6749 § 5.1: a reply carrying a token must not be stored by any cache.
NO_STORE = {"Cache-Control": "no-store", "Pragma": "no-cache"}


def create_app(settings: Settings | None = None, *, closure_steps: ClosureSteps | None = None) -> FastAPI:
    settings = settings or Settings()
    configure_logging(settings.service_name, settings.log_level)

    engine = build_engine(settings)
    sessions = make_session_factory(engine)
    get_session = session_dependency(sessions)
    public_key = read_secret_file(settings.jwt_public_key_file)
    issuer = JwtIssuer(read_secret_file(settings.jwt_private_key_file), public_key)
    clients = ServiceClients.from_text(read_secret_file(settings.service_clients_file) or "")
    passwords = Passwords()

    # users issues the tokens, so it signs its own service token for the closure steps.
    def own_service_token() -> str:
        return issuer.issue("service:users", typ="service", scope=INTERNAL_SCOPE, ttl=settings.service_token_ttl)

    remote_steps = None if closure_steps else RemoteClosureSteps(settings.portfolio_url, settings.market_data_url, own_service_token)
    closure = AccountClosure(sessions, closure_steps or remote_steps,
                             ClosureTiming(lease=settings.closure_lease, retry_max_delay=settings.closure_retry_max_delay))
    worker = ClosureWorker(closure, settings.closure_interval, settings.closure_batch) if settings.closure_worker_enabled else None

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        if worker:
            worker.start()
        yield
        if worker:
            worker.stop()
        if remote_steps:
            remote_steps.close()
        engine.dispose()  # close the pooled connections when the process stops

    app = create_service_app(
        "users",
        readiness_checks={"database": database_check(engine)},
        token_verifier=TokenVerifier(public_key),
        lifespan=lifespan,
    )

    def get_users(session: Session = Depends(get_session)) -> UserRepository:
        return UserRepository(session)

    def current_user_id(principal: Principal = Depends(get_principal)) -> uuid.UUID:
        if principal.is_service:
            raise Forbidden("a user token is required")
        try:
            return uuid.UUID(principal.subject)
        except ValueError as exc:
            raise Unauthorized("invalid token subject") from exc

    # --- accounts -------------------------------------------------------------------------

    @app.post("/v1/users", response_model=UserOut, status_code=201, tags=["accounts"])
    def register(
        data: RegisterIn,
        response: Response,
        users: UserRepository = Depends(get_users),
        idempotency_key: str | None = Header(default=None, max_length=128),
    ):
        user, created = service.register(data, idempotency_key, users, passwords)
        if not created:
            response.headers["Idempotent-Replayed"] = "true"
        return user

    @app.get("/v1/users/me", response_model=UserOut, tags=["accounts"])
    def me(user_id: uuid.UUID = Depends(current_user_id), users: UserRepository = Depends(get_users)):
        return service.get_active(user_id, users)

    @app.delete("/v1/users/me", response_model=UserOut, tags=["accounts"], responses={
        200: {"description": "Closed: portfolio closed, watchlist emptied, status DELETED"},
        202: {"description": "Closing: a service did not answer, the closure completes in the background"},
    })
    def close_account(response: Response, user_id: uuid.UUID = Depends(current_user_id)):
        """Close the account: the portfolio is closed (kept as a record), the watchlist emptied.

        Repeatable: on an account already closed it answers 200 again.
        """
        user = closure.request(user_id)
        response.status_code = 200 if user.status == "DELETED" else 202
        return user

    # --- tokens ---------------------------------------------------------------------------

    @app.post("/v1/auth/login", response_model=TokenOut, tags=["auth"])
    def login(data: LoginIn, response: Response, users: UserRepository = Depends(get_users)):
        user = service.authenticate(data.email, data.password, users, passwords)
        response.headers.update(NO_STORE)
        token = issuer.issue(str(user.id), typ="user", ttl=settings.access_token_ttl)
        return TokenOut(access_token=token, expires_in=settings.access_token_ttl)

    @app.post("/v1/auth/token", response_model=TokenOut, tags=["auth"])
    def service_token(request: Request, grant_type: str = Form(), scope: str = Form(default=INTERNAL_SCOPE)):
        """OAuth 2.0 client credentials grant (RFC 6749 § 4.4), with the client authenticated by HTTP Basic."""
        credentials = _basic_credentials(request.headers.get("Authorization"))
        if credentials is None or not clients.authenticate(*credentials):
            return _oauth_error(401, "invalid_client", {"WWW-Authenticate": 'Basic realm="users"'})
        if grant_type != "client_credentials":
            return _oauth_error(400, "unsupported_grant_type")
        if scope != INTERNAL_SCOPE:
            return _oauth_error(400, "invalid_scope")
        token = issuer.issue(f"service:{credentials[0]}", typ="service", scope=INTERNAL_SCOPE, ttl=settings.service_token_ttl)
        return JSONResponse(
            TokenOut(access_token=token, expires_in=settings.service_token_ttl).model_dump(), headers=NO_STORE
        )

    # --- internal -------------------------------------------------------------------------

    @app.get("/internal/v1/users/{user_id}", response_model=InternalUserOut, tags=["internal"])
    def internal_get_user(
        user_id: uuid.UUID, _: Principal = Depends(require_service), users: UserRepository = Depends(get_users)
    ):
        """For portfolio and market-data: does this user exist, and is the account active?"""
        user = users.get(user_id)
        if user is None:
            raise service.AccountNotFound("no such user")
        return user

    app.state.closure = closure
    return app


def _basic_credentials(header: str | None) -> tuple[str, str] | None:
    scheme, _, encoded = (header or "").partition(" ")
    if scheme.lower() != "basic":
        return None
    try:
        client_id, sep, secret = base64.b64decode(encoded, validate=True).decode().partition(":")
    except (binascii.Error, UnicodeDecodeError):
        return None
    return (client_id, secret) if sep else None


def _oauth_error(status: int, error: str, headers: dict[str, str] | None = None) -> JSONResponse:
    # The token endpoint answers errors in the format of RFC 6749 § 5.2, which OAuth clients expect.
    return JSONResponse({"error": error}, status_code=status, headers={**NO_STORE, **(headers or {})})
