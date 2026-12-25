from __future__ import annotations

import io
import json
import posixpath
import re
import urllib.parse
import zipfile
from dataclasses import dataclass
from typing import Dict, List

IMAGE_MIME = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png"}
MAX_ZIP_ENTRIES = 200
MAX_IMAGES = 50
MAX_IMAGE_BYTES = 1024 * 1024  # WeChat uploadimg / image material limit: 1MB

# Only URLs already hosted by WeChat survive in article content; everything else is filtered.
ALLOWED_IMAGE_HOSTS = {"mmbiz.qpic.cn", "mmbiz.qlogo.cn"}

# (?<![\w-]) keeps `data-src` / `data-original` from being mistaken for `src`.
# [^"'<>]*? keeps an unclosed quote from swallowing following tags.
IMG_SRC_RE = re.compile(r'(<img\b[^>]*?(?<![\w-])src\s*=\s*)(["\'])([^"\'<>]*?)\2', re.IGNORECASE)
IMG_TAG_RE = re.compile(r'<img\b[^>]*>', re.IGNORECASE)
UNQUOTED_SRC_RE = re.compile(r'<img\b[^>]*?(?<![\w-])src\s*=\s*([^\s"\'>])', re.IGNORECASE)
CSS_URL_RE = re.compile(r'url\(\s*(["\']?)([^)"\']+)\1\s*\)', re.IGNORECASE)
FORBIDDEN_TAG_RE = re.compile(r'<\s*(script|iframe|object|embed|form)\b', re.IGNORECASE)


class BundleError(Exception):
    """The uploaded bundle is malformed or violates WeChat limits."""


@dataclass
class Bundle:
    meta: dict
    content: str
    content_name: str
    files: Dict[str, bytes]


@dataclass
class ImageRef:
    src: str      # exact value written in the HTML src attribute
    path: str     # normalized path inside the bundle
    ext: str      # lowercase extension including dot
    mime: str


@dataclass
class Prepared:
    title: str
    author: str | None
    digest: str | None
    content_source_url: str | None
    need_open_comment: int | None
    only_fans_can_comment: int | None
    content: str
    content_name: str
    cover: ImageRef
    images: List[ImageRef]


def _normalize_entry(name: str) -> str:
    name = name.replace("\\", "/")
    if name.startswith("/") or re.match(r"^[A-Za-z]:", name):
        raise BundleError("bundle contains an absolute path")
    parts = [p for p in name.split("/") if p not in ("", ".")]
    if any(p == ".." for p in parts):
        raise BundleError("bundle contains a parent-directory path")
    return "/".join(parts)


def load_bundle(data: bytes, max_bytes: int) -> Bundle:
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise BundleError("bundle is not a valid zip file") from None
    files: Dict[str, bytes] = {}
    total = 0
    with zf:
        infos = zf.infolist()
        if len(infos) > MAX_ZIP_ENTRIES:
            raise BundleError(f"bundle contains more than {MAX_ZIP_ENTRIES} entries")
        for info in infos:
            if info.is_dir():
                continue
            if info.flag_bits & 0x1:
                raise BundleError("encrypted zip entries are not supported")
            name = _normalize_entry(info.filename)
            if not name:
                continue
            # zipfile itself refuses to return more than the declared file_size
            # (CRC/size enforced), so the declared total is a real extraction cap.
            total += info.file_size
            if total > max_bytes:
                raise BundleError("bundle is too large after extraction")
            files[name] = zf.read(info)

    if "meta.json" not in files:
        raise BundleError("meta.json is missing from the bundle")
    try:
        meta = json.loads(files["meta.json"].decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise BundleError("meta.json is not valid UTF-8 JSON") from None
    if not isinstance(meta, dict):
        raise BundleError("meta.json must contain a JSON object")

    content_name = _normalize_entry(str(meta.get("content") or "article.html"))
    if content_name not in files:
        raise BundleError(f"content file '{content_name}' is missing from the bundle")
    try:
        content = files[content_name].decode("utf-8-sig")
    except UnicodeDecodeError:
        raise BundleError(f"content file '{content_name}' is not valid UTF-8") from None
    return Bundle(meta=meta, content=content, content_name=content_name, files=files)


def _text(meta: dict, key: str, max_len: int, required: bool = False) -> str | None:
    value = meta.get(key)
    if value is None:
        if required:
            raise BundleError(f"meta.json: '{key}' is required")
        return None
    if not isinstance(value, str):
        raise BundleError(f"meta.json: '{key}' must be a string")
    value = value.strip()
    if required and not value:
        raise BundleError(f"meta.json: '{key}' must not be empty")
    if len(value) > max_len:
        raise BundleError(f"meta.json: '{key}' exceeds {max_len} characters")
    return value or None


def _flag(meta: dict, key: str) -> int | None:
    value = meta.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value not in (0, 1):
        raise BundleError(f"meta.json: '{key}' must be 0 or 1")
    return int(value)


def _resolve(bundle: Bundle, rel: str, base_dir: str, label: str) -> str:
    rel = rel.replace("\\", "/")
    if rel.startswith("/") or re.match(r"^[A-Za-z]:", rel):
        raise BundleError(f"{label}: absolute paths are not allowed")
    rel = urllib.parse.unquote(rel)
    joined = posixpath.normpath(posixpath.join(base_dir, rel)) if base_dir else posixpath.normpath(rel)
    if joined in ("", ".") or joined.startswith("../") or joined == "..":
        raise BundleError(f"{label}: path escapes the bundle")
    if joined not in bundle.files:
        raise BundleError(f"{label}: file not found in bundle")
    return joined


def _image_ref(bundle: Bundle, src: str, path: str) -> ImageRef:
    ext = posixpath.splitext(path)[1].lower()
    if ext not in IMAGE_MIME:
        raise BundleError(f"image '{src}' must be .jpg, .jpeg or .png")
    if len(bundle.files[path]) > MAX_IMAGE_BYTES:
        raise BundleError(f"image '{src}' exceeds the 1MB WeChat limit")
    return ImageRef(src=src, path=path, ext=ext, mime=IMAGE_MIME[ext])


def _remote_host_ok(url: str) -> bool:
    absolute = "https:" + url if url.startswith("//") else url
    host = (urllib.parse.urlsplit(absolute).hostname or "").lower()
    return host in ALLOWED_IMAGE_HOSTS


def _classify_src(bundle: Bundle, src: str, base_dir: str) -> ImageRef | None:
    """Return a local ImageRef, or None for an already-WeChat-hosted URL.

    Anything WeChat would silently strip raises BundleError instead of being
    forwarded unnoticed.
    """
    low = src.lower()
    if low.startswith("data:"):
        raise BundleError(
            f"image '{src[:48]}': data: URIs are stripped by WeChat; "
            "save the image as a file in the bundle and reference it by path"
        )
    if low.startswith(("http://", "https://", "//")):
        if not _remote_host_ok(src):
            raise BundleError(
                f"external image '{src}' would be stripped by WeChat; "
                "download it into the bundle (only mmbiz.qpic.cn / mmbiz.qlogo.cn URLs are kept)"
            )
        return None
    clean = src.split("#", 1)[0].split("?", 1)[0]
    path = _resolve(bundle, clean, base_dir, f"image '{src}'")
    return _image_ref(bundle, src, path)


def _scan_content(bundle: Bundle, content: str) -> List[ImageRef]:
    forbidden = FORBIDDEN_TAG_RE.search(content)
    if forbidden:
        raise BundleError(
            f"<{forbidden.group(1).lower()}> is removed by WeChat; drop it from the article HTML"
        )
    unquoted = UNQUOTED_SRC_RE.search(content)
    if unquoted:
        raise BundleError("an <img src=...> value is not quoted; wrap it in double quotes")
    for tag in IMG_TAG_RE.finditer(content):
        text = tag.group(0)
        if re.search(r'(?<![\w-])src\s*=', text, re.IGNORECASE) and not IMG_SRC_RE.search(text):
            raise BundleError("malformed <img> tag: the src value must be quoted and closed inside the tag")

    for match in CSS_URL_RE.finditer(content):
        target = match.group(2).strip()
        if target.lower().startswith("data:") or not (
            target.lower().startswith(("http://", "https://", "//")) and _remote_host_ok(target)
        ):
            raise BundleError(
                f"CSS url({target}) is not uploaded or kept by WeChat; "
                "use <img src=\"...\"> with a bundle file instead"
            )

    base_dir = posixpath.dirname(bundle.content_name)
    seen: set[str] = set()
    images: List[ImageRef] = []
    for match in IMG_SRC_RE.finditer(content):
        src = match.group(3).strip()
        if not src or src in seen:
            continue
        seen.add(src)
        ref = _classify_src(bundle, src, base_dir)
        if ref is not None:
            images.append(ref)
    if len(images) > MAX_IMAGES:
        raise BundleError(f"article references more than {MAX_IMAGES} local images")
    return images


def prepare(bundle: Bundle, max_content_chars: int = 20000, max_content_bytes: int = 1024 * 1024) -> Prepared:
    meta = bundle.meta
    title = _text(meta, "title", 32, required=True)
    assert title is not None
    author = _text(meta, "author", 16)
    digest = _text(meta, "digest", 120)
    source_url = _text(meta, "content_source_url", 1024)
    need_open_comment = _flag(meta, "need_open_comment")
    only_fans_can_comment = _flag(meta, "only_fans_can_comment")

    cover_rel = meta.get("cover")
    if not isinstance(cover_rel, str) or not cover_rel.strip():
        raise BundleError("meta.json: 'cover' is required (path inside the bundle)")
    cover_rel = cover_rel.strip()
    cover_path = _resolve(bundle, cover_rel, "", f"cover '{cover_rel}'")
    cover = _image_ref(bundle, cover_rel, cover_path)

    content = bundle.content
    if len(content) >= max_content_chars:
        raise BundleError(f"article content exceeds {max_content_chars} characters")
    if len(content.encode("utf-8")) >= max_content_bytes:
        raise BundleError("article content exceeds 1MB")

    return Prepared(
        title=title,
        author=author,
        digest=digest,
        content_source_url=source_url,
        need_open_comment=need_open_comment,
        only_fans_can_comment=only_fans_can_comment,
        content=content,
        content_name=bundle.content_name,
        cover=cover,
        images=_scan_content(bundle, content),
    )


def rewrite_content(content: str, mapping: Dict[str, str]) -> str:
    """Replace local image src values that were uploaded with their WeChat URLs."""

    def _sub(match: re.Match) -> str:
        src = match.group(3).strip()
        if src not in mapping:
            return match.group(0)
        return f"{match.group(1)}{match.group(2)}{mapping[src]}{match.group(2)}"

    return IMG_SRC_RE.sub(_sub, content)


def validate_final_content(content: str, max_content_chars: int = 20000, max_content_bytes: int = 1024 * 1024) -> None:
    if len(content) >= max_content_chars:
        raise BundleError(f"article content exceeds {max_content_chars} characters after image URLs are inlined")
    if len(content.encode("utf-8")) >= max_content_bytes:
        raise BundleError("article content exceeds 1MB after image URLs are inlined")
