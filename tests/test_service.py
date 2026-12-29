from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import os
import sqlite3
import sys
import time
import zipfile
from pathlib import Path
from typing import Any, Dict, Tuple

import httpx
import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "client") not in sys.path:
    sys.path.insert(0, str(ROOT / "client"))

from server.app import create_app  # noqa: E402
from server.auth import NonceStore, sign, verify_request  # noqa: E402
from server.config import Config  # noqa: E402
from server.store import AsyncTokenCache, Store  # noqa: E402
from server.wechat import WeChatClient, WeChatError  # noqa: E402

SECRET = "test-shared-secret-at-least-32-characters-long"


def make_cfg(**overrides: Any) -> Config:
    base = dict(app_id="wxapp", app_secret="appsecret", shared_secret=SECRET, db_path=":memory:")
    base.update(overrides)
    return Config(**base)


class FakeWeChat:
    def __init__(self) -> None:
        self.images: list[Tuple[str, str, bytes]] = []
        self.covers: list[Tuple[str, str, bytes]] = []
        self.drafts: list[Dict[str, Any]] = []
        self.published: list[str] = []
        self.publish_error: WeChatError | None = None
        self.upload_error: Exception | None = None
        self.draft_error: WeChatError | None = None
        self.draft_delay: float = 0.0

    async def upload_content_image(self, data: bytes, filename: str, mime: str) -> str:
        if self.upload_error is not None:
            raise self.upload_error
        self.images.append((filename, mime, data))
        return f"https://mmbiz.qpic.cn/img{len(self.images)}{Path(filename).suffix}"

    async def add_image_material(self, data: bytes, filename: str, mime: str) -> str:
        self.covers.append((filename, mime, data))
        return "cover_media_id"

    async def add_draft(self, article: Dict[str, Any]) -> str:
        if self.draft_delay:
            await asyncio.sleep(self.draft_delay)
        if self.draft_error is not None:
            raise self.draft_error
        self.drafts.append(article)
        return f"draft_media_id_{len(self.drafts)}"

    async def publish_draft(self, media_id: str) -> str:
        if self.publish_error is not None:
            raise self.publish_error
        self.published.append(media_id)
        return "publish_id_1"


def make_meta(**overrides: Any) -> Dict[str, Any]:
    meta = {
        "title": "测试文章标题",
        "author": "作者",
        "digest": "一段摘要",
        "cover": "cover.jpg",
        "content_source_url": "https://example.com/a",
        "need_open_comment": 1,
        "only_fans_can_comment": 0,
    }
    meta.update(overrides)
    return meta


def make_bundle(entries: Dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


def default_bundle(html: str | None = None, meta: Dict[str, Any] | None = None) -> bytes:
    html = html if html is not None else (
        '<section><p>正文第一段</p>'
        '<img src="images/a.png" alt="a">'
        '<img src="https://mmbiz.qpic.cn/already.jpg">'
        '<img src="images/a.png"></section>'
    )
    return make_bundle(
        {
            "meta.json": json.dumps(meta if meta is not None else make_meta(), ensure_ascii=False).encode("utf-8"),
            "article.html": html.encode("utf-8"),
            "images/a.png": b"\x89PNG\r\n\x1a\nfake-png",
            "cover.jpg": b"\xff\xd8\xff\xe0fake-jpg",
        }
    )


def signed_headers(body: bytes, *, secret: str = SECRET, ts: int | None = None,
                   nonce: str | None = None, idem: str = "") -> Dict[str, str]:
    timestamp = str(int(time.time()) if ts is None else ts)
    nonce = nonce or hashlib.sha256(body).hexdigest()[:24]
    headers = {
        "Content-Type": "application/json",
        "X-Pub-Tools-Timestamp": timestamp,
        "X-Pub-Tools-Nonce": nonce,
        "X-Pub-Tools-Signature": sign(secret, "POST", "/v1/push", timestamp, nonce, body, idem),
    }
    if idem:
        headers["X-Idempotency-Key"] = idem
    return headers


def push_body(bundle: bytes, mode: str = "draft") -> bytes:
    return json.dumps(
        {"mode": mode, "bundle_base64": base64.b64encode(bundle).decode("ascii")},
        ensure_ascii=False,
    ).encode("utf-8")


def do_push(client: TestClient, bundle: bytes, mode: str = "draft", **header_kw: Any):
    body = push_body(bundle, mode)
    return client.post("/v1/push", content=body, headers=signed_headers(body, **header_kw))


@pytest.fixture()
def env() -> Tuple[TestClient, FakeWeChat]:
    fake = FakeWeChat()
    return TestClient(create_app(make_cfg(), wechat=fake)), fake


def test_healthz(env: Tuple[TestClient, FakeWeChat]) -> None:
    client, _ = env
    resp = client.get("/healthz")
    assert resp.status_code == 200
    assert resp.json() == {"ok": True, "service": "pub-tools"}


def test_draft_flow_rewrites_images_and_uses_cover(env: Tuple[TestClient, FakeWeChat]) -> None:
    client, fake = env
    resp = do_push(client, default_bundle())
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["ok"] is True
    assert data["mode"] == "draft"
    assert data["draft_media_id"] == "draft_media_id_1"
    assert data["thumb_media_id"] == "cover_media_id"
    assert data["images_uploaded"] == 1

    assert len(fake.covers) == 1 and fake.covers[0][0] == "cover.jpg"
    assert len(fake.images) == 1 and fake.images[0][1] == "image/png"
    article = fake.drafts[0]
    assert article["title"] == "测试文章标题"
    assert article["author"] == "作者"
    assert article["digest"] == "一段摘要"
    assert article["content_source_url"] == "https://example.com/a"
    assert article["need_open_comment"] == 1
    assert article["only_fans_can_comment"] == 0
    assert article["thumb_media_id"] == "cover_media_id"
    assert "https://mmbiz.qpic.cn/img1.png" in article["content"]
    assert "images/a.png" not in article["content"]
    assert "https://mmbiz.qpic.cn/already.jpg" in article["content"]
    assert article["content"].count("https://mmbiz.qpic.cn/img1.png") == 2


def test_cover_upload_is_cached_between_pushes(env: Tuple[TestClient, FakeWeChat]) -> None:
    client, fake = env
    for index in range(2):
        resp = do_push(client, default_bundle(), nonce=f"nonce-cache-{index:04d}")
        assert resp.status_code == 200, resp.text
    assert len(fake.drafts) == 2
    assert len(fake.covers) == 1


def test_publish_mode(env: Tuple[TestClient, FakeWeChat]) -> None:
    client, fake = env
    resp = do_push(client, default_bundle(), mode="publish")
    assert resp.status_code == 200, resp.text
    assert resp.json()["publish_id"] == "publish_id_1"
    assert fake.published == ["draft_media_id_1"]


def test_publish_without_permission_returns_403(env: Tuple[TestClient, FakeWeChat]) -> None:
    client, fake = env
    fake.publish_error = WeChatError(48001, "api unauthorized", "freepublish/submit")
    resp = do_push(client, default_bundle(), mode="publish")
    assert resp.status_code == 403
    err = resp.json()["error"]
    assert err["code"] == "wechat_api_error"
    assert err["errcode"] == 48001
    assert "verified enterprise account" in err["message"]


def test_network_failure_maps_to_502(env: Tuple[TestClient, FakeWeChat]) -> None:
    client, fake = env
    fake.upload_error = httpx.ConnectError("connection refused")
    resp = do_push(client, default_bundle())
    assert resp.status_code == 502
    assert resp.json()["error"]["code"] == "wechat_network_error"
    assert not fake.drafts


def test_failed_push_releases_idempotency_claim(env: Tuple[TestClient, FakeWeChat]) -> None:
    client, fake = env
    fake.draft_error = WeChatError(45009, "reach max api daily quota limit", "draft/add")
    body = push_body(default_bundle())
    first = client.post("/v1/push", content=body, headers=signed_headers(body, idem="retry-key", nonce="nonce-retry-0001"))
    assert first.status_code == 502
    fake.draft_error = None
    second = client.post("/v1/push", content=body, headers=signed_headers(body, idem="retry-key", nonce="nonce-retry-0002"))
    assert second.status_code == 200, second.text
    assert len(fake.drafts) == 1


def test_bad_signature_rejected(env: Tuple[TestClient, FakeWeChat]) -> None:
    client, fake = env
    body = push_body(default_bundle())
    headers = signed_headers(body, secret="wrong-secret-but-long-enough-000000")
    resp = client.post("/v1/push", content=body, headers=headers)
    assert resp.status_code == 401
    assert resp.json()["error"]["code"] == "unauthorized"
    assert not fake.drafts


def test_missing_headers_rejected(env: Tuple[TestClient, FakeWeChat]) -> None:
    client, _ = env
    resp = client.post("/v1/push", content=push_body(default_bundle()), headers={"Content-Type": "application/json"})
    assert resp.status_code == 401


def test_replayed_nonce_rejected(env: Tuple[TestClient, FakeWeChat]) -> None:
    client, fake = env
    body = push_body(default_bundle())
    headers = signed_headers(body, nonce="fixed-nonce-123456")
    assert client.post("/v1/push", content=body, headers=headers).status_code == 200
    replay = client.post("/v1/push", content=body, headers=headers)
    assert replay.status_code == 401
    assert replay.json()["error"]["code"] == "replay"
    assert len(fake.drafts) == 1


def test_stale_timestamp_rejected(env: Tuple[TestClient, FakeWeChat]) -> None:
    client, _ = env
    body = push_body(default_bundle())
    headers = signed_headers(body, ts=int(time.time()) - 3600)
    resp = client.post("/v1/push", content=body, headers=headers)
    assert resp.status_code == 401
    assert resp.json()["error"]["code"] == "stale_timestamp"


def test_tampered_body_rejected(env: Tuple[TestClient, FakeWeChat]) -> None:
    client, fake = env
    body = push_body(default_bundle())
    headers = signed_headers(body)
    tampered = push_body(default_bundle(meta=make_meta(title="被篡改")))
    resp = client.post("/v1/push", content=tampered, headers=headers)
    assert resp.status_code == 401
    assert not fake.drafts


def test_tampered_idempotency_header_rejected(env: Tuple[TestClient, FakeWeChat]) -> None:
    client, fake = env
    body = push_body(default_bundle())
    headers = signed_headers(body, idem="key-original")
    headers["X-Idempotency-Key"] = "key-tampered"
    resp = client.post("/v1/push", content=body, headers=headers)
    assert resp.status_code == 401
    assert not fake.drafts


def test_idempotency_key_returns_same_result(env: Tuple[TestClient, FakeWeChat]) -> None:
    client, fake = env
    body = push_body(default_bundle())
    first = client.post("/v1/push", content=body, headers=signed_headers(body, idem="order-1", nonce="nonce-aaaaaaaa"))
    second = client.post("/v1/push", content=body, headers=signed_headers(body, idem="order-1", nonce="nonce-bbbbbbbb"))
    assert first.status_code == second.status_code == 200
    assert first.json() == second.json()
    assert len(fake.drafts) == 1

    other = push_body(default_bundle(meta=make_meta(title="另一篇")))
    conflict = client.post("/v1/push", content=other, headers=signed_headers(other, idem="order-1", nonce="nonce-cccccccc"))
    assert conflict.status_code == 409
    assert conflict.json()["error"]["code"] == "idempotency_conflict"


def test_expired_caches_are_pruned() -> None:
    fake = FakeWeChat()
    app = create_app(make_cfg(), wechat=fake)
    client = TestClient(app)
    store: Store = app.state.pub_tools["store"]

    body = push_body(default_bundle())
    assert client.post("/v1/push", content=body, headers=signed_headers(body, idem="k1", nonce="nonce-prune-0001")).status_code == 200
    assert len(fake.drafts) == 1 and len(fake.covers) == 1

    with store._write() as conn:
        conn.execute("UPDATE idempotency SET expires_at = 0 WHERE key = 'k1'")
        conn.execute("UPDATE cover_cache SET expires_at = 0")
    store.prune()

    assert client.post("/v1/push", content=body, headers=signed_headers(body, idem="k1", nonce="nonce-prune-0002")).status_code == 200
    assert len(fake.drafts) == 2
    assert len(fake.covers) == 2


def test_missing_local_image_rejected(env: Tuple[TestClient, FakeWeChat]) -> None:
    client, fake = env
    resp = do_push(client, default_bundle(html='<p>x</p><img src="images/missing.png">'))
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "invalid_bundle"
    assert "missing.png" in resp.json()["error"]["message"]
    assert not fake.covers and not fake.drafts


def test_title_too_long_rejected(env: Tuple[TestClient, FakeWeChat]) -> None:
    client, _ = env
    resp = do_push(client, default_bundle(meta=make_meta(title="长" * 33)))
    assert resp.status_code == 400
    assert "32" in resp.json()["error"]["message"]


def test_oversized_image_rejected(env: Tuple[TestClient, FakeWeChat]) -> None:
    client, _ = env
    entries = {
        "meta.json": json.dumps(make_meta()).encode(),
        "article.html": b'<img src="images/a.png">',
        "images/a.png": b"0" * (1024 * 1024 + 1),
        "cover.jpg": b"jpg",
    }
    resp = do_push(client, make_bundle(entries))
    assert resp.status_code == 400
    assert "1MB" in resp.json()["error"]["message"]


def test_zip_slip_rejected(env: Tuple[TestClient, FakeWeChat]) -> None:
    client, _ = env
    resp = do_push(client, make_bundle({"../evil.txt": b"x", "meta.json": b"{}"}))
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "invalid_bundle"


def test_high_ratio_zip_rejected_by_extraction_cap() -> None:
    client = TestClient(create_app(make_cfg(max_bundle_bytes=1024 * 1024), wechat=FakeWeChat()))
    entries = {
        "meta.json": json.dumps(make_meta()).encode(),
        "article.html": b"<p>x</p>",
        "cover.jpg": b"jpg",
        "big.bin": b"\0" * (4 * 1024 * 1024),
    }
    resp = do_push(client, make_bundle(entries))
    assert resp.status_code == 400
    assert "too large after extraction" in resp.json()["error"]["message"]


def test_invalid_base64_and_mode_rejected(env: Tuple[TestClient, FakeWeChat]) -> None:
    client, _ = env
    body = json.dumps({"mode": "draft", "bundle_base64": "not base64!!"}).encode()
    resp = client.post("/v1/push", content=body, headers=signed_headers(body))
    assert resp.status_code == 400
    body = json.dumps({"mode": "boom", "bundle_base64": "AAAA"}).encode()
    resp = client.post("/v1/push", content=body, headers=signed_headers(body))
    assert resp.status_code == 400
    assert "mode" in resp.json()["error"]["message"]


def test_chunked_oversized_body_rejected() -> None:
    client = TestClient(create_app(make_cfg(max_body_bytes=2048), wechat=FakeWeChat()))

    def chunks():
        yield b"x" * 4096

    resp = client.post("/v1/push", content=chunks(), headers={"Content-Type": "application/json"})
    assert resp.status_code == 413
    assert resp.json()["error"]["code"] == "payload_too_large"


def test_allowed_ips_enforced() -> None:
    client = TestClient(create_app(make_cfg(allowed_ips=("203.0.113.7",)), wechat=FakeWeChat()))
    resp = do_push(client, default_bundle())
    assert resp.status_code == 403
    assert resp.json()["error"]["code"] == "ip_not_allowed"


def test_data_src_attribute_not_confused_with_src(env: Tuple[TestClient, FakeWeChat]) -> None:
    client, fake = env
    html = '<img data-src="images/missing.png" src="images/a.png">'
    resp = do_push(client, default_bundle(html=html))
    assert resp.status_code == 200, resp.text
    assert resp.json()["images_uploaded"] == 1
    content = fake.drafts[0]["content"]
    assert 'data-src="images/missing.png"' in content
    assert 'src="https://mmbiz.qpic.cn/img1.png"' in content


def test_unquoted_src_rejected(env: Tuple[TestClient, FakeWeChat]) -> None:
    client, _ = env
    resp = do_push(client, default_bundle(html="<img src=images/a.png>"))
    assert resp.status_code == 400
    assert "quoted" in resp.json()["error"]["message"]


def test_unclosed_quote_rejected_without_swallowing_tags(env: Tuple[TestClient, FakeWeChat]) -> None:
    client, _ = env
    html = '<img src="images/a.png><p>middle</p><img src="images/b.png">'
    resp = do_push(client, default_bundle(html=html))
    assert resp.status_code == 400
    assert "malformed" in resp.json()["error"]["message"]


def test_external_image_rejected(env: Tuple[TestClient, FakeWeChat]) -> None:
    client, _ = env
    resp = do_push(client, default_bundle(html='<img src="https://cdn.example.com/pic.jpg">'))
    assert resp.status_code == 400
    assert "stripped by WeChat" in resp.json()["error"]["message"]


def test_data_uri_rejected(env: Tuple[TestClient, FakeWeChat]) -> None:
    client, _ = env
    resp = do_push(client, default_bundle(html='<img src="data:image/png;base64,AAAA">'))
    assert resp.status_code == 400
    assert "data:" in resp.json()["error"]["message"]


def test_css_background_url_rejected(env: Tuple[TestClient, FakeWeChat]) -> None:
    client, _ = env
    resp = do_push(client, default_bundle(html='<p style="background-image:url(images/a.png)">x</p>'))
    assert resp.status_code == 400
    assert "url(" in resp.json()["error"]["message"]


def test_script_tag_rejected(env: Tuple[TestClient, FakeWeChat]) -> None:
    client, _ = env
    resp = do_push(client, default_bundle(html="<p>x</p><script>alert(1)</script>"))
    assert resp.status_code == 400
    assert "script" in resp.json()["error"]["message"]


def test_same_file_via_two_src_paths_uploaded_once(env: Tuple[TestClient, FakeWeChat]) -> None:
    client, fake = env
    html = '<img src="images/a.png"><img src="./images/a.png">'
    resp = do_push(client, default_bundle(html=html))
    assert resp.status_code == 200, resp.text
    assert resp.json()["images_uploaded"] == 1
    assert len(fake.images) == 1
    assert fake.drafts[0]["content"].count("https://mmbiz.qpic.cn/img1.png") == 2


def test_nonce_store_expires_entries() -> None:
    store = NonceStore(ttl_seconds=10)
    assert store.remember("nonce-1", now=100.0) is True
    assert store.remember("nonce-1", now=105.0) is False
    assert store.remember("nonce-1", now=120.0) is True


def test_verify_request_does_not_consume_nonce_on_bad_signature() -> None:
    store = NonceStore()
    body = b"{}"
    with pytest.raises(Exception):
        verify_request(SECRET, {"x-pub-tools-timestamp": str(int(time.time())), "x-pub-tools-nonce": "nonce-xyz-123",
                                "x-pub-tools-signature": "deadbeef"}, body, 300, store)
    assert store._seen == {}


def test_default_size_budget_fits_base64() -> None:
    cfg = make_cfg()
    assert len(base64.b64encode(b"\0" * cfg.max_bundle_bytes)) + 1024 <= cfg.max_body_bytes


def test_config_rejects_inconsistent_size_caps(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("WX_APPID", "wxapp")
    monkeypatch.setenv("WX_APPSECRET", "secret")
    monkeypatch.setenv("PUB_TOOLS_SHARED_SECRET", SECRET)
    monkeypatch.setenv("PUB_TOOLS_DB_PATH", str(tmp_path / "x.sqlite3"))
    monkeypatch.setenv("PUB_TOOLS_MAX_BUNDLE_BYTES", str(20 * 1024 * 1024))
    monkeypatch.setenv("PUB_TOOLS_MAX_BODY_BYTES", str(25 * 1024 * 1024))
    with pytest.raises(RuntimeError, match="base64"):
        Config.from_env()


def test_client_bundle_and_signature_roundtrip(tmp_path: Path) -> None:
    import push as client_mod

    article = tmp_path / "article"
    (article / "images").mkdir(parents=True)
    (article / "meta.json").write_text(json.dumps(make_meta(), ensure_ascii=False), encoding="utf-8")
    (article / "article.html").write_text('<p>hi</p><img src="images/a.png">', encoding="utf-8")
    (article / "images" / "a.png").write_bytes(b"fake")
    (article / "cover.jpg").write_bytes(b"fake")
    (article / ".DS_Store").write_bytes(b"junk")
    (article / "notes.txt").write_bytes(b"private notes")
    (article / ".env").write_bytes(b"SECRET=do-not-send")

    bundle, skipped = client_mod.build_bundle(str(article))
    names = zipfile.ZipFile(io.BytesIO(bundle)).namelist()
    assert sorted(names) == ["article.html", "cover.jpg", "images/a.png", "meta.json"]
    assert set(skipped) == {".DS_Store", "notes.txt", ".env"}

    key = client_mod.default_idempotency_key(bundle)
    assert key == client_mod.default_idempotency_key(bundle) and len(key) == 32

    body = json.dumps({"mode": "draft", "bundle_base64": base64.b64encode(bundle).decode()}).encode()
    req = client_mod.build_signed_request("https://push.example.com", SECRET, body, key)
    headers = {k.lower(): v for k, v in req.header_items()}
    verify_request(SECRET, headers, body, 300, NonceStore())
    headers["x-idempotency-key"] = "tampered"
    with pytest.raises(Exception):
        verify_request(SECRET, headers, body, 300, NonceStore())


def test_client_loads_dotenv_without_overriding_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import push as client_mod

    env_file = tmp_path / "client.env"
    env_file.write_text(
        "# comment\n"
        "\n"
        "PUB_TOOLS_SERVER=https://push.example.com\n"
        "export PUB_TOOLS_SHARED_SECRET='quoted-secret-value-0123456789abcdef'\n"
        "PUB_TOOLS_EXISTING=from-file\n",
        encoding="utf-8",
    )
    monkeypatch.delenv("PUB_TOOLS_SERVER", raising=False)
    monkeypatch.delenv("PUB_TOOLS_SHARED_SECRET", raising=False)
    monkeypatch.setenv("PUB_TOOLS_EXISTING", "from-env")

    used = client_mod.load_env_file(str(env_file))

    assert used == str(env_file)
    assert os.environ["PUB_TOOLS_SERVER"] == "https://push.example.com"
    assert os.environ["PUB_TOOLS_SHARED_SECRET"] == "quoted-secret-value-0123456789abcdef"
    # explicit environment variables win over the .env file
    assert os.environ["PUB_TOOLS_EXISTING"] == "from-env"
    with pytest.raises(SystemExit):
        client_mod.load_env_file(str(tmp_path / "missing.env"))


# ---- multi-instance (shared SQLite file) --------------------------------


def _two_instances(tmp_path: Path) -> Tuple[TestClient, TestClient, FakeWeChat, FakeWeChat, str]:
    db = str(tmp_path / "shared.sqlite3")
    fake_a, fake_b = FakeWeChat(), FakeWeChat()
    app_a = create_app(make_cfg(db_path=db), wechat=fake_a)
    app_b = create_app(make_cfg(db_path=db), wechat=fake_b)
    return TestClient(app_a), TestClient(app_b), fake_a, fake_b, db


def test_nonce_replay_rejected_across_instances(tmp_path: Path) -> None:
    a, b, fake_a, fake_b, _ = _two_instances(tmp_path)
    body = push_body(default_bundle())
    headers = signed_headers(body, nonce="cross-instance-nonce-1")
    assert a.post("/v1/push", content=body, headers=headers).status_code == 200
    replay = b.post("/v1/push", content=body, headers=headers)
    assert replay.status_code == 401
    assert replay.json()["error"]["code"] == "replay"
    assert len(fake_a.drafts) + len(fake_b.drafts) == 1


def test_idempotency_result_shared_across_instances(tmp_path: Path) -> None:
    a, b, fake_a, fake_b, _ = _two_instances(tmp_path)
    body = push_body(default_bundle())
    first = a.post("/v1/push", content=body, headers=signed_headers(body, idem="shared-key", nonce="nonce-shared-0001"))
    second = b.post("/v1/push", content=body, headers=signed_headers(body, idem="shared-key", nonce="nonce-shared-0002"))
    assert first.status_code == second.status_code == 200
    assert first.json() == second.json()
    assert len(fake_a.drafts) + len(fake_b.drafts) == 1


def test_cover_material_shared_across_instances(tmp_path: Path) -> None:
    a, b, fake_a, fake_b, _ = _two_instances(tmp_path)
    assert do_push(a, default_bundle(), nonce="nonce-cover-a").status_code == 200
    assert do_push(b, default_bundle(), nonce="nonce-cover-b").status_code == 200
    assert len(fake_a.covers) + len(fake_b.covers) == 1
    assert len(fake_a.drafts) + len(fake_b.drafts) == 2


def test_concurrent_same_key_across_instances_creates_one_draft(tmp_path: Path) -> None:
    db = str(tmp_path / "race.sqlite3")
    fake_a, fake_b = FakeWeChat(), FakeWeChat()
    fake_a.draft_delay = 0.15
    app_a = create_app(make_cfg(db_path=db), wechat=fake_a)
    app_b = create_app(make_cfg(db_path=db), wechat=fake_b)
    body = push_body(default_bundle())

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app_a), base_url="http://a") as ca, \
                   httpx.AsyncClient(transport=httpx.ASGITransport(app=app_b), base_url="http://b") as cb:
            async def one(client, nonce):
                return await client.post("/v1/push", content=body, headers=signed_headers(body, idem="race-key", nonce=nonce))
            return await asyncio.gather(one(ca, "nonce-race-a001"), one(cb, "nonce-race-b001"))

    first, second = asyncio.run(scenario())
    assert first.status_code == second.status_code == 200, (first.text, second.text)
    assert first.json() == second.json()
    assert len(fake_a.drafts) + len(fake_b.drafts) == 1


def test_concurrent_same_key_single_instance_creates_one_draft() -> None:
    fake = FakeWeChat()
    fake.draft_delay = 0.05
    app = create_app(make_cfg(), wechat=fake)
    body = push_body(default_bundle())

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as ac:
            async def one(nonce):
                return await ac.post("/v1/push", content=body, headers=signed_headers(body, idem="race-key", nonce=nonce))
            return await asyncio.gather(one("nonce-race-0001"), one("nonce-race-0002"))

    first, second = asyncio.run(scenario())
    assert first.status_code == second.status_code == 200, (first.text, second.text)
    assert first.json() == second.json()
    assert len(fake.drafts) == 1


def test_crashed_processing_claim_is_reclaimed(tmp_path: Path) -> None:
    db = str(tmp_path / "crash.sqlite3")
    store = Store(db)
    assert store.idem_claim("crash-key", "hash", lock_ttl=300) == "claimed"
    store.close()
    # simulate the owning process dying: expire its lock directly in the database
    conn = sqlite3.connect(db)
    conn.execute("UPDATE idempotency SET lock_expires_at = 0 WHERE key = 'crash-key'")
    conn.commit()
    conn.close()

    fake = FakeWeChat()
    client = TestClient(create_app(make_cfg(db_path=db), wechat=fake))
    body = push_body(default_bundle())
    resp = client.post("/v1/push", content=body, headers=signed_headers(body, idem="crash-key", nonce="nonce-crash-0001"))
    assert resp.status_code == 200, resp.text
    assert len(fake.drafts) == 1


def test_busy_claim_times_out_with_409(tmp_path: Path) -> None:
    db = str(tmp_path / "busy.sqlite3")
    store = Store(db)
    assert store.idem_claim("busy-key", hashlib.sha256(push_body(default_bundle())).hexdigest(), lock_ttl=300) == "claimed"
    store.close()
    fake = FakeWeChat()
    client = TestClient(create_app(make_cfg(db_path=db, idempotency_wait_seconds=0.4), wechat=fake))
    body = push_body(default_bundle())
    resp = client.post("/v1/push", content=body, headers=signed_headers(body, idem="busy-key", nonce="nonce-busy-0001"))
    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "idempotency_in_progress"
    assert not fake.drafts


def test_token_shared_across_instances(tmp_path: Path) -> None:
    db = str(tmp_path / "token.sqlite3")
    store = Store(db)
    token_calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/cgi-bin/stable_token":
            token_calls.append(request.url.path)
            return httpx.Response(200, json={"access_token": "shared-token", "expires_in": 7200})
        if request.url.path == "/cgi-bin/draft/add":
            assert request.url.params["access_token"] == "shared-token"
            return httpx.Response(200, json={"media_id": "m1"})
        return httpx.Response(404)

    async def scenario():
        transport = httpx.MockTransport(handler)
        cache = AsyncTokenCache(store)
        c1 = WeChatClient("wxapp", "secret", transport=transport, token_cache=cache)
        c2 = WeChatClient("wxapp", "secret", transport=transport, token_cache=cache)
        try:
            assert await c1.add_draft({"title": "t", "content": "c"}) == "m1"
            assert await c2.add_draft({"title": "t", "content": "c"}) == "m1"
        finally:
            await c1.aclose()
            await c2.aclose()

    asyncio.run(scenario())
    store.close()
    assert len(token_calls) == 1


def test_store_prune_removes_expired_rows(tmp_path: Path) -> None:
    store = Store(str(tmp_path / "prune.sqlite3"))
    now = time.time()
    store.claim_nonce("old-nonce", ttl_seconds=1, now=now - 100)
    store.claim_nonce("fresh-nonce", ttl_seconds=600, now=now)
    store.idem_claim("old-key", "h", lock_ttl=1, now=now - 100)
    store.idem_finish("old-key", "{}", ttl_seconds=1, now=now - 100)
    removed = store.prune(now)
    assert removed >= 2
    assert store.claim_nonce("old-nonce", ttl_seconds=600, now=now) is True
    store.close()


def test_wechat_client_parses_errors_and_refreshes_token() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path == "/cgi-bin/stable_token":
            return httpx.Response(200, json={"access_token": f"tok{len(calls)}", "expires_in": 7200})
        if request.url.path == "/cgi-bin/draft/add" and calls.count("/cgi-bin/draft/add") == 1:
            return httpx.Response(200, json={"errcode": 40001, "errmsg": "invalid credential"})
        if request.url.path == "/cgi-bin/draft/add":
            return httpx.Response(200, json={"media_id": "m1"})
        if request.url.path == "/cgi-bin/freepublish/submit":
            return httpx.Response(200, json={"errcode": 48001, "errmsg": "api unauthorized"})
        return httpx.Response(404)

    async def scenario() -> None:
        client = WeChatClient("wxapp", "secret", transport=httpx.MockTransport(handler))
        try:
            media_id = await client.add_draft({"title": "t", "content": "c"})
            assert media_id == "m1"
            with pytest.raises(WeChatError) as info:
                await client.publish_draft("m1")
            assert info.value.errcode == 48001
        finally:
            await client.aclose()

    asyncio.run(scenario())
    assert calls.count("/cgi-bin/draft/add") == 2
