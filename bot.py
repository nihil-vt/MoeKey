import hashlib
import json
import os
import random
import signal
import sys
import threading
import time
from pathlib import Path

import requests

from boorubot import __version__
from boorubot.config import (
    ALLOWED_TEMPLATE_FIELDS,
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
    EXAMPLE_INSTANCE_URL,
    HASHTAG_RE,
    PLACEHOLDER_TAGS,
    PLACEHOLDER_VALUES,
    PROVIDER_RATINGS,
    PROVIDERS,
    SETTINGS_PATH,
    VALID_RATINGS,
    VALID_VISIBILITY,
    ConfigError,
    RedactingFormatter,
    load_config,
    log,
    redact,
    register_secret,
    validate_config,
)
from boorubot.drive import DriveOrganizer
from boorubot.posting import (
    JPEG_QUALITY,
    MAX_IMAGE_DIMENSION,
    MIME_TYPES,
    VIDEO_EXTENSIONS,
    DuplicateMediaError,
    MediaError,
    MediaTooLargeError,
    MisskeyAPIError,
    _process_image,
    _process_video,
    _retry_request,
    _single_line,
    build_alt_text,
    build_caption,
    build_spoiler,
    delete_drive_file,
    download_image,
    post_to_misskey,
    template_uses_field,
    upload_to_misskey,
)
from boorubot.providers import (
    BACKOFF_BASE,
    MAX_BACKOFF,
    MAX_PID,
    MAX_RETRIES,
    PAGE_SIZE,
    DanbooruProvider,
    GelbooruAPIError,
    GelbooruProvider,
    SafebooruProvider,
    choose_search,
    fetch_posts,
    http_json_get,
    make_provider,
    resolve_character_tags,
)
from boorubot.state import (
    STATE_PATH,
    write_json_atomic,
)
from boorubot.state import load_state as _load_state
from boorubot.state import save_state as _save_state

__all__ = [
    "ALLOWED_TEMPLATE_FIELDS",
    "BACKOFF_BASE",
    "DEFAULT_ALT_TEXT_TEMPLATE",
    "DEFAULT_CAPTION_TEMPLATE",
    "DEFAULT_DOWNLOAD_TIMEOUT_SECONDS",
    "DEFAULT_EXCLUDE_HASHTAGS",
    "DEFAULT_JPEG_QUALITY",
    "DEFAULT_MAX_ALT_TEXT_CHARS",
    "DEFAULT_MAX_CAPTION_CHARS",
    "DEFAULT_MAX_DIMENSION",
    "DEFAULT_MAX_DOWNLOAD_MB",
    "DEFAULT_MAX_FILE_MB",
    "DEFAULT_MAX_HASHTAGS",
    "DEFAULT_PRIORITIZE_CHARACTER_HASHTAGS",
    "DEFAULT_PROVIDER_REFERERS",
    "DEFAULT_SPOILER",
    "DEFAULT_SPOILER_RATINGS",
    "DEFAULT_SPOILER_TEXT",
    "DEFAULT_USER_AGENT",
    "DEFAULT_VISIBILITY",
    "EXAMPLE_INSTANCE_URL",
    "HASHTAG_RE",
    "JPEG_QUALITY",
    "MAX_BACKOFF",
    "MAX_IMAGE_DIMENSION",
    "MAX_PID",
    "MAX_RETRIES",
    "MIME_TYPES",
    "PAGE_SIZE",
    "PLACEHOLDER_TAGS",
    "PLACEHOLDER_VALUES",
    "PROVIDER_RATINGS",
    "PROVIDERS",
    "SETTINGS_PATH",
    "STATE_PATH",
    "VALID_RATINGS",
    "VALID_VISIBILITY",
    "VIDEO_EXTENSIONS",
    "ConfigError",
    "DanbooruProvider",
    "DriveOrganizer",
    "DuplicateMediaError",
    "GelbooruAPIError",
    "GelbooruProvider",
    "MediaError",
    "MediaTooLargeError",
    "MisskeyAPIError",
    "RedactingFormatter",
    "SafebooruProvider",
    "_process_image",
    "_process_video",
    "_retry_request",
    "_single_line",
    "build_alt_text",
    "build_caption",
    "build_spoiler",
    "choose_search",
    "delete_drive_file",
    "download_image",
    "fetch_posts",
    "http_json_get",
    "load_config",
    "load_state",
    "log",
    "make_provider",
    "post_image",
    "post_to_misskey",
    "redact",
    "register_secret",
    "resolve_character_tags",
    "run_cycle",
    "save_state",
    "upload_to_misskey",
    "validate_config",
]

HEALTHCHECK_GRACE_SECONDS = 300
INITIAL_HEARTBEAT_SECONDS = 300
RELOAD_POLL_SECONDS = 5.0
_RELOAD_EVENT = threading.Event()


def load_state():
    return _load_state(STATE_PATH)


def save_state(
    posted_ids,
    file_ids,
    search_last_posted=None,
    seen_hashes=None,
    max_file_ids=0,
    file_ratings=None,
    organized_files=None,
    drive_folders=None,
):
    return _save_state(
        posted_ids,
        file_ids,
        STATE_PATH,
        max_file_ids=max_file_ids,
        search_last_posted=search_last_posted,
        seen_hashes=seen_hashes,
        file_ratings=file_ratings,
        organized_files=organized_files,
        drive_folders=drive_folders,
    )


def _sha256_file(path):
    hasher = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def _with_character_tags(cfg, post):
    if "character_tags" in post:
        return post
    posting_cfg = cfg.get("posting", {})
    if not posting_cfg.get(
        "prioritize_character_hashtags", DEFAULT_PRIORITIZE_CHARACTER_HASHTAGS
    ):
        return post
    max_hashtags = posting_cfg.get("max_hashtags", DEFAULT_MAX_HASHTAGS)
    if not isinstance(max_hashtags, int) or max_hashtags <= 0:
        return post
    templates = (
        posting_cfg.get("caption_template", DEFAULT_CAPTION_TEMPLATE),
        posting_cfg.get("alt_text_template", DEFAULT_ALT_TEXT_TEMPLATE),
    )
    if not any(template_uses_field(template, "hashtags") for template in templates):
        return post
    enriched = dict(post)
    enriched["character_tags"] = resolve_character_tags(cfg, post)
    return enriched


def post_image(cfg, post, stored_file_id=None, seen_hashes=None, organizer=None):
    """Post an image, reusing an existing drive file when possible.

    Returns (note_id, file_id). When stored_file_id is given the drive file
    is reused directly; otherwise the image is downloaded and uploaded.
    """
    if not post.get("file_url"):
        raise ValueError(f"post {post.get('id')!r} has no file_url")

    instance_url = cfg["misskey"]["instance_url"]
    token = cfg["misskey"]["token"]
    posting_cfg = cfg.get("posting", {})
    rating = post.get("rating", "general")
    is_sensitive = rating in ("sensitive", "questionable", "explicit")
    caption_post = _with_character_tags(cfg, post)
    text = build_caption(caption_post, posting_cfg)
    alt_text = build_alt_text(caption_post, posting_cfg)
    visibility = posting_cfg.get("visibility", DEFAULT_VISIBILITY)
    spoiler = build_spoiler(rating, posting_cfg)

    file_id = stored_file_id
    newly_uploaded = False
    digest = None
    provider = post.get("provider", "gelbooru")

    if file_id is None:
        tmp_path, original_name = download_image(
            post["file_url"],
            media_cfg=cfg.get("media", {}),
            provider=provider,
        )
        try:
            digest = _sha256_file(tmp_path)
            if seen_hashes is not None and digest in seen_hashes:
                raise DuplicateMediaError(
                    f"media matches already posted {seen_hashes[digest]}"
                )
            log.info("Uploading to Misskey with filename: %s", original_name)
            file_id = upload_to_misskey(
                tmp_path,
                original_name,
                is_sensitive,
                instance_url,
                token,
                comment=alt_text,
            )
            newly_uploaded = True
            log.info("Uploaded as file: %s", file_id)
        finally:
            if Path(tmp_path).exists():
                os.unlink(tmp_path)
    else:
        log.info("Using drive file %s (already uploaded)", file_id)

    def cleanup_new_upload():
        if not newly_uploaded:
            return
        try:
            delete_drive_file(file_id, instance_url, token)
            log.warning("Deleted orphaned drive file %s", file_id)
        except Exception as cleanup_error:
            log.warning(
                "Could not delete orphaned drive file %s: %s",
                file_id,
                cleanup_error,
            )

    try:
        result = post_to_misskey(
            file_id,
            text,
            instance_url,
            token,
            visibility=visibility,
            spoiler=spoiler,
        )
    except MisskeyAPIError as e:
        stale = stored_file_id is not None and e.status_code == 400
        if not stale:
            cleanup_new_upload()
            raise
        log.warning("Drive file %s is stale (%s), re-uploading", stored_file_id, e)
        return post_image(cfg, post)
    except Exception:
        cleanup_new_upload()
        raise

    if seen_hashes is not None and digest:
        seen_hashes[digest] = _post_key(post)
    if organizer is not None and newly_uploaded:
        media_type = (
            "videos"
            if Path(original_name).suffix.lower() in VIDEO_EXTENSIONS
            else "photos"
        )
        organizer.organize_file(file_id, rating, media_type)
    note_id = result.get("createdNote", {}).get("id", "unknown")
    log.info("Posted! Note ID: %s", note_id)
    return note_id, file_id


def heartbeat_path():
    return STATE_PATH.parent / "heartbeat.json"


def write_heartbeat(delay_seconds, status="ok", error=""):
    now = time.time()
    payload = {
        "last_cycle_at": now,
        "next_check_at": now + max(0.0, float(delay_seconds)),
        "status": status,
    }
    if error:
        payload["error"] = redact(str(error))[:500]
    try:
        write_json_atomic(heartbeat_path(), payload)
    except OSError as e:
        log.warning("Could not write heartbeat: %s", e)


def run_healthcheck():
    path = heartbeat_path()
    if not path.is_file():
        log.error("Heartbeat file not found: %s", path)
        return 1
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError) as e:
        log.error("Could not read heartbeat %s: %s", path, e)
        return 1
    next_check = data.get("next_check_at") if isinstance(data, dict) else None
    if not isinstance(next_check, (int, float)):
        log.error("Heartbeat file is invalid: %s", path)
        return 1
    now = time.time()
    if now <= float(next_check) + HEALTHCHECK_GRACE_SECONDS:
        return 0
    log.error(
        "Heartbeat is stale (last cycle at %s, expected by %s)",
        data.get("last_cycle_at"),
        next_check,
    )
    return 1


def preview_cycle(cfg):
    posts = fetch_posts(cfg)
    usable = [p for p in posts if p.get("id") is not None and p.get("file_url")]
    if not usable:
        log.warning("No matching posts found")
        return None
    chosen = random.choice(usable)
    posting_cfg = cfg.get("posting", {})
    rating = chosen.get("rating", "general")
    spoiler = build_spoiler(rating, posting_cfg)
    caption_post = _with_character_tags(cfg, chosen)
    log.info(
        "Dry run: %s post #%s — rating: %s; visibility: %s; spoiler: %r",
        chosen.get("provider", "gelbooru"),
        chosen.get("id"),
        rating,
        posting_cfg.get("visibility", DEFAULT_VISIBILITY),
        spoiler,
    )
    log.info("Source: %s", chosen.get("source") or "(none)")
    log.info("Caption:\n%s", build_caption(caption_post, posting_cfg) or "(empty)")
    log.info("Alt text: %s", build_alt_text(caption_post, posting_cfg) or "(empty)")
    return chosen


def _log_config_error(error):
    for line in str(error).splitlines():
        log.error("%s", line)


def _log_summary(cfg):
    booru = cfg["booru"]
    log.info("Instance: %s", cfg["misskey"]["instance_url"])
    log.info("Provider: %s", booru["provider"])
    for search in booru["searches"]:
        log.info(
            "Search %s: tags=%s; rating=%s; weight=%s",
            search["name"],
            ", ".join(search["tags"]),
            ", ".join(search["rating"]),
            search["weight"],
        )
    log.info("Interval: %s hour(s)", cfg["schedule"]["interval_hours"])
    media = cfg.get("media", {})
    log.info(
        "Media: max %s px; target %s MB; download ceiling %s MB",
        media.get("max_dimension", DEFAULT_MAX_DIMENSION),
        media.get("max_file_mb", DEFAULT_MAX_FILE_MB),
        media.get("max_download_mb", DEFAULT_MAX_DOWNLOAD_MB),
    )
    log.info(
        "Visibility: %s", cfg.get("posting", {}).get("visibility", DEFAULT_VISIBILITY)
    )
    drive = cfg.get("drive", {})
    if drive.get("organize", False):
        log.info(
            "Drive organization: root=%s; backfill existing=%s",
            drive.get("root_folder", "booru-bot"),
            drive.get("backfill_existing", True),
        )


def _config_stamp():
    try:
        stat = SETTINGS_PATH.stat()
    except OSError:
        return None
    return stat.st_mtime_ns, stat.st_size


def _handle_reload_signal(signum, frame):
    _RELOAD_EVENT.set()


def _wait_for_reload(seconds, last_stamp):
    deadline = time.monotonic() + max(0.0, seconds)
    while True:
        if _RELOAD_EVENT.is_set():
            _RELOAD_EVENT.clear()
            return True
        if _config_stamp() != last_stamp:
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        _RELOAD_EVENT.wait(min(remaining, RELOAD_POLL_SECONDS))


def _reload_config(current_cfg, current_interval):
    try:
        new_cfg = load_config(SETTINGS_PATH)
        validate_config(new_cfg)
    except (ConfigError, OSError) as e:
        _log_config_error(e)
        log.error("Settings reload failed; keeping previous settings")
        return current_cfg, current_interval, False
    new_interval = float(new_cfg["schedule"]["interval_hours"]) * 3600
    log.info("Reloaded settings from %s", SETTINGS_PATH)
    _log_summary(new_cfg)
    return new_cfg, new_interval, True


def _post_key(post):
    return f"{post.get('provider', 'gelbooru')}:{post.get('id')}"


def _is_skippable_post_error(error):
    if isinstance(error, (MediaError, ValueError)):
        return True
    if isinstance(error, MisskeyAPIError):
        return error.status_code in (400, 413)
    if isinstance(error, requests.exceptions.HTTPError):
        return error.response is not None and 400 <= error.response.status_code < 500
    return False


def _max_file_ids(cfg):
    return cfg.get("state", {}).get("max_file_ids", 0)


def run_cycle(
    cfg,
    posted_ids,
    file_ids,
    search_last_posted=None,
    seen_hashes=None,
    file_ratings=None,
    organized_files=None,
    drive_folders=None,
):
    if search_last_posted is None:
        search_last_posted = {}
    if seen_hashes is None:
        seen_hashes = {}
    if file_ratings is None:
        file_ratings = {}
    if organized_files is None:
        organized_files = set()
    if drive_folders is None:
        drive_folders = {}
    organizer = None
    if cfg.get("drive", {}).get("organize", False):
        organizer = DriveOrganizer(cfg, file_ratings, organized_files, drive_folders)
    posts = fetch_posts(cfg, last_posted=search_last_posted)

    if not posts:
        log.warning("No matching posts found")
        return False

    usable = [p for p in posts if p.get("id") is not None and p.get("file_url")]
    unposted = [p for p in usable if _post_key(p) not in posted_ids]

    def post_kwargs(extra=None):
        kwargs = {"seen_hashes": seen_hashes}
        if organizer is not None:
            kwargs["organizer"] = organizer
        if extra:
            kwargs.update(extra)
        return kwargs

    if unposted:
        for chosen in unposted:
            post_id = _post_key(chosen)
            log.info(
                "Posting %s — rating: %s",
                post_id,
                chosen.get("rating", "general"),
            )
            try:
                note_id, file_id = post_image(cfg, chosen, **post_kwargs())
            except Exception as e:
                if not _is_skippable_post_error(e):
                    raise
                log.warning("Skipping %s after error: %s", post_id, e)
                continue
            posted_ids.add(post_id)
            file_ids[post_id] = file_id
            search_name = chosen.get("search")
            if search_name:
                search_last_posted[search_name] = time.time()
            save_state(
                posted_ids,
                file_ids,
                search_last_posted=search_last_posted,
                seen_hashes=seen_hashes,
                max_file_ids=_max_file_ids(cfg),
                file_ratings=file_ratings,
                organized_files=organized_files,
                drive_folders=drive_folders,
            )
            return True
        log.warning("No postable candidates from this page; trying later")
        return False

    if not cfg["schedule"].get("repost_when_empty", True):
        log.info("All fetched posts already posted, trying later")
        return False

    reposts = [p for p in usable if _post_key(p) in posted_ids]
    if not reposts:
        log.info("Nothing to repost from this page, trying later")
        return False

    old = random.choice(reposts)
    old_id = _post_key(old)
    log.info("All fetched posts already posted, reposting %s from drive", old_id)
    stored = file_ids.get(old_id)
    note_id, file_id = post_image(
        cfg,
        old,
        stored_file_id=stored,
        **post_kwargs(),
    )
    file_ids[old_id] = file_id
    search_name = old.get("search")
    if search_name:
        search_last_posted[search_name] = time.time()
    save_state(
        posted_ids,
        file_ids,
        search_last_posted=search_last_posted,
        seen_hashes=seen_hashes,
        max_file_ids=_max_file_ids(cfg),
        file_ratings=file_ratings,
        organized_files=organized_files,
        drive_folders=drive_folders,
    )
    return True


def main():
    args = sys.argv[1:]
    if "--version" in args:
        print(f"MoeKey {__version__}")
        return 0
    if "--healthcheck" in args:
        return run_healthcheck()

    log.info("Starting MoeKey")

    try:
        cfg = load_config(SETTINGS_PATH)
        validate_config(cfg)
    except ConfigError as e:
        _log_config_error(e)
        return 1

    check = "--check" in args
    once = "--once" in args
    dry_run = "--dry-run" in args
    organize_drive = "--organize-drive" in args

    _log_summary(cfg)
    log.info("State file: %s", STATE_PATH)

    if check:
        log.info("Settings OK: %s", SETTINGS_PATH)
        return 0

    if dry_run:
        try:
            chosen = preview_cycle(cfg)
        except (GelbooruAPIError, requests.exceptions.RequestException) as e:
            log.error("Preview failed: %s", e)
            return 1
        return 0 if chosen is not None else 1

    (
        posted_ids,
        file_ids,
        search_last_posted,
        seen_hashes,
        file_ratings,
        organized_files,
        drive_folders,
    ) = load_state()
    interval = float(cfg["schedule"]["interval_hours"]) * 3600
    log.info("Already posted: %d images", len(posted_ids))

    def save_all_state():
        save_state(
            posted_ids,
            file_ids,
            search_last_posted=search_last_posted,
            seen_hashes=seen_hashes,
            max_file_ids=_max_file_ids(cfg),
            file_ratings=file_ratings,
            organized_files=organized_files,
            drive_folders=drive_folders,
        )

    if organize_drive:
        organizer = DriveOrganizer(
            cfg,
            file_ratings,
            organized_files,
            drive_folders,
            force=True,
        )
        try:
            organizer.backfill(file_ids, save_callback=save_all_state)
        except Exception as e:
            log.error("Drive organization failed: %s", e)
            return 1
        return 0

    if not once:
        if hasattr(signal, "SIGHUP"):
            signal.signal(signal.SIGHUP, _handle_reload_signal)
        write_heartbeat(INITIAL_HEARTBEAT_SECONDS, status="starting")

    if cfg.get("drive", {}).get("organize", False) and cfg.get("drive", {}).get(
        "backfill_existing", True
    ):
        organizer = DriveOrganizer(cfg, file_ratings, organized_files, drive_folders)

        def backfill_progress(done, total):
            if done % 25 == 0 or done == total:
                log.info("Drive organization progress: %d/%d", done, total)
            if not once:
                write_heartbeat(INITIAL_HEARTBEAT_SECONDS, status="organizing")

        try:
            organizer.backfill(
                file_ids,
                save_callback=save_all_state,
                progress_callback=backfill_progress,
            )
        except Exception as e:
            log.warning("Drive organization backfill failed: %s", e)

    last_stamp = _config_stamp()

    while True:
        posted = False
        cycle_error = ""
        try:
            posted = run_cycle(
                cfg,
                posted_ids,
                file_ids,
                search_last_posted,
                seen_hashes,
                file_ratings,
                organized_files,
                drive_folders,
            )
        except GelbooruAPIError as e:
            cycle_error = str(e)
            log.warning("Booru API error: %s", e)
        except MisskeyAPIError as e:
            cycle_error = str(e)
            log.error("Misskey API error: %s", e)
        except MediaError as e:
            cycle_error = str(e)
            log.warning("Media rejected: %s", e)
        except requests.exceptions.HTTPError as e:
            cycle_error = str(e)
            log.error("HTTP error: %s", e)
            if e.response is not None:
                log.error("Response: %s", e.response.text[:500])
        except requests.exceptions.ConnectionError as e:
            cycle_error = str(e) or "Connection error"
            log.error("Connection error — is the instance reachable?")
        except requests.exceptions.Timeout as e:
            cycle_error = str(e) or "Request timed out"
            log.error("Request timed out")
        except Exception as e:
            cycle_error = str(e)
            log.error("Unexpected error: %s", e, exc_info=True)

        if once:
            return 0 if posted else 1

        if posted:
            delay = interval
            log.info("Sleeping for %s hour(s)...", cfg["schedule"]["interval_hours"])
        else:
            delay = min(interval, 300)
            log.info("Nothing posted this cycle; sleeping before retry")

        status = "error" if cycle_error else ("ok" if posted else "idle")
        write_heartbeat(delay, status=status, error=cycle_error)

        if _wait_for_reload(delay, last_stamp):
            last_stamp = _config_stamp()
            cfg, interval, _ = _reload_config(cfg, interval)
            last_stamp = _config_stamp()


if __name__ == "__main__":
    sys.exit(main())
