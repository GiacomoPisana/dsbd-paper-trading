import json
import logging
import time

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import Depends
from fastapi.testclient import TestClient

from chassis.app import create_service_app
from chassis.auth import AUDIENCE, ISSUER, Principal, TokenVerifier, get_principal, require_service
from chassis.errors import NotFound
from chassis.logging import JsonFormatter


@pytest.fixture(scope="module")
def keys():
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public_pem = private.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    ).decode()
    return private, public_pem


def token(private, **claims):
    now = int(time.time())
    base = {"iss": ISSUER, "aud": AUDIENCE, "sub": "u1", "iat": now, "exp": now + 60}
    return jwt.encode(base | claims, private, algorithm="RS256")


@pytest.fixture
def client(keys):
    _, public_pem = keys
    failing = {"db": lambda: (_ for _ in ()).throw(RuntimeError("down"))}
    app = create_service_app("test", token_verifier=TokenVerifier(public_pem))

    @app.get("/missing")
    def missing():
        raise NotFound("thing not found")

    @app.get("/me")
    def me(principal: Principal = Depends(get_principal)):
        return {"sub": principal.subject, "kind": principal.kind}

    @app.get("/internal")
    def internal(principal: Principal = Depends(require_service)):
        return {"ok": True}

    ready_app = create_service_app("test2", readiness_checks=failing)
    return TestClient(app), TestClient(ready_app)


def test_request_id_is_echoed_and_generated(client):
    api, _ = client
    assert api.get("/health", headers={"X-Request-ID": "abc-1"}).headers["X-Request-ID"] == "abc-1"
    assert len(api.get("/health").headers["X-Request-ID"]) == 36
    # an id that does not look like one is replaced
    assert api.get("/health", headers={"X-Request-ID": "bad id\n"}).headers["X-Request-ID"] != "bad id\n"


def test_errors_are_problem_details(client):
    api, _ = client
    response = api.get("/missing", headers={"X-Request-ID": "r-9"})
    assert response.status_code == 404
    assert response.headers["content-type"] == "application/problem+json"
    body = response.json()
    assert body["type"] == "not-found" and body["detail"] == "thing not found" and body["request_id"] == "r-9"


def test_readiness_fails_when_a_check_fails(client):
    _, ready = client
    response = ready.get("/ready")
    assert response.status_code == 503
    assert response.json()["checks"] == {"db": "failing"}
    assert ready.get("/health").status_code == 200


def test_valid_user_token(client, keys):
    api, _ = client
    response = api.get("/me", headers={"Authorization": f"Bearer {token(keys[0])}"})
    assert response.json() == {"sub": "u1", "kind": "user"}


@pytest.mark.parametrize(
    "claims",
    [{"exp": int(time.time()) - 60}, {"aud": "someone-else"}, {"iss": "someone-else"}],
)
def test_rejected_tokens(client, keys, claims):
    api, _ = client
    assert api.get("/me", headers={"Authorization": f"Bearer {token(keys[0], **claims)}"}).status_code == 401


@pytest.mark.parametrize("header", [None, "Basic abc", "Bearer "])
def test_missing_bearer_token_is_a_problem_401(client, header):
    api, _ = client
    response = api.get("/me", headers={"Authorization": header} if header else {})
    assert response.status_code == 401
    assert response.headers["content-type"] == "application/problem+json"
    assert response.headers["www-authenticate"] == "Bearer"


def test_openapi_declares_the_bearer_scheme(client):
    """So that /docs shows the Authorize button and sends the token."""
    api, _ = client
    spec = api.get("/openapi.json").json()
    schemes = spec["components"]["securitySchemes"]
    assert schemes["HTTPBearer"] == {"type": "http", "scheme": "bearer", "description": schemes["HTTPBearer"]["description"]}
    assert spec["paths"]["/me"]["get"]["security"] == [{"HTTPBearer": []}]


def test_token_signed_by_another_key_is_rejected(client):
    api, _ = client
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    assert api.get("/me", headers={"Authorization": f"Bearer {token(other)}"}).status_code == 401


def test_internal_endpoint_requires_a_service_token(client, keys):
    api, _ = client
    user = token(keys[0])
    service = token(keys[0], sub="service:orders", typ="service", scope="internal")
    assert api.get("/internal", headers={"Authorization": f"Bearer {user}"}).status_code == 403
    assert api.get("/internal", headers={"Authorization": f"Bearer {service}"}).status_code == 200
    assert api.get("/internal").status_code == 401


def test_json_log_line_carries_extra_fields():
    record = logging.LogRecord("x", logging.INFO, "", 0, "hello", None, None)
    record.order_id = "o-1"
    line = json.loads(JsonFormatter("svc").format(record))
    assert line["msg"] == "hello" and line["service"] == "svc" and line["order_id"] == "o-1"
