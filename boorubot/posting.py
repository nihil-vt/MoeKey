import json
import math
import random
import re
import shutil
import string
import subprocess
import tempfile
import time
from pathlib import Path
from urllib.parse import urlsplit

import requests

from .config import (
    DEFAULT_ALT_TEXT_TEMPLATE,
    DEFAULT_CAPTION_TEMPLATE,
    DEFAULT_DOWNLOAD_TIMEOUT_SECONDS,
    DEFAULT_EXCLUDE_HASHTAGS,
    DEFAULT_JPEG_QUALITY,
    DEFAULT_MAX_ALT_TEXT_CHARS,
    DEFAULT_MAX_CAPTION_CHARS,
    DEFAULT_MAX_DIMENSION,
    DEFAULT_MAX_DOWNLOAD_MB,
    DEFAULT_MAX_FILE_MB,
    DEFAULT_MAX_HASHTAGS,
    DEFAULT_PRIORITIZE_CHARACTER_HASHTAGS,
    DEFAULT_PROVIDER_REFERERS,
    DEFAULT_SPOILER,
    DEFAULT_SPOILER_RATINGS,
    DEFAULT_SPOILER_TEXT,
    DEFAULT_USER_AGENT,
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

MAX_IMAGE_DIMENSION = DEFAULT_MAX_DIMENSION
JPEG_QUALITY = DEFAULT_JPEG_QUALITY
MIN_QUALITY = 40
QUALITY_STEP = 10
DIMENSION_SCALE = 0.85
MIN_DIMENSION = 64
MAX_COMPRESSION_ROUNDS = 20
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp"}
VIDEO_EXTENSIONS = {".mp4", ".webm", ".mov", ".mkv", ".m4v"}
MAX_VIDEO_ROUNDS = 4
MAX_VIDEO_FPS = 30
MIN_VIDEO_SHORT_SIDE = 480
VIDEO_BITS_PER_PIXEL = 0.05
MAX_VIDEO_VIDEO_KBPS = 12000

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


class DuplicateMediaError(MediaError):
    """Raised when downloaded media matches already-posted content."""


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


def _new_temp_path(suffix):
    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=suffix)
    tmp.close()
    return Path(tmp.name)


def _has_alpha(img):
    return img.mode in ("RGBA", "LA", "PA") or "transparency" in img.info


def _resize_to_fit(image, max_dimension, Image):
    if max(image.size) > max_dimension:
        resized = image.copy()
        resized.thumbnail((max_dimension, max_dimension), Image.LANCZOS)
        return resized
    return image.copy()


def _save_static(image, path, fmt, quality):
    if fmt == "JPEG":
        image.save(path, "JPEG", quality=quality, optimize=True, progressive=True)
    elif fmt == "WEBP":
        image.save(path, "WEBP", quality=quality, method=4)
    else:
        image.save(path, "PNG", optimize=True, compress_level=9)


def _write_static_with_target(image, out_path, fmt, quality, target_bytes, Image):
    current = image
    current_quality = quality
    rounds = 0
    while True:
        _save_static(current, out_path, fmt, current_quality)
        if out_path.stat().st_size <= target_bytes or rounds >= MAX_COMPRESSION_ROUNDS:
            break
        if fmt in ("JPEG", "WEBP") and current_quality > MIN_QUALITY:
            current_quality = max(MIN_QUALITY, current_quality - QUALITY_STEP)
        else:
            if max(current.size) <= MIN_DIMENSION:
                break
            new_size = (
                max(1, int(current.width * DIMENSION_SCALE)),
                max(1, int(current.height * DIMENSION_SCALE)),
            )
            current = current.resize(new_size, Image.LANCZOS)
            current_quality = quality
        rounds += 1
    return current, current_quality, rounds


def _extract_animated_frames(img):
    frames = []
    durations = []
    loop = img.info.get("loop", 0)
    for index in range(getattr(img, "n_frames", 1)):
        img.seek(index)
        frames.append(img.convert("RGBA").copy())
        duration = img.info.get("duration")
        if isinstance(duration, (int, float)) and duration > 0:
            durations.append(int(duration))
        else:
            durations.append(100)
    return frames, durations, loop


def _write_animated_with_target(
    frames, out_path, durations, loop, quality, target_bytes, Image
):
    current_frames = frames
    current_quality = quality
    rounds = 0
    while True:
        current_frames[0].save(
            out_path,
            "WEBP",
            save_all=True,
            append_images=current_frames[1:],
            duration=durations,
            loop=loop,
            quality=current_quality,
            method=4,
        )
        if out_path.stat().st_size <= target_bytes or rounds >= MAX_COMPRESSION_ROUNDS:
            break
        if current_quality > MIN_QUALITY:
            current_quality = max(MIN_QUALITY, current_quality - QUALITY_STEP)
        else:
            if max(current_frames[0].size) <= MIN_DIMENSION:
                break
            new_size = (
                max(1, int(current_frames[0].width * DIMENSION_SCALE)),
                max(1, int(current_frames[0].height * DIMENSION_SCALE)),
            )
            current_frames = [
                frame.resize(new_size, Image.LANCZOS) for frame in current_frames
            ]
            current_quality = quality
        rounds += 1
    return current_frames[0].size, current_quality, rounds


def _process_image(path, media_cfg=None):
    """Resize/recompress an image to fit configured dimensions and size.

    Returns (output_path, new_suffix_or_None, changed).
    """
    from PIL import Image, ImageOps, features

    media_cfg = media_cfg or {}
    max_dimension = int(media_cfg.get("max_dimension", DEFAULT_MAX_DIMENSION))
    target_mb = float(media_cfg.get("max_file_mb", DEFAULT_MAX_FILE_MB))
    target_bytes = max(1, int(target_mb * 1024 * 1024))
    quality = int(media_cfg.get("jpeg_quality", DEFAULT_JPEG_QUALITY))
    quality = max(1, min(100, quality))

    with Image.open(path) as img:
        animated = bool(getattr(img, "is_animated", False)) or (
            getattr(img, "n_frames", 1) > 1
        )
        width, height = img.size
        if max(width, height) <= max_dimension and path.stat().st_size <= target_bytes:
            return path, None, False

        if animated:
            if not features.check("webp"):
                log.warning(
                    "Pillow WebP support unavailable; leaving animated image unchanged"
                )
                return path, None, False
            frames, durations, loop = _extract_animated_frames(img)
            frames = [_resize_to_fit(frame, max_dimension, Image) for frame in frames]
            out_path = _new_temp_path(".webp")
            try:
                final_size, final_quality, rounds = _write_animated_with_target(
                    frames,
                    out_path,
                    durations,
                    loop,
                    quality,
                    target_bytes,
                    Image,
                )
            except Exception:
                out_path.unlink(missing_ok=True)
                raise
            log.info(
                "Compressed animated image %dx%d → %dx%d (quality %d, %d round(s), %dKB)",
                width,
                height,
                final_size[0],
                final_size[1],
                final_quality,
                rounds,
                out_path.stat().st_size // 1024,
            )
            return out_path, ".webp", True

        has_alpha = _has_alpha(img)
        frame = ImageOps.exif_transpose(img).copy()
        if has_alpha:
            base = frame.convert("RGBA")
        elif frame.mode in ("L", "1"):
            base = frame.convert("L")
        else:
            base = frame.convert("RGB")
        base = _resize_to_fit(base, max_dimension, Image)
        if has_alpha:
            if features.check("webp"):
                out_format, suffix = "WEBP", ".webp"
            else:
                out_format, suffix = "PNG", ".png"
        else:
            out_format, suffix = "JPEG", ".jpg"

    out_path = _new_temp_path(suffix)
    try:
        final, final_quality, rounds = _write_static_with_target(
            base,
            out_path,
            out_format,
            quality,
            target_bytes,
            Image,
        )
    except Exception:
        out_path.unlink(missing_ok=True)
        raise
    log.info(
        "Compressed image %dx%d → %dx%d (%s, quality %d, %d round(s), %dKB)",
        width,
        height,
        final.width,
        final.height,
        suffix,
        final_quality,
        rounds,
        out_path.stat().st_size // 1024,
    )
    return out_path, suffix, True


def _parse_frame_rate(value):
    try:
        if isinstance(value, str) and "/" in value:
            numerator, denominator = value.split("/", 1)
            denominator_value = float(denominator)
            if denominator_value <= 0:
                return MAX_VIDEO_FPS
            fps = float(numerator) / denominator_value
        elif value is not None:
            fps = float(value)
        else:
            return float(MAX_VIDEO_FPS)
    except (TypeError, ValueError, ZeroDivisionError):
        return float(MAX_VIDEO_FPS)
    return fps if fps > 0 else float(MAX_VIDEO_FPS)


def _run_ffmpeg(command):
    subprocess.run(
        command,
        capture_output=True,
        text=True,
        timeout=600,
        check=True,
    )


def _video_filters(source_fps, max_side):
    filters = []
    if source_fps > MAX_VIDEO_FPS + 0.01:
        filters.append(f"fps={MAX_VIDEO_FPS}")
    filters.append(
        f"scale=w='min(iw,{max_side})':h='min(ih,{max_side})':"
        "force_original_aspect_ratio=decrease:force_divisible_by=2"
    )
    return ",".join(filters)


def _process_video(path, media_cfg=None):
    """Compress a video with ffmpeg to fit media dimensions and size targets.

    Resolution and frame rate are reduced to match the bitrate budget, with a
    480p quality floor (unless the source is smaller). If hitting the size
    target would require going below that floor, quality wins and the output
    may exceed max_file_mb.
    """
    path = Path(path)
    media_cfg = media_cfg or {}
    ffmpeg = shutil.which("ffmpeg")
    ffprobe = shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        log.warning("ffmpeg/ffprobe not available; uploading video unchanged")
        return path, None, False

    max_dimension = int(media_cfg.get("max_dimension", DEFAULT_MAX_DIMENSION))
    target_mb = float(media_cfg.get("max_file_mb", DEFAULT_MAX_FILE_MB))
    target_bytes = max(1, int(target_mb * 1024 * 1024))

    probe = subprocess.run(
        [
            ffprobe,
            "-v",
            "error",
            "-print_format",
            "json",
            "-show_format",
            "-show_streams",
            str(path),
        ],
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    info = json.loads(probe.stdout or "{}")
    streams = info.get("streams") if isinstance(info, dict) else None
    if not isinstance(streams, list):
        streams = []
    video_stream = next(
        (
            stream
            for stream in streams
            if isinstance(stream, dict) and stream.get("codec_type") == "video"
        ),
        None,
    )
    if video_stream is None:
        return path, None, False
    width = int(video_stream.get("width") or 0)
    height = int(video_stream.get("height") or 0)
    if width <= 0 or height <= 0:
        return path, None, False
    format_info = info.get("format") if isinstance(info, dict) else {}
    if not isinstance(format_info, dict):
        format_info = {}
    try:
        duration = float(
            format_info.get("duration") or video_stream.get("duration") or 0
        )
    except (TypeError, ValueError):
        duration = 0.0
    has_audio = any(
        isinstance(stream, dict) and stream.get("codec_type") == "audio"
        for stream in streams
    )
    source_fps = _parse_frame_rate(
        video_stream.get("avg_frame_rate") or video_stream.get("r_frame_rate")
    )

    if max(width, height) <= max_dimension and path.stat().st_size <= target_bytes:
        return path, None, False

    duration = max(duration, 0.1)
    effective_fps = min(source_fps, float(MAX_VIDEO_FPS))
    target_total_kbps = target_bytes * 8 / 1000 / duration * 0.95
    audio_kbps = 0
    if has_audio:
        audio_kbps = 64 if target_total_kbps < 400 else 96
    video_budget_kbps = min(
        MAX_VIDEO_VIDEO_KBPS,
        max(30.0, target_total_kbps - audio_kbps),
    )

    source_long = max(width, height)
    source_short = min(width, height)
    aspect = source_long / source_short
    initial_max_side = min(source_long, max_dimension)
    floor_short = min(source_short, MIN_VIDEO_SHORT_SIDE)
    floor_side = min(
        initial_max_side,
        int(math.ceil(floor_short * aspect)),
    )
    floor_pixels = (floor_side * floor_side) / aspect
    initial_pixels = (initial_max_side * initial_max_side) / aspect
    quality_floor_video_kbps = (
        VIDEO_BITS_PER_PIXEL * floor_pixels * effective_fps / 1000
    )
    floor_limited = video_budget_kbps < quality_floor_video_kbps
    required_pixels = video_budget_kbps * 1000 / (VIDEO_BITS_PER_PIXEL * effective_fps)
    desired_pixels = max(
        floor_pixels,
        min(initial_pixels, required_pixels),
    )
    max_side = int(math.floor(math.sqrt(desired_pixels * aspect)))
    max_side = max(floor_side, min(initial_max_side, max_side))
    if floor_limited:
        max_side = floor_side
        video_kbps = max(video_budget_kbps, quality_floor_video_kbps)
    else:
        video_kbps = video_budget_kbps

    filters = _video_filters(source_fps, max_side)
    scale_factor = min(1.0, max_side / source_long)
    output_width = max(2, int(round(width * scale_factor / 2)) * 2)
    output_height = max(2, int(round(height * scale_factor / 2)) * 2)

    out_path = _new_temp_path(".mp4")
    pass_dir = Path(tempfile.mkdtemp(prefix="booru-video-pass-"))
    pass_log = str(pass_dir / "ffmpeg2pass")
    attempts = 1 if floor_limited else MAX_VIDEO_ROUNDS
    try:
        for attempt in range(attempts):
            pass1 = [
                ffmpeg,
                "-y",
                "-i",
                str(path),
                "-map",
                "0:v:0",
                "-vf",
                filters,
                "-c:v",
                "libx264",
                "-preset",
                "fast",
                "-b:v",
                f"{int(video_kbps)}k",
                "-passlogfile",
                pass_log,
                "-pass",
                "1",
                "-pix_fmt",
                "yuv420p",
                "-an",
                "-f",
                "null",
                "/dev/null",
            ]
            pass2 = [
                ffmpeg,
                "-y",
                "-i",
                str(path),
                "-map",
                "0:v:0",
                "-map",
                "0:a?",
                "-vf",
                filters,
                "-c:v",
                "libx264",
                "-preset",
                "fast",
                "-b:v",
                f"{int(video_kbps)}k",
                "-passlogfile",
                pass_log,
                "-pass",
                "2",
                "-pix_fmt",
                "yuv420p",
            ]
            if has_audio:
                pass2.extend(["-c:a", "aac", "-b:a", f"{audio_kbps}k"])
            else:
                pass2.append("-an")
            pass2.extend(["-movflags", "+faststart", str(out_path)])
            _run_ffmpeg(pass1)
            _run_ffmpeg(pass2)
            size = out_path.stat().st_size
            if size <= target_bytes or floor_limited or attempt == attempts - 1:
                break
            ratio = target_bytes / size
            video_kbps = max(30, int(video_kbps * ratio * 0.92))
    except Exception:
        out_path.unlink(missing_ok=True)
        raise
    finally:
        shutil.rmtree(pass_dir, ignore_errors=True)

    final_size = out_path.stat().st_size
    if final_size > target_bytes:
        reason = (
            f"preserving {MIN_VIDEO_SHORT_SIDE}p quality floor"
            if floor_limited
            else f"after {attempts} attempt(s)"
        )
        log.warning(
            "Video exceeds target size (%dKB > %dKB) %s",
            final_size // 1024,
            target_bytes // 1024,
            reason,
        )
    log.info(
        "Compressed video %dx%d@%.0ffps → ~%dx%d@%.0ffps (%d kbps video, %dKB)",
        width,
        height,
        source_fps,
        output_width,
        output_height,
        effective_fps,
        int(video_kbps),
        final_size // 1024,
    )
    return out_path, ".mp4", True


def download_image(url, media_cfg=None, provider="gelbooru"):
    media_cfg = media_cfg or {}
    max_download_mb = float(media_cfg.get("max_download_mb", DEFAULT_MAX_DOWNLOAD_MB))
    max_bytes = int(max_download_mb * 1024 * 1024)
    timeout = float(
        media_cfg.get("download_timeout_seconds", DEFAULT_DOWNLOAD_TIMEOUT_SECONDS)
    )
    user_agent = media_cfg.get("user_agent") or DEFAULT_USER_AGENT
    providers_cfg = media_cfg.get("providers")
    provider_cfg = (
        providers_cfg.get(provider, {}) if isinstance(providers_cfg, dict) else {}
    )
    if not isinstance(provider_cfg, dict):
        provider_cfg = {}
    user_agent = provider_cfg.get("user_agent") or user_agent
    referer = provider_cfg.get("referer", DEFAULT_PROVIDER_REFERERS.get(provider, ""))
    headers = {"User-Agent": user_agent}
    if referer:
        headers["Referer"] = referer
    resp = requests.get(url, headers=headers, timeout=timeout, stream=True)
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
                    f"Media exceeds download safety ceiling of {max_bytes} bytes"
                )
        tmp_path, filename, ext = _write_response_to_temp(resp, url, max_bytes)
    finally:
        resp.close()

    if content_type.startswith("image/") or ext.lower() in IMAGE_EXTENSIONS:
        try:
            from PIL import Image  # noqa: F401
        except ImportError:
            log.warning("Pillow not available, skipping image processing")
        else:
            try:
                processed_path, suffix, converted = _process_image(tmp_path, media_cfg)
            except Exception as e:
                log.warning("Image processing failed: %s", e)
            else:
                if converted:
                    tmp_path.unlink(missing_ok=True)
                    tmp_path = processed_path
                    if suffix:
                        filename = str(Path(filename).with_suffix(suffix))
                    log.info(
                        "Prepared image for upload: %s (%dKB)",
                        filename,
                        processed_path.stat().st_size // 1024,
                    )
    elif content_type.startswith("video/") or ext.lower() in VIDEO_EXTENSIONS:
        try:
            processed_path, suffix, converted = _process_video(tmp_path, media_cfg)
        except Exception as e:
            log.warning("Video processing failed: %s", e)
        else:
            if converted:
                tmp_path.unlink(missing_ok=True)
                tmp_path = processed_path
                if suffix:
                    filename = str(Path(filename).with_suffix(suffix))
                log.info(
                    "Prepared video for upload: %s (%dKB)",
                    filename,
                    processed_path.stat().st_size // 1024,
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
    spoiler="",
):
    url = f"{instance_url.rstrip('/')}/api/notes/create"
    payload = {
        "i": token,
        "text": text,
        "fileIds": [file_id],
        "visibility": visibility,
    }
    if spoiler:
        payload["cw"] = spoiler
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


def delete_drive_file(file_id, instance_url, token):
    url = f"{instance_url.rstrip('/')}/api/drive/files/delete"
    payload = {"i": token, "fileId": file_id}
    resp = _retry_request(
        "file deletion", lambda: requests.post(url, json=payload, timeout=30)
    )
    if resp.status_code >= 400:
        _misskey_response_json(resp, "file deletion")
        return
    if resp.content:
        try:
            data = resp.json()
        except ValueError:
            return
        if isinstance(data, dict) and data.get("error"):
            _misskey_response_json(resp, "file deletion")


def build_spoiler(rating, posting_cfg=None):
    posting_cfg = posting_cfg or {}
    if not posting_cfg.get("spoiler", DEFAULT_SPOILER):
        return ""
    ratings = posting_cfg.get("spoiler_ratings", DEFAULT_SPOILER_RATINGS)
    if rating in (ratings or []):
        return DEFAULT_SPOILER_TEXT
    return ""


def _single_line(value):
    if value is None:
        return ""
    if not isinstance(value, str):
        value = str(value)
    cleaned = "".join(ch if ord(ch) >= 32 and ord(ch) != 127 else " " for ch in value)
    return " ".join(cleaned.split())


_WORD_CHAR_RE = re.compile(r"\w", re.UNICODE)
_MULTI_UNDERSCORE_RE = re.compile(r"_+")
_BRACKET_PAIRS = {"(": ")", "[": "]", "「": "」", "（": "）"}
_BRACKET_CLOSERS = set(_BRACKET_PAIRS.values())


def _split_tags(value):
    if isinstance(value, (list, tuple)):
        candidates = []
        for item in value:
            candidates.extend(_single_line(item).split())
        return candidates
    return _single_line(value or "").split()


def _brackets_balanced(token):
    stack = []
    for char in token:
        if char in _BRACKET_PAIRS:
            stack.append(_BRACKET_PAIRS[char])
        elif char in _BRACKET_CLOSERS:
            if not stack or stack.pop() != char:
                return False
    return not stack


def _normalize_character_hashtag_token(tag):
    cleaned = _single_line(tag)
    if not cleaned:
        return ""
    chars = []
    for char in cleaned:
        if (
            _WORD_CHAR_RE.fullmatch(char)
            or char in _BRACKET_PAIRS
            or char in _BRACKET_CLOSERS
        ):
            chars.append(char)
        else:
            chars.append("_")
    token = _MULTI_UNDERSCORE_RE.sub("_", "".join(chars)).strip("_")
    if not token:
        return ""
    if not _brackets_balanced(token):
        chars = [
            "_" if char in _BRACKET_PAIRS or char in _BRACKET_CLOSERS else char
            for char in token
        ]
        token = _MULTI_UNDERSCORE_RE.sub("_", "".join(chars)).strip("_")
    if not token:
        return ""
    if token.isdigit():
        token = f"_{token}"
    return token


def _template_values(post, posting_cfg):
    source = _single_line(post.get("source") or "")
    candidates = _split_tags(post.get("tags") or "")
    exclude = {
        str(t).strip().lower()
        for t in posting_cfg.get("exclude_hashtags", DEFAULT_EXCLUDE_HASHTAGS)
    }
    tag_list = [
        t for t in candidates if t.lower() not in exclude and HASHTAG_RE.fullmatch(t)
    ]
    max_hashtags = posting_cfg.get("max_hashtags", DEFAULT_MAX_HASHTAGS)
    prioritize_characters = posting_cfg.get(
        "prioritize_character_hashtags", DEFAULT_PRIORITIZE_CHARACTER_HASHTAGS
    )
    if not isinstance(max_hashtags, int) or max_hashtags <= 0:
        hashtags = ""
    elif prioritize_characters:
        character_candidates = _split_tags(post.get("character_tags") or "")
        character_keys = {t.casefold() for t in character_candidates}
        character_hashtags = []
        seen_tokens = set()
        for t in character_candidates:
            if t.lower() in exclude:
                continue
            token = _normalize_character_hashtag_token(t)
            key = token.casefold()
            if not token or key in seen_tokens:
                continue
            seen_tokens.add(key)
            character_hashtags.append(token)

        general_hashtags = []
        remaining = max(0, max_hashtags - len(character_hashtags))
        if remaining:
            for t in tag_list:
                if t.casefold() in character_keys:
                    continue
                key = t.casefold()
                if key in seen_tokens:
                    continue
                seen_tokens.add(key)
                general_hashtags.append(t)
                if len(general_hashtags) >= remaining:
                    break
        hashtags = " ".join(f"#{t}" for t in [*character_hashtags, *general_hashtags])
    else:
        hashtags = " ".join(f"#{t}" for t in tag_list[:max_hashtags])
    return {
        "source": source,
        "hashtags": hashtags,
        "tags": ", ".join(tag_list),
        "rating": _single_line(post.get("rating", "")),
        "id": _single_line(post.get("id", "")),
    }


def template_uses_field(template, field_name):
    if not isinstance(template, str) or not template:
        return False
    try:
        parts = string.Formatter().parse(template)
    except ValueError:
        return False
    return any(field == field_name for _, field, _, _ in parts)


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


def _truncate_text(text, limit, label):
    if len(text) <= limit:
        return text
    if limit <= 1:
        return text[:limit]
    truncated = text[: limit - 1].rstrip() + "…"
    log.warning(
        "%s exceeded %d characters (%d); truncated",
        label,
        limit,
        len(text),
    )
    return truncated


def build_caption(post, posting_cfg=None):
    posting_cfg = posting_cfg or {}
    values = _template_values(post, posting_cfg)
    template = posting_cfg.get("caption_template", DEFAULT_CAPTION_TEMPLATE)
    text = _render_template(template, values)
    limit = posting_cfg.get("max_caption_chars", DEFAULT_MAX_CAPTION_CHARS)
    return _truncate_text(text, int(limit), "Caption")


def build_alt_text(post, posting_cfg=None):
    posting_cfg = posting_cfg or {}
    values = _template_values(post, posting_cfg)
    template = posting_cfg.get("alt_text_template", DEFAULT_ALT_TEXT_TEMPLATE)
    text = _render_template(template, values)
    limit = posting_cfg.get("max_alt_text_chars", DEFAULT_MAX_ALT_TEXT_CHARS)
    return _truncate_text(text, int(limit), "Alt text")
