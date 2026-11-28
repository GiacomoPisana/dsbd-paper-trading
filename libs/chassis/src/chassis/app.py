"""The skeleton every service starts from: request ids, error format, health endpoints."""

from collections.abc import Callable
from contextlib import AbstractAsyncContextManager

from fastapi import FastAPI

from chassis.auth import TokenVerifier
from chassis.errors import install_error_handlers
from chassis.health import health_router
from chassis.request_id import RequestIdMiddleware


def create_service_app(
    title: str,
    *,
    version: str = "1.0.0",
    readiness_checks: dict[str, Callable[[], None]] | None = None,
    token_verifier: TokenVerifier | None = None,
    lifespan: Callable[[FastAPI], AbstractAsyncContextManager] | None = None,
) -> FastAPI:
    app = FastAPI(title=title, version=version, lifespan=lifespan)
    app.state.token_verifier = token_verifier
    app.add_middleware(RequestIdMiddleware)
    install_error_handlers(app)
    app.include_router(health_router(readiness_checks or {}))
    return app
