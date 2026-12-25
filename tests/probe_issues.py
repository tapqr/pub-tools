"""Adversarial probes against the current pub-tools code. Run before fixing."""
from __future__ import annotations

import base64
import io
import json
import struct
import sys
import time
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from server import bundle as B
from server.auth import NonceStore, sign, verify_request
from server.config import Config

SECRET = "probe-shared-secret-at-least-32-characters-long"


def mk(entries):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


def base_entries(html, extra=None):
    e = {
        "meta.json": json.dumps({"title": "t", "cover": "cover.jpg"}, ensure_ascii=False).encode(),
        "article.html": html.encode(),
        "cover.jpg": b"jpg",
        "images/a.png": b"png-a",
        "images/b.png": b"png-b",
    }
    if extra:
        e.update(extra)
    return e


def probe(name, fn):
    try:
        result = fn()
        print(f"[{name}] {result}")
    except Exception as exc:
        print(f"[{name}] raised {type(exc).__name__}: {exc}")


def p1_zipbomb():
    payload = b"\0" * (5 * 1024 * 1024)
    raw = bytearray(mk({"meta.json": b"{}", "article.html": b"x", "cover.jpg": b"c", "big.bin": payload}))
    # tamper declared uncompressed sizes (local header +18, central dir +24) to 100 bytes
    data = bytes(raw)
    zf = zipfile.ZipFile(io.BytesIO(data))
    info = zf.getinfo("big.bin")
    local_off = info.header_offset
    cd_off = data.rfind(b"PK\x01\x02")
    patched = bytearray(data)
    struct.pack_into("<I", patched, local_off + 18, 100)
    struct.pack_into("<I", patched, cd_off + 24, 100)
    try:
        bundle = B.load_bundle(bytes(patched), max_bytes=1024 * 1024)
        return f"declared-size check bypassed: big.bin actual={len(bundle.files['big.bin'])} bytes (cap 1MB)"
    except B.BundleError as exc:
        return f"rejected: {exc}"


def p2_data_src():
    html = '<img data-src="images/missing.png" src="images/a.png">'
    bundle = B.load_bundle(mk(base_entries(html)), 20 * 1024 * 1024)
    doc = B.prepare(bundle)
    return f"images resolved={[r.src for r in doc.images]} (real src is images/a.png)"


def p3_unquoted():
    html = "<img src=images/a.png>"
    bundle = B.load_bundle(mk(base_entries(html)), 20 * 1024 * 1024)
    doc = B.prepare(bundle)
    return f"images resolved={[r.src for r in doc.images]} -> local path stays in HTML, WeChat will drop it"


def p4_unclosed_quote():
    html = '<img src="images/a.png><p>middle</p><img src="images/b.png">'
    bundle = B.load_bundle(mk(base_entries(html)), 20 * 1024 * 1024)
    doc = B.prepare(bundle)
    out = B.rewrite_content(doc.content, {r.src: "https://mmbiz.qpic.cn/x.png" for r in doc.images})
    return f"rewritten={out!r}"


def p5_external_image():
    html = '<img src="https://cdn.example.com/pic.jpg">'
    bundle = B.load_bundle(mk(base_entries(html)), 20 * 1024 * 1024)
    doc = B.prepare(bundle)
    return f"images={len(doc.images)}; external URL kept silently (WeChat filters non-mmbiz images)"


def p6_data_uri():
    html = '<img src="data:image/png;base64,AAAA">'
    bundle = B.load_bundle(mk(base_entries(html)), 20 * 1024 * 1024)
    doc = B.prepare(bundle)
    return f"images={len(doc.images)}; data URI kept silently"


def p7_size_budget():
    cfg = Config(app_id="a", app_secret="b", shared_secret=SECRET)
    b64_len = len(base64.b64encode(b"\0" * cfg.max_bundle_bytes))
    return (f"max_bundle={cfg.max_bundle_bytes} -> base64={b64_len} vs max_body={cfg.max_body_bytes}: "
            f"{'MAX-SIZE BUNDLE ALWAYS 413' if b64_len > cfg.max_body_bytes else 'ok'}")


def p8_idem_not_signed():
    body = b'{"mode":"draft"}'
    ts = str(int(time.time()))
    headers = {
        "x-pub-tools-timestamp": ts,
        "x-pub-tools-nonce": "probe-nonce-0001",
        "x-pub-tools-signature": sign(SECRET, "POST", "/v1/push", ts, "probe-nonce-0001", body, "original-key"),
        "x-idempotency-key": "original-key",
    }
    verify_request(SECRET, headers, body, 300, NonceStore())
    headers["x-idempotency-key"] = "tampered-key"
    try:
        verify_request(SECRET, headers, body, 300, NonceStore())
        return "STILL BROKEN: Idempotency-Key can be altered without breaking the signature"
    except Exception as exc:
        return f"fixed: tampering rejected ({exc})"


def p9_css_url():
    html = '<p style="background-image:url(images/a.png)">x</p>'
    bundle = B.load_bundle(mk(base_entries(html)), 20 * 1024 * 1024)
    doc = B.prepare(bundle)
    return f"images={len(doc.images)}; CSS url() local image kept silently"


if __name__ == "__main__":
    probe("zip-bomb", p1_zipbomb)
    probe("data-src", p2_data_src)
    probe("unquoted-src", p3_unquoted)
    probe("unclosed-quote", p4_unclosed_quote)
    probe("external-image", p5_external_image)
    probe("data-uri", p6_data_uri)
    probe("size-budget", p7_size_budget)
    probe("idem-not-signed", p8_idem_not_signed)
    probe("css-url", p9_css_url)
