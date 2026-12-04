"""Configuration of the orders service."""

from sqlalchemy import URL

from chassis.config import ServiceSettings


class Settings(ServiceSettings):
    service_name: str = "orders"

    db_host: str = "localhost"
    db_port: int = 5432
    db_name: str = "orders"
    db_user: str = "orders"
    db_password: str = ""
    db_pool_size: int = 5
    db_max_overflow: int = 5

    jwt_public_key_file: str = "/run/secrets/jwt_public_key.pem"

    # The service token of orders, for the calls to market-data and portfolio
    users_url: str = "http://users:8000"
    client_id: str = "orders"
    client_secret: str = ""

    market_data_url: str = "http://market-data:8000"
    market_data_timeout: float = 2.0

    portfolio_target: str = "portfolio:50051"
    # Deadline of one ApplyOrder call, retried once: with portfolio down the client gets its 202 in
    # about 4 s, and the worker keeps retrying in the background.
    portfolio_deadline: float = 2.0

    worker_enabled: bool = True
    worker_interval: float = 2.0  # seconds between two passes over the pending orders
    worker_batch: int = 10  # orders claimed per pass
    # While an order is being processed it is claimed for this long: no other replica touches it.
    # Longer than the worst case of one processing (price + ApplyOrder with its retries).
    processing_lease: float = 30.0
    retry_max_delay: float = 300.0  # cap of the backoff between two attempts on a pending order
    # An order that could not get a price for this long is rejected: portfolio was never called,
    # so rejecting it cannot undo anything. After the call to portfolio, there is no deadline.
    price_timeout: float = 900.0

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
