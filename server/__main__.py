"""Run the pub-tools service: python -m server

State (replay nonces, idempotency claims/results, access_token, cover cache)
lives in a shared SQLite database, so several workers or several instances on
the same host can run concurrently. Set PUB_TOOLS_WORKERS to scale up.

For instances on different hosts, SQLite on a network filesystem is not a safe
locking substrate; move server/store.py to Postgres/Redis first.
"""
from __future__ import annotations

import uvicorn

from .config import Config


def main() -> None:
    cfg = Config.from_env()
    kwargs = {"host": cfg.host, "port": cfg.port, "workers": cfg.workers, "log_level": "info"}
    if cfg.tls_cert and cfg.tls_key:
        kwargs["ssl_certfile"] = cfg.tls_cert
        kwargs["ssl_keyfile"] = cfg.tls_key
    uvicorn.run("server.app:create_app", factory=True, **kwargs)


if __name__ == "__main__":
    main()
