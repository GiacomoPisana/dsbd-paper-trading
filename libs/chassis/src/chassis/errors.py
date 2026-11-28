"""Errors in one format for every service: Problem Details for HTTP APIs (RFC 9457).

Each error reply is an application/problem+json body with a stable `type`, so that a client
tells "insufficient cash" from "service unavailable" without parsing a message, and with the
request id, so that an error seen by a client can be found in the logs.
"""

import logging

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from chassis.request_id import current_request_id

log = logging.getLogger(__name__)

PROBLEM_JSON = "application/problem+json"


class ProblemError(Exception):
    """An error the service layer raises; the handler turns it into a problem+json reply."""

    status: int = 400
    type: str = "about:blank"
    title: str = "Bad Request"

    def __init__(self, detail: str | None = None, *, headers: dict[str, str] | None = None, **extra):
        super().__init__(detail or self.title)
        self.detail = detail or self.title
        self.headers = headers
        self.extra = extra


class NotFound(ProblemError):
    status, type, title = 404, "not-found", "Not Found"


class Conflict(ProblemError):
    status, type, title = 409, "conflict", "Conflict"


class Unauthorized(ProblemError):
    status, type, title = 401, "unauthorized", "Unauthorized"


class Forbidden(ProblemError):
    status, type, title = 403, "forbidden", "Forbidden"


class DependencyUnavailable(ProblemError):
    """A service or an external source this request needs did not answer in time."""

    status, type, title = 503, "dependency-unavailable", "Service Unavailable"


def problem(status: int, type_: str, title: str, detail: str, request: Request, headers=None, **extra) -> JSONResponse:
    body = {
        "type": type_,
        "title": title,
        "status": status,
        "detail": detail,
        "instance": request.url.path,
        "request_id": current_request_id(),
        **extra,
    }
    return JSONResponse(body, status_code=status, media_type=PROBLEM_JSON, headers=headers)


def install_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(ProblemError)
    async def _problem(request: Request, exc: ProblemError):
        if exc.status >= 500:
            log.warning("request failed", extra={"problem": exc.type, "detail": exc.detail})
        return problem(exc.status, exc.type, exc.title, exc.detail, request, exc.headers, **exc.extra)

    @app.exception_handler(HTTPException)
    async def _http(request: Request, exc: HTTPException):
        return problem(exc.status_code, "http-error", str(exc.detail), str(exc.detail), request, exc.headers)

    @app.exception_handler(RequestValidationError)
    async def _validation(request: Request, exc: RequestValidationError):
        errors = [{"loc": list(e["loc"]), "msg": e["msg"]} for e in exc.errors()]
        return problem(422, "validation-error", "Unprocessable Content", "invalid request", request, errors=errors)

    @app.exception_handler(Exception)
    async def _unexpected(request: Request, exc: Exception):
        log.exception("unhandled error")
        return problem(500, "internal-error", "Internal Server Error", "unexpected error", request)
