"""The REST API of orders: status codes, headers, validation, who sees which order."""

import uuid

import pytest
from sqlalchemy import text


@pytest.fixture
def me(token, portfolio):
    user_id = uuid.uuid4()
    portfolio.open(user_id)
    return user_id, token(str(user_id))


def place(api, headers, body=None, key="key-1"):
    extra = {"Idempotency-Key": key} if key else {}
    return api.post("/v1/orders", json=body or {"symbol": "aapl", "side": "BUY", "quantity": 10},
                    headers=headers | extra)


def test_an_executed_order_is_created(api, me):
    _, auth = me
    response = place(api, auth)

    assert response.status_code == 201
    body = response.json()
    assert response.headers["Location"] == f"/v1/orders/{body['id']}"
    assert (body["symbol"], body["side"], body["status"]) == ("AAPL", "BUY", "EXECUTED")
    assert body["price"] == "187.2500"  # money as a string, exact
    assert body["amount"] == "1872.5000"
    assert body["price_date"] == "2026-12-03"
    assert "Idempotent-Replayed" not in response.headers


def test_a_rejected_order_is_created_with_its_reason(api, me):
    _, auth = me
    response = place(api, auth, {"symbol": "AAPL", "side": "SELL", "quantity": 1})
    assert response.status_code == 201
    assert (response.json()["status"], response.json()["reject_reason"]) == ("REJECTED", "INSUFFICIENT_SHARES")


def test_a_repeated_request_returns_the_same_order(api, me):
    _, auth = me
    first = place(api, auth)
    again = place(api, auth)

    assert again.status_code == 200
    assert again.headers["Idempotent-Replayed"] == "true"
    assert again.json()["id"] == first.json()["id"]


def test_the_same_key_for_another_order_is_422(api, me):
    _, auth = me
    place(api, auth)
    response = place(api, auth, {"symbol": "AAPL", "side": "BUY", "quantity": 11})
    assert response.status_code == 422
    assert response.json()["type"] == "idempotency-key-reused"


@pytest.mark.parametrize("key", [None, "", "has space", "x" * 129])
def test_an_idempotency_key_is_required(api, me, key):
    _, auth = me
    headers = auth | ({"Idempotency-Key": key} if key is not None else {})
    response = api.post("/v1/orders", json={"symbol": "AAPL", "side": "BUY", "quantity": 1}, headers=headers)
    assert response.status_code == 400
    assert response.headers["content-type"] == "application/problem+json"
    assert response.json()["type"] == "idempotency-key-required"


@pytest.mark.parametrize("body", [
    {"symbol": "AAPL", "side": "BUY", "quantity": 0},
    {"symbol": "AAPL", "side": "BUY", "quantity": 10.5},
    {"symbol": "AAPL", "side": "BUY", "quantity": "10"},
    {"symbol": "AAPL", "side": "HOLD", "quantity": 1},
    {"symbol": "AA PL", "side": "BUY", "quantity": 1},
    {"side": "BUY", "quantity": 1},
])
def test_invalid_orders_are_422(api, me, body):
    _, auth = me
    assert place(api, auth, body).status_code == 422


def test_a_pending_order_is_accepted_and_completed_later(api, me, market_data, engine):
    _, auth = me
    market_data.down = True
    response = place(api, auth)
    assert response.status_code == 202
    assert response.json()["status"] == "PENDING"

    market_data.down = False
    with engine.begin() as connection:
        connection.execute(text("UPDATE orders SET next_attempt_at = now() - interval '1 second'"))
    api.orders.run_pending()

    order = api.get(response.headers["Location"], headers=auth).json()
    assert order["status"] == "EXECUTED"


def test_get_and_list_my_orders(api, me):
    _, auth = me
    executed = place(api, auth, key="a").json()
    rejected = place(api, auth, {"symbol": "NOPE", "side": "BUY", "quantity": 1}, key="b").json()

    assert api.get(f"/v1/orders/{executed['id']}", headers=auth).json()["id"] == executed["id"]
    listed = api.get("/v1/orders", headers=auth).json()
    assert [o["id"] for o in listed] == [rejected["id"], executed["id"]]  # newest first
    only_rejected = api.get("/v1/orders", params={"status": "REJECTED"}, headers=auth).json()
    assert [o["reject_reason"] for o in only_rejected] == ["NO_PRICE"]


def test_another_users_order_does_not_exist_for_me(api, me, token):
    _, auth = me
    order = place(api, auth).json()
    stranger = token(str(uuid.uuid4()))

    response = api.get(f"/v1/orders/{order['id']}", headers=stranger)
    assert response.status_code == 404
    assert api.get("/v1/orders", headers=stranger).json() == []


def test_a_user_token_is_required(api, token):
    assert api.get("/v1/orders").status_code == 401
    assert api.get("/v1/orders", headers=token("service:portfolio", service=True)).status_code == 403
