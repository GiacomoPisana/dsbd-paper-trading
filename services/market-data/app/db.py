"""The engine of the market-data database: one per process, with its pool of connections."""

from sqlalchemy import Engine

from app.config import Settings
from chassis.db import make_engine


def build_engine(settings: Settings) -> Engine:
    return make_engine(settings.database_url, pool_size=settings.db_pool_size, max_overflow=settings.db_max_overflow)
