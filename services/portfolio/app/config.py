"""Configuration of the portfolio service."""

from decimal import Decimal

from sqlalchemy import URL

from chassis.config import ServiceSettings


class Settings(ServiceSettings):
    service_name: str = "portfolio"

    db_host: str = "localhost"
    db_port: int = 5432
    db_name: str = "portfolio"
    db_user: str = "portfolio"
    db_password: str = ""
    db_pool_size: int = 5
    db_max_overflow: int = 5

    jwt_public_key_file: str = "/run/secrets/jwt_public_key.pem"

    users_url: str = "http://users:8000"
    client_id: str = "portfolio"
    client_secret: str = ""

    grpc_port: int = 50051
    # Threads serving gRPC calls; each holds at most one database connection, so keeping it at the
    # size of the pool (pool_size + max_overflow) means a call never waits for a connection.
    grpc_workers: int = 10

    initial_capital: Decimal = Decimal("10000.0000")
    currency: str = "USD"

    @property
    def database_url(self) -> URL:
        return URL.create(
            "postgresql+psycopg",
            username=self.db_user,
            password=self.db_password,
            host=self.db_host,
            port=self.db_port,
            database=self.db_name,
        )
