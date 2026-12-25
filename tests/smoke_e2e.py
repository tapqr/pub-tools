"""End-to-end smoke test over real HTTP: runs the service with a fake WeChat API
and invokes client/push.py as a subprocess against 127.0.0.1.

Run: .venv/Scripts/python.exe tests/smoke_e2e.py
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import httpx
import uvicorn

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from server.app import create_app  # noqa: E402
from server.config import Config  # noqa: E402
from server.wechat import WeChatClient  # noqa: E402

SECRET = "smoke-shared-secret-at-least-32-characters"
received: list[dict] = []


def fake_wechat(request: httpx.Request) -> httpx.Response:
    path = request.url.path
    if path == "/cgi-bin/stable_token":
        return httpx.Response(200, json={"access_token": "tok-smoke", "expires_in": 7200})
    if path == "/cgi-bin/media/uploadimg":
        assert request.url.params["access_token"] == "tok-smoke"
        return httpx.Response(200, json={"url": "https://mmbiz.qpic.cn/smoke-body.png"})
    if path == "/cgi-bin/material/add_material":
        assert request.url.params["type"] == "image"
        return httpx.Response(200, json={"media_id": "smoke-cover-media", "url": "https://mmbiz.qpic.cn/smoke-cover.png"})
    if path == "/cgi-bin/draft/add":
        payload = json.loads(request.content.decode("utf-8"))
        received.append(payload)
        return httpx.Response(200, json={"media_id": "smoke-draft-1"})
    return httpx.Response(404, json={"errcode": 404, "errmsg": "not mocked"})


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def main() -> int:
    port = free_port()
    cfg = Config(app_id="wxsmoke", app_secret="smoke-secret", shared_secret=SECRET,
                 host="127.0.0.1", port=port, db_path=":memory:")
    wechat = WeChatClient(cfg.app_id, cfg.app_secret, transport=httpx.MockTransport(fake_wechat))
    app = create_app(cfg, wechat=wechat)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    assert server.started, "server did not start"

    article_dir = ROOT / "example" / "article"
    env = dict(os.environ, PUB_TOOLS_SERVER=f"http://127.0.0.1:{port}", PUB_TOOLS_SHARED_SECRET=SECRET)
    proc = subprocess.run(
        [sys.executable, str(ROOT / "client" / "push.py"), "--dir", str(article_dir), "--idempotency-key", "smoke-1"],
        env=env, capture_output=True, text=True, timeout=60,
    )
    print(proc.stdout)
    if proc.returncode != 0:
        print(proc.stderr, file=sys.stderr)
        return 1
    assert len(received) == 1
    article = received[0]["articles"][0]
    assert article["title"] == "示例文章：本机生成，服务器代推"
    assert "https://mmbiz.qpic.cn/smoke-body.png" in article["content"]
    assert "images/inline.png" not in article["content"]
    assert article["thumb_media_id"] == "smoke-cover-media"

    proc2 = subprocess.run(
        [sys.executable, str(ROOT / "client" / "push.py"), "--dir", str(article_dir), "--idempotency-key", "smoke-1"],
        env=env, capture_output=True, text=True, timeout=60,
    )
    assert proc2.returncode == 0, proc2.stderr
    assert len(received) == 1, "idempotent retry must not create a second draft"

    server.should_exit = True
    thread.join(timeout=5)
    print("smoke e2e passed: 1 draft created, retry deduplicated")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
