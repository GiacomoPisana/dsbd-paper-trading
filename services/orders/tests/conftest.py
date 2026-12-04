"""Integration tests against a real PostgreSQL, started in a container for the test session."""

import time
import uuid
from pathlib import Path

import jwt
import pytest
from alembic import command
from alembic.config import Config
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from testcontainers.community.postgres import PostgresContainer

from app.config import Settings
from chassis.auth import AUDIENCE, ISSUER

SERVICE_DIR = Path(__file__).resolve().parents[1]
TABLES = "orders"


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
        worker_enabled=False,  # the tests run the passes of the worker themselves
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
def market_data():
    from tests.fakes import FakeMarketData

    return FakeMarketData()


@pytest.fixture
def portfolio():
    from tests.fakes import FakePortfolio

    return FakePortfolio()


@pytest.fixture
def orders(sessions, market_data, portfolio):
    """The service, without HTTP: for the tests of the rules."""
    from app.service import OrderService, Timing

    return OrderService(sessions, market_data, portfolio, Timing(processing_lease=30, retry_max_delay=1, price_timeout=900))


@pytest.fixture
def api(settings, migrated, signing_key, market_data, portfolio):
    from app.main import create_app  # imported here: the domain tests do not need the web app

    app = create_app(settings.model_copy(update={"jwt_public_key_file": signing_key[1]}),
                     market_data=market_data, portfolio=portfolio)
    with TestClient(app) as client:
        client.orders = app.state.orders
        yield client


@pytest.fixture
def sessions(engine):
    return sessionmaker(bind=engine, expire_on_commit=False)


@pytest.fixture
def user():
    return str(uuid.uuid4())
