from __future__ import annotations

import asyncio
import json
import time
from typing import Any, Callable, Dict, Optional

import httpx

API_BASE = "https://api.weixin.qq.com"
TOKEN_ERRCODES = {40001, 40014, 42001}


class WeChatError(Exception):
    def __init__(self, errcode: int, errmsg: str, api: str) -> None:
        super().__init__(f"WeChat API {api} failed (errcode={errcode}): {errmsg}")
        self.errcode = errcode
        self.errmsg = errmsg
        self.api = api


class _MemoryTokenCache:
    """Per-process fallback used when no shared cache is supplied."""

    def __init__(self) -> None:
        self._token: Optional[str] = None
        self._expires = 0.0

    async def get(self) -> Optional[tuple[str, float]]:
        if self._token and time.time() < self._expires:
            return self._token, self._expires
        return None

    async def set(self, token: str, expires_at: float) -> None:
        self._token = token
        self._expires = expires_at


class WeChatClient:
    """Minimal WeChat Official Account client: stable token, images, draft, publish.

    token_cache lets several instances share one access_token (SQLite backed).
    stable_token with force_refresh=False returns the current valid token, so a
    cross-process refresh stampede is harmless; force_refresh is only used after
    an invalid/expired-token error.
    """

    def __init__(self, app_id: str, app_secret: str, timeout: float = 30.0,
                 transport: Optional[httpx.AsyncBaseTransport] = None,
                 token_cache: Any = None) -> None:
        self._app_id = app_id
        self._app_secret = app_secret
        self._client = httpx.AsyncClient(base_url=API_BASE, timeout=timeout, transport=transport)
        self._cache = token_cache if token_cache is not None else _MemoryTokenCache()
        self._lock = asyncio.Lock()

    async def aclose(self) -> None:
        await self._client.aclose()

    @staticmethod
    def _parse(resp: httpx.Response, api: str) -> Dict[str, Any]:
        try:
            data = resp.json()
        except ValueError:
            raise WeChatError(-1, f"non-JSON response (HTTP {resp.status_code})", api) from None
        if not isinstance(data, dict):
            raise WeChatError(-1, f"unexpected response payload (HTTP {resp.status_code})", api)
        errcode = data.get("errcode")
        if errcode:
            raise WeChatError(int(errcode), str(data.get("errmsg", "")), api)
        return data

    async def _fetch_token(self, force_refresh: bool) -> str:
        payload = {
            "grant_type": "client_credential",
            "appid": self._app_id,
            "secret": self._app_secret,
            "force_refresh": force_refresh,
        }
        resp = await self._client.post(
            "/cgi-bin/stable_token",
            content=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        data = self._parse(resp, "stable_token")
        token = data.get("access_token")
        if not token:
            raise WeChatError(-1, "response has no access_token", "stable_token")
        expires_in = int(data.get("expires_in", 7200))
        await self._cache.set(token, time.time() + max(expires_in - 300, 60))
        return token

    async def token(self, force_refresh: bool = False) -> str:
        if not force_refresh:
            cached = await self._cache.get()
            if cached:
                return cached[0]
        async with self._lock:
            if not force_refresh:
                cached = await self._cache.get()
                if cached:
                    return cached[0]
            return await self._fetch_token(force_refresh)

    async def _with_token_retry(self, api: str, send: Callable[[str], Any]) -> Dict[str, Any]:
        """Call send(token); on an expired/invalid token refresh once and retry."""
        token = await self.token()
        for attempt in (1, 2):
            resp = await send(token)
            try:
                return self._parse(resp, api)
            except WeChatError as exc:
                if attempt == 1 and exc.errcode in TOKEN_ERRCODES:
                    token = await self.token(force_refresh=True)
                    continue
                raise

    async def _post_json(self, api: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")

        async def send(token: str) -> httpx.Response:
            return await self._client.post(
                f"{api}?access_token={token}",
                content=body,
                headers={"Content-Type": "application/json; charset=utf-8"},
            )

        return await self._with_token_retry(api, send)

    async def _post_media(self, api: str, data: bytes, filename: str, mime: str,
                          extra_query: str = "") -> Dict[str, Any]:
        async def send(token: str) -> httpx.Response:
            return await self._client.post(
                f"{api}?access_token={token}{extra_query}",
                files={"media": (filename, data, mime)},
            )

        return await self._with_token_retry(api, send)

    async def upload_content_image(self, data: bytes, filename: str, mime: str) -> str:
        """Upload an image used inside article body; returns the mmbiz URL."""
        result = await self._post_media("/cgi-bin/media/uploadimg", data, filename, mime)
        url = result.get("url")
        if not url:
            raise WeChatError(-1, "response has no url", "media/uploadimg")
        return str(url)

    async def add_image_material(self, data: bytes, filename: str, mime: str) -> str:
        """Upload a permanent image material (used as cover); returns media_id."""
        result = await self._post_media("/cgi-bin/material/add_material", data, filename, mime, "&type=image")
        media_id = result.get("media_id")
        if not media_id:
            raise WeChatError(-1, "response has no media_id", "material/add_material")
        return str(media_id)

    async def add_draft(self, article: Dict[str, Any]) -> str:
        result = await self._post_json("/cgi-bin/draft/add", {"articles": [article]})
        media_id = result.get("media_id")
        if not media_id:
            raise WeChatError(-1, "response has no media_id", "draft/add")
        return str(media_id)

    async def publish_draft(self, media_id: str) -> str:
        result = await self._post_json("/cgi-bin/freepublish/submit", {"media_id": media_id})
        return str(result.get("publish_id", ""))
