"""PortfolioService over a real gRPC channel, and the REST API, from the same process."""

import uuid
from decimal import Decimal

import grpc
import pytest
from grpc_health.v1 import health_pb2, health_pb2_grpc
from papertrading.portfolio.v1 import portfolio_pb2 as pb
from papertrading.portfolio.v1 import portfolio_pb2_grpc as pb_grpc

from chassis.grpc import ClientInterceptor, from_money, to_money


@pytest.fixture
def stub(api, token):
    service_token = token("service:orders", service=True)["Authorization"].split()[1]
    channel = grpc.intercept_channel(grpc.insecure_channel(f"127.0.0.1:{api.grpc_port}"), ClientInterceptor(lambda: service_token))
    yield pb_grpc.PortfolioServiceStub(channel)
    channel.close()


def apply_request(user_id, side=pb.SIDE_BUY, quantity=10, price="100", order_id=None, symbol="AAPL"):
    return pb.ApplyOrderRequest(order_id=order_id or str(uuid.uuid4()), user_id=user_id, symbol=symbol,
                                side=side, quantity=quantity, price=to_money(Decimal(price)))


def open_portfolio(api, token, user):
    return api.post("/v1/portfolios", headers=token(user))


def test_open_portfolio_is_idempotent(api, token, user):
    first = open_portfolio(api, token, user)
    assert first.status_code == 201 and first.json()["cash"] == "10000.0000" and first.json()["positions"] == []
    assert open_portfolio(api, token, user).status_code == 200


def test_inactive_account_cannot_open(api, token, user, fake_users):
    fake_users.statuses[uuid.UUID(user)] = "DELETING"
    assert open_portfolio(api, token, user).status_code == 403


def test_apply_order_over_grpc(api, token, user, stub):
    open_portfolio(api, token, user)
    reply = stub.ApplyOrder(apply_request(user, quantity=10, price="355.58"))
    assert reply.outcome == pb.OUTCOME_APPLIED and not reply.replayed
    assert from_money(reply.cash) == Decimal("6444.2000") and reply.position_quantity == 10
    body = api.get("/v1/portfolios/me", headers=token(user)).json()
    assert body["cash"] == "6444.2000" and body["positions"] == [{"symbol": "AAPL", "quantity": 10}]
    audit = api.get("/v1/portfolios/me/audit", headers=token(user)).json()
    assert audit["consistent"] is True and audit["executed_buys"] == "3555.8000"


def test_retry_over_grpc_is_replayed(api, token, user, stub):
    open_portfolio(api, token, user)
    request = apply_request(user)
    stub.ApplyOrder(request)
    again = stub.ApplyOrder(request)
    assert again.replayed and from_money(again.cash) == Decimal("9000")


def test_rejection_is_a_reply_not_an_error(api, token, user, stub):
    open_portfolio(api, token, user)
    reply = stub.ApplyOrder(apply_request(user, side=pb.SIDE_SELL))
    assert reply.outcome == pb.OUTCOME_REJECTED and reply.reject_reason == pb.REJECT_REASON_INSUFFICIENT_SHARES


@pytest.mark.parametrize(
    ("request_change", "code"),
    [
        ({"order_id": "not-a-uuid"}, grpc.StatusCode.INVALID_ARGUMENT),
        ({"quantity": 0}, grpc.StatusCode.INVALID_ARGUMENT),
        ({"side": pb.SIDE_UNSPECIFIED}, grpc.StatusCode.INVALID_ARGUMENT),
    ],
)
def test_malformed_requests(api, token, user, stub, request_change, code):
    request = apply_request(user)
    for field, value in request_change.items():
        setattr(request, field, value)
    with pytest.raises(grpc.RpcError) as error:
        stub.ApplyOrder(request)
    assert error.value.code() == code


def test_order_id_reused_is_a_failed_precondition(api, token, user, stub):
    open_portfolio(api, token, user)
    request = apply_request(user)
    stub.ApplyOrder(request)
    request.quantity = 11
    with pytest.raises(grpc.RpcError) as error:
        stub.ApplyOrder(request)
    assert error.value.code() == grpc.StatusCode.FAILED_PRECONDITION


def test_grpc_requires_a_service_token(api, token, user):
    channel = grpc.insecure_channel(f"127.0.0.1:{api.grpc_port}")
    plain = pb_grpc.PortfolioServiceStub(channel)
    with pytest.raises(grpc.RpcError) as error:
        plain.ApplyOrder(apply_request(user))
    assert error.value.code() == grpc.StatusCode.UNAUTHENTICATED
    user_token = token(user)["Authorization"].split()[1]
    as_user = pb_grpc.PortfolioServiceStub(grpc.intercept_channel(channel, ClientInterceptor(lambda: user_token)))
    with pytest.raises(grpc.RpcError) as error:
        as_user.ApplyOrder(apply_request(user))
    assert error.value.code() == grpc.StatusCode.PERMISSION_DENIED
    channel.close()


def test_request_id_travels_in_metadata(api, token, user, stub):
    from chassis.logging import request_id_var

    open_portfolio(api, token, user)
    reset = request_id_var.set("grpc-req-7")
    try:
        _, call = stub.ApplyOrder.with_call(apply_request(user))
    finally:
        request_id_var.reset(reset)
    assert dict(call.initial_metadata())["x-request-id"] == "grpc-req-7"


def test_grpc_health(api):
    channel = grpc.insecure_channel(f"127.0.0.1:{api.grpc_port}")
    reply = health_pb2_grpc.HealthStub(channel).Check(health_pb2.HealthCheckRequest(service="papertrading.portfolio.v1.PortfolioService"))
    assert reply.status == health_pb2.HealthCheckResponse.SERVING
    channel.close()


def test_close_portfolio_is_internal_and_idempotent(api, token, user, stub):
    open_portfolio(api, token, user)
    path = f"/internal/v1/portfolios/{user}/close"
    assert api.post(path, headers=token(user)).status_code == 403
    service = token("service:users", service=True)
    assert api.post(path, headers=service).status_code == 204
    assert api.post(path, headers=service).status_code == 204
    assert api.get("/v1/portfolios/me", headers=token(user)).json()["status"] == "CLOSED"
    assert stub.ApplyOrder(apply_request(user)).reject_reason == pb.REJECT_REASON_PORTFOLIO_CLOSED
