"""Client of the users service, shared by the services that need to know if an account is active.

A GET, so retried on failure; behind a circuit breaker, so that with users down the caller fails
fast with 503 instead of holding a thread for every timeout. The call carries a service token of
the calling service, obtained with its client credentials.
"""

import uuid

from chassis.auth import ServiceTokenProvider
from chassis.circuit_breaker import CircuitBreaker
from chassis.http import ResilientClient, RetryPolicy


class UsersClient:
    def __init__(self, base_url: str, client_id: str, client_secret: str):
        token = ServiceTokenProvider(f"{base_url}/v1/auth/token", client_id, client_secret)
        self._http = ResilientClient(
            "users",
            base_url,
            timeout=2.0,
            retry=RetryPolicy(attempts=3, base_delay=0.2, budget=5.0),
            breaker=CircuitBreaker("users", failure_threshold=5, reset_timeout=30),
            token=token,
        )

    def account_status(self, user_id: uuid.UUID) -> str | None:
        """ACTIVE, DELETING, DELETED, or None when users does not know the account."""
        response = self._http.get(f"/internal/v1/users/{user_id}")
        if response.status_code == 404:
            return None
        response.raise_for_status()
        return response.json()["status"]

    def close(self) -> None:
        self._http.close()
