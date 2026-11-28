"""Liveness and readiness.

/health  the process is alive and serving requests; it checks nothing else, so that a slow
         database does not get a healthy process restarted
/ready   the process can do its work: every check passes (its database answers, ...); a replica
         that is not ready gets no traffic, and comes back when the checks pass again
"""

import logging
from collections.abc import Callable

from fastapi import APIRouter
from fastapi.responses import JSONResponse

log = logging.getLogger(__name__)


def health_router(checks: dict[str, Callable[[], None]]) -> APIRouter:
    router = APIRouter(tags=["health"])

    @router.get("/health")
    def health():
        return {"status": "ok"}

    @router.get("/ready")
    def ready():
        results = {}
        for name, check in checks.items():
            try:
                check()
                results[name] = "ok"
            except Exception as exc:  # any failure makes the replica not ready
                log.warning("readiness check failed", extra={"check": name, "error": str(exc)})
                results[name] = "failing"
        ok = all(value == "ok" for value in results.values())
        return JSONResponse({"status": "ready" if ok else "not-ready", "checks": results}, status_code=200 if ok else 503)

    return router
