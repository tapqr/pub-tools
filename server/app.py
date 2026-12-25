from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import html
import json
import time
from contextlib import asynccontextmanager
from typing import Any, Dict

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from .auth import AuthError, StoreNonceStore, verify_request
from .bundle import (
    BundleError,
    ImageRef,
    load_bundle,
    prepare,
    rewrite_content,
    validate_final_content,
)
from .config import Config
from .store import AsyncTokenCache, Store
from .wechat import WeChatClient, WeChatError

IDEMPOTENCY_TTL_SECONDS = 24 * 3600
COVER_CACHE_TTL_SECONDS = 6 * 3600
MAX_IDEMPOTENCY_KEY_LEN = 128
CLAIM_POLL_SECONDS = 0.2

WECHAT_HINTS = {
    48001: "no permission for this API; freepublish/submit requires a verified enterprise account",
    40164: "server IP is not in the Official Account API IP whitelist",
    40013: "WX_APPID is invalid",
    40125: "WX_APPSECRET is invalid",
    45009: "WeChat API daily quota reached",
}


def _error(status: int, code: str, message: str, **extra: Any) -> JSONResponse:
    payload: Dict[str, Any] = {"ok": False, "error": {"code": code, "message": message}}
    payload["error"].update(extra)
    return JSONResponse(payload, status_code=status)


class _BodyTooLarge(Exception):
    def __init__(self, limit: int) -> None:
        super().__init__(f"request body exceeds {limit} bytes")
        self.limit = limit


async def _read_body(request: Request, limit: int) -> bytes:
    """Read the body with a hard cap, including chunked requests without Content-Length."""
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > limit:
            raise _BodyTooLarge(limit)
        chunks.append(chunk)
    return b"".join(chunks)


async def _ensure_cover(store: Store, wx: Any, cover_bytes: bytes, ref: ImageRef,
                        cfg: Config) -> str:
    """Share one permanent cover material across instances via a SQLite claim."""
    cover_hash = hashlib.sha256(cover_bytes).hexdigest()
    deadline = time.time() + cfg.cover_wait_seconds
    while True:
        status = await asyncio.to_thread(store.cover_claim, cover_hash, cfg.processing_lock_ttl)
        if status == "cached":
            media_id = await asyncio.to_thread(store.cover_get, cover_hash)
            if media_id:
                return media_id
        elif status == "claimed":
            try:
                media_id = await wx.add_image_material(cover_bytes, "cover" + ref.ext, ref.mime)
            except BaseException:
                await asyncio.to_thread(store.cover_release, cover_hash)
                raise
            await asyncio.to_thread(store.cover_set, cover_hash, media_id, COVER_CACHE_TTL_SECONDS)
            return media_id
        if time.time() >= deadline:
            # Another instance is still uploading; fall back to uploading ourselves.
            media_id = await wx.add_image_material(cover_bytes, "cover" + ref.ext, ref.mime)
            await asyncio.to_thread(store.cover_set, cover_hash, media_id, COVER_CACHE_TTL_SECONDS)
            return media_id
        await asyncio.sleep(CLAIM_POLL_SECONDS)


def create_app(config: Config | None = None, wechat: Any | None = None,
               store: Store | None = None) -> FastAPI:
    cfg = config or Config.from_env()
    shared = store if store is not None else Store(cfg.db_path)
    client = wechat or WeChatClient(cfg.app_id, cfg.app_secret, token_cache=AsyncTokenCache(shared))
    nonces = StoreNonceStore(shared, ttl_seconds=cfg.max_skew_seconds * 2)

    state: Dict[str, Any] = {
        "wechat": client,
        "store": shared,
        "push_slots": asyncio.Semaphore(cfg.max_concurrent_pushes),
    }

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        try:
            yield
        finally:
            close = getattr(client, "aclose", None)
            if close is not None:
                await close()
            shared.close()

    app = FastAPI(title="pub-tools", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    @app.exception_handler(Exception)
    async def _unhandled(_: Request, exc: Exception) -> JSONResponse:
        return _error(500, "internal_error", "unexpected server error")

    @app.get("/healthz")
    async def healthz() -> Dict[str, Any]:
        return {"ok": True, "service": "pub-tools"}

    @app.post("/v1/push")
    async def push(request: Request) -> JSONResponse:
        peer_ip = request.client.host if request.client else ""
        if cfg.allowed_ips and peer_ip not in cfg.allowed_ips:
            return _error(403, "ip_not_allowed", "source IP is not allowed")

        await asyncio.to_thread(shared.prune)

        content_length = request.headers.get("content-length", "")
        if content_length.isdigit() and int(content_length) > cfg.max_body_bytes:
            return _error(413, "payload_too_large", f"request body exceeds {cfg.max_body_bytes} bytes")
        try:
            body = await _read_body(request, cfg.max_body_bytes)
        except _BodyTooLarge as exc:
            return _error(413, "payload_too_large", str(exc))

        headers = {k.lower(): v for k, v in request.headers.items()}
        try:
            await asyncio.to_thread(
                verify_request, cfg.shared_secret, headers, body, cfg.max_skew_seconds,
                nonces, request.method, request.url.path,
            )
        except AuthError as exc:
            return _error(401, exc.code, str(exc))

        idem_key = headers.get("x-idempotency-key", "").strip()
        if len(idem_key) > MAX_IDEMPOTENCY_KEY_LEN:
            return _error(400, "bad_request", f"Idempotency-Key exceeds {MAX_IDEMPOTENCY_KEY_LEN} characters")
        body_hash = hashlib.sha256(body).hexdigest()

        # Cross-instance idempotency: claim atomically in SQLite. A concurrent
        # request with the same key waits for the first one instead of duplicating.
        claimed = False
        if idem_key:
            deadline = time.time() + cfg.idempotency_wait_seconds
            while True:
                status = await asyncio.to_thread(
                    shared.idem_claim, idem_key, body_hash, cfg.processing_lock_ttl
                )
                if status == "claimed":
                    claimed = True
                    break
                if status == "conflict":
                    return _error(409, "idempotency_conflict", "Idempotency-Key was already used with a different body")
                if status == "cached":
                    record = await asyncio.to_thread(shared.idem_result, idem_key)
                    if record is not None:
                        return JSONResponse(json.loads(record["result_json"]))
                if time.time() >= deadline:
                    return _error(409, "idempotency_in_progress",
                                  "another request with this Idempotency-Key is still processing; retry later")
                await asyncio.sleep(CLAIM_POLL_SECONDS)

        finished = False
        try:
            try:
                payload = json.loads(body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                return _error(400, "bad_request", "request body must be UTF-8 JSON")
            if not isinstance(payload, dict):
                return _error(400, "bad_request", "request body must be a JSON object")

            mode = str(payload.get("mode") or "draft").lower()
            if mode not in ("draft", "publish"):
                return _error(400, "bad_request", "mode must be 'draft' or 'publish'")
            bundle_b64 = payload.get("bundle_base64")
            if not isinstance(bundle_b64, str) or not bundle_b64:
                return _error(400, "bad_request", "bundle_base64 is required")
            try:
                bundle_bytes = base64.b64decode(bundle_b64, validate=True)
            except (binascii.Error, ValueError):
                return _error(400, "bad_request", "bundle_base64 is not valid base64")
            if len(bundle_bytes) > cfg.max_bundle_bytes:
                return _error(413, "payload_too_large", f"bundle exceeds {cfg.max_bundle_bytes} bytes")

            try:
                bundle = load_bundle(bundle_bytes, cfg.max_bundle_bytes)
                doc = prepare(bundle)
                validate_final_content(doc.content)
            except BundleError as exc:
                return _error(400, "invalid_bundle", str(exc))

            wx = state["wechat"]
            async with state["push_slots"]:
                try:
                    # Body images first: if the rewritten article turns out to be
                    # too long we fail before creating any permanent cover material.
                    url_by_path: Dict[str, str] = {}
                    mapping: Dict[str, str] = {}
                    for index, ref in enumerate(doc.images, start=1):
                        if ref.path not in url_by_path:
                            url = await wx.upload_content_image(
                                bundle.files[ref.path], f"image_{index}{ref.ext}", ref.mime
                            )
                            url_by_path[ref.path] = html.escape(url, quote=True)
                        mapping[ref.src] = url_by_path[ref.path]
                    content = rewrite_content(doc.content, mapping)
                    validate_final_content(content)

                    thumb_media_id = await _ensure_cover(
                        shared, wx, bundle.files[doc.cover.path], doc.cover, cfg
                    )

                    article: Dict[str, Any] = {
                        "title": doc.title,
                        "content": content,
                        "thumb_media_id": thumb_media_id,
                    }
                    if doc.author:
                        article["author"] = doc.author
                    if doc.digest:
                        article["digest"] = doc.digest
                    if doc.content_source_url:
                        article["content_source_url"] = doc.content_source_url
                    if doc.need_open_comment is not None:
                        article["need_open_comment"] = doc.need_open_comment
                    if doc.only_fans_can_comment is not None:
                        article["only_fans_can_comment"] = doc.only_fans_can_comment

                    draft_media_id = await wx.add_draft(article)
                    result: Dict[str, Any] = {
                        "ok": True,
                        "mode": mode,
                        "title": doc.title,
                        "draft_media_id": draft_media_id,
                        "thumb_media_id": thumb_media_id,
                        "images_uploaded": len(url_by_path),
                    }
                    if mode == "publish":
                        result["publish_id"] = await wx.publish_draft(draft_media_id)
                except WeChatError as exc:
                    hint = WECHAT_HINTS.get(exc.errcode, "")
                    message = f"{exc.errmsg} ({exc.api}, errcode={exc.errcode})"
                    if hint:
                        message = f"{message}; hint: {hint}"
                    status = 403 if exc.errcode == 48001 else 502
                    return _error(status, "wechat_api_error", message, errcode=exc.errcode, api=exc.api)
                except httpx.HTTPError as exc:
                    # No automatic retry: draft/add and material uploads are not idempotent.
                    return _error(502, "wechat_network_error", f"cannot reach WeChat API: {type(exc).__name__}")

            if claimed:
                await asyncio.to_thread(
                    shared.idem_finish, idem_key, json.dumps(result, ensure_ascii=False),
                    IDEMPOTENCY_TTL_SECONDS,
                )
                finished = True
            return JSONResponse(result)
        finally:
            if claimed and not finished:
                await asyncio.to_thread(shared.idem_release, idem_key)

    app.state.pub_tools = state
    return app
