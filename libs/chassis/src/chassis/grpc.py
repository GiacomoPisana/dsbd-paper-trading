"""gRPC: the same hygiene as HTTP, through interceptors, and Money conversions.

Server side, every call goes through one interceptor that:
- takes the request id from the x-request-id metadata (or creates one) for the logs;
- authenticates the caller from the authorization metadata: only services of the platform,
  with an internal-scope token, may call;
- writes one access log line per call, with the method, the status code and the duration.
Client side, an interceptor adds the request id and a service token to every call.

Needs the `grpc` extra of chassis (grpcio, googleapis-common-protos).
"""

import logging
import re
import time
from collections.abc import Callable
from decimal import ROUND_HALF_EVEN, Decimal

import grpc
from google.type.money_pb2 import Money

from chassis.auth import INTERNAL_SCOPE, TokenVerifier
from chassis.errors import Unauthorized
from chassis.logging import request_id_var
from chassis.request_id import new_request_id

REQUEST_ID_KEY = "x-request-id"
_VALID_ID = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
NANOS = Decimal(1_000_000_000)

access_log = logging.getLogger("access")


class ServerInterceptor(grpc.ServerInterceptor):
    def __init__(self, verifier: TokenVerifier):
        self._verifier = verifier

    def intercept_service(self, continuation, handler_call_details):
        handler = continuation(handler_call_details)
        if handler is None or handler.unary_unary is None:
            return handler
        method = handler_call_details.method
        if method.startswith("/grpc.health."):  # health checks: no token, no access log
            return handler
        inner = handler.unary_unary

        def behaviour(request, context: grpc.ServicerContext):
            metadata = dict(context.invocation_metadata())
            incoming = metadata.get(REQUEST_ID_KEY, "")
            token = request_id_var.set(incoming if _VALID_ID.match(incoming) else new_request_id())
            started = time.perf_counter()
            code = grpc.StatusCode.OK
            try:
                context.send_initial_metadata(((REQUEST_ID_KEY, request_id_var.get()),))
                self._authenticate(metadata.get("authorization", ""), context)
                return inner(request, context)
            except Exception:
                code = context.code() or grpc.StatusCode.UNKNOWN
                raise
            finally:
                if code is grpc.StatusCode.OK and context.code() not in (None, grpc.StatusCode.OK):
                    code = context.code()
                access_log.info(
                    "rpc",
                    extra={"method": method, "code": code.name,
                           "duration_ms": round((time.perf_counter() - started) * 1000, 1)},
                )
                request_id_var.reset(token)

        return grpc.unary_unary_rpc_method_handler(
            behaviour,
            request_deserializer=handler.request_deserializer,
            response_serializer=handler.response_serializer,
        )

    def _authenticate(self, header: str, context: grpc.ServicerContext) -> None:
        scheme, _, token = header.partition(" ")
        if scheme.lower() != "bearer" or not token:
            context.abort(grpc.StatusCode.UNAUTHENTICATED, "missing bearer token")
        try:
            principal = self._verifier.verify(token)
        except Unauthorized as exc:
            context.abort(grpc.StatusCode.UNAUTHENTICATED, exc.detail)
        if not principal.is_service or INTERNAL_SCOPE not in principal.scopes:
            context.abort(grpc.StatusCode.PERMISSION_DENIED, "only services of the platform may call")


class _ClientCallDetails(grpc.ClientCallDetails):
    def __init__(self, details, metadata):
        self.method = details.method
        self.timeout = details.timeout
        self.credentials = details.credentials
        self.wait_for_ready = details.wait_for_ready
        self.compression = details.compression
        self.metadata = metadata


class ClientInterceptor(grpc.UnaryUnaryClientInterceptor):
    """Adds the current request id and a bearer token to every unary call."""

    def __init__(self, token: Callable[[], str] | None = None):
        self._token = token

    def intercept_unary_unary(self, continuation, client_call_details, request):
        metadata = list(client_call_details.metadata or [])
        if (request_id := request_id_var.get()) is not None:
            metadata.append((REQUEST_ID_KEY, request_id))
        if self._token is not None:
            metadata.append(("authorization", f"Bearer {self._token()}"))
        return continuation(_ClientCallDetails(client_call_details, metadata), request)


def to_money(amount: Decimal, currency: str = "USD") -> Money:
    """google.type.Money: whole units plus nanos (10^-9), both with the sign of the amount."""
    nanos_total = (amount * NANOS).to_integral_value(rounding=ROUND_HALF_EVEN)
    units, nanos = divmod(abs(int(nanos_total)), 1_000_000_000)
    sign = -1 if nanos_total < 0 else 1
    return Money(currency_code=currency, units=sign * units, nanos=sign * nanos)


def from_money(money: Money) -> Decimal:
    return Decimal(money.units) + Decimal(money.nanos) / NANOS
