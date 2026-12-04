import base64
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text

from chassis.auth import TokenVerifier
from tests.conftest import ORDERS_SECRET

PASSWORD = "correct-horse-battery"


def register(client, email="ada@example.org", password=PASSWORD, key=None):
    headers = {"Idempotency-Key": key} if key else {}
    return client.post("/v1/users", json={"email": email, "password": password}, headers=headers)


def login(client, email="ada@example.org", password=PASSWORD):
    return client.post("/v1/auth/login", json={"email": email, "password": password})


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


def service_token(client, secret=ORDERS_SECRET, grant="client_credentials"):
    basic = base64.b64encode(f"orders:{secret}".encode()).decode()
    return client.post("/v1/auth/token", data={"grant_type": grant}, headers={"Authorization": f"Basic {basic}"})


# --- registration -----------------------------------------------------------------------------


def test_register_normalises_the_email(client):
    response = register(client, email="  Ada@Example.ORG ")
    assert response.status_code == 201
    assert response.json()["email"] == "ada@example.org"
    assert response.json()["status"] == "ACTIVE"
    assert "password" not in response.text


def test_second_account_with_the_same_email_is_a_conflict(client):
    register(client)
    response = register(client, email="ADA@example.org")
    assert response.status_code == 409
    assert response.json()["type"] == "email-taken"


def test_repeated_registration_with_the_same_key_returns_the_same_user(client):
    first = register(client, key="key-1")
    second = register(client, key="key-1")
    assert second.status_code == 201
    assert second.json()["id"] == first.json()["id"]
    assert second.headers["Idempotent-Replayed"] == "true"


def test_same_key_for_another_email_is_rejected(client):
    register(client, key="key-1")
    response = register(client, email="bob@example.org", key="key-1")
    assert response.status_code == 422
    assert response.json()["type"] == "idempotency-key-reused"


def test_short_password_is_rejected(client):
    assert register(client, password="short").status_code == 422


# --- concurrency ------------------------------------------------------------------------------


def race(app, attempts, request):
    """Run `attempts` requests at the same instant, each from its own client and thread."""
    barrier = threading.Barrier(attempts)

    def one(_):
        local = TestClient(app)
        barrier.wait()
        return request(local)

    with ThreadPoolExecutor(attempts) as pool:
        return list(pool.map(one, range(attempts)))


def test_concurrent_registrations_of_one_email_create_one_account(app):
    responses = race(app, 10, lambda c: register(c))
    statuses = sorted(r.status_code for r in responses)
    assert statuses == [201] + [409] * 9


def test_concurrent_retries_with_one_key_all_get_the_same_account(app):
    responses = race(app, 10, lambda c: register(c, key="same-key"))
    assert {r.status_code for r in responses} == {201}
    assert len({r.json()["id"] for r in responses}) == 1


# --- login and tokens -------------------------------------------------------------------------


def test_login_returns_a_token_the_other_services_can_verify(client, public_key):
    user_id = register(client).json()["id"]
    response = login(client, email="ADA@example.org")
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    body = response.json()
    assert body["token_type"] == "Bearer" and body["expires_in"] == 900
    principal = TokenVerifier(public_key).verify(body["access_token"])
    assert principal.subject == user_id and principal.kind == "user"


def test_wrong_password_and_unknown_email_look_the_same(client):
    register(client)
    wrong = login(client, password="wrong-password-123")
    unknown = login(client, email="nobody@example.org")
    assert wrong.status_code == unknown.status_code == 401
    assert wrong.json()["detail"] == unknown.json()["detail"]


def test_me_requires_a_token(client):
    assert client.get("/v1/users/me").status_code == 401
    register(client)
    token = login(client).json()["access_token"]
    assert client.get("/v1/users/me", headers=bearer(token)).json()["email"] == "ada@example.org"


def test_service_token_with_client_credentials(client, public_key):
    response = service_token(client)
    assert response.status_code == 200
    principal = TokenVerifier(public_key).verify(response.json()["access_token"])
    assert principal.subject == "service:orders" and principal.is_service and "internal" in principal.scopes


def test_service_token_errors_follow_oauth(client):
    wrong = service_token(client, secret="wrong")
    assert wrong.status_code == 401 and wrong.json() == {"error": "invalid_client"}
    assert wrong.headers["WWW-Authenticate"].startswith("Basic")
    assert service_token(client, grant="password").json() == {"error": "unsupported_grant_type"}


def test_internal_endpoint_accepts_only_service_tokens(client):
    user_id = register(client).json()["id"]
    user_token = login(client).json()["access_token"]
    svc_token = service_token(client).json()["access_token"]
    assert client.get(f"/internal/v1/users/{user_id}", headers=bearer(user_token)).status_code == 403
    response = client.get(f"/internal/v1/users/{user_id}", headers=bearer(svc_token))
    assert response.status_code == 200 and response.json()["status"] == "ACTIVE"
    assert client.get(f"/internal/v1/users/{uuid.uuid4()}", headers=bearer(svc_token)).status_code == 404


def test_a_service_token_cannot_act_as_a_user(client):
    svc_token = service_token(client).json()["access_token"]
    assert client.get("/v1/users/me", headers=bearer(svc_token)).status_code == 403


# --- account closure --------------------------------------------------------------------------


def test_account_closure(client, steps):
    user_id = register(client).json()["id"]
    token = login(client).json()["access_token"]

    closed = client.delete("/v1/users/me", headers=bearer(token))
    assert closed.status_code == 200 and closed.json()["status"] == "DELETED"
    assert [name for name, _ in steps.calls] == ["portfolio", "market-data"]  # portfolio first
    assert all(str(uid) == user_id for _, uid in steps.calls)

    again = client.delete("/v1/users/me", headers=bearer(token))  # repeatable
    assert again.status_code == 200 and again.json()["status"] == "DELETED"
    assert client.get("/v1/users/me", headers=bearer(token)).status_code == 404
    assert login(client).status_code == 401


def test_email_of_a_closed_account_can_be_registered_again(client, settings):
    first_id = register(client).json()["id"]
    engine = create_engine(settings.database_url)
    with engine.begin() as connection:  # what the closure worker does at its last step
        connection.execute(text("UPDATE users SET status = 'DELETED', deleted_at = now()"))
    engine.dispose()
    second = register(client)
    assert second.status_code == 201 and second.json()["id"] != first_id


def test_readiness_checks_the_database(client):
    response = client.get("/ready")
    assert response.status_code == 200 and response.json()["checks"] == {"database": "ok"}
