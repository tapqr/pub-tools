"""SQLite-backed shared state so several pub-tools instances can run safely.

Holds: replay nonces, idempotency claims/results, the WeChat access_token and
the cover material cache. WAL mode plus BEGIN IMMEDIATE transactions give
atomic cross-process claims; busy_timeout handles writer contention.

Scope: multiple processes on the SAME host (or containers sharing one local
volume). SQLite over NFS/network filesystems is not reliable for locking; for
cross-host deployments move this layer to Postgres/Redis instead.
"""
from __future__ import annotations

import asyncio
import functools
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, Optional, Tuple

SCHEMA = """
CREATE TABLE IF NOT EXISTS nonces (
    nonce TEXT PRIMARY KEY,
    expires_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS idempotency (
    key TEXT PRIMARY KEY,
    body_hash TEXT NOT NULL,
    status TEXT NOT NULL,
    result_json TEXT,
    expires_at REAL NOT NULL,
    lock_expires_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS token_cache (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    access_token TEXT NOT NULL,
    expires_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS cover_cache (
    sha256 TEXT PRIMARY KEY,
    media_id TEXT,
    expires_at REAL NOT NULL,
    lock_expires_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_nonces_expires ON nonces(expires_at);
CREATE INDEX IF NOT EXISTS idx_idem_expires ON idempotency(expires_at);
CREATE INDEX IF NOT EXISTS idx_cover_expires ON cover_cache(expires_at);
"""


def _transient_retry(func: Callable) -> Callable:
    """Retry short, idempotent write ops on transient SQLite lock/readonly errors.

    All decorated methods are keyed claims/updates/deletes, so replaying them
    after a transient failure cannot double-apply an effect.
    """

    @functools.wraps(func)
    def wrapper(self, *args, **kwargs):
        for attempt in range(5):
            try:
                return func(self, *args, **kwargs)
            except sqlite3.OperationalError as exc:
                text = str(exc).lower()
                if ("locked" in text or "readonly" in text) and attempt < 4:
                    time.sleep(0.05 * (attempt + 1))
                    continue
                raise

    return wrapper


class Store:
    def __init__(self, path: str, busy_timeout_ms: int = 5000) -> None:
        self.path = path
        self._lock = threading.RLock()
        if path != ":memory:":
            Path(path).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)
        # Several instances may initialise WAL at the same moment; retry briefly
        # instead of failing startup on a transient lock/readonly error.
        last_error: Exception | None = None
        for attempt in range(6):
            try:
                self._conn = sqlite3.connect(
                    path, timeout=busy_timeout_ms / 1000.0, check_same_thread=False, isolation_level=None
                )
                self._conn.row_factory = sqlite3.Row
                with self._lock:
                    self._conn.execute(f"PRAGMA busy_timeout = {int(busy_timeout_ms)}")
                    if path != ":memory:":
                        self._conn.execute("PRAGMA journal_mode = WAL")
                    self._conn.execute("PRAGMA synchronous = NORMAL")
                    self._conn.executescript(SCHEMA)
                break
            except sqlite3.OperationalError as exc:
                last_error = exc
                time.sleep(0.05 * (attempt + 1))
        else:
            raise RuntimeError(f"cannot initialise SQLite store at {path}: {last_error}")
        self._ops_since_prune = 0

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
                self._conn.execute("COMMIT")
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise

    def _maybe_prune(self, now: float) -> None:
        self._ops_since_prune += 1
        if self._ops_since_prune >= 64:
            self._ops_since_prune = 0
            self.prune(now)

    # ---- nonces -------------------------------------------------------
    @_transient_retry
    def claim_nonce(self, nonce: str, ttl_seconds: float, now: Optional[float] = None) -> bool:
        """Atomically remember a nonce. False means it was already used (replay)."""
        now = time.time() if now is None else now
        with self._write() as conn:
            cur = conn.execute(
                "INSERT OR IGNORE INTO nonces(nonce, expires_at) VALUES(?, ?)",
                (nonce, now + ttl_seconds),
            )
            inserted = cur.rowcount == 1
        self._maybe_prune(now)
        return inserted

    # ---- idempotency --------------------------------------------------
    @_transient_retry
    def idem_claim(self, key: str, body_hash: str, lock_ttl: float,
                   now: Optional[float] = None) -> str:
        """Return 'claimed', 'cached', 'conflict' or 'busy'."""
        now = time.time() if now is None else now
        with self._write() as conn:
            row = conn.execute("SELECT * FROM idempotency WHERE key = ?", (key,)).fetchone()
            if row is not None:
                if row["status"] == "done" and row["expires_at"] > now:
                    return "cached" if row["body_hash"] == body_hash else "conflict"
                if row["status"] == "processing" and row["lock_expires_at"] > now:
                    return "busy"
                conn.execute(
                    "UPDATE idempotency SET body_hash=?, status='processing', result_json=NULL,"
                    " expires_at=0, lock_expires_at=?, updated_at=? WHERE key=?",
                    (body_hash, now + lock_ttl, now, key),
                )
            else:
                conn.execute(
                    "INSERT INTO idempotency(key, body_hash, status, result_json, expires_at,"
                    " lock_expires_at, updated_at) VALUES(?, ?, 'processing', NULL, 0, ?, ?)",
                    (key, body_hash, now + lock_ttl, now),
                )
        self._maybe_prune(now)
        return "claimed"

    def idem_result(self, key: str, now: Optional[float] = None) -> Optional[Dict[str, Any]]:
        now = time.time() if now is None else now
        with self._lock:
            row = self._conn.execute(
                "SELECT body_hash, result_json FROM idempotency"
                " WHERE key=? AND status='done' AND expires_at > ?",
                (key, now),
            ).fetchone()
        if row is None or row["result_json"] is None:
            return None
        return {"body_hash": row["body_hash"], "result_json": row["result_json"]}

    @_transient_retry
    def idem_finish(self, key: str, result_json: str, ttl_seconds: float,
                    now: Optional[float] = None) -> None:
        now = time.time() if now is None else now
        with self._write() as conn:
            conn.execute(
                "UPDATE idempotency SET status='done', result_json=?, expires_at=?,"
                " lock_expires_at=0, updated_at=? WHERE key=?",
                (result_json, now + ttl_seconds, now, key),
            )

    @_transient_retry
    def idem_release(self, key: str) -> None:
        """Drop a processing claim so a retry can proceed after a failure."""
        with self._write() as conn:
            conn.execute("DELETE FROM idempotency WHERE key=? AND status='processing'", (key,))

    # ---- access token -------------------------------------------------
    def token_get(self, now: Optional[float] = None) -> Optional[Tuple[str, float]]:
        now = time.time() if now is None else now
        with self._lock:
            row = self._conn.execute(
                "SELECT access_token, expires_at FROM token_cache WHERE id=1 AND expires_at > ?",
                (now,),
            ).fetchone()
        return (row["access_token"], row["expires_at"]) if row else None

    @_transient_retry
    def token_set(self, token: str, expires_at: float) -> None:
        with self._write() as conn:
            conn.execute(
                "INSERT INTO token_cache(id, access_token, expires_at) VALUES(1, ?, ?)"
                " ON CONFLICT(id) DO UPDATE SET access_token=excluded.access_token,"
                " expires_at=excluded.expires_at",
                (token, expires_at),
            )

    # ---- cover material cache ----------------------------------------
    def cover_get(self, sha256: str, now: Optional[float] = None) -> Optional[str]:
        now = time.time() if now is None else now
        with self._lock:
            row = self._conn.execute(
                "SELECT media_id FROM cover_cache WHERE sha256=? AND media_id IS NOT NULL"
                " AND expires_at > ?",
                (sha256, now),
            ).fetchone()
        return row["media_id"] if row else None

    @_transient_retry
    def cover_claim(self, sha256: str, lock_ttl: float, now: Optional[float] = None) -> str:
        """Return 'cached', 'claimed' or 'busy'."""
        now = time.time() if now is None else now
        with self._write() as conn:
            row = conn.execute("SELECT * FROM cover_cache WHERE sha256=?", (sha256,)).fetchone()
            if row is not None:
                if row["media_id"] is not None and row["expires_at"] > now:
                    return "cached"
                if row["media_id"] is None and row["lock_expires_at"] > now:
                    return "busy"
                conn.execute(
                    "UPDATE cover_cache SET media_id=NULL, expires_at=0, lock_expires_at=? WHERE sha256=?",
                    (now + lock_ttl, sha256),
                )
            else:
                conn.execute(
                    "INSERT INTO cover_cache(sha256, media_id, expires_at, lock_expires_at)"
                    " VALUES(?, NULL, 0, ?)",
                    (sha256, now + lock_ttl),
                )
        return "claimed"

    @_transient_retry
    def cover_set(self, sha256: str, media_id: str, ttl_seconds: float,
                  now: Optional[float] = None) -> None:
        now = time.time() if now is None else now
        with self._write() as conn:
            conn.execute(
                "INSERT INTO cover_cache(sha256, media_id, expires_at, lock_expires_at)"
                " VALUES(?, ?, ?, 0) ON CONFLICT(sha256) DO UPDATE SET media_id=excluded.media_id,"
                " expires_at=excluded.expires_at, lock_expires_at=0",
                (sha256, media_id, now + ttl_seconds),
            )

    @_transient_retry
    def cover_release(self, sha256: str) -> None:
        with self._write() as conn:
            conn.execute(
                "DELETE FROM cover_cache WHERE sha256=? AND media_id IS NULL", (sha256,)
            )

    # ---- maintenance --------------------------------------------------
    @_transient_retry
    def prune(self, now: Optional[float] = None) -> int:
        now = time.time() if now is None else now
        with self._write() as conn:
            removed = 0
            for sql in (
                "DELETE FROM nonces WHERE expires_at < ?",
                "DELETE FROM idempotency WHERE status='done' AND expires_at < ?",
                "DELETE FROM idempotency WHERE status='processing' AND lock_expires_at < ?",
                "DELETE FROM cover_cache WHERE media_id IS NOT NULL AND expires_at < ?",
                "DELETE FROM cover_cache WHERE media_id IS NULL AND lock_expires_at < ?",
            ):
                removed += conn.execute(sql, (now,)).rowcount
        return removed


class AsyncTokenCache:
    """Async facade over Store token methods, for use inside WeChatClient."""

    def __init__(self, store: Store) -> None:
        self._store = store

    async def get(self) -> Optional[Tuple[str, float]]:
        return await asyncio.to_thread(self._store.token_get)

    async def set(self, token: str, expires_at: float) -> None:
        await asyncio.to_thread(self._store.token_set, token, expires_at)
