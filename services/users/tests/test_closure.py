"""The account closure saga: forward only, repeatable, completed by the worker when a service is down."""

import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import create_engine, text

from tests.test_users import bearer, login, register


@pytest.fixture
def engine(settings):
    engine = create_engine(settings.database_url)
    yield engine
    engine.dispose()


@pytest.fixture
def account(client):
    user_id = uuid.UUID(register(client).json()["id"])
    return user_id, bearer(login(client).json()["access_token"])


def make_due(engine):
    with engine.begin() as connection:
        connection.execute(text("UPDATE users SET closure_next_attempt_at = now() - interval '1 second'"
                                " WHERE status = 'DELETING'"))


def state(engine, user_id):
    with engine.connect() as connection:
        return connection.execute(text("SELECT status, closure_attempts, closure_last_error FROM users WHERE id = :id"),
                                  {"id": user_id}).one()


def test_a_service_down_leaves_the_account_closing(client, app, account, steps, engine):
    user_id, auth = account
    steps.down = {"market-data"}

    response = client.delete("/v1/users/me", headers=auth)
    assert response.status_code == 202 and response.json()["status"] == "DELETING"
    status, attempts, error = state(engine, user_id)
    assert (status, attempts) == ("DELETING", 1)
    assert "market-data" in error

    # Already closing: the account cannot be used, and its email is still taken.
    assert login(client).status_code == 401
    assert client.get("/v1/users/me", headers=auth).status_code == 404
    assert register(client).status_code == 409

    steps.down = set()
    make_due(engine)
    assert app.state.closure.run_pending() == 1
    assert state(engine, user_id).status == "DELETED"
    # every step ran again from the first: they are idempotent
    assert [name for name, _ in steps.calls] == ["portfolio", "market-data", "portfolio", "market-data"]
    assert register(client).status_code == 201  # the email is free again


def test_the_worker_retries_until_every_step_succeeds(app, client, account, steps, engine):
    user_id, auth = account
    steps.down = {"portfolio"}
    client.delete("/v1/users/me", headers=auth)

    make_due(engine)
    app.state.closure.run_pending()
    assert state(engine, user_id)[:2] == ("DELETING", 2)
    assert all(name == "portfolio" for name, _ in steps.calls)  # stops at the failed step

    steps.down = set()
    make_due(engine)
    app.state.closure.run_pending()
    assert state(engine, user_id).status == "DELETED"


def test_a_closure_in_progress_is_not_taken_by_the_worker(app, client, account, steps):
    steps.down = {"portfolio"}
    client.delete("/v1/users/me", headers=account[1])  # deferred: next attempt in the future
    assert app.state.closure.run_pending() == 0


def test_a_repeated_request_pushes_a_stuck_closure(client, account, steps, engine):
    _, auth = account
    steps.down = {"portfolio"}
    assert client.delete("/v1/users/me", headers=auth).status_code == 202

    steps.down = set()
    make_due(engine)
    assert client.delete("/v1/users/me", headers=auth).status_code == 200


def test_concurrent_requests_run_the_closure_once(client, account, steps, engine):
    user_id, auth = account
    with ThreadPoolExecutor(8) as pool:
        codes = list(pool.map(lambda _: client.delete("/v1/users/me", headers=auth).status_code, range(8)))

    assert state(engine, user_id).status == "DELETED"
    assert [name for name, _ in steps.calls] == ["portfolio", "market-data"]  # one run, by the request that started it
    assert set(codes) <= {200, 202}  # the others saw it closing (lease held) or closed


def test_closures_started_before_the_worker_existed_are_completed(app, client, account, steps, engine):
    # What migration 0002 does for accounts left DELETING by the previous version.
    user_id, _ = account
    with engine.begin() as connection:
        connection.execute(text("UPDATE users SET status = 'DELETING', closure_next_attempt_at = now() WHERE id = :id"),
                           {"id": user_id})
    assert app.state.closure.run_pending() == 1
    assert state(engine, user_id).status == "DELETED"
