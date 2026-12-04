"""The orders service: receives the orders of the users and executes them.

Started with `uvicorn --factory app.main:create_app`. The tests build the app with fake
market-data and portfolio clients instead of the real ones.
"""

import re
import uuid
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Header, Query, Response

from app.clients import MarketDataClient, PortfolioClient
from app.config import Settings
from app.db import build_engine
from app.models import Order, OrderStatus
from app.schemas import OrderIn, OrderOut
from app.service import OrderRequest, OrderService, Timing
from app.worker import PendingOrdersWorker
from chassis.app import create_service_app
from chassis.auth import Principal, ServiceTokenProvider, TokenVerifier, get_principal
from chassis.config import read_secret_file
from chassis.db import database_check, make_session_factory
from chassis.errors import Forbidden, ProblemError, Unauthorized
from chassis.logging import configure_logging

IDEMPOTENCY_KEY = re.compile(r"^[\x21-\x7e]{1,128}$")  # printable ASCII, no spaces


class IdempotencyKeyRequired(ProblemError):
    status, type, title = 400, "idempotency-key-required", "Idempotency Key Required"


def create_app(settings: Settings | None = None, *, market_data=None, portfolio=None) -> FastAPI:
    settings = settings or Settings()
    configure_logging(settings.service_name, settings.log_level)

    engine = build_engine(settings)
    sessions = make_session_factory(engine)
    if market_data is None or portfolio is None:
        token = ServiceTokenProvider(f"{settings.users_url}/v1/auth/token", settings.client_id, settings.client_secret)
        market_data = market_data or MarketDataClient(settings.market_data_url, token, settings.market_data_timeout)
        portfolio = portfolio or PortfolioClient(settings.portfolio_target, token, deadline=settings.portfolio_deadline)
    orders = OrderService(sessions, market_data, portfolio, Timing(
        processing_lease=settings.processing_lease, retry_max_delay=settings.retry_max_delay,
        price_timeout=settings.price_timeout,
    ))
    worker = PendingOrdersWorker(orders, settings.worker_interval, settings.worker_batch) if settings.worker_enabled else None

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        if worker:
            worker.start()
        yield
        if worker:
            worker.stop()
        portfolio.close()
        market_data.close()
        engine.dispose()

    app = create_service_app(
        "orders",
        readiness_checks={"database": database_check(engine)},
        token_verifier=TokenVerifier(read_secret_file(settings.jwt_public_key_file)),
        lifespan=lifespan,
    )

    def current_user_id(principal: Principal = Depends(get_principal)) -> uuid.UUID:
        if principal.is_service:
            raise Forbidden("a user token is required")
        try:
            return uuid.UUID(principal.subject)
        except ValueError as exc:
            raise Unauthorized("invalid token subject") from exc

    def located(response: Response, order: Order) -> Order:
        response.headers["Location"] = f"/v1/orders/{order.id}"
        return order

    @app.post("/v1/orders", response_model=OrderOut, status_code=201, tags=["orders"], responses={
        200: {"description": "Repeated request: the order it created"},
        202: {"description": "Accepted, not completed yet: follow the Location"},
        400: {"description": "Idempotency-Key missing or malformed"},
        422: {"description": "Invalid order, or Idempotency-Key already used for a different order"},
    })
    def place_order(
        data: OrderIn,
        response: Response,
        user_id: uuid.UUID = Depends(current_user_id),
        idempotency_key: str | None = Header(default=None, description="Unique per order, e.g. a UUID; "
                                                                            "repeat it to retry the same order"),
    ):
        """Place an order and execute it at the last close of the symbol.

        201: executed or rejected (see status). 202: still pending, e.g. a service did not answer;
        it is completed in the background. Sending the same request again with the same
        Idempotency-Key never creates a second order: it returns this one.
        """
        if idempotency_key is None or not IDEMPOTENCY_KEY.match(idempotency_key):
            raise IdempotencyKeyRequired("send an Idempotency-Key header (1-128 printable characters, e.g. a UUID)")
        request = OrderRequest(symbol=data.symbol.strip().upper(), side=data.side, quantity=data.quantity)
        order, created = orders.place(user_id, idempotency_key, request)
        if order.status == OrderStatus.PENDING:
            response.status_code = 202
        elif not created:
            response.status_code = 200
        if not created:
            response.headers["Idempotent-Replayed"] = "true"
        return located(response, order)

    @app.get("/v1/orders/{order_id}", response_model=OrderOut, tags=["orders"])
    def get_order(order_id: uuid.UUID, user_id: uuid.UUID = Depends(current_user_id)):
        return orders.get(user_id, order_id)

    @app.get("/v1/orders", response_model=list[OrderOut], tags=["orders"])
    def list_orders(
        status: OrderStatus | None = None,
        limit: int = Query(default=50, ge=1, le=200),
        user_id: uuid.UUID = Depends(current_user_id),
    ):
        """The orders of the authenticated user, newest first."""
        return orders.list_orders(user_id, status, limit)

    app.state.orders = orders
    return app
