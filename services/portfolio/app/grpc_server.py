"""The gRPC side of portfolio: PortfolioService.ApplyOrder, called by orders.

Business outcomes (applied, rejected) are normal replies; status codes are kept for problems with
the call itself, so that orders can tell what to retry:
  INVALID_ARGUMENT     malformed request: retrying will not help
  FAILED_PRECONDITION  order_id reused for a different order: a bug of the caller
  UNAVAILABLE          the database is not reachable: safe to retry, ApplyOrder is idempotent
"""

import logging
import uuid
from concurrent import futures

import grpc
from grpc_health.v1 import health, health_pb2, health_pb2_grpc
from papertrading.portfolio.v1 import portfolio_pb2 as pb
from papertrading.portfolio.v1 import portfolio_pb2_grpc as pb_grpc
from sqlalchemy.exc import OperationalError
from sqlalchemy.exc import TimeoutError as PoolTimeout
from sqlalchemy.orm import Session, sessionmaker

from app import service
from app.models import Outcome, RejectReason, Side
from chassis.auth import TokenVerifier
from chassis.grpc import ServerInterceptor, from_money, to_money

log = logging.getLogger(__name__)

SIDES = {pb.SIDE_BUY: Side.BUY, pb.SIDE_SELL: Side.SELL}
REASONS = {
    RejectReason.INSUFFICIENT_CASH: pb.REJECT_REASON_INSUFFICIENT_CASH,
    RejectReason.INSUFFICIENT_SHARES: pb.REJECT_REASON_INSUFFICIENT_SHARES,
    RejectReason.PORTFOLIO_NOT_FOUND: pb.REJECT_REASON_PORTFOLIO_NOT_FOUND,
    RejectReason.PORTFOLIO_CLOSED: pb.REJECT_REASON_PORTFOLIO_CLOSED,
}
SERVICE_NAME = pb.DESCRIPTOR.services_by_name["PortfolioService"].full_name


class PortfolioServicer(pb_grpc.PortfolioServiceServicer):
    def __init__(self, sessions: sessionmaker[Session], currency: str):
        self._sessions = sessions
        self._currency = currency

    def ApplyOrder(self, request: pb.ApplyOrderRequest, context: grpc.ServicerContext) -> pb.ApplyOrderResponse:
        try:
            order = service.OrderRequest(
                order_id=uuid.UUID(request.order_id),
                user_id=uuid.UUID(request.user_id),
                symbol=request.symbol.strip().upper(),
                side=SIDES[request.side],
                quantity=request.quantity,
                price=from_money(request.price),
            )
            if request.price.currency_code != self._currency:
                raise service.InvalidOrder(f"price must be in {self._currency}")
            with self._sessions() as session:
                result = service.apply_order(order, session)
        except (ValueError, KeyError) as exc:  # bad UUID, unknown side, InvalidOrder
            context.abort(grpc.StatusCode.INVALID_ARGUMENT, str(exc) or "invalid request")
        except service.OrderIdReused as exc:
            context.abort(grpc.StatusCode.FAILED_PRECONDITION, str(exc))
        except (OperationalError, PoolTimeout):
            log.warning("database unavailable", exc_info=True)
            context.abort(grpc.StatusCode.UNAVAILABLE, "portfolio database unavailable, retry")

        return pb.ApplyOrderResponse(
            order_id=str(result.order_id),
            outcome=pb.OUTCOME_APPLIED if result.outcome == Outcome.APPLIED else pb.OUTCOME_REJECTED,
            reject_reason=REASONS.get(result.reject_reason, pb.REJECT_REASON_UNSPECIFIED),
            cash=to_money(result.cash_after, self._currency) if result.cash_after is not None else None,
            position_quantity=result.position_after or 0,
            replayed=result.replayed,
        )


def build_server(servicer: PortfolioServicer, verifier: TokenVerifier, port: int, workers: int):
    """A gRPC server with the chassis interceptor, the standard health service, and a port."""
    server = grpc.server(futures.ThreadPoolExecutor(max_workers=workers), interceptors=[ServerInterceptor(verifier)])
    pb_grpc.add_PortfolioServiceServicer_to_server(servicer, server)
    health_servicer = health.HealthServicer()
    health_pb2_grpc.add_HealthServicer_to_server(health_servicer, server)
    # Plaintext inside the private network of the stack: callers are authenticated by their token.
    bound = server.add_insecure_port(f"[::]:{port}")
    return server, health_servicer, bound


def set_serving(health_servicer: health.HealthServicer, serving: bool) -> None:
    status = health_pb2.HealthCheckResponse.SERVING if serving else health_pb2.HealthCheckResponse.NOT_SERVING
    for name in ("", SERVICE_NAME):
        health_servicer.set(name, status)
