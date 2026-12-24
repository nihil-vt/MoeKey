import random
import time

import requests

from .config import PROVIDER_RATINGS, log

PAGE_SIZE = 100
# Gelbooru's DAPI hard-caps limit at 100 and rejects pid > 10 with an HTTP 200
# HTML body ("Too deep! Pull it back some.").
MAX_PID = 10
MAX_RETRIES = 3
BACKOFF_BASE = 2.0
MAX_BACKOFF = 30.0
DANBOORU_MAX_PAGE = 1000


class GelbooruAPIError(Exception):
    """Raised when a booru returns an unusable (non-JSON/empty) response."""


def _retry_after_seconds(resp):
    value = resp.headers.get("Retry-After")
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        return None


def http_json_get(url, params, retries=MAX_RETRIES, headers=None):
    """GET a JSON document, retrying transient failures and rejecting HTML."""
    last_error = None
    for attempt in range(retries + 1):
        try:
            kwargs = {"params": params, "timeout": 30}
            if headers:
                kwargs["headers"] = headers
            resp = requests.get(url, **kwargs)
        except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as e:
            last_error = e
            if attempt >= retries:
                raise
            delay = min(MAX_BACKOFF, BACKOFF_BASE * (2**attempt))
            delay += random.uniform(0, 1)
            log.warning(
                "Request failed (%s); retrying in %.1fs", type(e).__name__, delay
            )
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
                delay = min(MAX_BACKOFF, BACKOFF_BASE * (2**attempt)) + random.uniform(
                    0, 1
                )
            log.warning(
                "HTTP %d from booru; retrying in %.1fs", resp.status_code, delay
            )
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

        if not isinstance(data, (dict, list)):
            raise GelbooruAPIError(
                f"Unexpected JSON payload type: {type(data).__name__}"
            )
        if isinstance(data, list) and not isinstance(data, dict):
            return {"post": data}
        return data

    raise last_error  # pragma: no cover - loop always returns/raises


def _tags_to_string(tags):
    if isinstance(tags, (list, tuple)):
        return " ".join(str(t) for t in tags)
    if tags is None:
        return ""
    return str(tags)


def _normalize_post(provider, post, rating_map=None):
    tags = post.get("tags")
    if tags is None:
        tags = post.get("tag_string") or ""
    rating = str(post.get("rating") or "general").lower()
    if rating_map:
        rating = rating_map.get(rating, rating)
    return {
        "provider": provider,
        "id": str(post.get("id")),
        "file_url": post.get("file_url") or "",
        "source": post.get("source") or "",
        "tags": _tags_to_string(tags),
        "rating": rating,
    }


class GelbooruProvider:
    name = "gelbooru"
    base_url = "https://gelbooru.com/index.php"
    max_pid = MAX_PID
    allowed_ratings = PROVIDER_RATINGS["gelbooru"]

    def __init__(self, api_key="", user_id=""):
        self.api_key = api_key
        self.user_id = user_id

    def _query_tags(self, search):
        all_tags = list(search["tags"]) + [
            f"-{tag}" for tag in search.get("exclude_tags", [])
        ]
        rating_filter = set(search.get("rating", self.allowed_ratings))
        if rating_filter and rating_filter != set(self.allowed_ratings):
            all_tags.extend(f"rating:{r}" for r in sorted(rating_filter))
        return " ".join(all_tags), rating_filter

    def _params(self, search):
        tags_str, _ = self._query_tags(search)
        params = {
            "page": "dapi",
            "s": "post",
            "q": "index",
            "tags": tags_str,
            "json": 1,
            "limit": PAGE_SIZE,
        }
        if self.api_key:
            params["api_key"] = self.api_key
        if self.user_id:
            params["user_id"] = self.user_id
        return params

    def _extract_posts(self, data):
        raw = data.get("post") or []
        if isinstance(raw, dict):
            raw = [raw]
        if not isinstance(raw, list):
            return []
        return [
            _normalize_post(self.name, post)
            for post in raw
            if isinstance(post, dict) and post.get("id") is not None
        ]

    def fetch(self, search):
        base_url = self.base_url
        params = self._params(search)
        _, rating_filter = self._query_tags(search)

        data = http_json_get(base_url, params)
        attrs = data.get("@attributes")
        if not isinstance(attrs, dict):
            attrs = {}
        try:
            count = int(attrs.get("count") or 0)
        except (TypeError, ValueError):
            count = 0
        posts = self._extract_posts(data)

        if count > PAGE_SIZE:
            last_page = min(max(0, (count - 1) // PAGE_SIZE), self.max_pid)
            page = random.randint(0, last_page)
            if page != 0:
                try:
                    page_data = http_json_get(base_url, {**params, "pid": page})
                    page_posts = self._extract_posts(page_data)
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


class SafebooruProvider(GelbooruProvider):
    name = "safebooru"
    base_url = "https://safebooru.org/index.php"
    allowed_ratings = PROVIDER_RATINGS["safebooru"]


class DanbooruProvider:
    name = "danbooru"
    base_url = "https://danbooru.donmai.us"
    allowed_ratings = PROVIDER_RATINGS["danbooru"]
    rating_map = {
        "g": "general",
        "s": "sensitive",
        "q": "questionable",
        "e": "explicit",
        "general": "general",
        "sensitive": "sensitive",
        "questionable": "questionable",
        "explicit": "explicit",
    }

    def __init__(self, username="", api_key=""):
        self.username = username
        self.api_key = api_key

    def _auth_params(self):
        if self.username and self.api_key:
            return {"login": self.username, "api_key": self.api_key}
        return {}

    def _query_tags(self, search):
        all_tags = list(search["tags"]) + [
            f"-{tag}" for tag in search.get("exclude_tags", [])
        ]
        rating_filter = set(search.get("rating", self.allowed_ratings))
        if rating_filter and rating_filter != set(self.allowed_ratings):
            all_tags.extend(f"rating:{r}" for r in sorted(rating_filter))
        return " ".join(all_tags), rating_filter

    def _headers(self):
        return {"User-Agent": "misskey-booru-bot/1.0"}

    def _extract_posts(self, data):
        raw = data.get("post") if isinstance(data, dict) else data
        if isinstance(raw, dict):
            raw = [raw]
        if not isinstance(raw, list):
            return []
        posts = []
        for post in raw:
            if not isinstance(post, dict) or post.get("id") is None:
                continue
            if not post.get("file_url"):
                continue
            normalized = _normalize_post(self.name, post, rating_map=self.rating_map)
            posts.append(normalized)
        return posts

    def fetch(self, search):
        tags_str, rating_filter = self._query_tags(search)
        params = {"tags": tags_str, "limit": PAGE_SIZE, **self._auth_params()}
        headers = self._headers()

        count = None
        try:
            count_data = http_json_get(
                f"{self.base_url}/counts/posts.json", dict(params), headers=headers
            )
            counts = count_data.get("counts") if isinstance(count_data, dict) else None
            if isinstance(counts, dict):
                count = int(counts.get("posts") or 0)
        except (
            GelbooruAPIError,
            requests.exceptions.RequestException,
            ValueError,
            TypeError,
        ) as e:
            log.warning("Danbooru count request failed (%s); using page 0", e)

        page = 0
        if count and count > PAGE_SIZE:
            last_page = min(max(0, (count - 1) // PAGE_SIZE), DANBOORU_MAX_PAGE)
            page = random.randint(0, last_page)

        fetch_params = dict(params)
        if page:
            fetch_params["page"] = page
        try:
            data = http_json_get(
                f"{self.base_url}/posts.json", fetch_params, headers=headers
            )
        except (GelbooruAPIError, requests.exceptions.RequestException) as e:
            if not page:
                raise
            log.warning("Danbooru page %d fetch failed (%s); using page 0", page, e)
            fetch_params.pop("page", None)
            data = http_json_get(
                f"{self.base_url}/posts.json", fetch_params, headers=headers
            )

        posts = self._extract_posts(data)
        if rating_filter:
            posts = [p for p in posts if p.get("rating") in rating_filter]
        random.shuffle(posts)
        return posts


def make_provider(cfg):
    booru = cfg["booru"]
    provider = booru.get("provider", "gelbooru")
    if provider == "gelbooru":
        credentials = booru.get("gelbooru", {})
        return GelbooruProvider(
            api_key=credentials.get("api_key", ""),
            user_id=credentials.get("user_id", ""),
        )
    if provider == "safebooru":
        return SafebooruProvider()
    if provider == "danbooru":
        credentials = booru.get("danbooru", {})
        return DanbooruProvider(
            username=credentials.get("username", ""),
            api_key=credentials.get("api_key", ""),
        )
    raise ValueError(f"Unknown provider: {provider}")


def choose_search(cfg, last_posted=None, now=None):
    searches = cfg["booru"]["searches"]
    last_posted = last_posted or {}
    now = time.time() if now is None else now
    eligible = []
    weights = []
    for search in searches:
        cooldown_hours = float(search.get("min_interval_hours", 0) or 0)
        last = last_posted.get(search["name"])
        if cooldown_hours > 0 and isinstance(last, (int, float)):
            if now - last < cooldown_hours * 3600:
                continue
        eligible.append(search)
        weights.append(float(search.get("weight", 1)))
    if not eligible:
        return None
    return random.choices(eligible, weights=weights, k=1)[0]


def fetch_posts(cfg, last_posted=None, now=None):
    provider = make_provider(cfg)
    search = choose_search(cfg, last_posted=last_posted, now=now)
    if search is None:
        log.info("No searches are due yet; trying later")
        return []
    log.info("Fetching posts from %s (search: %s)...", provider.name, search["name"])
    posts = provider.fetch(search)
    for post in posts:
        post["search"] = search["name"]
    return posts
