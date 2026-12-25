"""Cross-process stress test for the SQLite store (real separate processes).

Run: .venv/Scripts/python.exe tests/multiprocess_store.py
"""
from __future__ import annotations

import multiprocessing as mp
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from server.store import Store  # noqa: E402

WORKERS = 4
KEYS = 150


def worker(db_path: str, index: int, queue: mp.Queue, barrier: mp.Barrier) -> None:
    store = Store(db_path)
    nonce_wins = 0
    idem_wins = 0
    busy = 0
    barrier.wait(timeout=60)  # force real cross-process contention
    try:
        for i in range(KEYS):
            if store.claim_nonce(f"nonce-{i}", ttl_seconds=600):
                nonce_wins += 1
            status = store.idem_claim(f"key-{i}", f"hash-{index}", lock_ttl=600)
            if status == "claimed":
                idem_wins += 1
                store.idem_finish(f"key-{i}", '{"ok":true}', ttl_seconds=3600)
            elif status == "busy":
                busy += 1
    finally:
        store.close()
    queue.put((index, nonce_wins, idem_wins, busy))


def main() -> int:
    with tempfile.TemporaryDirectory() as tmp:
        db = str(Path(tmp) / "stress.sqlite3")
        Store(db).close()  # create schema once
        queue: mp.Queue = mp.Queue()
        barrier = mp.Barrier(WORKERS)
        started = time.time()
        procs = [mp.Process(target=worker, args=(db, i, queue, barrier)) for i in range(WORKERS)]
        for p in procs:
            p.start()
        results = [queue.get(timeout=120) for _ in procs]
        for p in procs:
            p.join(timeout=30)
            assert p.exitcode == 0, f"worker exited with {p.exitcode}"
        elapsed = time.time() - started

        nonce_total = sum(r[1] for r in results)
        idem_total = sum(r[2] for r in results)
        busy_total = sum(r[3] for r in results)
        print(f"workers={WORKERS} keys={KEYS} elapsed={elapsed:.2f}s")
        print(f"nonce claims granted={nonce_total} (expected {KEYS})")
        print(f"idempotency claims granted={idem_total} (expected {KEYS}), busy={busy_total}")
        assert nonce_total == KEYS, "a nonce was claimed more than once across processes"
        assert idem_total == KEYS, "an idempotency key was claimed more than once across processes"

        store = Store(db)
        for i in range(KEYS):
            assert store.claim_nonce(f"nonce-{i}", ttl_seconds=600) is False
            assert store.idem_claim(f"key-{i}", "another-hash", lock_ttl=600) == "conflict"
        store.close()
        print("multiprocess store stress passed: no duplicate nonce or idempotency claims")
    return 0


if __name__ == "__main__":
    mp.freeze_support()
    raise SystemExit(main())
