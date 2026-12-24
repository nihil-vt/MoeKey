import random
import string
import tempfile
import time
from pathlib import Path
from urllib.parse import urlsplit

import requests

from .config import (
    DEFAULT_ALT_TEXT_TEMPLATE,
    DEFAULT_CAPTION_TEMPLATE,
    DEFAULT_EXCLUDE_HASHTAGS,
    DEFAULT_MAX_DOWNLOAD_MB,
    DEFAULT_MAX_HASHTAGS,
    DEFAULT_VISIBILITY,
    HASHTAG_RE,
    log,
)
from .providers import (
    BACKOFF_BASE,
    MAX_BACKOFF,
    MAX_RETRIES,
    _retry_after_seconds,
)

MAX_IMAGE_DIMENSION = 1920
JPEG_QUALITY = 85

MIME_TYPES = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".bmp": "image/bmp",
    ".mp4": "video/mp4",
    ".webm": "video/webm",
    ".mov": "video/quicktime",
    ".mkv": "video/x-matroska",
    ".m4v": "video/x-m4v",
}


class MediaError(Exception):
    """Raised when downloaded media is unusable or rejected."""


class MediaTooLargeError(MediaError):
    """Raised when a downloaded file exceeds the configured size limit."""


class MisskeyAPIError(Exception):
    """Raised when Misskey returns an HTTP error or API error payload."""

    def __init__(self, message, *, status_code=None, code=None):
        super().__init__(message)
        self.status_code = status_code
        self.code = code


def _write_response_to_temp(resp, url, max_bytes):
    filename = Path(urlsplit(url).path).name or "image.jpg"
    ext = Path(filename).suffix or ".jpg"
    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=ext)
    tmp_path = Path(tmp.name)
    total = 0
    try:
        with tmp:
            for chunk in resp.iter_content(chunk_size=8192):
                if not chunk:
                    continue
                total += len(chunk)
                if total > max_bytes:
                    raise MediaTooLargeError(
                        f"Media exceeds maximum download size of {max_bytes} bytes"
                    )
                tmp.write(chunk)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    return tmp_path, filename, ext


def _compress_large_image(
    path, max_dimension=MAX_IMAGE_DIMENSION, quality=JPEG_QUALITY
):
    """Convert only oversized static RGB/L images to a resized JPEG.

    Animated images, images with transparency/alpha or palette modes, and
    images already within the dimension limit are left untouched.
    """
    from PIL import Image

    with Image.open(path) as img:
        if getattr(img, "is_animated", False):
            log.info("Preserving animated image without JPEG conversion")
            return path, False
        if img.mode not in ("RGB", "L"):
            log.info("Preserving image mode %s without JPEG conversion", img.mode)
            return path, False
        original = img.size
        if max(original) <= max_dimension:
            return path, False
        converted = img.copy()
        converted.thumbnail((max_dimension, max_dimension), Image.LANCZOS)

    converted_path = path.with_name(path.name + ".converted.jpg")
    try:
        converted.save(converted_path, "JPEG", quality=quality, optimize=True)
    except Exception:
        converted_path.unlink(missing_ok=True)
        raise
    log.info(
        "Resized %dx%d → %dx%d",
        original[0],
        original[1],
        converted.size[0],
        converted.size[1],
    )
    return converted_path, True


def download_image(url, max_bytes=DEFAULT_MAX_DOWNLOAD_MB * 1024 * 1024):
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        "Referer": "https://gelbooru.com/",
    }
    resp = requests.get(url, headers=headers, timeout=60, stream=True)
    try:
        resp.raise_for_status()
        content_type = (
            resp.headers.get("Content-Type", "").split(";")[0].strip().lower()
        )
        if content_type and not content_type.startswith(("image/", "video/")):
            raise MediaError(f"Unexpected media Content-Type: {content_type!r}")
        declared = resp.headers.get("Content-Length")
        if declared:
            try:
                declared_bytes = int(declared)
            except (TypeError, ValueError):
                declared_bytes = None
            if declared_bytes is not None and declared_bytes > max_bytes:
                raise MediaTooLargeError(
                    f"Media exceeds maximum download size of {max_bytes} bytes"
                )
        tmp_path, filename, ext = _write_response_to_temp(resp, url, max_bytes)
    finally:
        resp.close()

    if content_type.startswith("image/") and ext.lower() != ".gif":
        try:
            from PIL import Image  # noqa: F401
        except ImportError:
            log.warning("Pillow not available, skipping compression")
        else:
            try:
                converted_path, was_converted = _compress_large_image(tmp_path)
            except Exception as e:
                log.warning("Image compression failed: %s", e)
            else:
                if was_converted:
                    tmp_path.unlink(missing_ok=True)
                    tmp_path = converted_path
                    filename = str(Path(filename).with_suffix(".jpg"))
                    log.info(
                        "Compressed image to %dKB", tmp_path.stat().st_size // 1024
                    )

    return str(tmp_path), filename


def _misskey_response_json(resp, action):
    try:
        data = resp.json()
    except ValueError:
        data = None
    error = data.get("error") if isinstance(data, dict) else None
    if resp.status_code >= 400 or error:
        code = None
        message = None
        if isinstance(error, dict):
            code = error.get("code") or error.get("id")
            message = error.get("message") or error.get("info")
        detail = ": ".join(str(part) for part in (code, message) if part)
        if not detail:
            detail = f"HTTP {resp.status_code}"
        raise MisskeyAPIError(
            f"Misskey {action} failed: {detail}",
            status_code=resp.status_code,
            code=code,
        )
    if not isinstance(data, dict):
        raise MisskeyAPIError(
            f"Misskey {action} returned an unexpected response",
            status_code=resp.status_code,
        )
    return data


def _retry_request(action, request_fn, retries=MAX_RETRIES):
    """Run a Misskey HTTP request, retrying transient failures."""
    last_error = None
    for attempt in range(retries + 1):
        try:
            resp = request_fn()
        except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as e:
            last_error = e
            if attempt >= retries:
                raise
            delay = min(MAX_BACKOFF, BACKOFF_BASE * (2**attempt))
            delay += random.uniform(0, 1)
            log.warning(
                "Misskey %s request failed (%s); retrying in %.1fs",
                action,
                type(e).__name__,
                delay,
            )
            time.sleep(delay)
            continue

        if resp.status_code == 429 or 500 <= resp.status_code < 600:
            last_error = requests.exceptions.HTTPError(
                f"HTTP {resp.status_code}", response=resp
            )
            if attempt >= retries:
                return resp
            delay = _retry_after_seconds(resp)
            if delay is None:
                delay = min(MAX_BACKOFF, BACKOFF_BASE * (2**attempt))
                delay += random.uniform(0, 1)
            log.warning(
                "Misskey %s returned HTTP %d; retrying in %.1fs",
                action,
                resp.status_code,
                delay,
            )
            time.sleep(delay)
            continue

        return resp

    raise last_error  # pragma: no cover - loop always returns/raises


def upload_to_misskey(
    file_path, original_name, is_sensitive, instance_url, token, comment=""
):
    url = f"{instance_url.rstrip('/')}/api/drive/files/create"
    ext = Path(original_name).suffix.lower()
    mime = MIME_TYPES.get(ext, "application/octet-stream")
    data = {"i": token, "isSensitive": str(is_sensitive).lower()}
    if comment:
        data["comment"] = comment

    def do_post():
        with open(file_path, "rb") as f:
            files = {"file": (original_name, f, mime)}
            return requests.post(url, files=files, data=data, timeout=120)

    resp = _retry_request("file upload", do_post)
    result = _misskey_response_json(resp, "file upload")
    file_id = result.get("id")
    if not isinstance(file_id, str) or not file_id:
        raise MisskeyAPIError(
            "Misskey file upload returned no file id",
            status_code=resp.status_code,
        )
    return file_id


def post_to_misskey(
    file_id,
    text,
    instance_url,
    token,
    *,
    visibility=DEFAULT_VISIBILITY,
    content_warning="",
):
    url = f"{instance_url.rstrip('/')}/api/notes/create"
    payload = {
        "i": token,
        "text": text,
        "fileIds": [file_id],
        "visibility": visibility,
    }
    if content_warning:
        payload["cw"] = content_warning
    resp = _retry_request(
        "note creation", lambda: requests.post(url, json=payload, timeout=30)
    )
    result = _misskey_response_json(resp, "note creation")
    note = result.get("createdNote")
    if not isinstance(note, dict) or not note.get("id"):
        raise MisskeyAPIError(
            "Misskey note creation returned no note id",
            status_code=resp.status_code,
        )
    return result


def _single_line(value):
    if value is None:
        return ""
    if not isinstance(value, str):
        value = str(value)
    cleaned = "".join(ch if ord(ch) >= 32 and ord(ch) != 127 else " " for ch in value)
    return " ".join(cleaned.split())


def _template_values(post, posting_cfg):
    source = _single_line(post.get("source") or "")
    raw_tags = post.get("tags") or ""
    if isinstance(raw_tags, (list, tuple)):
        candidates = []
        for item in raw_tags:
            candidates.extend(_single_line(item).split())
    else:
        candidates = _single_line(raw_tags).split()
    exclude = {
        str(t).strip().lower()
        for t in posting_cfg.get("exclude_hashtags", DEFAULT_EXCLUDE_HASHTAGS)
    }
    tag_list = [
        t for t in candidates if t.lower() not in exclude and HASHTAG_RE.fullmatch(t)
    ]
    max_hashtags = posting_cfg.get("max_hashtags", DEFAULT_MAX_HASHTAGS)
    hashtags = " ".join(f"#{t}" for t in tag_list[:max_hashtags])
    return {
        "source": source,
        "hashtags": hashtags,
        "tags": ", ".join(tag_list),
        "rating": _single_line(post.get("rating", "")),
        "id": _single_line(post.get("id", "")),
    }


def _render_template(template, values):
    if not template:
        return ""
    formatter = string.Formatter()
    lines = []
    for line in template.splitlines():
        pieces = []
        missing = False
        try:
            parts = list(formatter.parse(line))
        except ValueError:
            parts = [(line, None, None, None)]
        for literal, field, format_spec, conversion in parts:
            if literal:
                pieces.append(literal)
            if field is None:
                continue
            value = values.get(field, "")
            if conversion:
                value = formatter.convert_field(value, conversion)
            value = formatter.format_field(value, format_spec or "")
            if not value:
                missing = True
            pieces.append(value)
        if not missing:
            rendered = "".join(pieces).strip()
            if rendered:
                lines.append(rendered)
    return "\n".join(lines)


def build_caption(post, posting_cfg=None):
    posting_cfg = posting_cfg or {}
    values = _template_values(post, posting_cfg)
    template = posting_cfg.get("caption_template", DEFAULT_CAPTION_TEMPLATE)
    return _render_template(template, values)


def build_alt_text(post, posting_cfg=None):
    posting_cfg = posting_cfg or {}
    values = _template_values(post, posting_cfg)
    template = posting_cfg.get("alt_text_template", DEFAULT_ALT_TEXT_TEMPLATE)
    return _render_template(template, values)
