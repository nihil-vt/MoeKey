import json
import logging
import os
import random
import re
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import urlsplit

import requests
import yaml

_SECRETS = set()


def register_secret(value):
    """Register a credential so it is scrubbed from every log record."""
    if isinstance(value, str):
        value = value.strip()
        if len(value) >= 4:
            _SECRETS.add(value)


def redact(text):
    if not _SECRETS or not isinstance(text, str):
        return text
    for secret in sorted(_SECRETS, key=len, reverse=True):
        text = text.replace(secret, "[REDACTED]")
    return text


class RedactingFormatter(logging.Formatter):
    def format(self, record):
        return redact(super().format(record))


LOG_FORMAT = "%(asctime)s [%(levelname)s] %(message)s"
LOG_DATE_FORMAT = "%Y-%m-%d %H:%M:%S"
logging.basicConfig(level=logging.INFO, format=LOG_FORMAT, datefmt=LOG_DATE_FORMAT)
for _handler in logging.getLogger().handlers:
    _handler.setFormatter(RedactingFormatter(LOG_FORMAT, datefmt=LOG_DATE_FORMAT))
log = logging.getLogger("bot")

SETTINGS_PATH = Path(os.getenv("SETTINGS_FILE") or "/config/settings.yml")
STATE_PATH = Path(os.getenv("STATE_FILE") or "/data/state.json")

PAGE_SIZE = 100
# Gelbooru's DAPI hard-caps limit at 100 and rejects pid > 10 with an HTTP 200
# HTML body ("Too deep! Pull it back some.").
MAX_PID = 10
MAX_RETRIES = 3
BACKOFF_BASE = 2.0
MAX_BACKOFF = 30.0
VALID_RATINGS = {"general", "sensitive", "questionable", "explicit"}
DEFAULT_MAX_DOWNLOAD_MB = 25
MAX_IMAGE_DIMENSION = 1920
JPEG_QUALITY = 85
HASHTAG_RE = re.compile(r"^\w+$", re.UNICODE)
PLACEHOLDER_VALUES = {"", "YOUR_TOKEN_HERE", "YOUR_API_KEY_HERE", "YOUR_USER_ID_HERE"}
PLACEHOLDER_TAGS = {"your_tag_here", "YOUR_TAG_HERE"}
EXAMPLE_INSTANCE_URL = "https://misskey.example.com"


class GelbooruAPIError(Exception):
    """Raised when Gelbooru returns an unusable (non-JSON/empty) response."""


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


def load_config(path=None):
    settings_path = Path(path) if path is not None else SETTINGS_PATH
    if not settings_path.is_file():
        log.error("Settings file not found: %s", settings_path)
        log.error("Copy the example settings file and edit it:")
        log.error("  cp settings.example.yml settings.yml")
        sys.exit(1)

    try:
        with open(settings_path) as f:
            cfg = yaml.safe_load(f) or {}
    except yaml.YAMLError as e:
        log.error("Could not parse %s: %s", settings_path, e)
        sys.exit(1)
    if not isinstance(cfg, dict):
        log.error("%s must contain a YAML mapping at the top level", settings_path)
        sys.exit(1)

    def section(name):
        value = cfg.setdefault(name, {})
        if not isinstance(value, dict):
            log.error("%s: '%s' must be a mapping", settings_path, name)
            sys.exit(1)
        return value

    misskey = section("misskey")
    gelbooru = section("gelbooru")
    schedule = section("schedule")

    def require(section_name, section_data, key, hint):
        value = section_data.get(key)
        if not isinstance(value, str) or value.strip() in PLACEHOLDER_VALUES:
            log.error("%s: %s.%s is not set", settings_path, section_name, key)
            log.error("Set %s.%s to %s", section_name, key, hint)
            sys.exit(1)
        return value.strip()

    misskey_token = require("misskey", misskey, "token", "your Misskey API token")
    gelbooru_key = require("gelbooru", gelbooru, "api_key", "your Gelbooru API key")
    gelbooru_uid = require("gelbooru", gelbooru, "user_id", "your Gelbooru user ID")

    for secret in (misskey_token, gelbooru_key, gelbooru_uid):
        register_secret(secret)

    gelbooru.update({
        "api_key": gelbooru_key,
        "user_id": gelbooru_uid,
        "tags": gelbooru.get("tags") or [],
        "rating": gelbooru.get("rating") or sorted(VALID_RATINGS),
    })
    gelbooru.setdefault("exclude_tags", [])
    gelbooru.setdefault("max_download_mb", DEFAULT_MAX_DOWNLOAD_MB)

    misskey["token"] = misskey_token

    schedule.setdefault("interval_hours", 1)
    schedule.setdefault("repost_when_empty", True)

    return cfg


def validate_config(cfg):
    tags = cfg["gelbooru"]["tags"]
    if not isinstance(tags, list) or not tags or not all(
        isinstance(t, str) and t.strip() for t in tags
    ):
        log.error("gelbooru.tags must be a non-empty list of tag strings")
        sys.exit(1)
    if any(t.strip().lower() in {p.lower() for p in PLACEHOLDER_TAGS} for t in tags):
        log.error("gelbooru.tags still contains the example value 'your_tag_here'")
        log.error("Replace it with at least one Gelbooru search tag")
        sys.exit(1)

    exclude_tags = cfg["gelbooru"].get("exclude_tags", [])
    if not isinstance(exclude_tags, list) or not all(
        isinstance(t, str) and t.strip() for t in exclude_tags
    ):
        log.error("gelbooru.exclude_tags must be a list of tag strings")
        sys.exit(1)

    ratings = cfg["gelbooru"]["rating"]
    if not isinstance(ratings, list) or not all(isinstance(r, str) for r in ratings):
        log.error("gelbooru.rating must be a list of rating strings")
        sys.exit(1)
    unknown = set(ratings) - VALID_RATINGS
    if unknown:
        log.error("Unknown rating(s) in config: %s", ", ".join(sorted(unknown)))
        sys.exit(1)

    try:
        interval = float(cfg["schedule"]["interval_hours"])
    except (TypeError, ValueError):
        log.error("schedule.interval_hours must be a number")
        sys.exit(1)
    if interval <= 0:
        log.error("schedule.interval_hours must be greater than 0")
        sys.exit(1)

    try:
        max_download_mb = float(
            cfg["gelbooru"].get("max_download_mb", DEFAULT_MAX_DOWNLOAD_MB)
        )
    except (TypeError, ValueError):
        log.error("gelbooru.max_download_mb must be a number")
        sys.exit(1)
    if max_download_mb <= 0:
        log.error("gelbooru.max_download_mb must be greater than 0")
        sys.exit(1)

    url = cfg["misskey"].get("instance_url", "")
    if not isinstance(url, str) or not url.startswith(("http://", "https://")):
        log.error("misskey.instance_url must be an http(s) URL")
        sys.exit(1)
    if url.rstrip("/") == EXAMPLE_INSTANCE_URL:
        log.error("misskey.instance_url is still the example value")
        log.error("Set it to your Misskey instance URL, e.g. https://misskey.io")
        sys.exit(1)


def load_state():
    if not STATE_PATH.exists():
        return set(), {}

    try:
        with open(STATE_PATH) as f:
            data = json.load(f)
        if not isinstance(data, dict):
            raise ValueError("state root is not an object")
    except (ValueError, OSError) as e:
        backup = STATE_PATH.with_suffix(".json.corrupt")
        log.warning("Could not read state file (%s); starting fresh", e)
        try:
            os.replace(STATE_PATH, backup)
            log.warning("Moved unreadable state to %s", backup)
        except OSError:
            pass
        return set(), {}

    raw_posted = data.get("posted_ids") or []
    if isinstance(raw_posted, list):
        posted_ids = {str(v) for v in raw_posted if v is not None}
    else:
        log.warning("state posted_ids is not a list; ignoring it")
        posted_ids = set()
    file_ids = data.get("file_ids") or {}
    if not isinstance(file_ids, dict):
        log.warning("state file_ids is not a mapping; ignoring it")
        file_ids = {}
    file_ids = {str(k): v for k, v in file_ids.items()}
    return posted_ids, file_ids


def save_state(posted_ids, file_ids):
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "posted_ids": sorted({str(v) for v in posted_ids if v is not None}),
        "file_ids": {str(k): v for k, v in file_ids.items()},
    }
    tmp_path = STATE_PATH.with_suffix(".json.tmp")
    with open(tmp_path, "w") as f:
        json.dump(payload, f, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_path, STATE_PATH)


def _retry_after_seconds(resp):
    value = resp.headers.get("Retry-After")
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        return None


def http_json_get(url, params, retries=MAX_RETRIES):
    """GET a JSON document, retrying transient failures and rejecting HTML."""
    last_error = None
    for attempt in range(retries + 1):
        try:
            resp = requests.get(url, params=params, timeout=30)
        except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as e:
            last_error = e
            if attempt >= retries:
                raise
            delay = min(MAX_BACKOFF, BACKOFF_BASE * (2 ** attempt))
            delay += random.uniform(0, 1)
            log.warning("Request failed (%s); retrying in %.1fs", type(e).__name__, delay)
            time.sleep(delay)
            continue

        if resp.status_code == 429 or 500 <= resp.status_code < 600:
            last_error = requests.exceptions.HTTPError(
                f"HTTP {resp.status_code}", response=resp
            )
            if attempt >= retries:
                resp.raise_for_status()
            delay = _retry_after_seconds(resp)
            if delay is None:
                delay = min(MAX_BACKOFF, BACKOFF_BASE * (2 ** attempt)) + random.uniform(0, 1)
            log.warning("HTTP %d from Gelbooru; retrying in %.1fs", resp.status_code, delay)
            time.sleep(delay)
            continue

        resp.raise_for_status()

        content_type = resp.headers.get("Content-Type", "")
        body = resp.content or b""
        looks_json = body.lstrip()[:1] in (b"{", b"[")
        if ("json" not in content_type.lower() and not looks_json) or not body.strip():
            snippet = body[:200].decode("utf-8", "replace").replace("\n", " ")
            raise GelbooruAPIError(
                f"Non-JSON response (HTTP {resp.status_code}, "
                f"Content-Type={content_type!r}): {snippet!r}"
            )

        try:
            data = resp.json()
        except ValueError as e:
            snippet = body[:200].decode("utf-8", "replace").replace("\n", " ")
            raise GelbooruAPIError(
                f"Invalid JSON (HTTP {resp.status_code}): {snippet!r}"
            ) from e

        if not isinstance(data, dict):
            raise GelbooruAPIError(
                f"Unexpected JSON payload type: {type(data).__name__}"
            )
        return data

    raise last_error  # pragma: no cover - loop always returns/raises


def fetch_gelbooru_posts(cfg):
    base_url = "https://gelbooru.com/index.php"
    g = cfg["gelbooru"]
    exclude_tags = g.get("exclude_tags") or []
    all_tags = list(g["tags"]) + [f"-{t}" for t in exclude_tags]
    rating_filter = set(g["rating"])
    if rating_filter and rating_filter != VALID_RATINGS:
        all_tags.extend(f"rating:{r}" for r in sorted(rating_filter))
    tags_str = " ".join(all_tags)

    params = {
        "page": "dapi",
        "s": "post",
        "q": "index",
        "tags": tags_str,
        "json": 1,
        "api_key": g["api_key"],
        "user_id": g["user_id"],
        "limit": PAGE_SIZE,
    }

    data = http_json_get(base_url, params)
    attrs = data.get("@attributes")
    if not isinstance(attrs, dict):
        attrs = {}
    try:
        count = int(attrs.get("count") or 0)
    except (TypeError, ValueError):
        count = 0
    posts = _extract_posts(data)

    if count > PAGE_SIZE:
        last_page = min(max(0, (count - 1) // PAGE_SIZE), MAX_PID)
        page = random.randint(0, last_page)
        if page != 0:
            try:
                page_data = http_json_get(base_url, {**params, "pid": page})
                page_posts = _extract_posts(page_data)
                if page_posts:
                    posts = page_posts
                else:
                    log.info("Page %d returned no posts; using page 0", page)
            except (GelbooruAPIError, requests.exceptions.RequestException) as e:
                log.warning("Page %d fetch failed (%s); using page 0", page, e)

    if rating_filter:
        posts = [p for p in posts if p.get("rating") in rating_filter]

    random.shuffle(posts)
    return posts


def _extract_posts(data):
    raw = data.get("post") or []
    if isinstance(raw, dict):
        raw = [raw]
    if not isinstance(raw, list):
        return []
    posts = []
    for post in raw:
        if not isinstance(post, dict):
            continue
        if post.get("id") is not None:
            post = {**post, "id": str(post["id"])}
        posts.append(post)
    return posts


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


def _compress_large_image(path, max_dimension=MAX_IMAGE_DIMENSION, quality=JPEG_QUALITY):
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
        original[0], original[1], converted.size[0], converted.size[1],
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
        content_type = resp.headers.get("Content-Type", "").split(";")[0].strip().lower()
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
                    log.info("Compressed image to %dKB", tmp_path.stat().st_size // 1024)

    return str(tmp_path), filename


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


def upload_to_misskey(file_path, original_name, is_sensitive, instance_url, token):
    url = f"{instance_url.rstrip('/')}/api/drive/files/create"
    ext = Path(original_name).suffix.lower()
    mime = MIME_TYPES.get(ext, "application/octet-stream")
    with open(file_path, "rb") as f:
        files = {"file": (original_name, f, mime)}
        data = {"i": token, "isSensitive": str(is_sensitive).lower()}
        resp = requests.post(url, files=files, data=data, timeout=120)
    result = _misskey_response_json(resp, "file upload")
    file_id = result.get("id")
    if not isinstance(file_id, str) or not file_id:
        raise MisskeyAPIError(
            "Misskey file upload returned no file id",
            status_code=resp.status_code,
        )
    return file_id


def post_to_misskey(file_id, text, instance_url, token):
    url = f"{instance_url.rstrip('/')}/api/notes/create"
    payload = {
        "i": token,
        "text": text,
        "fileIds": [file_id],
        "visibility": "public",
    }
    resp = requests.post(url, json=payload, timeout=30)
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
    cleaned = "".join(
        ch if ord(ch) >= 32 and ord(ch) != 127 else " " for ch in value
    )
    return " ".join(cleaned.split())


def build_caption(post):
    source = _single_line(post.get("source") or "")
    raw_tags = post.get("tags") or ""
    if isinstance(raw_tags, (list, tuple)):
        candidates = []
        for item in raw_tags:
            candidates.extend(_single_line(item).split())
    else:
        candidates = _single_line(raw_tags).split()
    lines = []
    if source:
        lines.append(f"Sauce: {source}")
    exclude = {
        "highres", "absurdres", "commentary", "commentary_request",
        "english_commentary", "solo", "1girl", "2girls", "multiple_girls",
    }
    tag_list = [
        t for t in candidates
        if t not in exclude and HASHTAG_RE.fullmatch(t)
    ]
    if tag_list:
        hashtags = " ".join(f"#{t}" for t in tag_list[:10])
        lines.append(hashtags)
    return "\n".join(lines)


def post_image(cfg, post, stored_file_id=None):
    """Post an image, reusing an existing drive file when possible.

    Returns (note_id, file_id). When stored_file_id is given the drive file
    is reused directly; otherwise the image is downloaded and uploaded.
    """
    if not post.get("file_url"):
        raise ValueError(f"post {post.get('id')!r} has no file_url")

    instance_url = cfg["misskey"]["instance_url"]
    token = cfg["misskey"]["token"]
    rating = post.get("rating", "general")
    is_sensitive = rating in ("sensitive", "questionable", "explicit")
    text = build_caption(post)

    file_id = stored_file_id

    max_mb = cfg.get("gelbooru", {}).get("max_download_mb", DEFAULT_MAX_DOWNLOAD_MB)
    max_bytes = int(float(max_mb) * 1024 * 1024)
    if file_id is None:
        tmp_path, original_name = download_image(post["file_url"], max_bytes=max_bytes)
        try:
            log.info("Uploading to Misskey with filename: %s", original_name)
            file_id = upload_to_misskey(
                tmp_path, original_name, is_sensitive,
                instance_url, token,
            )
            log.info("Uploaded as file: %s", file_id)
        finally:
            if Path(tmp_path).exists():
                os.unlink(tmp_path)
    else:
        log.info("Using drive file %s (already uploaded)", file_id)

    try:
        result = post_to_misskey(file_id, text, instance_url, token)
    except MisskeyAPIError as e:
        stale = stored_file_id is not None and e.status_code == 400
        if not stale:
            raise
        log.warning("Drive file %s is stale (%s), re-uploading", stored_file_id, e)
        return post_image(cfg, post)

    note_id = result.get("createdNote", {}).get("id", "unknown")
    log.info("Posted! Note ID: %s", note_id)
    return note_id, file_id


def run_cycle(cfg, posted_ids, file_ids):
    log.info("Fetching posts from Gelbooru...")
    posts = fetch_gelbooru_posts(cfg)

    if not posts:
        log.warning("No matching posts found")
        return False

    usable = [p for p in posts if p.get("id") is not None and p.get("file_url")]
    chosen = next((p for p in usable if p.get("id") not in posted_ids), None)

    if chosen is not None:
        post_id = str(chosen.get("id"))
        log.info("Posting #%s — rating: %s", post_id, chosen.get("rating", "general"))
        note_id, file_id = post_image(cfg, chosen)
        posted_ids.add(post_id)
        file_ids[post_id] = file_id
        save_state(posted_ids, file_ids)
        return True

    if not cfg["schedule"].get("repost_when_empty", True):
        log.info("All fetched posts already posted, trying later")
        return False

    reposts = [p for p in usable if p.get("id") in posted_ids]
    if not reposts:
        log.info("Nothing to repost from this page, trying later")
        return False

    old = random.choice(reposts)
    old_id = str(old.get("id"))
    log.info("All fetched posts already posted, reposting #%s from drive", old_id)
    stored = file_ids.get(old_id)
    note_id, file_id = post_image(cfg, old, stored_file_id=stored)
    file_ids[old_id] = file_id
    save_state(posted_ids, file_ids)
    return True


def main():
    log.info("Starting Misskey Gelbooru Bot")

    cfg = load_config()
    validate_config(cfg)
    args = sys.argv[1:]
    check = "--check" in args
    once = "--once" in args

    log.info("Instance: %s", cfg["misskey"]["instance_url"])
    log.info("Tags: %s", ", ".join(cfg["gelbooru"]["tags"]))
    log.info("Rating: %s", ", ".join(cfg["gelbooru"]["rating"]))
    log.info("Interval: %s hour(s)", cfg["schedule"]["interval_hours"])
    log.info("Max download: %s MB", cfg["gelbooru"]["max_download_mb"])
    log.info("State file: %s", STATE_PATH)

    if check:
        log.info("Settings OK: %s", SETTINGS_PATH)
        return 0

    posted_ids, file_ids = load_state()
    interval = float(cfg["schedule"]["interval_hours"]) * 3600
    log.info("Already posted: %d images", len(posted_ids))

    while True:
        posted = False
        try:
            posted = run_cycle(cfg, posted_ids, file_ids)
        except GelbooruAPIError as e:
            log.warning("Gelbooru API error: %s", e)
        except MisskeyAPIError as e:
            log.error("Misskey API error: %s", e)
        except MediaError as e:
            log.warning("Media rejected: %s", e)
        except requests.exceptions.HTTPError as e:
            log.error("HTTP error: %s", e)
            if e.response is not None:
                log.error("Response: %s", e.response.text[:500])
        except requests.exceptions.ConnectionError:
            log.error("Connection error — is the instance reachable?")
        except requests.exceptions.Timeout:
            log.error("Request timed out")
        except Exception as e:
            log.error("Unexpected error: %s", e, exc_info=True)

        if once:
            return 0 if posted else 1

        if not posted:
            log.info("Nothing posted this cycle; sleeping before retry")
            time.sleep(min(interval, 300))
            continue

        log.info("Sleeping for %s hour(s)...", cfg["schedule"]["interval_hours"])
        time.sleep(interval)


if __name__ == "__main__":
    sys.exit(main())
