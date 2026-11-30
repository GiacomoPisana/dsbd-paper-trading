from alembic import command
from sqlalchemy import text

from tests.conftest import alembic_config


def test_migrations_match_the_models(settings, migrated):
    command.check(alembic_config(settings))


def test_migrations_can_be_rolled_back_and_applied_again(settings, migrated):
    config = alembic_config(settings)
    command.downgrade(config, "base")
    command.upgrade(config, "head")


def test_the_collector_lease_exists_and_is_free(engine):
    with engine.connect() as connection:
        row = connection.execute(text("SELECT owner FROM job_leases WHERE name = 'collector'")).one()
    assert row.owner is None
