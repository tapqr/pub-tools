#!/usr/bin/env python3
"""Pack a local article directory into a bundle and push it to the pub-tools service.

Standard library only. The shared secret never leaves this machine except as an
HMAC signature.

Article directory layout:
  meta.json       title/author/digest/cover/content_source_url/need_open_comment/...
  article.html    article body (or another file name set via meta.json "content")
  images/*.jpg    images referenced from the HTML as <img src="images/xxx.jpg">
  cover.jpg       cover image referenced via meta.json "cover"

Environment variables:
  PUB_TOOLS_SERVER          service base URL, e.g. https://push.example.com
  PUB_TOOLS_SHARED_SECRET   same HMAC key configured on the server
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import io
import json
import os
import secrets
import ssl
import sys
import time
import urllib.error
import urllib.request
import zipfile

SKIP_NAMES = {".ds_store", "thumbs.db", "desktop.ini"}
# Only files the server actually consumes are transmitted; anything else in the
# directory (notes, .env, source markdown, ...) stays on this machine.
BUNDLE_EXTENSIONS = {".json", ".html", ".htm", ".jpg", ".jpeg", ".png"}


def build_bundle(article_dir: str) -> tuple[bytes, list[str]]:
    root = os.path.abspath(article_dir)
    if not os.path.isfile(os.path.join(root, "meta.json")):
        raise SystemExit(f"meta.json not found in {root}")
    skipped: list[str] = []
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
            for name in sorted(filenames):
                full = os.path.join(dirpath, name)
                rel = os.path.relpath(full, root).replace(os.sep, "/")
                if name.startswith(".") or name.lower() in SKIP_NAMES:
                    skipped.append(rel)
                    continue
                if os.path.splitext(name)[1].lower() not in BUNDLE_EXTENSIONS:
                    skipped.append(rel)
                    continue
                zf.write(full, rel)
    return buf.getvalue(), skipped


def default_idempotency_key(bundle: bytes) -> str:
    """Stable per-content key so a timeout retry never creates a second draft."""
    return hashlib.sha256(bundle).hexdigest()[:32]


def build_signed_request(server: str, secret: str, body: bytes, idempotency_key: str = "") -> urllib.request.Request:
    timestamp = str(int(time.time()))
    nonce = secrets.token_hex(16)
    body_hash = hashlib.sha256(body).hexdigest()
    canonical = "\n".join(["POST", "/v1/push", timestamp, nonce, idempotency_key, body_hash]).encode("utf-8")
    signature = hmac.new(secret.encode("utf-8"), canonical, hashlib.sha256).hexdigest()
    headers = {
        "Content-Type": "application/json; charset=utf-8",
        "X-Pub-Tools-Timestamp": timestamp,
        "X-Pub-Tools-Nonce": nonce,
        "X-Pub-Tools-Signature": signature,
        "User-Agent": "pub-tools-client/1.1",
    }
    if idempotency_key:
        headers["X-Idempotency-Key"] = idempotency_key
    return urllib.request.Request(server.rstrip("/") + "/v1/push", data=body, headers=headers, method="POST")


def send(request: urllib.request.Request, timeout: float) -> tuple[int, str]:
    try:
        with urllib.request.urlopen(request, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", errors="replace")
    except (urllib.error.URLError, ssl.SSLError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        raise SystemExit(f"cannot reach server: {reason}") from None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Push a local article bundle to the pub-tools service")
    parser.add_argument("--dir", required=True, help="article directory containing meta.json")
    parser.add_argument("--server", default=os.environ.get("PUB_TOOLS_SERVER", ""), help="service base URL")
    parser.add_argument("--secret", default=os.environ.get("PUB_TOOLS_SHARED_SECRET", ""), help="shared HMAC secret")
    parser.add_argument("--mode", choices=("draft", "publish"), default="draft", help="draft: write to draft box; publish: submit for publishing")
    parser.add_argument("--idempotency-key", default="", help="defaults to a hash of the bundle so retries never duplicate drafts")
    parser.add_argument("--timeout", type=float, default=120.0, help="HTTP timeout in seconds")
    parser.add_argument("--bundle-out", default="", help="also save the generated zip bundle to this path")
    args = parser.parse_args(argv)

    if not args.server:
        parser.error("--server or PUB_TOOLS_SERVER is required")
    if not args.secret or len(args.secret) < 32:
        parser.error("--secret or PUB_TOOLS_SHARED_SECRET is required (at least 32 characters)")
    if not args.server.lower().startswith(("https://", "http://127.0.0.1", "http://localhost")):
        parser.error("use https:// for the server URL (plain http is only allowed for local testing)")

    bundle, skipped = build_bundle(args.dir)
    if skipped:
        print(f"not transmitted (unsupported type): {', '.join(skipped)}", file=sys.stderr)
    if args.bundle_out:
        with open(args.bundle_out, "wb") as fh:
            fh.write(bundle)
    idempotency_key = args.idempotency_key or default_idempotency_key(bundle)
    print(f"bundle: {len(bundle)} bytes, mode={args.mode}, idempotency-key={idempotency_key}", file=sys.stderr)

    body = json.dumps(
        {"mode": args.mode, "bundle_base64": base64.b64encode(bundle).decode("ascii")},
        separators=(",", ":"),
    ).encode("utf-8")
    status, text = 0, ""
    for attempt in range(4):
        # Fresh timestamp/nonce per attempt; the idempotency key stays the same.
        request = build_signed_request(args.server, args.secret, body, idempotency_key)
        status, text = send(request, args.timeout)
        if status == 409 and "idempotency_in_progress" in text and attempt < 3:
            print("another push with this key is still processing; retrying in 3s...", file=sys.stderr)
            time.sleep(3)
            continue
        break
    payload = None
    try:
        payload = json.loads(text)
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    except json.JSONDecodeError:
        print(text)
    return 0 if status == 200 and isinstance(payload, dict) and payload.get("ok") is True else 1


if __name__ == "__main__":
    raise SystemExit(main())
