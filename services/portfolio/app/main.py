"""The portfolio service: REST for users (open, read, audit), gRPC for orders (ApplyOrder).

Both servers run in the same process and share its engine: the REST API on uvicorn's port, the
gRPC server on its own thread pool and port, started and stopped with the application.
"""

import uuid
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Response
from sqlalchemy.orm import Session

from app import service
from app.config import Settings
from app.db import build_engine
from app.grpc_server import PortfolioServicer, build_server, set_serving
from app.schemas import AuditOut, PortfolioOut
from chassis.app import create_service_app
from chassis.auth import Principal, TokenVerifier, get_principal, require_service
from chassis.config import read_secret_file
from chassis.db import database_check, make_session_factory, session_dependency
from chassis.errors import Forbidden, ProblemError, Unauthorized
from chassis.logging import configure_logging
from chassis.users_client import UsersClient


class AccountNotActive(Forbidden):
    type, title = "account-not-active", "Account Not Active"


class PortfolioClosed(ProblemError):
    status, type, title = 409, "portfolio-closed", "Portfolio Closed"


def create_app(settings: Settings | None = None, *, users=None) -> FastAPI:
    settings = settings or Settings()
    configure_logging(settings.service_name, settings.log_level)

    engine = build_engine(settings)
    sessions = make_session_factory(engine)
    get_session = session_dependency(sessions)
    verifier = TokenVerifier(read_secret_file(settings.jwt_public_key_file))
    users = users or UsersClient(settings.users_url, settings.client_id, settings.client_secret)
    grpc_server, grpc_health, grpc_port = build_server(
        PortfolioServicer(sessions, settings.currency), verifier, settings.grpc_port, settings.grpc_workers
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        grpc_server.start()
        set_serving(grpc_health, True)
        app.state.grpc_port = grpc_port
        yield
        set_serving(grpc_health, False)  # callers checking health stop sending new calls
        grpc_server.stop(grace=5).wait()  # calls in progress get up to 5 s to finish
        engine.dispose()

    app = create_service_app(
        "portfolio", readiness_checks={"database": database_check(engine)}, token_verifier=verifier, lifespan=lifespan
    )

    def current_user_id(principal: Principal = Depends(get_principal)) -> uuid.UUID:
        if principal.is_service:
            raise Forbidden("a user token is required")
        try:
            return uuid.UUID(principal.subject)
        except ValueError as exc:
            raise Unauthorized("invalid token subject") from exc

    def portfolio_out(user_id: uuid.UUID, session: Session) -> dict:
        portfolio, positions = service.get_portfolio(user_id, session)
        return {**{c: getattr(portfolio, c) for c in PortfolioOut.model_fields if c != "positions"},
                "positions": [{"symbol": p.symbol, "quantity": p.quantity} for p in positions]}

    @app.post("/v1/portfolios", response_model=PortfolioOut, status_code=201, tags=["portfolios"],
              responses={200: {"description": "The portfolio already existed"}})
    def open_portfolio(response: Response, user_id: uuid.UUID = Depends(current_user_id),
                       session: Session = Depends(get_session)):
        """Open the portfolio of the authenticated user with the initial capital; idempotent."""
        session.close()  # no connection held during the call to users
        if users.account_status(user_id) != "ACTIVE":
            raise AccountNotActive("the account is not active")
        portfolio, created = service.open_portfolio(user_id, settings.initial_capital, settings.currency, session)
        if portfolio.status != "OPEN":
            raise PortfolioClosed("the portfolio of this account is closed")
        response.status_code = 201 if created else 200
        return portfolio_out(user_id, session)

    @app.get("/v1/portfolios/me", response_model=PortfolioOut, tags=["portfolios"])
    def my_portfolio(user_id: uuid.UUID = Depends(current_user_id), session: Session = Depends(get_session)):
        return portfolio_out(user_id, session)

    @app.get("/v1/portfolios/me/audit", response_model=AuditOut, tags=["portfolios"])
    def my_audit(user_id: uuid.UUID = Depends(current_user_id), session: Session = Depends(get_session)):
        """Checks invariant 3 on the live data: cash = initial capital - buys + sells."""
        return service.audit(user_id, session)

    @app.post("/internal/v1/portfolios/{user_id}/close", status_code=204, tags=["internal"])
    def close(user_id: uuid.UUID, _: Principal = Depends(require_service), session: Session = Depends(get_session)):
        """Step of the account closure: idempotent, and a no-op for a user without a portfolio."""
        service.close_portfolio(user_id, session)

    return app
