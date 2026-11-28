import httpx
import pytest

from chassis.circuit_breaker import CircuitBreaker
from chassis.errors import DependencyUnavailable
from chassis.http import ResilientClient, RetryPolicy
from chassis.logging import request_id_var


def make_client(handler, *, attempts=3, breaker=None):
    calls = []

    def recording(request: httpx.Request):
        calls.append(request)
        return handler(request, len(calls))

    client = ResilientClient(
        "dep",
        "http://dep",
        retry=RetryPolicy(attempts=attempts, base_delay=0),
        breaker=breaker,
        transport=httpx.MockTransport(recording),
        sleep=lambda _: None,
    )
    return client, calls


def test_get_is_retried_after_a_503_and_succeeds():
    client, calls = make_client(lambda req, n: httpx.Response(503 if n < 3 else 200, json={}))
    assert client.get("/x").status_code == 200
    assert len(calls) == 3


def test_get_is_retried_after_a_transport_error():
    def handler(req, n):
        if n == 1:
            raise httpx.ConnectError("refused")
        return httpx.Response(200)

    client, calls = make_client(handler)
    assert client.get("/x").status_code == 200
    assert len(calls) == 2


def test_post_without_idempotency_key_is_not_retried():
    client, calls = make_client(lambda req, n: httpx.Response(503))
    with pytest.raises(DependencyUnavailable):
        client.post("/x", json={})
    assert len(calls) == 1


def test_post_with_idempotency_key_is_retried():
    client, calls = make_client(lambda req, n: httpx.Response(503 if n == 1 else 201))
    assert client.post("/x", json={}, headers={"Idempotency-Key": "k"}).status_code == 201
    assert len(calls) == 2


def test_a_4xx_is_an_answer_and_is_not_retried():
    client, calls = make_client(lambda req, n: httpx.Response(404))
    assert client.get("/x").status_code == 404
    assert len(calls) == 1


def test_gives_up_after_the_last_attempt():
    client, calls = make_client(lambda req, n: httpx.Response(503), attempts=3)
    with pytest.raises(DependencyUnavailable):
        client.get("/x")
    assert len(calls) == 3


def test_open_circuit_fails_without_calling():
    breaker = CircuitBreaker("dep", failure_threshold=2, reset_timeout=60)
    client, calls = make_client(lambda req, n: httpx.Response(503), attempts=2, breaker=breaker)
    with pytest.raises(DependencyUnavailable):
        client.get("/x")
    with pytest.raises(DependencyUnavailable, match="circuit open"):
        client.get("/x")
    assert len(calls) == 2


def test_request_id_is_propagated():
    client, calls = make_client(lambda req, n: httpx.Response(200))
    token = request_id_var.set("req-123")
    try:
        client.get("/x")
    finally:
        request_id_var.reset(token)
    assert calls[0].headers["X-Request-ID"] == "req-123"
