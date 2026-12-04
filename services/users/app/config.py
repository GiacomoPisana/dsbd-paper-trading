"""Configuration of the users service.

Plain values come from the environment (DB_HOST, ACCESS_TOKEN_TTL, ...); db_password comes from
the secret file db_password, and the keys from the files named by the *_FILE settings.
"""

from sqlalchemy import URL

from chassis.config import ServiceSettings


class Settings(ServiceSettings):
    service_name: str = "users"

    db_host: str = "localhost"
    db_port: int = 5432
    db_name: str = "users"
    db_user: str = "users"
    db_password: str = ""
    db_pool_size: int = 5
    db_max_overflow: int = 5

    # The private key signs the tokens; the public key is the one the other services verify them with.
    jwt_private_key_file: str = "/run/secrets/jwt_private_key.pem"
    jwt_public_key_file: str = "/run/secrets/jwt_public_key.pem"
    # The services allowed to get a service token: one "client_id:secret" per line.
    service_clients_file: str = "/run/secrets/service_clients"

    access_token_ttl: int = 900  # seconds: a user token lives 15 minutes
    service_token_ttl: int = 300

    # The account closure: the internal endpoints it calls, and its worker
    portfolio_url: str = "http://portfolio:8000"
    market_data_url: str = "http://market-data:8000"
    closure_worker_enabled: bool = True
    closure_interval: float = 5.0  # seconds between two passes over the closures to complete
    closure_batch: int = 10
    closure_lease: float = 30.0  # a closure in progress is not taken by another replica for this long
    closure_retry_max_delay: float = 300.0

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
