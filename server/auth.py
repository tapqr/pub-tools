from __future__ import annotations

import hashlib
import hmac
import time
from typing import Any, Mapping


class AuthError(Exception):
    def __init__(self, message: str, code: str = "unauthorized") -> None:
        super().__init__(message)
        self.code = code


def sign(secret: str, method: str, path: str, timestamp: str, nonce: str, body: bytes,
         idempotency_key: str = "") -> str:
    """HMAC-SHA256 binding method, path, timestamp, nonce, idempotency key and body hash."""
    body_hash = hashlib.sha256(body).hexdigest()
    canonical = "\n".join(
        [method.upper(), path, timestamp, nonce, idempotency_key, body_hash]
    ).encode("utf-8")
    return hmac.new(secret.encode("utf-8"), canonical, hashlib.sha256).hexdigest()


class NonceStore:
    """In-memory replay guard for single-process use and tests.

    Production multi-instance deployments use StoreNonceStore (SQLite) instead,
    so a nonce consumed by one instance is rejected by every other instance and
    survives restarts.
    """

    def __init__(self, ttl_seconds: int = 600) -> None:
        self._ttl = ttl_seconds
        self._seen: dict[str, float] = {}

    def remember(self, nonce: str, now: float) -> bool:
        """Return False when the nonce was already used inside the TTL window."""
        self._prune(now)
        if nonce in self._seen:
            return False
        self._seen[nonce] = now + self._ttl
        return True

    def _prune(self, now: float) -> None:
        expired = [key for key, expiry in self._seen.items() if expiry < now]
        for key in expired:
            del self._seen[key]


def verify_request(
    secret: str,
    headers: Mapping[str, str],
    body: bytes,
    max_skew_seconds: int,
    nonces: NonceStore,
    method: str = "POST",
    path: str = "/v1/push",
    now: float | None = None,
) -> None:
    """Raise AuthError unless the request carries a fresh, correctly signed, unseen nonce."""
    timestamp = headers.get("x-pub-tools-timestamp", "")
    nonce = headers.get("x-pub-tools-nonce", "")
    signature = headers.get("x-pub-tools-signature", "")
    idempotency_key = headers.get("x-idempotency-key", "").strip()
    if not timestamp or not nonce or not signature:
        raise AuthError("missing authentication headers")
    try:
        ts_value = int(timestamp)
    except ValueError:
        raise AuthError("invalid timestamp header") from None
    nonce = nonce.strip()
    if not 8 <= len(nonce) <= 64:
        raise AuthError("invalid nonce header")
    current = time.time() if now is None else now
    if abs(current - ts_value) > max_skew_seconds:
        raise AuthError("timestamp outside allowed window", code="stale_timestamp")
    expected = sign(secret, method, path, timestamp, nonce, body, idempotency_key)
    if not hmac.compare_digest(expected, signature.strip().lower()):
        raise AuthError("bad signature")
    # Only consume the nonce after the signature checks out, so unauthenticated
    # traffic cannot fill the replay cache.
    if not nonces.remember(nonce, current):
        raise AuthError("nonce already used", code="replay")


class StoreNonceStore:
    """Adapter exposing the same remember() API on top of the SQLite Store."""

    def __init__(self, store: Any, ttl_seconds: float) -> None:
        self._store = store
        self._ttl = ttl_seconds

    def remember(self, nonce: str, now: float) -> bool:
        return self._store.claim_nonce(nonce, self._ttl, now=now)
