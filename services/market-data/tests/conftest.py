"""Integration tests against a real PostgreSQL, started in a container for the test session."""

import time
import uuid
from datetime import UTC, datetime
from pathlib import Path

import jwt
import pytest
from alembic import command
from alembic.config import Config
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from testcontainers.community.postgres import PostgresContainer

from app.config import Settings
from app.main import create_app
from chassis.auth import AUDIENCE, ISSUER
from tests.fakes import Clock, FakeSource, FakeUsers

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


@pytest.fixture
def steady_minute(engine):
    """For the tests of the per-minute credits: the window follows the database clock, so a test
    that crossed into a new minute would find fresh credits. Near the end of a minute, wait for the next."""
    with engine.connect() as connection:
        second = connection.execute(text("SELECT extract(second FROM clock_timestamp())")).scalar()
    if second >= 57:
        time.sleep(60.5 - float(second))


@pytest.fixture(autouse=True)
def clean_tables(engine):
    with engine.begin() as connection:
        connection.execute(text(f"TRUNCATE {TABLES}"))
        connection.execute(text("UPDATE job_leases SET owner = NULL, expires_at = 'epoch'"))


# --- the API ----------------------------------------------------------------------------------


@pytest.fixture(scope="session")
def signing_key(tmp_path_factory):
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    path = tmp_path_factory.mktemp("keys") / "public.pem"
    path.write_bytes(
        private.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    )
    return private, str(path)


@pytest.fixture
def token(signing_key):
    """token(sub) for a user, token("service:orders", service=True) for a service."""

    def make(subject: str, *, service: bool = False) -> dict:
        now = int(time.time())
        claims = {"iss": ISSUER, "aud": AUDIENCE, "sub": subject, "iat": now, "exp": now + 300,
                  "typ": "service" if service else "user", "scope": "internal" if service else ""}
        return {"Authorization": f"Bearer {jwt.encode(claims, signing_key[0], algorithm='RS256')}"}

    return make


@pytest.fixture
def fake_source():
    return FakeSource()


@pytest.fixture
def fake_users():
    return FakeUsers()


@pytest.fixture
def clock():
    return Clock(datetime(2026, 11, 30, 22, 0, tzinfo=UTC))  # Monday 17:00 in New York


@pytest.fixture
def api(settings, migrated, signing_key, fake_source, fake_users, clock):
    app = create_app(settings.model_copy(update={"jwt_public_key_file": signing_key[1]}),
                     source=fake_source, users=fake_users, clock=clock)
    with TestClient(app) as client:
        yield client


@pytest.fixture
def user():
    return str(uuid.uuid4())
