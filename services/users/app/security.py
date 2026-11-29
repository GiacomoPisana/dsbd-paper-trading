"""Passwords, signed tokens and the registry of service clients."""

import hashlib
import hmac
import time
import uuid
from typing import Literal

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from cryptography.hazmat.primitives import serialization

from chassis.auth import ALGORITHM, AUDIENCE, ISSUER


class Passwords:
    """Argon2id, the password hash recommended by OWASP and RFC 9106: slow and memory-hard on purpose."""

    def __init__(self, hasher: PasswordHasher | None = None):
        self._hasher = hasher or PasswordHasher()
        # Verified when the email is unknown, so that the reply takes as long as for a wrong
        # password: the response time does not tell which emails are registered.
        self._dummy_hash = self._hasher.hash("not-a-real-password")

    def hash(self, password: str) -> str:
        return self._hasher.hash(password)

    def verify(self, password_hash: str, password: str) -> bool:
        try:
            return self._hasher.verify(password_hash, password)
        except (VerificationError, InvalidHashError):
            return False

    def burn_time(self, password: str) -> None:
        self.verify(self._dummy_hash, password)

    def needs_rehash(self, password_hash: str) -> bool:
        """True when the hash was made with older parameters: it is replaced at the next login."""
        return self._hasher.check_needs_rehash(password_hash)


class JwtIssuer:
    """Signs the tokens of the platform with the private key of users (RS256)."""

    def __init__(self, private_key_pem: str, public_key_pem: str):
        self._private_key = private_key_pem
        public = serialization.load_pem_public_key(public_key_pem.encode())
        der = public.public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
        # Key id: the verifiers can tell which key signed a token, and a new key can be introduced
        # next to the old one when the keys are rotated.
        self.kid = hashlib.sha256(der).hexdigest()[:16]

    def issue(self, subject: str, *, typ: Literal["user", "service"], ttl: int, scope: str = "") -> str:
        now = int(time.time())
        claims = {
            "iss": ISSUER,
            "aud": AUDIENCE,
            "sub": subject,
            "iat": now,
            "exp": now + ttl,
            "jti": uuid.uuid4().hex,
            "typ": typ,
            "scope": scope,
        }
        return jwt.encode(claims, self._private_key, algorithm=ALGORITHM, headers={"kid": self.kid})


class ServiceClients:
    """The services allowed to get a service token, with their secrets."""

    def __init__(self, secrets: dict[str, str]):
        self._secrets = secrets

    @classmethod
    def from_text(cls, text: str) -> "ServiceClients":
        secrets = {}
        for line in text.splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                client_id, _, secret = line.partition(":")
                secrets[client_id.strip()] = secret.strip()
        return cls(secrets)

    def authenticate(self, client_id: str, secret: str) -> bool:
        expected = self._secrets.get(client_id)
        # compare_digest takes the same time wherever the strings differ: no timing side channel.
        if expected is None:
            hmac.compare_digest(secret.encode(), secret.encode())
            return False
        return hmac.compare_digest(expected.encode(), secret.encode())
