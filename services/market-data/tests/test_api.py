import uuid
from datetime import UTC, date, datetime

from sqlalchemy import text

from app.source import SourceUnavailable, SymbolNotFound


def test_watching_a_new_symbol_fetches_its_history(api, token, user, fake_source):
    fake_source.add("AAPL", date(2026, 11, 27), date(2026, 11, 30))
    response = api.put("/v1/watchlist/aapl", headers=token(user))
    assert response.status_code == 201
    assert response.json()["symbol"] == "AAPL" and response.json()["status"] == "ACTIVE"
    assert response.json()["last_trade_date"] == "2026-11-30"


def test_watching_again_changes_nothing(api, token, user, fake_source):
    fake_source.add("AAPL", date(2026, 11, 30))
    api.put("/v1/watchlist/AAPL", headers=token(user))
    again = api.put("/v1/watchlist/AAPL", headers=token(user))
    assert again.status_code == 200
    assert len(fake_source.calls) == 1  # the history is fetched once
    assert [item["symbol"] for item in api.get("/v1/watchlist", headers=token(user)).json()] == ["AAPL"]


def test_a_second_user_does_not_fetch_again(api, token, user, fake_source):
    fake_source.add("AAPL", date(2026, 11, 30))
    api.put("/v1/watchlist/AAPL", headers=token(user))
    assert api.put("/v1/watchlist/AAPL", headers=token(str(uuid.uuid4()))).status_code == 201
    assert len(fake_source.calls) == 1


def test_unknown_symbol_is_rejected_and_not_kept(api, token, user, fake_source):
    fake_source.errors["ZZZZ"] = SymbolNotFound("unknown")
    response = api.put("/v1/watchlist/ZZZZ", headers=token(user))
    assert response.status_code == 422 and response.json()["type"] == "unknown-symbol"
    assert api.get("/v1/watchlist", headers=token(user)).json() == []
    # known as invalid now: rejected without asking the source again
    assert api.put("/v1/watchlist/ZZZZ", headers=token(user)).status_code == 422
    assert len(fake_source.calls) == 1


def test_source_down_accepts_the_symbol_and_defers_its_history(api, token, user, fake_source):
    fake_source.errors["AAPL"] = SourceUnavailable("timeout")
    response = api.put("/v1/watchlist/AAPL", headers=token(user))
    assert response.status_code == 202 and response.json()["status"] == "PENDING"


def test_inactive_account_cannot_watch(api, token, user, fake_users):
    fake_users.statuses[uuid.UUID(user)] = "DELETING"
    assert api.put("/v1/watchlist/AAPL", headers=token(user)).status_code == 403


def test_unwatch_is_idempotent(api, token, user, fake_source):
    fake_source.add("AAPL", date(2026, 11, 30))
    api.put("/v1/watchlist/AAPL", headers=token(user))
    assert api.delete("/v1/watchlist/AAPL", headers=token(user)).status_code == 204
    assert api.delete("/v1/watchlist/AAPL", headers=token(user)).status_code == 204
    assert api.get("/v1/watchlist", headers=token(user)).json() == []


def test_latest_price_with_its_date_and_freshness(api, token, user, fake_source):
    fake_source.add("AAPL", date(2026, 11, 27), close="358.54001")
    fake_source.add("AAPL", date(2026, 11, 30), close="356.52")
    api.put("/v1/watchlist/AAPL", headers=token(user))
    body = api.get("/v1/prices/AAPL/latest", headers=token(user)).json()
    assert body["trade_date"] == "2026-11-30" and body["close"] == "356.520000"
    assert body["expected_session"] == "2026-11-30" and body["stale"] is False


def test_stale_when_the_collection_is_behind(api, token, user, fake_source, clock):
    fake_source.add("AAPL", date(2026, 11, 30))
    api.put("/v1/watchlist/AAPL", headers=token(user))
    clock.now = datetime(2026, 12, 2, 22, 0, tzinfo=UTC)  # two sessions later, nothing collected
    body = api.get("/v1/prices/AAPL/latest", headers=token(user)).json()
    assert body["trade_date"] == "2026-11-30" and body["expected_session"] == "2026-12-02" and body["stale"] is True


def test_no_price_yet_is_a_404(api, token, user):
    response = api.get("/v1/prices/MSFT/latest", headers=token(user))
    assert response.status_code == 404 and response.json()["type"] == "price-not-available"


def test_average_of_the_last_n_closes(api, token, user, fake_source):
    for day, close in ((24, "10"), (25, "20"), (26, "30"), (27, "40")):
        fake_source.add("AAPL", date(2026, 11, day), close=close)
    api.put("/v1/watchlist/AAPL", headers=token(user))
    body = api.get("/v1/prices/AAPL/average?days=3", headers=token(user)).json()
    assert body["average_close"] == "30.000000" and body["days_available"] == 3
    assert body["from_date"] == "2026-11-25" and body["to_date"] == "2026-11-27"
    longer = api.get("/v1/prices/AAPL/average?days=30", headers=token(user)).json()
    assert longer["days_available"] == 4 and longer["average_close"] == "25.000000"
    assert api.get("/v1/prices/AAPL/average?days=0", headers=token(user)).status_code == 422


def test_prices_are_readable_with_a_service_token(api, token, user, fake_source):
    fake_source.add("AAPL", date(2026, 11, 30))
    api.put("/v1/watchlist/AAPL", headers=token(user))
    assert api.get("/v1/prices/AAPL/latest", headers=token("service:orders", service=True)).status_code == 200


def test_watchlist_requires_a_user(api, token):
    assert api.get("/v1/watchlist").status_code == 401
    assert api.get("/v1/watchlist", headers=token("not-a-uuid")).status_code == 401
    assert api.get("/v1/watchlist", headers=token("service:orders", service=True)).status_code == 403


def test_collection_status_and_manual_run(api, token, user, fake_source, engine):
    fake_source.add("AAPL", date(2026, 11, 27))
    api.put("/v1/watchlist/AAPL", headers=token(user))
    with engine.begin() as connection:  # pretend the collection is behind
        connection.execute(text("UPDATE symbols SET checked_through = '2026-11-26'"))
    status = api.get("/v1/collections/status", headers=token(user)).json()
    assert status["symbols_behind"] == 1 and status["expected_session"] == "2026-11-30"

    assert api.post("/internal/v1/collections", headers=token(user)).status_code == 403
    run = api.post("/internal/v1/collections", headers=token("service:ops", service=True))
    assert run.status_code == 200 and run.json()["status"] == "SUCCEEDED"
    assert api.post("/internal/v1/collections", headers=token("service:ops", service=True)).status_code == 204
    assert api.get("/v1/collections/status", headers=token(user)).json()["symbols_behind"] == 0


def test_account_closure_clears_the_watchlist(api, token, user, fake_source):
    fake_source.add("AAPL", date(2026, 11, 30))
    fake_source.add("MSFT", date(2026, 11, 30))
    other = str(uuid.uuid4())
    for symbol in ("AAPL", "MSFT"):
        api.put(f"/v1/watchlist/{symbol}", headers=token(user))
    api.put("/v1/watchlist/AAPL", headers=token(other))
    service_token = token("service:users", service=True)

    assert api.delete(f"/internal/v1/watchlists/{user}", headers=token(user)).status_code == 403
    assert api.delete(f"/internal/v1/watchlists/{user}", headers=service_token).status_code == 204
    assert api.delete(f"/internal/v1/watchlists/{user}", headers=service_token).status_code == 204  # repeatable

    assert api.get("/v1/watchlist", headers=token(user)).json() == []
    assert [item["symbol"] for item in api.get("/v1/watchlist", headers=token(other)).json()] == ["AAPL"]
    assert api.get("/v1/prices/AAPL/latest", headers=token(other)).status_code == 200  # shared data stays
