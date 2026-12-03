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
TABLES = "applied_orders, positions, portfolios"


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
        grpc_port=0,  # any free port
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


class FakeUsers:
    def __init__(self):
        self.statuses: dict = {}

    def account_status(self, user_id):
        return self.statuses.get(user_id, "ACTIVE")


@pytest.fixture
def fake_users():
    return FakeUsers()


@pytest.fixture
def api(settings, migrated, signing_key, fake_users):
    """The REST API and, started by the same lifespan, the gRPC server on a free port."""
    from app.main import create_app  # imported here: the domain tests do not need the web app

    app = create_app(settings.model_copy(update={"jwt_public_key_file": signing_key[1]}), users=fake_users)
    with TestClient(app) as client:
        client.grpc_port = app.state.grpc_port
        yield client


@pytest.fixture
def sessions(engine):
    return sessionmaker(bind=engine, expire_on_commit=False)


@pytest.fixture
def user():
    return str(uuid.uuid4())
