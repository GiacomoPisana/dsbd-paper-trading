from alembic import command
from alembic.config import Config

from tests.conftest import SERVICE_DIR


def alembic_config(settings) -> Config:
    config = Config(str(SERVICE_DIR / "alembic.ini"))
    config.attributes["url"] = settings.database_url
    config.attributes["skip_logging_config"] = True
    return config


def test_migrations_match_the_models(settings, migrated):
    # Fails if a model changed without a migration: the schema the code expects is the one deployed.
    command.check(alembic_config(settings))


def test_migrations_can_be_rolled_back_and_applied_again(settings, migrated):
    config = alembic_config(settings)
    command.downgrade(config, "base")
    command.upgrade(config, "head")
