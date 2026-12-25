from __future__ import annotations

import os
from dataclasses import dataclass


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


@dataclass(frozen=True)
class Config:
    app_id: str
    app_secret: str
    shared_secret: str
    host: str = "127.0.0.1"
    port: int = 8787
    max_skew_seconds: int = 300
    # base64 inflates the bundle by 4/3, so the body cap must exceed the bundle cap.
    max_body_bytes: int = 28 * 1024 * 1024
    max_bundle_bytes: int = 20 * 1024 * 1024
    max_concurrent_pushes: int = 4
    # Shared SQLite state (nonces, idempotency, token, cover cache) for multi-instance runs.
    db_path: str = "data/wxpush.sqlite3"
    workers: int = 1
    idempotency_wait_seconds: float = 60.0
    processing_lock_ttl: float = 300.0
    cover_wait_seconds: float = 15.0
    allowed_ips: tuple[str, ...] = ()
    tls_cert: str = ""
    tls_key: str = ""

    @classmethod
    def from_env(cls) -> "Config":
        allowed = tuple(x.strip() for x in _env("WXPUSH_ALLOWED_IPS").split(",") if x.strip())
        cfg = cls(
            app_id=_env("WX_APPID"),
            app_secret=_env("WX_APPSECRET"),
            shared_secret=_env("WXPUSH_SHARED_SECRET"),
            host=_env("WXPUSH_HOST", "127.0.0.1"),
            port=int(_env("WXPUSH_PORT", "8787")),
            max_skew_seconds=int(_env("WXPUSH_MAX_SKEW_SECONDS", "300")),
            max_body_bytes=int(_env("WXPUSH_MAX_BODY_BYTES", str(28 * 1024 * 1024))),
            max_bundle_bytes=int(_env("WXPUSH_MAX_BUNDLE_BYTES", str(20 * 1024 * 1024))),
            max_concurrent_pushes=int(_env("WXPUSH_MAX_CONCURRENT_PUSHES", "4")),
            db_path=_env("WXPUSH_DB_PATH", "data/wxpush.sqlite3"),
            workers=int(_env("WXPUSH_WORKERS", "1")),
            idempotency_wait_seconds=float(_env("WXPUSH_IDEMPOTENCY_WAIT_SECONDS", "60")),
            processing_lock_ttl=float(_env("WXPUSH_PROCESSING_LOCK_TTL", "300")),
            cover_wait_seconds=float(_env("WXPUSH_COVER_WAIT_SECONDS", "15")),
            allowed_ips=allowed,
            tls_cert=_env("WXPUSH_TLS_CERT"),
            tls_key=_env("WXPUSH_TLS_KEY"),
        )
        missing = [
            name
            for name, value in (
                ("WX_APPID", cfg.app_id),
                ("WX_APPSECRET", cfg.app_secret),
                ("WXPUSH_SHARED_SECRET", cfg.shared_secret),
            )
            if not value
        ]
        if missing:
            raise RuntimeError("missing required env vars: " + ", ".join(missing))
        if len(cfg.shared_secret) < 32:
            raise RuntimeError("WXPUSH_SHARED_SECRET must be at least 32 characters")
        if bool(cfg.tls_cert) != bool(cfg.tls_key):
            raise RuntimeError("WXPUSH_TLS_CERT and WXPUSH_TLS_KEY must be set together")
        if not 1 <= cfg.port <= 65535:
            raise RuntimeError("WXPUSH_PORT must be between 1 and 65535")
        if cfg.max_skew_seconds < 1 or cfg.max_concurrent_pushes < 1:
            raise RuntimeError("WXPUSH_MAX_SKEW_SECONDS and WXPUSH_MAX_CONCURRENT_PUSHES must be >= 1")
        if cfg.workers < 1:
            raise RuntimeError("WXPUSH_WORKERS must be >= 1")
        if cfg.processing_lock_ttl < 1 or cfg.idempotency_wait_seconds < 0 or cfg.cover_wait_seconds < 0:
            raise RuntimeError("invalid WXPUSH_PROCESSING_LOCK_TTL / wait seconds")
        # A bundle at the cap must still fit in the body after base64 + JSON framing.
        if cfg.max_body_bytes < (cfg.max_bundle_bytes * 4 + 2) // 3 + 65536:
            raise RuntimeError(
                "WXPUSH_MAX_BODY_BYTES is too small for WXPUSH_MAX_BUNDLE_BYTES after base64 encoding"
            )
        return cfg
