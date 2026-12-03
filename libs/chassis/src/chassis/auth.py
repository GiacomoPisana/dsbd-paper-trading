"""Authentication with JSON Web Tokens signed by the users service (RS256).

users signs tokens with its private key; every other service verifies them with the public
key alone, without calling users on each request. Two kinds of token:

- user token     sub = the user id; a user acts only on their own resources
- service token  sub = "service:<name>", scope "internal"; obtained by a service with the
                 OAuth 2.0 client credentials grant, for calls made on its own behalf
                 (background workers, internal endpoints, the gRPC call to portfolio)
"""

import logging
import threading
import time
from dataclasses import dataclass, field
from typing import Literal

import httpx
import jwt
from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from chassis.errors import DependencyUnavailable, Forbidden, Unauthorized

log = logging.getLogger(__name__)

ISSUER = "paper-trading-users"
AUDIENCE = "paper-trading"
ALGORITHM = "RS256"
INTERNAL_SCOPE = "internal"


@dataclass(frozen=True)
class Principal:
    subject: str
    kind: Literal["user", "service"]
    scopes: frozenset[str] = field(default_factory=frozenset)

    @property
    def is_service(self) -> bool:
        return self.kind == "service"


class TokenVerifier:
    def __init__(self, public_key_pem: str, *, issuer: str = ISSUER, audience: str = AUDIENCE, leeway: int = 10):
        self._key = public_key_pem
        self._issuer = issuer
        self._audience = audience
        self._leeway = leeway  # seconds of clock skew tolerated between the machines

    def verify(self, token: str) -> Principal:
        try:
            claims = jwt.decode(
                token,
                self._key,
                algorithms=[ALGORITHM],  # fixed: a token cannot choose a weaker algorithm
                issuer=self._issuer,
                audience=self._audience,
                leeway=self._leeway,
                options={"require": ["exp", "iat", "sub", "iss", "aud"]},
            )
        except jwt.ExpiredSignatureError as exc:
            raise Unauthorized("token expired", headers={"WWW-Authenticate": 'Bearer error="invalid_token"'}) from exc
        except jwt.InvalidTokenError as exc:
            raise Unauthorized("invalid token", headers={"WWW-Authenticate": 'Bearer error="invalid_token"'}) from exc
        kind = "service" if claims.get("typ") == "service" else "user"
        return Principal(claims["sub"], kind, frozenset(claims.get("scope", "").split()))


# Declares the bearer scheme in the OpenAPI document (the Authorize button of /docs); the missing
# token is reported by get_principal, as problem+json, instead of by FastAPI.
bearer_scheme = HTTPBearer(auto_error=False, description="Token from POST /v1/auth/login (users) or /v1/auth/token (services)")


def get_principal(request: Request, credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme)) -> Principal:
    """FastAPI dependency: the caller, from the bearer token; 401 without a valid one."""
    if credentials is None or not credentials.credentials:
        raise Unauthorized("missing bearer token", headers={"WWW-Authenticate": "Bearer"})
    verifier: TokenVerifier = request.app.state.token_verifier
    return verifier.verify(credentials.credentials)


def require_service(principal: Principal = Depends(get_principal)) -> Principal:
    """FastAPI dependency for internal endpoints: only other services of the platform."""
    if not principal.is_service or INTERNAL_SCOPE not in principal.scopes:
        raise Forbidden("internal endpoint")
    return principal


def ensure_can_act_for(principal: Principal, user_id: str) -> None:
    """A user acts only on their own resources; a service of the platform on anyone's."""
    if principal.is_service and INTERNAL_SCOPE in principal.scopes:
        return
    if principal.subject != user_id:
        raise Forbidden("cannot act on another user's resources")


class ServiceTokenProvider:
    """Gets a service token with the client credentials grant, and reuses it until shortly before it expires."""

    def __init__(self, token_url: str, client_id: str, client_secret: str, *, timeout: float = 2.0, margin: float = 30.0):
        self._token_url = token_url
        self._client_id = client_id
        self._client_secret = client_secret
        self._timeout = timeout
        self._margin = margin
        self._lock = threading.Lock()
        self._token: str | None = None
        self._expires_at = 0.0

    def __call__(self) -> str:
        with self._lock:  # one refresh at a time; the other threads wait and reuse it
            if self._token is None or time.monotonic() >= self._expires_at - self._margin:
                self._refresh()
            return self._token

    def _refresh(self) -> None:
        try:
            response = httpx.post(
                self._token_url,
                data={"grant_type": "client_credentials", "scope": INTERNAL_SCOPE},
                auth=(self._client_id, self._client_secret),
                timeout=self._timeout,
            )
        except httpx.TransportError as exc:
            raise DependencyUnavailable("users unavailable: cannot obtain a service token") from exc
        if response.status_code != 200:
            log.error("service token refused", extra={"status": response.status_code})
            raise DependencyUnavailable("cannot obtain a service token")
        body = response.json()
        self._token = body["access_token"]
        self._expires_at = time.monotonic() + body["expires_in"]
