"""Integration tests against a real PostgreSQL, started in a container for the test session."""

from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text
from testcontainers.community.postgres import PostgresContainer

from app.config import Settings

SERVICE_DIR = Path(__file__).resolve().parents[1]
TABLES = "watchlist, prices, symbols, api_credits, collection_runs"


@pytest.fixture(scope="session")
def postgres():
    with PostgresContainer("postgres:17-alpine", driver="psycopg") as container:
        yield container


@pytest.fixture(scope="session")
def settings(postgres) -> Settings:
    return Settings(
        db_host=postgres.get_container_host_ip(),
        db_port=int(postgres.get_exposed_port(5432)),
        db_name=postgres.dbname,
        db_user=postgres.username,
        db_password=postgres.password,
        log_level="WARNING",
        collector_enabled=False,
    )


def alembic_config(settings) -> Config:
    config = Config(str(SERVICE_DIR / "alembic.ini"))
    config.attributes["url"] = settings.database_url
    config.attributes["skip_logging_config"] = True
    return config


@pytest.fixture(scope="session")
def migrated(settings):
    command.upgrade(alembic_config(settings), "head")


@pytest.fixture(scope="session")
def engine(settings, migrated):
    engine = create_engine(settings.database_url)
    yield engine
    engine.dispose()


@pytest.fixture(autouse=True)
def clean_tables(engine):
    with engine.begin() as connection:
        connection.execute(text(f"TRUNCATE {TABLES}"))
        connection.execute(text("UPDATE job_leases SET owner = NULL, expires_at = 'epoch'"))
