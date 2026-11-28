"""The engine and the sessions of a service's own database.

One engine per process, with a bounded pool of connections; one session per request.
pool_pre_ping tests a connection before lending it, so that one the database closed while idle
is replaced instead of failing the request. pool_timeout is short: with every connection lent,
a request fails fast with 503 instead of holding its thread for 30 seconds.
"""

from collections.abc import Callable, Iterator

from sqlalchemy import Engine, create_engine, text
from sqlalchemy.orm import Session, sessionmaker


def make_engine(url: str, *, pool_size: int = 5, max_overflow: int = 5, pool_timeout: float = 5.0) -> Engine:
    return create_engine(
        url,
        pool_size=pool_size,
        max_overflow=max_overflow,
        pool_timeout=pool_timeout,
        pool_pre_ping=True,
        pool_recycle=1800,
    )


def make_session_factory(engine: Engine) -> sessionmaker[Session]:
    # expire_on_commit=False: the objects of a committed session can still be read to build the reply
    return sessionmaker(bind=engine, expire_on_commit=False)


def session_dependency(factory: sessionmaker[Session]) -> Callable[[], Iterator[Session]]:
    def get_session() -> Iterator[Session]:
        with factory() as session:
            yield session

    return get_session


def database_check(engine: Engine) -> Callable[[], None]:
    def check() -> None:
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))

    return check
