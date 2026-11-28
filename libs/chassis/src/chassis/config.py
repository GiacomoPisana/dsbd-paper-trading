"""Configuration read from the environment, with secrets read from files.

Plain settings come from environment variables (Twelve-Factor, factor III). Secrets such as
passwords and keys come from files under SECRETS_DIR, where Docker Compose mounts them:
an environment variable is visible to anyone who can run `docker inspect`, a secret file is not.
"""

import os
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

SECRETS_DIR = os.environ.get("SECRETS_DIR", "/run/secrets")


class ServiceSettings(BaseSettings):
    model_config = SettingsConfigDict(
        secrets_dir=SECRETS_DIR if Path(SECRETS_DIR).is_dir() else None,
        extra="ignore",
    )

    service_name: str
    log_level: str = "INFO"


def read_secret_file(path: str | None) -> str | None:
    """Read a secret stored in a file, such as a PEM key; None when no path is configured."""
    if not path:
        return None
    return Path(path).read_text().strip()
