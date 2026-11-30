"""Configuration of the market-data service."""

from datetime import time

from sqlalchemy import URL

from chassis.config import ServiceSettings


class Settings(ServiceSettings):
    service_name: str = "market-data"

    db_host: str = "localhost"
    db_port: int = 5432
    db_name: str = "market_data"
    db_user: str = "market_data"
    db_password: str = ""
    db_pool_size: int = 5
    db_max_overflow: int = 5

    jwt_public_key_file: str = "/run/secrets/jwt_public_key.pem"

    # Calls to users on its own behalf: client credentials, with the secret from a file.
    users_url: str = "http://users:8000"
    client_id: str = "market-data"
    client_secret: str = ""

    # The external source of prices.
    twelve_data_api_key: str = ""
    twelve_data_url: str = "https://api.twelvedata.com"
    twelve_data_timeout: float = 10.0
    # Limits of the Twelve Data Basic plan; shared by every replica through the database.
    credits_per_minute: int = 8
    credits_per_day: int = 800

    # The daily collection: after the close of the exchange, in its own time zone.
    exchange_timezone: str = "America/New_York"
    collect_after: time = time(16, 30)  # NYSE closes at 16:00; bars are final shortly after
    backfill_days: int = 30
    collector_enabled: bool = True
    collector_interval: float = 60.0  # seconds between two checks for work
    lease_ttl: float = 120.0  # a collector that stops renewing loses the lease after this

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
