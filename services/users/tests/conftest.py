"""Integration tests against a real PostgreSQL, started in a container for the test session."""

from pathlib import Path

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
from chassis.errors import DependencyUnavailable

SERVICE_DIR = Path(__file__).resolve().parents[1]
ORDERS_SECRET = "orders-test-secret"


@pytest.fixture(scope="session")
def postgres():
    with PostgresContainer("postgres:17-alpine", driver="psycopg") as container:
        yield container


@pytest.fixture(scope="session")
def key_files(tmp_path_factory):
    directory = tmp_path_factory.mktemp("secrets")
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private_pem = private.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )
    public_pem = private.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    (directory / "private.pem").write_bytes(private_pem)
    (directory / "public.pem").write_bytes(public_pem)
    (directory / "clients").write_text(f"orders:{ORDERS_SECRET}\n")
    return directory


@pytest.fixture(scope="session")
def settings(postgres, key_files) -> Settings:
    return Settings(
        db_host=postgres.get_container_host_ip(),
        db_port=int(postgres.get_exposed_port(5432)),
        db_name=postgres.dbname,
        db_user=postgres.username,
        db_password=postgres.password,
        jwt_private_key_file=str(key_files / "private.pem"),
        jwt_public_key_file=str(key_files / "public.pem"),
        service_clients_file=str(key_files / "clients"),
        log_level="WARNING",
        closure_worker_enabled=False,  # the tests run the passes of the worker themselves
    )


@pytest.fixture(scope="session")
def migrated(settings):
    config = Config(str(SERVICE_DIR / "alembic.ini"))
    config.attributes["url"] = settings.database_url
    config.attributes["skip_logging_config"] = True
    command.upgrade(config, "head")


class FakeClosureSteps:
    """portfolio and market-data as the closure sees them: idempotent steps that can be made to fail."""

    def __init__(self):
        self.reset()

    def reset(self):
        self.calls: list[tuple[str, object]] = []
        self.down: set[str] = set()  # "portfolio", "market-data"

    def _step(self, name: str, user_id) -> None:
        self.calls.append((name, user_id))
        if name in self.down:
            raise DependencyUnavailable(f"{name} unavailable (ConnectError)")

    def close_portfolio(self, user_id) -> None:
        self._step("portfolio", user_id)

    def clear_watchlist(self, user_id) -> None:
        self._step("market-data", user_id)


@pytest.fixture(scope="session")
def session_steps():
    return FakeClosureSteps()


@pytest.fixture
def steps(session_steps):
    session_steps.reset()
    return session_steps


@pytest.fixture(scope="session")
def app(settings, migrated, session_steps):
    return create_app(settings, closure_steps=session_steps)


@pytest.fixture(autouse=True)
def clean_tables(settings, migrated):
    engine = create_engine(settings.database_url)
    with engine.begin() as connection:
        connection.execute(text("TRUNCATE users"))
    engine.dispose()


@pytest.fixture
def client(app) -> TestClient:
    return TestClient(app)


@pytest.fixture
def public_key(key_files) -> str:
    return (key_files / "public.pem").read_text()
