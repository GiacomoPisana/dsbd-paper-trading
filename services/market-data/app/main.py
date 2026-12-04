"""The market-data service: watchlists, the daily collection of prices, and the prices themselves.

Started with `uvicorn --factory app.main:create_app`. The tests build the app with a fake source
and a fake users client instead of the real ones.
"""

import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime

from fastapi import Depends, FastAPI, Path, Query, Response
from sqlalchemy.orm import Session

from app import service
from app.collector import Collector, CollectorWorker
from app.config import Settings
from app.credits import CreditLimiter
from app.db import build_engine
from app.schemas import AverageOut, BarOut, CollectionRunOut, CollectionStatusOut, LatestPriceOut, WatchlistItemOut
from app.source import TwelveDataClient
from chassis.app import create_service_app
from chassis.auth import Principal, TokenVerifier, get_principal, require_service
from chassis.config import read_secret_file
from chassis.db import database_check, make_session_factory, session_dependency
from chassis.errors import Forbidden, Unauthorized
from chassis.logging import configure_logging
from chassis.users_client import UsersClient

SYMBOL = Path(pattern=r"^[A-Za-z0-9.\-]{1,16}$", description="Ticker symbol, e.g. AAPL")


def create_app(settings: Settings | None = None, *, source=None, users=None, clock=None) -> FastAPI:
    settings = settings or Settings()
    configure_logging(settings.service_name, settings.log_level)

    engine = build_engine(settings)
    sessions = make_session_factory(engine)
    get_session = session_dependency(sessions)
    limiter = CreditLimiter(engine, per_minute=settings.credits_per_minute, per_day=settings.credits_per_day)
    source = source or TwelveDataClient(settings.twelve_data_api_key, settings.twelve_data_url, timeout=settings.twelve_data_timeout)
    users = users or UsersClient(settings.users_url, settings.client_id, settings.client_secret)
    collector = Collector(sessions, engine, source, limiter, settings, **({"clock": clock} if clock else {}))
    worker = CollectorWorker(collector, limiter, settings.collector_interval) if settings.collector_enabled else None

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        if worker:
            worker.start()
        yield
        if worker:
            worker.stop()
        engine.dispose()

    app = create_service_app(
        "market-data",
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

    # --- watchlist (the authenticated user's own) -----------------------------------------------

    @app.get("/v1/watchlist", response_model=list[WatchlistItemOut], tags=["watchlist"])
    def get_watchlist(user_id: uuid.UUID = Depends(current_user_id), session: Session = Depends(get_session)):
        return service.watchlist(user_id, session)

    @app.put("/v1/watchlist/{symbol}", response_model=WatchlistItemOut, tags=["watchlist"],
             responses={201: {"description": "Added"}, 202: {"description": "Added; history fetched later"}})
    def add_to_watchlist(response: Response, symbol: str = SYMBOL, user_id: uuid.UUID = Depends(current_user_id)):
        """Idempotent: 201 when added, 200 when it was already there, 202 when its history is still to be fetched."""
        result = service.watch(user_id, service.normalize_symbol(symbol), sessions=sessions, users=users, collector=collector)
        response.status_code = 202 if result.status == "PENDING" else 201 if result.added else 200
        return {"symbol": result.entry.symbol, "status": result.status, "added_at": result.entry.added_at,
                "last_trade_date": result.last_trade_date}

    @app.delete("/v1/watchlist/{symbol}", status_code=204, tags=["watchlist"])
    def remove_from_watchlist(symbol: str = SYMBOL, user_id: uuid.UUID = Depends(current_user_id),
                              session: Session = Depends(get_session)):
        service.unwatch(user_id, service.normalize_symbol(symbol), session)

    # --- prices (any authenticated caller: users, and orders with its service token) -------------

    @app.get("/v1/prices/{symbol}/latest", response_model=LatestPriceOut, tags=["prices"])
    def latest(symbol: str = SYMBOL, _: Principal = Depends(get_principal), session: Session = Depends(get_session)):
        return service.latest_price(service.normalize_symbol(symbol), collector.target_session(), session)

    @app.get("/v1/prices/{symbol}/average", response_model=AverageOut, tags=["prices"])
    def average(symbol: str = SYMBOL, days: int = Query(ge=1, le=365), _: Principal = Depends(get_principal),
                session: Session = Depends(get_session)):
        return service.average_close(service.normalize_symbol(symbol), days, session)

    @app.get("/v1/prices/{symbol}", response_model=list[BarOut], tags=["prices"])
    def bars(symbol: str = SYMBOL, limit: int = Query(default=30, ge=1, le=365), _: Principal = Depends(get_principal),
             session: Session = Depends(get_session)):
        return service.history(service.normalize_symbol(symbol), limit, session)

    # --- collection ------------------------------------------------------------------------------

    @app.get("/v1/collections/status", response_model=CollectionStatusOut, tags=["collection"])
    def collection_status(_: Principal = Depends(get_principal), session: Session = Depends(get_session)):
        """How fresh the prices are: the session expected by now, symbols behind it, the last run."""
        return service.collection_status(collector, limiter.used(), session)

    @app.post("/internal/v1/collections", response_model=CollectionRunOut, tags=["internal"],
              responses={204: {"description": "Nothing to collect, or another replica holds the lease"}})
    def collect_now(_: Principal = Depends(require_service)):
        """Run a pass now instead of waiting for the next minute (operations, demos)."""
        run = collector.run_once()
        return Response(status_code=204) if run is None else run

    @app.delete("/internal/v1/watchlists/{user_id}", status_code=204, tags=["internal"])
    def clear_watchlist(user_id: uuid.UUID, _: Principal = Depends(require_service), session: Session = Depends(get_session)):
        """Step of the account closure: empty the user's watchlist. Idempotent."""
        service.clear_watchlist(user_id, session)
        return Response(status_code=204)

    app.state.collector = collector
    app.state.started_at = datetime.now(UTC)
    return app
