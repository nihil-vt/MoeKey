import logging
import os
import re
import string
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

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

VALID_RATINGS = {"general", "sensitive", "questionable", "explicit"}
PROVIDERS = {"gelbooru", "danbooru", "safebooru"}
PROVIDER_RATINGS = {
    "gelbooru": VALID_RATINGS,
    "danbooru": VALID_RATINGS,
    "safebooru": {"general"},
}
DEFAULT_MAX_DIMENSION = 1920
DEFAULT_MAX_FILE_MB = 8
DEFAULT_JPEG_QUALITY = 85
DEFAULT_MAX_DOWNLOAD_MB = 200
DEFAULT_DOWNLOAD_TIMEOUT_SECONDS = 60
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)
DEFAULT_PROVIDER_REFERERS = {
    "gelbooru": "https://gelbooru.com/",
    # Danbooru's CDN rejects requests that include a Referer header.
    "danbooru": "",
    "safebooru": "https://safebooru.org/",
}
DEFAULT_PROVIDER_USER_AGENTS = {
    # Danbooru's CDN returns 403 for browser-like User-Agents.
    "danbooru": "MoeKey/1.0",
}
VALID_VISIBILITY = {"public", "home", "followers"}
DEFAULT_VISIBILITY = "public"
DEFAULT_SPOILER = False
DEFAULT_SPOILER_TEXT = "NSFW"
DEFAULT_SPOILER_RATINGS = ["sensitive", "questionable", "explicit"]
DEFAULT_CAPTION_TEMPLATE = "Sauce: {source}\n{hashtags}"
DEFAULT_ALT_TEXT_TEMPLATE = ""
DEFAULT_MAX_CAPTION_CHARS = 3000
DEFAULT_MAX_ALT_TEXT_CHARS = 1500
DEFAULT_MAX_HASHTAGS = 10
DEFAULT_PRIORITIZE_CHARACTER_HASHTAGS = False
DEFAULT_DRIVE_ROOT_FOLDER = "booru-bot"
DEFAULT_EXCLUDE_HASHTAGS = [
    "highres",
    "absurdres",
    "commentary",
    "commentary_request",
    "english_commentary",
    "solo",
    "1girl",
    "2girls",
    "multiple_girls",
]
ALLOWED_TEMPLATE_FIELDS = {"source", "hashtags", "tags", "rating", "id"}
HASHTAG_RE = re.compile(r"^\w+$", re.UNICODE)
PLACEHOLDER_VALUES = {"", "YOUR_TOKEN_HERE", "YOUR_API_KEY_HERE", "YOUR_USER_ID_HERE"}
PLACEHOLDER_TAGS = {"your_tag_here", "YOUR_TAG_HERE"}
EXAMPLE_INSTANCE_URL = "https://misskey.example.com"


class ConfigError(Exception):
    """Raised when settings cannot be loaded or are invalid."""


def normalize_instance_url(value):
    """Normalize a Misskey domain or URL, defaulting to HTTPS."""
    if not isinstance(value, str):
        raise ValueError("instance URL must be text")
    raw = value.strip()
    if not raw:
        raise ValueError("instance URL is empty")
    if any(char.isspace() for char in raw):
        raise ValueError("instance URL must not contain whitespace")
    if "?" in raw or "#" in raw:
        raise ValueError("instance URL must not contain a query or fragment")
    if "://" not in raw:
        raw = "https://" + raw.lstrip("/")
    parsed = urlsplit(raw)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("instance URL must be an http(s) URL")
    path = parsed.path.rstrip("/")
    return urlunsplit((scheme, parsed.netloc, path, "", ""))


def _clean_provider_credential(section_data, key, section_name):
    value = section_data.get(key)
    if value is None:
        value = ""
    if not isinstance(value, str):
        raise ConfigError(f"booru.{section_name}.{key} must be text")
    value = value.strip()
    if value in PLACEHOLDER_VALUES:
        value = ""
    if value:
        register_secret(value)
    section_data[key] = value
    return value


def load_config(path=None):
    settings_path = Path(path) if path is not None else SETTINGS_PATH
    if not settings_path.is_file():
        raise ConfigError(
            f"Settings file not found: {settings_path}\n"
            "Restore the tracked settings.yml (git checkout -- settings.yml) "
            "and fill in the blanks."
        )

    try:
        with open(settings_path) as f:
            cfg = yaml.safe_load(f) or {}
    except yaml.YAMLError as e:
        raise ConfigError(f"Could not parse {settings_path}: {e}") from e
    if not isinstance(cfg, dict):
        raise ConfigError(
            f"{settings_path} must contain a YAML mapping at the top level"
        )
    if "booru" not in cfg and "gelbooru" in cfg:
        raise ConfigError(
            f"{settings_path} uses the old top-level 'gelbooru:' layout.\n"
            "Move it under 'booru:' and add 'provider: gelbooru' and a "
            "'searches:' list."
        )

    def section(name):
        value = cfg.setdefault(name, {})
        if not isinstance(value, dict):
            raise ConfigError(f"{settings_path}: '{name}' must be a mapping")
        return value

    misskey = section("misskey")
    booru = section("booru")
    media = section("media")
    state_cfg = section("state")
    drive_cfg = section("drive")
    schedule = section("schedule")
    posting = section("posting")

    def require(section_name, section_data, key, hint):
        value = section_data.get(key)
        if not isinstance(value, str) or value.strip() in PLACEHOLDER_VALUES:
            raise ConfigError(
                f"{settings_path}: {section_name}.{key} is not set\n"
                f"Set {section_name}.{key} to {hint}"
            )
        return value.strip()

    misskey_token = require("misskey", misskey, "token", "your Misskey API token")
    register_secret(misskey_token)
    misskey["token"] = misskey_token
    if isinstance(misskey.get("instance_url"), str) and misskey["instance_url"].strip():
        try:
            misskey["instance_url"] = normalize_instance_url(misskey["instance_url"])
        except ValueError:
            pass

    provider = booru.setdefault("provider", "gelbooru")
    if not isinstance(provider, str):
        raise ConfigError(f"{settings_path}: booru.provider must be text")
    provider = provider.strip()
    if provider not in PROVIDERS:
        raise ConfigError(
            "booru.provider must be one of: " + ", ".join(sorted(PROVIDERS))
        )
    booru["provider"] = provider

    gelbooru = booru.setdefault("gelbooru", {})
    if not isinstance(gelbooru, dict):
        raise ConfigError(f"{settings_path}: 'booru.gelbooru' must be a mapping")
    danbooru = booru.setdefault("danbooru", {})
    if not isinstance(danbooru, dict):
        raise ConfigError(f"{settings_path}: 'booru.danbooru' must be a mapping")

    gelbooru_key = _clean_provider_credential(gelbooru, "api_key", "gelbooru")
    gelbooru_uid = _clean_provider_credential(gelbooru, "user_id", "gelbooru")
    danbooru_user = _clean_provider_credential(danbooru, "username", "danbooru")
    danbooru_key = _clean_provider_credential(danbooru, "api_key", "danbooru")

    if provider == "gelbooru":
        if not gelbooru_key or not gelbooru_uid:
            missing = "api_key" if not gelbooru_key else "user_id"
            hint = (
                "your Gelbooru API key"
                if missing == "api_key"
                else "your Gelbooru user ID"
            )
            raise ConfigError(
                f"{settings_path}: booru.gelbooru.{missing} is not set\n"
                f"Set booru.gelbooru.{missing} to {hint}"
            )
    elif provider == "danbooru":
        if bool(danbooru_user) != bool(danbooru_key):
            raise ConfigError(
                "booru.danbooru.username and booru.danbooru.api_key must be "
                "set together, or both left empty for anonymous access"
            )

    if "exclude_tags" not in booru or booru["exclude_tags"] is None:
        booru["exclude_tags"] = []
    if "rating" not in booru or booru["rating"] is None:
        booru["rating"] = sorted(PROVIDER_RATINGS[provider])
    booru.setdefault("searches", [])

    media.setdefault("max_dimension", DEFAULT_MAX_DIMENSION)
    media.setdefault("max_file_mb", DEFAULT_MAX_FILE_MB)
    media.setdefault("jpeg_quality", DEFAULT_JPEG_QUALITY)
    media.setdefault("max_download_mb", DEFAULT_MAX_DOWNLOAD_MB)
    media.setdefault("download_timeout_seconds", DEFAULT_DOWNLOAD_TIMEOUT_SECONDS)
    media.setdefault("user_agent", DEFAULT_USER_AGENT)
    media_providers = media.setdefault("providers", {})
    if not isinstance(media_providers, dict):
        raise ConfigError(f"{settings_path}: media.providers must be a mapping")
    for provider_name, referer in DEFAULT_PROVIDER_REFERERS.items():
        provider_cfg = media_providers.setdefault(provider_name, {})
        if not isinstance(provider_cfg, dict):
            raise ConfigError(
                f"{settings_path}: media.providers.{provider_name} must be a mapping"
            )
        provider_cfg.setdefault("referer", referer)
        provider_cfg.setdefault(
            "user_agent", DEFAULT_PROVIDER_USER_AGENTS.get(provider_name, "")
        )

    state_cfg.setdefault("max_file_ids", 0)

    drive_cfg.setdefault("organize", False)
    drive_cfg.setdefault("root_folder", DEFAULT_DRIVE_ROOT_FOLDER)
    drive_cfg.setdefault("backfill_existing", True)

    schedule.setdefault("interval_hours", 1)
    schedule.setdefault("repost_when_empty", True)

    posting.setdefault("visibility", DEFAULT_VISIBILITY)
    posting.setdefault("caption_template", DEFAULT_CAPTION_TEMPLATE)
    posting.setdefault("alt_text_template", DEFAULT_ALT_TEXT_TEMPLATE)
    posting.setdefault("max_caption_chars", DEFAULT_MAX_CAPTION_CHARS)
    posting.setdefault("max_alt_text_chars", DEFAULT_MAX_ALT_TEXT_CHARS)
    posting.setdefault("max_hashtags", DEFAULT_MAX_HASHTAGS)
    posting.setdefault(
        "prioritize_character_hashtags", DEFAULT_PRIORITIZE_CHARACTER_HASHTAGS
    )
    posting.setdefault("exclude_hashtags", list(DEFAULT_EXCLUDE_HASHTAGS))
    posting.setdefault("spoiler", DEFAULT_SPOILER)
    posting.setdefault("spoiler_ratings", list(DEFAULT_SPOILER_RATINGS))

    return cfg


def _validate_template(field_name, template):
    if not isinstance(template, str):
        raise ConfigError(f"posting.{field_name} must be a string")
    try:
        parsed = list(string.Formatter().parse(template))
    except ValueError as e:
        raise ConfigError(f"posting.{field_name} is not a valid template: {e}") from e
    fields = {field for _, field, _, _ in parsed if field is not None}
    unknown = fields - ALLOWED_TEMPLATE_FIELDS
    if unknown:
        raise ConfigError(
            f"posting.{field_name} uses unknown placeholder(s): "
            f"{', '.join(sorted(unknown))}. Allowed: "
            f"{', '.join(sorted(ALLOWED_TEMPLATE_FIELDS))}"
        )


def _validate_tags(value, field_name):
    if (
        not isinstance(value, list)
        or not value
        or not all(isinstance(t, str) and t.strip() for t in value)
    ):
        raise ConfigError(f"{field_name} must be a non-empty list of tag strings")
    if any(t.strip().lower() in {p.lower() for p in PLACEHOLDER_TAGS} for t in value):
        raise ConfigError(
            f"{field_name} still contains the example value 'your_tag_here'\n"
            "Replace it with at least one search tag"
        )
    return [t.strip() for t in value]


def _validate_tag_list(value, field_name):
    if not isinstance(value, list) or not all(
        isinstance(t, str) and t.strip() for t in value
    ):
        raise ConfigError(f"{field_name} must be a list of tag strings")
    return [t.strip() for t in value]


def _validate_ratings(value, allowed, field_name):
    if (
        not isinstance(value, list)
        or not value
        or not all(isinstance(r, str) for r in value)
    ):
        raise ConfigError(f"{field_name} must be a non-empty list of rating strings")
    unknown = set(value) - allowed
    if unknown:
        raise ConfigError(
            f"{field_name} has unknown rating(s): {', '.join(sorted(unknown))}. "
            f"Allowed for this provider: {', '.join(sorted(allowed))}"
        )
    return list(value)


def _validate_positive_number(value, field_name):
    if isinstance(value, bool):
        raise ConfigError(f"{field_name} must be a number")
    try:
        number = float(value)
    except (TypeError, ValueError) as e:
        raise ConfigError(f"{field_name} must be a number") from e
    if number <= 0:
        raise ConfigError(f"{field_name} must be greater than 0")
    return number


def _validate_nonnegative_number(value, field_name):
    if isinstance(value, bool):
        raise ConfigError(f"{field_name} must be a number")
    try:
        number = float(value)
    except (TypeError, ValueError) as e:
        raise ConfigError(f"{field_name} must be a number") from e
    if number < 0:
        raise ConfigError(f"{field_name} must be 0 or greater")
    return number


def _validate_positive_int(value, field_name):
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ConfigError(f"{field_name} must be a positive integer")
    return value


def validate_config(cfg):
    raw_url = cfg["misskey"].get("instance_url", "")
    if not isinstance(raw_url, str) or not raw_url.strip():
        raise ConfigError(
            "misskey.instance_url is not set\n"
            "Set it to your Misskey domain or URL, e.g. misskey.io"
        )
    try:
        url = normalize_instance_url(raw_url)
    except ValueError as e:
        raise ConfigError("misskey.instance_url must be a domain or http(s) URL") from e
    if url == EXAMPLE_INSTANCE_URL:
        raise ConfigError(
            "misskey.instance_url is still the example value\n"
            "Set it to your Misskey instance domain or URL, e.g. misskey.io"
        )
    cfg["misskey"]["instance_url"] = url

    booru = cfg.get("booru")
    if not isinstance(booru, dict):
        raise ConfigError("'booru' must be a mapping")
    provider = booru.get("provider", "gelbooru")
    if provider not in PROVIDERS:
        raise ConfigError(
            "booru.provider must be one of: " + ", ".join(sorted(PROVIDERS))
        )
    allowed_ratings = PROVIDER_RATINGS[provider]

    if provider == "gelbooru":
        gelbooru = booru.get("gelbooru", {})
        if not isinstance(gelbooru, dict):
            raise ConfigError("booru.gelbooru must be a mapping")
        for key, hint in (
            ("api_key", "your Gelbooru API key"),
            ("user_id", "your Gelbooru user ID"),
        ):
            value = gelbooru.get(key)
            if not isinstance(value, str) or value.strip() in PLACEHOLDER_VALUES:
                raise ConfigError(
                    f"booru.gelbooru.{key} is not set\n"
                    f"Set booru.gelbooru.{key} to {hint}"
                )
    elif provider == "danbooru":
        danbooru = booru.get("danbooru", {})
        if not isinstance(danbooru, dict):
            raise ConfigError("booru.danbooru must be a mapping")
        username = (danbooru.get("username") or "").strip()
        api_key = (danbooru.get("api_key") or "").strip()
        if username in PLACEHOLDER_VALUES:
            username = ""
        if api_key in PLACEHOLDER_VALUES:
            api_key = ""
        if bool(username) != bool(api_key):
            raise ConfigError(
                "booru.danbooru.username and booru.danbooru.api_key must be "
                "set together, or both left empty for anonymous access"
            )

    default_exclude = _validate_tag_list(
        booru.get("exclude_tags", []), "booru.exclude_tags"
    )
    default_rating = _validate_ratings(
        booru.get("rating", sorted(allowed_ratings)),
        allowed_ratings,
        "booru.rating",
    )
    if "max_download_mb" in booru:
        raise ConfigError(
            "booru.max_download_mb was replaced by media.max_download_mb "
            "(download safety ceiling) and media.max_file_mb (compression target)"
        )
    booru["exclude_tags"] = default_exclude
    booru["rating"] = default_rating

    searches = booru.get("searches")
    if not isinstance(searches, list) or not searches:
        raise ConfigError("booru.searches must be a non-empty list")
    seen_names = set()
    normalized_searches = []
    for index, search in enumerate(searches, start=1):
        if not isinstance(search, dict):
            raise ConfigError(f"booru.searches[{index}] must be a mapping")
        name = search.get("name") or f"search-{index}"
        if not isinstance(name, str) or not name.strip():
            raise ConfigError(f"booru.searches[{index}].name must be text")
        name = name.strip()
        if name in seen_names:
            raise ConfigError(f"Duplicate search name in booru.searches: {name}")
        seen_names.add(name)
        tags = _validate_tags(search.get("tags"), f"booru.searches[{name}].tags")
        exclude_tags = _validate_tag_list(
            search.get("exclude_tags", default_exclude),
            f"booru.searches[{name}].exclude_tags",
        )
        rating = _validate_ratings(
            search.get("rating", default_rating),
            allowed_ratings,
            f"booru.searches[{name}].rating",
        )
        weight = _validate_positive_number(
            search.get("weight", 1), f"booru.searches[{name}].weight"
        )
        min_interval = _validate_nonnegative_number(
            search.get("min_interval_hours", 0),
            f"booru.searches[{name}].min_interval_hours",
        )
        normalized = dict(search)
        normalized.update(
            {
                "name": name,
                "tags": tags,
                "exclude_tags": exclude_tags,
                "rating": rating,
                "weight": weight,
                "min_interval_hours": min_interval,
            }
        )
        normalized_searches.append(normalized)
    booru["searches"] = normalized_searches

    media = cfg.setdefault("media", {})
    if not isinstance(media, dict):
        raise ConfigError("'media' must be a mapping")
    media["max_dimension"] = _validate_positive_int(
        media.get("max_dimension", DEFAULT_MAX_DIMENSION),
        "media.max_dimension",
    )
    media["max_file_mb"] = _validate_positive_number(
        media.get("max_file_mb", DEFAULT_MAX_FILE_MB),
        "media.max_file_mb",
    )
    jpeg_quality = media.get("jpeg_quality", DEFAULT_JPEG_QUALITY)
    if (
        isinstance(jpeg_quality, bool)
        or not isinstance(jpeg_quality, int)
        or not 1 <= jpeg_quality <= 100
    ):
        raise ConfigError("media.jpeg_quality must be an integer from 1 to 100")
    media["jpeg_quality"] = jpeg_quality
    media["max_download_mb"] = _validate_positive_number(
        media.get("max_download_mb", DEFAULT_MAX_DOWNLOAD_MB),
        "media.max_download_mb",
    )
    if media["max_download_mb"] < media["max_file_mb"]:
        raise ConfigError(
            "media.max_download_mb must be greater than or equal to media.max_file_mb"
        )
    media["download_timeout_seconds"] = _validate_positive_number(
        media.get("download_timeout_seconds", DEFAULT_DOWNLOAD_TIMEOUT_SECONDS),
        "media.download_timeout_seconds",
    )
    user_agent = media.get("user_agent", DEFAULT_USER_AGENT)
    if not isinstance(user_agent, str) or not user_agent.strip():
        raise ConfigError("media.user_agent must be non-empty text")
    media["user_agent"] = user_agent.strip()
    media_providers = media.setdefault("providers", {})
    if not isinstance(media_providers, dict):
        raise ConfigError("media.providers must be a mapping")
    unknown_media_providers = set(media_providers) - PROVIDERS
    if unknown_media_providers:
        raise ConfigError(
            "media.providers has unknown provider(s): "
            + ", ".join(sorted(unknown_media_providers))
        )
    for provider_name in PROVIDERS:
        provider_cfg = media_providers.setdefault(provider_name, {})
        if not isinstance(provider_cfg, dict):
            raise ConfigError(f"media.providers.{provider_name} must be a mapping")
        referer = provider_cfg.get("referer", DEFAULT_PROVIDER_REFERERS[provider_name])
        if not isinstance(referer, str):
            raise ConfigError(f"media.providers.{provider_name}.referer must be text")
        provider_cfg["referer"] = referer.strip()
        provider_user_agent = provider_cfg.get(
            "user_agent", DEFAULT_PROVIDER_USER_AGENTS.get(provider_name, "")
        )
        if not isinstance(provider_user_agent, str):
            raise ConfigError(
                f"media.providers.{provider_name}.user_agent must be text"
            )
        provider_cfg["user_agent"] = provider_user_agent.strip()

    state_cfg = cfg.setdefault("state", {})
    if not isinstance(state_cfg, dict):
        raise ConfigError("'state' must be a mapping")
    max_file_ids = state_cfg.get("max_file_ids", 0)
    if (
        isinstance(max_file_ids, bool)
        or not isinstance(max_file_ids, int)
        or max_file_ids < 0
    ):
        raise ConfigError("state.max_file_ids must be an integer of 0 or more")
    state_cfg["max_file_ids"] = max_file_ids

    drive_cfg = cfg.setdefault("drive", {})
    if not isinstance(drive_cfg, dict):
        raise ConfigError("'drive' must be a mapping")
    organize = drive_cfg.get("organize", False)
    if not isinstance(organize, bool):
        raise ConfigError("drive.organize must be true or false")
    root_folder = drive_cfg.get("root_folder", DEFAULT_DRIVE_ROOT_FOLDER)
    if (
        not isinstance(root_folder, str)
        or not root_folder.strip()
        or "/" in root_folder
    ):
        raise ConfigError("drive.root_folder must be non-empty text without '/'")
    backfill = drive_cfg.get("backfill_existing", True)
    if not isinstance(backfill, bool):
        raise ConfigError("drive.backfill_existing must be true or false")
    drive_cfg["organize"] = organize
    drive_cfg["root_folder"] = root_folder.strip()
    drive_cfg["backfill_existing"] = backfill

    try:
        interval = float(cfg["schedule"]["interval_hours"])
    except (TypeError, ValueError) as e:
        raise ConfigError("schedule.interval_hours must be a number") from e
    if interval <= 0:
        raise ConfigError("schedule.interval_hours must be greater than 0")

    posting = cfg.get("posting")
    if posting is None:
        return
    if not isinstance(posting, dict):
        raise ConfigError("'posting' must be a mapping")

    visibility = posting.get("visibility", DEFAULT_VISIBILITY)
    if visibility not in VALID_VISIBILITY:
        raise ConfigError(
            "posting.visibility must be one of: " + ", ".join(sorted(VALID_VISIBILITY))
        )

    if "content_warning" in posting:
        raise ConfigError(
            "posting.content_warning was replaced by posting.spoiler (true/false) "
            "and posting.spoiler_ratings"
        )
    spoiler = posting.get("spoiler", DEFAULT_SPOILER)
    if not isinstance(spoiler, bool):
        raise ConfigError("posting.spoiler must be true or false")
    posting["spoiler"] = spoiler
    spoiler_ratings = posting.get("spoiler_ratings", DEFAULT_SPOILER_RATINGS)
    if not isinstance(spoiler_ratings, list) or not all(
        isinstance(rating, str) for rating in spoiler_ratings
    ):
        raise ConfigError("posting.spoiler_ratings must be a list of rating strings")
    unknown_spoiler_ratings = set(spoiler_ratings) - VALID_RATINGS
    if unknown_spoiler_ratings:
        raise ConfigError(
            "posting.spoiler_ratings has unknown rating(s): "
            + ", ".join(sorted(unknown_spoiler_ratings))
        )
    posting["spoiler_ratings"] = list(spoiler_ratings)

    _validate_template(
        "caption_template",
        posting.get("caption_template", DEFAULT_CAPTION_TEMPLATE),
    )
    _validate_template(
        "alt_text_template",
        posting.get("alt_text_template", DEFAULT_ALT_TEXT_TEMPLATE),
    )
    posting["max_caption_chars"] = _validate_positive_int(
        posting.get("max_caption_chars", DEFAULT_MAX_CAPTION_CHARS),
        "posting.max_caption_chars",
    )
    posting["max_alt_text_chars"] = _validate_positive_int(
        posting.get("max_alt_text_chars", DEFAULT_MAX_ALT_TEXT_CHARS),
        "posting.max_alt_text_chars",
    )

    max_hashtags = posting.get("max_hashtags", DEFAULT_MAX_HASHTAGS)
    if (
        isinstance(max_hashtags, bool)
        or not isinstance(max_hashtags, int)
        or max_hashtags < 0
    ):
        raise ConfigError("posting.max_hashtags must be an integer of 0 or more")

    prioritize_character_hashtags = posting.get(
        "prioritize_character_hashtags", DEFAULT_PRIORITIZE_CHARACTER_HASHTAGS
    )
    if not isinstance(prioritize_character_hashtags, bool):
        raise ConfigError("posting.prioritize_character_hashtags must be true or false")
    posting["prioritize_character_hashtags"] = prioritize_character_hashtags

    exclude_hashtags = posting.get("exclude_hashtags", DEFAULT_EXCLUDE_HASHTAGS)
    if not isinstance(exclude_hashtags, list) or not all(
        isinstance(t, str) for t in exclude_hashtags
    ):
        raise ConfigError("posting.exclude_hashtags must be a list of strings")
