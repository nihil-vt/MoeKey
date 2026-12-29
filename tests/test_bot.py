import hashlib
import json
import logging
import random
import subprocess
import sys
from pathlib import Path

import pytest
import requests
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import boorubot.posting as posting
import boorubot.providers as providers
import bot


class FakeResponse:
    def __init__(self, status=200, body=b"", headers=None, json_data=None):
        self.status_code = status
        self._json = json_data
        if json_data is not None and not body:
            body = json.dumps(json_data).encode()
            headers = {"Content-Type": "application/json", **(headers or {})}
        self.content = body
        self.headers = headers or {}
        self.text = body.decode("utf-8", "replace")

    def raise_for_status(self):
        if 400 <= self.status_code:
            raise requests.exceptions.HTTPError(
                f"HTTP {self.status_code}", response=self
            )

    def json(self):
        if self._json is not None:
            return self._json
        return json.loads(self.text)

    def iter_content(self, chunk_size=1):
        for i in range(0, len(self.content), chunk_size):
            yield self.content[i : i + chunk_size]

    def close(self):
        pass


def cfg(**overrides):
    base = {
        "booru": {
            "provider": "gelbooru",
            "gelbooru": {"api_key": "k", "user_id": "u"},
            "danbooru": {"username": "", "api_key": ""},
            "exclude_tags": [],
            "rating": ["general", "sensitive", "questionable", "explicit"],
            "searches": [
                {
                    "name": "default",
                    "tags": ["araga_kiwi"],
                    "exclude_tags": [],
                    "rating": ["general", "sensitive", "questionable", "explicit"],
                    "weight": 1.0,
                }
            ],
        },
        "media": {
            "max_dimension": bot.DEFAULT_MAX_DIMENSION,
            "max_file_mb": bot.DEFAULT_MAX_FILE_MB,
            "jpeg_quality": bot.DEFAULT_JPEG_QUALITY,
            "max_download_mb": bot.DEFAULT_MAX_DOWNLOAD_MB,
        },
        "state": {"max_file_ids": 0},
        "drive": {
            "organize": False,
            "root_folder": "booru-bot",
            "backfill_existing": True,
        },
        "misskey": {"instance_url": "https://example.test", "token": "t"},
        "schedule": {"interval_hours": 1, "repost_when_empty": True},
        "posting": {
            "visibility": "public",
            "spoiler": bot.DEFAULT_SPOILER,
            "spoiler_ratings": list(bot.DEFAULT_SPOILER_RATINGS),
            "caption_template": bot.DEFAULT_CAPTION_TEMPLATE,
            "alt_text_template": bot.DEFAULT_ALT_TEXT_TEMPLATE,
            "max_hashtags": bot.DEFAULT_MAX_HASHTAGS,
            "exclude_hashtags": list(bot.DEFAULT_EXCLUDE_HASHTAGS),
        },
    }
    for key, value in overrides.items():
        base[key].update(value)
    return base


def settings_data(**overrides):
    data = {
        "misskey": {
            "instance_url": "https://misskey.test",
            "token": "test-misskey-token-12345",
        },
        "booru": {
            "provider": "gelbooru",
            "gelbooru": {
                "api_key": "test-gelbooru-key-12345",
                "user_id": "987654",
            },
            "danbooru": {"username": "", "api_key": ""},
            "exclude_tags": [],
            "rating": ["general"],
            "searches": [{"name": "default", "tags": ["araga_kiwi"]}],
        },
        "schedule": {"interval_hours": 1, "repost_when_empty": True},
    }
    for section, values in overrides.items():
        data[section].update(values)
    return data


def single_search_cfg(**search_overrides):
    base = cfg()
    search = {**base["booru"]["searches"][0], **search_overrides}
    base["booru"]["searches"] = [search]
    return base


def test_html_200_raises_api_error(monkeypatch):
    monkeypatch.setattr(
        bot.requests,
        "get",
        lambda *a, **k: FakeResponse(
            body=b"Too deep! Pull it back some.",
            headers={"Content-Type": "text/html"},
        ),
    )
    with pytest.raises(bot.GelbooruAPIError):
        bot.http_json_get("https://x", {})


def test_null_attributes_yields_empty_posts(monkeypatch):
    monkeypatch.setattr(
        bot.requests,
        "get",
        lambda *a, **k: FakeResponse(json_data={"@attributes": None, "post": None}),
    )
    assert bot.fetch_posts(cfg()) == []


def test_post_dict_is_normalized(monkeypatch):
    payload = {
        "@attributes": {"count": 1},
        "post": {"id": 1, "file_url": "x", "rating": "general"},
    }
    monkeypatch.setattr(
        bot.requests, "get", lambda *a, **k: FakeResponse(json_data=payload)
    )
    posts = bot.fetch_posts(cfg())
    assert len(posts) == 1 and posts[0]["id"] == "1"


def test_bad_random_page_falls_back_to_first(monkeypatch):
    calls = []

    def fake_get(url, params=None, **k):
        calls.append(params)
        if params and "pid" in params:
            return FakeResponse(
                body=b"Too deep!", headers={"Content-Type": "text/html"}
            )
        return FakeResponse(
            json_data={
                "@attributes": {"count": 500},
                "post": [{"id": 7, "file_url": "u", "rating": "general"}],
            }
        )

    monkeypatch.setattr(bot.requests, "get", fake_get)
    monkeypatch.setattr(bot.random, "randint", lambda a, b: min(2, b))
    posts = bot.fetch_posts(cfg())
    assert [p["id"] for p in posts] == ["7"]
    assert any("pid" in (p or {}) for p in calls)


def test_random_page_capped_by_gelbooru_pid_limit(monkeypatch):
    calls = []

    def fake_get(url, params=None, **k):
        calls.append(params)
        return FakeResponse(
            json_data={
                "@attributes": {"count": 100000},
                "post": [{"id": 1, "file_url": "u", "rating": "general"}],
            }
        )

    monkeypatch.setattr(bot.requests, "get", fake_get)
    monkeypatch.setattr(bot.random, "randint", lambda a, b: b)
    posts = bot.fetch_posts(cfg())
    assert [p["id"] for p in posts] == ["1"]
    pids = [p.get("pid") for p in calls if p and "pid" in p]
    assert pids == [bot.MAX_PID]


def test_retry_on_500_then_success(monkeypatch):
    responses = [
        FakeResponse(status=500, body=b"err", headers={"Content-Type": "text/plain"}),
        FakeResponse(json_data={"ok": True}),
    ]
    monkeypatch.setattr(bot.requests, "get", lambda *a, **k: responses.pop(0))
    monkeypatch.setattr(bot.time, "sleep", lambda *_: None)
    assert bot.http_json_get("https://x", {}) == {"ok": True}


def test_retry_after_is_honoured(monkeypatch):
    responses = [
        FakeResponse(status=429, body=b"", headers={"Retry-After": "7"}),
        FakeResponse(json_data={"ok": True}),
    ]
    monkeypatch.setattr(bot.requests, "get", lambda *a, **k: responses.pop(0))
    slept = []
    monkeypatch.setattr(bot.time, "sleep", slept.append)
    bot.http_json_get("https://x", {})
    assert slept == [7.0]


def test_rating_filter(monkeypatch):
    payload = {
        "@attributes": {"count": 2},
        "post": [
            {"id": 1, "file_url": "a", "rating": "general"},
            {"id": 2, "file_url": "b", "rating": "explicit"},
        ],
    }
    monkeypatch.setattr(
        bot.requests, "get", lambda *a, **k: FakeResponse(json_data=payload)
    )
    posts = bot.fetch_posts(single_search_cfg(rating=["general"]))
    assert [p["id"] for p in posts] == ["1"]


def test_rating_filter_added_to_query(monkeypatch):
    calls = []

    def fake_get(url, params=None, **k):
        calls.append(params)
        return FakeResponse(json_data={"@attributes": {"count": 0}, "post": []})

    monkeypatch.setattr(bot.requests, "get", fake_get)
    assert bot.fetch_posts(single_search_cfg(rating=["general"])) == []
    tags = calls[0]["tags"].split()
    assert "rating:general" in tags
    assert "rating:explicit" not in tags


def test_load_config_missing_file_gives_setup_hint(tmp_path):
    with pytest.raises(bot.ConfigError) as exc:
        bot.load_config(tmp_path / "settings.yml")
    assert "Settings file not found" in str(exc.value)
    assert "git checkout -- settings.yml" in str(exc.value)


@pytest.mark.parametrize(
    "path,placeholder",
    [
        (("misskey", "token"), "YOUR_TOKEN_HERE"),
        (("booru", "gelbooru", "api_key"), "YOUR_API_KEY_HERE"),
        (("booru", "gelbooru", "user_id"), "YOUR_USER_ID_HERE"),
    ],
)
def test_load_config_rejects_placeholder_fields(tmp_path, path, placeholder):
    data = settings_data()
    target = data
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = placeholder
    settings_file = tmp_path / "settings.yml"
    settings_file.write_text(yaml.safe_dump(data))
    with pytest.raises(bot.ConfigError) as exc:
        bot.load_config(settings_file)
    assert ".".join(path) in str(exc.value)


def test_load_config_accepts_valid_settings_and_registers_secrets(tmp_path):
    token = "test-misskey-token-unique-987"
    data = settings_data(misskey={"token": token})
    data["booru"].pop("rating")
    data["booru"].pop("exclude_tags")
    data["schedule"].pop("interval_hours")
    data["schedule"].pop("repost_when_empty")
    path = tmp_path / "settings.yml"
    path.write_text(yaml.safe_dump(data))

    loaded = bot.load_config(path)
    bot.validate_config(loaded)

    assert loaded["misskey"]["token"] == token
    assert loaded["booru"]["gelbooru"]["api_key"] == "test-gelbooru-key-12345"
    assert loaded["booru"]["gelbooru"]["user_id"] == "987654"
    assert set(loaded["booru"]["rating"]) == bot.VALID_RATINGS
    assert loaded["booru"]["exclude_tags"] == []
    search = loaded["booru"]["searches"][0]
    assert search["name"] == "default"
    assert search["rating"] == sorted(bot.VALID_RATINGS)
    assert search["exclude_tags"] == []
    assert search["weight"] == 1.0
    assert loaded["media"]["max_dimension"] == bot.DEFAULT_MAX_DIMENSION
    assert loaded["media"]["max_file_mb"] == bot.DEFAULT_MAX_FILE_MB
    assert loaded["media"]["jpeg_quality"] == bot.DEFAULT_JPEG_QUALITY
    assert loaded["media"]["max_download_mb"] == bot.DEFAULT_MAX_DOWNLOAD_MB
    assert loaded["schedule"]["interval_hours"] == 1
    assert loaded["schedule"]["repost_when_empty"] is True
    assert loaded["posting"]["visibility"] == "public"
    assert loaded["posting"]["spoiler"] is False
    assert loaded["posting"]["spoiler_ratings"] == bot.DEFAULT_SPOILER_RATINGS
    assert loaded["posting"]["caption_template"] == bot.DEFAULT_CAPTION_TEMPLATE
    assert loaded["posting"]["max_hashtags"] == bot.DEFAULT_MAX_HASHTAGS
    assert loaded["posting"]["prioritize_character_hashtags"] is False
    assert loaded["media"]["providers"]["danbooru"]["referer"] == ""
    assert loaded["media"]["providers"]["danbooru"]["user_agent"] == "MoeKey/1.0"
    assert token not in bot.redact(f"failed with token={token}")


def test_validate_config_rejects_bad_media_settings():
    with pytest.raises(bot.ConfigError) as exc:
        bot.validate_config(cfg(booru={"max_download_mb": 25}))
    assert "media.max_download_mb" in str(exc.value)

    with pytest.raises(bot.ConfigError) as exc:
        bot.validate_config(cfg(media={"max_dimension": 0}))
    assert "max_dimension" in str(exc.value)

    with pytest.raises(bot.ConfigError) as exc:
        bot.validate_config(cfg(media={"jpeg_quality": 101}))
    assert "jpeg_quality" in str(exc.value)

    with pytest.raises(bot.ConfigError) as exc:
        bot.validate_config(cfg(media={"max_file_mb": 10, "max_download_mb": 5}))
    assert "max_download_mb" in str(exc.value)


def test_validate_config_rejects_example_values():
    with pytest.raises(bot.ConfigError) as exc:
        bot.validate_config(single_search_cfg(tags=["your_tag_here"]))
    assert "your_tag_here" in str(exc.value)

    with pytest.raises(bot.ConfigError) as exc:
        bot.validate_config(cfg(misskey={"instance_url": bot.EXAMPLE_INSTANCE_URL}))
    assert "misskey.instance_url" in str(exc.value)


def test_validate_config_normalizes_instance_domain_or_url():
    cases = [
        ("misskey.test", "https://misskey.test"),
        ("misskey.test/", "https://misskey.test"),
        ("http://localhost:3000/", "http://localhost:3000"),
        ("https://misskey.test/misskey/", "https://misskey.test/misskey"),
    ]
    for raw, expected in cases:
        config = cfg(misskey={"instance_url": raw, "token": "t"})
        bot.validate_config(config)
        assert config["misskey"]["instance_url"] == expected

    for bad in ("ftp://not-http.test", "https://", "not a url", "https://x/?q=1"):
        with pytest.raises(bot.ConfigError):
            bot.validate_config(cfg(misskey={"instance_url": bad, "token": "t"}))


def test_validate_config_rejects_bad_posting_settings():
    with pytest.raises(bot.ConfigError) as exc:
        bot.validate_config(cfg(posting={"visibility": "secret"}))
    assert "visibility" in str(exc.value)

    with pytest.raises(bot.ConfigError) as exc:
        bot.validate_config(cfg(posting={"caption_template": "Hi {unknown}"}))
    assert "unknown placeholder" in str(exc.value)

    with pytest.raises(bot.ConfigError) as exc:
        bot.validate_config(cfg(posting={"max_hashtags": -1}))
    assert "max_hashtags" in str(exc.value)

    with pytest.raises(bot.ConfigError) as exc:
        bot.validate_config(cfg(posting={"prioritize_character_hashtags": "yes"}))
    assert "prioritize_character_hashtags" in str(exc.value)

    with pytest.raises(bot.ConfigError) as exc:
        bot.validate_config(cfg(posting={"spoiler": "yes"}))
    assert "posting.spoiler" in str(exc.value)

    with pytest.raises(bot.ConfigError) as exc:
        bot.validate_config(cfg(posting={"spoiler_ratings": ["safe"]}))
    assert "unknown rating" in str(exc.value)

    with pytest.raises(bot.ConfigError) as exc:
        bot.validate_config(cfg(posting={"content_warning": {"safe": "x"}}))
    assert "replaced by posting.spoiler" in str(exc.value)


def test_check_command_prints_summary_without_posting(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    token = "test-check-token-unique-456"
    data = settings_data(misskey={"token": token})
    settings_file = tmp_path / "settings.yml"
    settings_file.write_text(yaml.safe_dump(data))
    state_file = tmp_path / "state" / "state.json"
    monkeypatch.setattr(bot, "SETTINGS_PATH", settings_file)
    monkeypatch.setattr(bot, "STATE_PATH", state_file)
    monkeypatch.setattr(bot.sys, "argv", ["bot.py", "--check"])

    def fail_cycle(*args, **kwargs):
        raise AssertionError("run_cycle must not be called in --check mode")

    monkeypatch.setattr(bot, "run_cycle", fail_cycle)
    assert bot.main() == 0
    assert not state_file.exists()
    assert "Settings OK" in caplog.text
    assert token not in caplog.text


def test_tracked_settings_has_expected_sections_and_blanks():
    settings_path = Path(__file__).resolve().parents[1] / "settings.yml"
    settings = yaml.safe_load(settings_path.read_text())
    assert set(settings) >= {"misskey", "booru", "posting", "schedule"}
    assert settings["misskey"]["instance_url"] == ""
    assert settings["misskey"]["token"] == ""
    assert settings["booru"]["gelbooru"]["api_key"] == ""
    assert settings["booru"]["gelbooru"]["user_id"] == ""
    assert settings["booru"]["danbooru"]["username"] == ""
    assert settings["booru"]["danbooru"]["api_key"] == ""
    assert settings["booru"]["searches"][0]["tags"] == []
    assert settings["posting"]["max_hashtags"] == 10
    assert settings["posting"]["prioritize_character_hashtags"] is False
    assert settings["media"]["max_dimension"] == 1920
    assert settings["media"]["max_file_mb"] == 8
    assert settings["media"]["jpeg_quality"] == 85
    assert settings["media"]["max_download_mb"] == 200
    with pytest.raises(bot.ConfigError) as exc:
        bot.load_config(settings_path)
    assert "misskey.token" in str(exc.value)


def test_settings_safety_checker_allows_blank_file():
    repo = Path(__file__).resolve().parents[1]
    script = repo / "scripts" / "check_settings_safe.py"
    result = subprocess.run(
        [sys.executable, str(script), str(repo / "settings.yml")],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_settings_safety_checker_rejects_real_credentials(tmp_path):
    repo = Path(__file__).resolve().parents[1]
    script = repo / "scripts" / "check_settings_safe.py"
    data = yaml.safe_load((repo / "settings.yml").read_text())
    data["misskey"]["instance_url"] = "https://private.example"
    data["misskey"]["token"] = "real-secret-token"
    data["booru"]["gelbooru"]["api_key"] = "real-api-key"
    settings_path = tmp_path / "settings.yml"
    settings_path.write_text(yaml.safe_dump(data))
    result = subprocess.run(
        [sys.executable, str(script), str(settings_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 1
    assert "misskey.instance_url" in result.stderr
    assert "misskey.token" in result.stderr
    assert "booru.gelbooru.api_key" in result.stderr


def test_settings_safety_checker_allows_placeholders(tmp_path):
    repo = Path(__file__).resolve().parents[1]
    script = repo / "scripts" / "check_settings_safe.py"
    data = yaml.safe_load((repo / "settings.yml").read_text())
    data["misskey"]["instance_url"] = "https://misskey.example.com"
    data["misskey"]["token"] = "YOUR_TOKEN_HERE"
    settings_path = tmp_path / "settings.yml"
    settings_path.write_text(yaml.safe_dump(data))
    result = subprocess.run(
        [sys.executable, str(script), str(settings_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_redacting_formatter_scrubs_secret():
    secret = "super-secret-token-123"
    bot.register_secret(secret)
    record = logging.LogRecord(
        "bot",
        logging.ERROR,
        __file__,
        1,
        "request failed: %s",
        (f"https://x?api_key={secret}",),
        None,
    )
    output = bot.RedactingFormatter("%(message)s").format(record)
    assert secret not in output
    assert "[REDACTED]" in output


def test_misskey_error_payload_raises_api_error(monkeypatch):
    monkeypatch.setattr(
        bot.requests,
        "post",
        lambda *a, **k: FakeResponse(
            status=400,
            json_data={"error": {"code": "NO_SUCH_FILE", "message": "No such file"}},
        ),
    )
    with pytest.raises(bot.MisskeyAPIError) as exc:
        bot.post_to_misskey("f", "t", "https://example.test", "tok")
    assert exc.value.status_code == 400
    assert exc.value.code == "NO_SUCH_FILE"
    assert "No such file" in str(exc.value)


def test_misskey_post_requires_created_note(monkeypatch):
    monkeypatch.setattr(
        bot.requests,
        "post",
        lambda *a, **k: FakeResponse(json_data={"createdNote": {}}),
    )
    with pytest.raises(bot.MisskeyAPIError):
        bot.post_to_misskey("f", "t", "https://example.test", "tok")


def test_state_roundtrip_atomic(tmp_path, monkeypatch):
    state = tmp_path / "state" / "state.json"
    monkeypatch.setattr(bot, "STATE_PATH", state)
    bot.save_state(
        {"gelbooru:3", "gelbooru:1", "gelbooru:2"},
        {"gelbooru:1": "abc"},
    )
    assert state.exists()
    assert not (state.parent / "state.json.tmp").exists()
    posted, files, last_posted, hashes, ratings, organized, folders = bot.load_state()
    assert posted == {"gelbooru:1", "gelbooru:2", "gelbooru:3"}
    assert files == {"gelbooru:1": "abc"}
    assert last_posted == {}
    assert hashes == {}
    assert ratings == {}
    assert organized == set()
    assert folders == {}


def test_load_state_migrates_legacy_integer_ids(tmp_path, monkeypatch):
    state = tmp_path / "state.json"
    state.write_text(
        json.dumps(
            {
                "posted_ids": [1, "2", None, "danbooru:42"],
                "file_ids": {1: "f", "danbooru:42": "g"},
            }
        )
    )
    monkeypatch.setattr(bot, "STATE_PATH", state)
    assert bot.load_state() == (
        {"gelbooru:1", "gelbooru:2", "danbooru:42"},
        {"gelbooru:1": "f", "danbooru:42": "g"},
        {},
        {},
        {},
        set(),
        {},
    )


def test_load_state_corrupt_starts_fresh(tmp_path, monkeypatch):
    state = tmp_path / "state.json"
    state.write_text("{not json")
    monkeypatch.setattr(bot, "STATE_PATH", state)
    assert bot.load_state() == (set(), {}, {}, {}, {}, set(), {})
    assert (tmp_path / "state.json.corrupt").exists()


def test_stale_drive_file_reupload(monkeypatch):
    uploaded = {"n": 0}

    def fake_upload(*a, **k):
        uploaded["n"] += 1
        return "newfile"

    def fake_post(file_id, *a, **k):
        if file_id == "stale":
            raise bot.MisskeyAPIError("bad", status_code=400)
        return {"createdNote": {"id": "note1"}}

    monkeypatch.setattr(bot, "upload_to_misskey", fake_upload)
    monkeypatch.setattr(bot, "post_to_misskey", fake_post)
    monkeypatch.setattr(
        bot, "download_image", lambda url, **k: ("/tmp/fake.jpg", "fake.jpg")
    )
    monkeypatch.setattr(bot, "_sha256_file", lambda path: "testhash")
    monkeypatch.setattr(bot.Path, "exists", lambda self: False)

    note_id, file_id = bot.post_image(
        cfg(), {"id": 1, "file_url": "u", "rating": "general"}, stored_file_id="stale"
    )
    assert (note_id, file_id) == ("note1", "newfile")
    assert uploaded["n"] == 1


def test_invalid_post_entries_are_skipped(monkeypatch):
    payload = {
        "@attributes": {"count": 2},
        "post": [
            {"id": 1, "rating": "general"},
            {"id": 2, "file_url": "b", "rating": "general"},
        ],
    }
    monkeypatch.setattr(
        bot.requests, "get", lambda *a, **k: FakeResponse(json_data=payload)
    )
    monkeypatch.setattr(
        bot, "download_image", lambda url, **k: ("/tmp/fake.jpg", "fake.jpg")
    )
    monkeypatch.setattr(bot, "_sha256_file", lambda path: "testhash")
    monkeypatch.setattr(bot, "upload_to_misskey", lambda *a, **k: "fid")
    monkeypatch.setattr(
        bot, "post_to_misskey", lambda *a, **k: {"createdNote": {"id": "n"}}
    )
    monkeypatch.setattr(bot.Path, "exists", lambda self: False)
    monkeypatch.setattr(bot, "save_state", lambda *a, **k: None)
    posted_ids, file_ids = set(), {}
    posted = bot.run_cycle(cfg(), posted_ids, file_ids)
    assert posted is True
    assert posted_ids == {"gelbooru:2"}


def test_download_rejects_non_media_content_type(monkeypatch):
    monkeypatch.setattr(
        bot.requests,
        "get",
        lambda *a, **k: FakeResponse(
            status=200,
            body=b"<html>error</html>",
            headers={"Content-Type": "text/html; charset=utf-8"},
        ),
    )
    with pytest.raises(bot.MediaError):
        bot.download_image("https://example.test/file.jpg")


def test_download_rejects_oversized_body_at_safety_ceiling(monkeypatch):
    monkeypatch.setattr(
        bot.requests,
        "get",
        lambda *a, **k: FakeResponse(
            status=200,
            body=b"x" * 100,
            headers={"Content-Type": "image/jpeg"},
        ),
    )
    with pytest.raises(bot.MediaTooLargeError):
        bot.download_image(
            "https://example.test/file.jpg",
            media_cfg={"max_download_mb": 50 / (1024 * 1024)},
        )


def test_download_image_compresses_and_updates_filename(monkeypatch):
    pytest.importorskip("PIL")
    import io

    from PIL import Image

    buffer = io.BytesIO()
    Image.new("RGB", (40, 20), "red").save(buffer, "PNG")
    monkeypatch.setattr(
        bot.requests,
        "get",
        lambda *a, **k: FakeResponse(
            status=200,
            body=buffer.getvalue(),
            headers={"Content-Type": "image/png"},
        ),
    )
    path, name = bot.download_image(
        "https://example.test/pic.png",
        media_cfg={
            "max_dimension": 10,
            "max_file_mb": 1,
            "jpeg_quality": 85,
            "max_download_mb": 200,
        },
    )
    try:
        assert name == "pic.jpg"
        assert path.endswith(".jpg")
        with Image.open(path) as img:
            assert img.format == "JPEG"
            assert max(img.size) <= 10
    finally:
        Path(path).unlink(missing_ok=True)


def test_post_image_passes_media_settings_to_download(monkeypatch):
    seen = {}

    def fake_download(url, **kwargs):
        seen["media_cfg"] = kwargs["media_cfg"]
        return "/tmp/fake.jpg", "fake.jpg"

    monkeypatch.setattr(bot, "download_image", fake_download)
    monkeypatch.setattr(bot, "upload_to_misskey", lambda *a, **k: "fid")
    monkeypatch.setattr(
        bot, "post_to_misskey", lambda *a, **k: {"createdNote": {"id": "nid"}}
    )
    monkeypatch.setattr(bot, "_sha256_file", lambda path: "testhash")
    monkeypatch.setattr(bot.Path, "exists", lambda self: False)
    config = cfg(media={"max_file_mb": 3, "max_download_mb": 50})
    note_id, file_id = bot.post_image(
        config,
        {"id": "1", "file_url": "https://example.test/a.jpg", "rating": "general"},
    )
    assert (note_id, file_id) == ("nid", "fid")
    assert seen["media_cfg"] == config["media"]


def test_caption_sanitizes_source_and_tags():
    post = {
        "source": "https://example.test/art\nInjected\tline\x00",
        "tags": "solo valid_tag ubel_(series) bad:tag\nx",
    }
    caption = bot.build_caption(post)
    assert "Sauce: https://example.test/art Injected line" in caption
    assert "#valid_tag" in caption
    assert "#ubel_(series)" not in caption
    assert "#bad:tag" not in caption
    assert caption.count("\n") == 1


def test_process_image_leaves_small_image_untouched(tmp_path):
    pytest.importorskip("PIL")
    from PIL import Image

    original = tmp_path / "small.png"
    Image.new("RGB", (10, 10), "red").save(original)
    path, suffix, changed = bot._process_image(
        original,
        {"max_dimension": 20, "max_file_mb": 1, "jpeg_quality": 85},
    )
    assert (path, suffix, changed) == (original, None, False)


def test_process_image_resizes_and_compresses_static(tmp_path):
    pytest.importorskip("PIL")
    from PIL import Image

    original = tmp_path / "large.png"
    Image.new("RGB", (400, 200), "red").save(original)
    path, suffix, changed = bot._process_image(
        original,
        {"max_dimension": 100, "max_file_mb": 0.05, "jpeg_quality": 85},
    )
    assert changed is True
    assert suffix == ".jpg"
    assert path != original
    assert path.stat().st_size <= int(0.05 * 1024 * 1024)
    with Image.open(path) as img:
        assert img.format == "JPEG"
        assert max(img.size) <= 100


def test_process_image_iteratively_shrinks_to_target(tmp_path):
    pytest.importorskip("PIL")
    from PIL import Image

    original = tmp_path / "noise.png"
    data = random.Random(123).randbytes(150 * 150 * 3)
    Image.frombytes("RGB", (150, 150), data).save(original)
    target_bytes = 4 * 1024
    path, suffix, changed = bot._process_image(
        original,
        {
            "max_dimension": 200,
            "max_file_mb": target_bytes / (1024 * 1024),
            "jpeg_quality": 90,
        },
    )
    assert changed is True
    assert suffix == ".jpg"
    assert path.stat().st_size <= target_bytes
    with Image.open(path) as img:
        assert max(img.size) <= 150


def test_process_image_preserves_transparency(tmp_path):
    pytest.importorskip("PIL")
    from PIL import Image

    original = tmp_path / "alpha.png"
    img = Image.new("RGBA", (40, 40), (255, 0, 0, 0))
    img.putpixel((0, 0), (0, 255, 0, 128))
    img.save(original)
    path, suffix, changed = bot._process_image(
        original,
        {"max_dimension": 10, "max_file_mb": 1, "jpeg_quality": 85},
    )
    assert changed is True
    assert suffix in (".webp", ".png")
    with Image.open(path) as result:
        assert "A" in result.getbands()
        alpha = result.convert("RGBA").getchannel("A")
        low, high = alpha.getextrema()
        assert low == 0
        assert high > 0


def test_process_image_preserves_animation(tmp_path):
    pytest.importorskip("PIL")
    from PIL import Image, features

    if not features.check("webp"):
        pytest.skip("Pillow built without WebP animation support")
    original = tmp_path / "anim.gif"
    frames = [Image.new("RGB", (40, 40), "red"), Image.new("RGB", (40, 40), "blue")]
    frames[0].save(
        original,
        save_all=True,
        append_images=frames[1:],
        duration=[50, 80],
        loop=0,
    )
    path, suffix, changed = bot._process_image(
        original,
        {"max_dimension": 10, "max_file_mb": 1, "jpeg_quality": 85},
    )
    assert changed is True
    assert suffix == ".webp"
    with Image.open(path) as img:
        assert getattr(img, "is_animated", False) is True
        assert img.n_frames == 2
        assert max(img.size) <= 10


def test_build_caption_uses_template_and_drops_empty_lines():
    post = {
        "id": "5",
        "rating": "explicit",
        "source": "",
        "tags": "solo valid_tag extra_tag",
    }
    posting = {
        "caption_template": "Title {id}\nSauce: {source}\n{hashtags}\nTags: {tags}",
        "alt_text_template": "{tags} [{rating}]",
        "max_hashtags": 1,
        "exclude_hashtags": ["solo"],
    }
    assert bot.build_caption(post, posting) == (
        "Title 5\n#valid_tag\nTags: valid_tag, extra_tag"
    )
    assert bot.build_alt_text(post, posting) == "valid_tag, extra_tag [explicit]"


def test_post_image_uses_posting_controls(monkeypatch):
    seen = {}

    def fake_upload(
        file_path, original_name, is_sensitive, instance_url, token, comment=""
    ):
        seen["sensitive"] = is_sensitive
        seen["comment"] = comment
        return "fid"

    def fake_post(file_id, text, instance_url, token, **kwargs):
        seen["text"] = text
        seen.update(kwargs)
        return {"createdNote": {"id": "nid"}}

    monkeypatch.setattr(
        bot, "download_image", lambda url, **k: ("/tmp/fake.jpg", "fake.jpg")
    )
    monkeypatch.setattr(bot, "_sha256_file", lambda path: "testhash")
    monkeypatch.setattr(bot, "upload_to_misskey", fake_upload)
    monkeypatch.setattr(bot, "post_to_misskey", fake_post)
    monkeypatch.setattr(bot.Path, "exists", lambda self: False)
    config = cfg(
        posting={
            "visibility": "home",
            "spoiler": True,
            "spoiler_ratings": ["explicit"],
            "alt_text_template": "alt: {tags}",
        }
    )
    post = {
        "id": "1",
        "file_url": "https://example.test/a.jpg",
        "rating": "explicit",
        "source": "https://src.test/1",
        "tags": "solo tag_one",
    }
    assert bot.post_image(config, post) == ("nid", "fid")
    assert seen["sensitive"] is True
    assert seen["comment"] == "alt: tag_one"
    assert seen["visibility"] == "home"
    assert seen["spoiler"] == "NSFW"
    assert "#tag_one" in seen["text"]


def test_spoiler_is_off_by_default_and_respects_rating_list():
    explicit_post = {"id": "1", "rating": "explicit"}
    general_post = {"id": "2", "rating": "general"}
    assert bot.build_spoiler("explicit", cfg()["posting"]) == ""
    posting = cfg()["posting"]
    posting["spoiler"] = True
    posting["spoiler_ratings"] = ["questionable"]
    assert bot.build_spoiler("questionable", posting) == "NSFW"
    assert bot.build_spoiler("explicit", posting) == ""
    assert bot.build_spoiler("general", posting) == ""
    assert bot.build_spoiler(explicit_post["rating"], posting) == ""
    assert bot.build_spoiler(general_post["rating"], posting) == ""


def test_misskey_note_retries_transient_500(monkeypatch):
    responses = [
        FakeResponse(status=500, body=b"oops", headers={"Content-Type": "text/plain"}),
        FakeResponse(json_data={"createdNote": {"id": "n1"}}),
    ]
    calls = []

    def fake_post(*args, **kwargs):
        calls.append(kwargs)
        return responses.pop(0)

    monkeypatch.setattr(bot.requests, "post", fake_post)
    slept = []
    monkeypatch.setattr(bot.time, "sleep", slept.append)
    result = bot.post_to_misskey("f", "t", "https://example.test", "tok")
    assert result["createdNote"]["id"] == "n1"
    assert len(calls) == 2
    assert len(slept) == 1


def test_dry_run_does_not_post_or_save(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    settings_file = tmp_path / "settings.yml"
    settings_file.write_text(yaml.safe_dump(settings_data()))
    monkeypatch.setattr(bot, "SETTINGS_PATH", settings_file)
    monkeypatch.setattr(bot, "STATE_PATH", tmp_path / "state" / "state.json")
    monkeypatch.setattr(
        bot,
        "fetch_posts",
        lambda config: [
            {
                "id": "9",
                "file_url": "https://example.test/a.jpg",
                "rating": "explicit",
                "source": "https://src.test/9",
                "tags": "solo tag_one",
            }
        ],
    )

    def fail(*args, **kwargs):
        raise AssertionError("dry run must not download, upload, post, or save")

    for name in (
        "download_image",
        "upload_to_misskey",
        "post_to_misskey",
        "save_state",
    ):
        monkeypatch.setattr(bot, name, fail)
    monkeypatch.setattr(bot.sys, "argv", ["bot.py", "--dry-run"])
    assert bot.main() == 0
    assert "Dry run: gelbooru post #9" in caplog.text
    assert "#tag_one" in caplog.text


def test_healthcheck_uses_heartbeat_deadline(tmp_path, monkeypatch):
    monkeypatch.setattr(bot, "STATE_PATH", tmp_path / "state" / "state.json")
    monkeypatch.setattr(bot.time, "time", lambda: 1000.0)
    assert bot.run_healthcheck() == 1
    bot.write_heartbeat(60, status="ok")
    assert bot.run_healthcheck() == 0
    monkeypatch.setattr(
        bot.time,
        "time",
        lambda: 1000.0 + 60 + bot.HEALTHCHECK_GRACE_SECONDS + 1,
    )
    assert bot.run_healthcheck() == 1


def test_reload_config_success_and_failure(tmp_path, monkeypatch):
    settings_file = tmp_path / "settings.yml"
    monkeypatch.setattr(bot, "SETTINGS_PATH", settings_file)
    old = cfg()

    same, interval, reloaded = bot._reload_config(old, 3600)
    assert (same, interval, reloaded) == (old, 3600, False)

    data = settings_data()
    data["schedule"]["interval_hours"] = 2
    settings_file.write_text(yaml.safe_dump(data))
    updated, interval, reloaded = bot._reload_config(old, 3600)
    assert reloaded is True
    assert updated["schedule"]["interval_hours"] == 2
    assert interval == 7200


def test_reload_signal_wakes_wait():
    bot._RELOAD_EVENT.clear()
    bot._handle_reload_signal(None, None)
    assert bot._wait_for_reload(60, bot._config_stamp()) is True


def test_version_flag(monkeypatch, capsys):
    monkeypatch.setattr(bot.sys, "argv", ["bot.py", "--version"])
    assert bot.main() == 0
    assert "MoeKey 0.1.0" in capsys.readouterr().out


def test_provider_check_script_reports_config_errors():
    repo = Path(__file__).resolve().parents[1]
    script = repo / "scripts" / "check_providers.py"
    result = subprocess.run(
        [sys.executable, str(script), str(repo / "settings.yml")],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 1
    assert "misskey.token" in result.stderr


def test_caption_and_alt_text_are_truncated():
    post = {
        "id": "1",
        "rating": "general",
        "source": "",
        "tags": "alpha beta gamma delta",
    }
    posting = {
        "caption_template": "{tags}",
        "alt_text_template": "{tags}",
        "max_caption_chars": 10,
        "max_alt_text_chars": 8,
        "exclude_hashtags": [],
    }
    caption = bot.build_caption(post, posting)
    alt_text = bot.build_alt_text(post, posting)
    assert len(caption) <= 10
    assert caption.endswith("…")
    assert len(alt_text) <= 8
    assert alt_text.endswith("…")


def test_validate_config_rejects_bad_posting_and_state_limits():
    with pytest.raises(bot.ConfigError) as exc:
        bot.validate_config(cfg(posting={"max_caption_chars": 0}))
    assert "max_caption_chars" in str(exc.value)

    with pytest.raises(bot.ConfigError) as exc:
        bot.validate_config(cfg(posting={"max_alt_text_chars": -5}))
    assert "max_alt_text_chars" in str(exc.value)

    with pytest.raises(bot.ConfigError) as exc:
        bot.validate_config(cfg(state={"max_file_ids": -1}))
    assert "max_file_ids" in str(exc.value)


def test_delete_drive_file_accepts_no_content(monkeypatch):
    calls = []

    def fake_post(url, json=None, **kwargs):
        calls.append((url, json))
        return FakeResponse(status=204, body=b"", headers={})

    monkeypatch.setattr(bot.requests, "post", fake_post)
    bot.delete_drive_file("fid", "https://example.test", "tok")
    assert calls == [
        (
            "https://example.test/api/drive/files/delete",
            {"i": "tok", "fileId": "fid"},
        )
    ]


def test_post_image_cleans_up_new_upload_on_note_failure(monkeypatch):
    deleted = []
    monkeypatch.setattr(
        bot, "download_image", lambda url, **k: ("/tmp/fake.jpg", "fake.jpg")
    )
    monkeypatch.setattr(bot, "_sha256_file", lambda path: "testhash")
    monkeypatch.setattr(bot, "upload_to_misskey", lambda *a, **k: "newfid")
    monkeypatch.setattr(
        bot,
        "post_to_misskey",
        lambda *a, **k: (_ for _ in ()).throw(
            bot.MisskeyAPIError("note failed", status_code=500)
        ),
    )
    monkeypatch.setattr(
        bot, "delete_drive_file", lambda file_id, *a: deleted.append(file_id)
    )
    monkeypatch.setattr(bot.Path, "exists", lambda self: False)
    with pytest.raises(bot.MisskeyAPIError):
        bot.post_image(
            cfg(),
            {"id": "1", "file_url": "https://example.test/a.jpg", "rating": "general"},
        )
    assert deleted == ["newfid"]


def test_post_image_does_not_delete_reused_file_on_note_failure(monkeypatch):
    deleted = []
    monkeypatch.setattr(
        bot,
        "post_to_misskey",
        lambda *a, **k: (_ for _ in ()).throw(
            bot.MisskeyAPIError("note failed", status_code=500)
        ),
    )
    monkeypatch.setattr(
        bot, "delete_drive_file", lambda file_id, *a: deleted.append(file_id)
    )
    with pytest.raises(bot.MisskeyAPIError):
        bot.post_image(
            cfg(),
            {"id": "1", "file_url": "https://example.test/a.jpg", "rating": "general"},
            stored_file_id="reusedfid",
        )
    assert deleted == []


def test_run_cycle_skips_media_failure_and_posts_next(monkeypatch):
    posts = [
        {"provider": "gelbooru", "id": "1", "file_url": "a", "rating": "general"},
        {"provider": "gelbooru", "id": "2", "file_url": "b", "rating": "general"},
    ]
    calls = []

    def fake_post(cfg, post, stored_file_id=None, seen_hashes=None):
        calls.append(post["id"])
        if post["id"] == "1":
            raise bot.MediaError("bad image")
        return "note", "fid2"

    monkeypatch.setattr(bot, "fetch_posts", lambda cfg, **kwargs: posts)
    monkeypatch.setattr(bot, "post_image", fake_post)
    monkeypatch.setattr(bot, "save_state", lambda *a, **k: None)
    posted_ids, file_ids = set(), {}
    assert bot.run_cycle(cfg(), posted_ids, file_ids) is True
    assert calls == ["1", "2"]
    assert posted_ids == {"gelbooru:2"}
    assert file_ids["gelbooru:2"] == "fid2"


def test_run_cycle_aborts_on_misskey_auth_error(monkeypatch):
    posts = [
        {"provider": "gelbooru", "id": "1", "file_url": "a", "rating": "general"},
        {"provider": "gelbooru", "id": "2", "file_url": "b", "rating": "general"},
    ]
    calls = []

    def fake_post(cfg, post, stored_file_id=None, seen_hashes=None):
        calls.append(post["id"])
        raise bot.MisskeyAPIError("unauthorized", status_code=401)

    monkeypatch.setattr(bot, "fetch_posts", lambda cfg, **kwargs: posts)
    monkeypatch.setattr(bot, "post_image", fake_post)
    with pytest.raises(bot.MisskeyAPIError):
        bot.run_cycle(cfg(), set(), {})
    assert calls == ["1"]


def test_save_state_prunes_old_file_ids(tmp_path, monkeypatch):
    monkeypatch.setattr(bot, "STATE_PATH", tmp_path / "state.json")
    bot.save_state(
        {"gelbooru:1", "gelbooru:2"},
        {
            "gelbooru:1": "a",
            "gelbooru:2": "b",
            "gelbooru:3": "c",
        },
        max_file_ids=2,
    )
    posted, files, last_posted, hashes, ratings, organized, folders = bot.load_state()
    assert posted == {"gelbooru:1", "gelbooru:2"}
    assert files == {"gelbooru:2": "b", "gelbooru:3": "c"}
    assert last_posted == {}
    assert hashes == {}
    assert ratings == {}
    assert organized == set()
    assert folders == {}


def test_choose_search_respects_min_interval_cooldown(monkeypatch):
    searches = [
        {"name": "a", "weight": 1, "min_interval_hours": 1},
        {"name": "b", "weight": 2, "min_interval_hours": 0},
    ]
    config = {"booru": {"searches": searches}}
    captured = {}

    def fake_choices(population, weights, k):
        captured["names"] = [search["name"] for search in population]
        captured["weights"] = weights
        return [population[0]]

    monkeypatch.setattr(bot.random, "choices", fake_choices)
    now = 10000.0
    result = bot.choose_search(config, {"a": now - 1800}, now)
    assert result["name"] == "b"
    assert captured["names"] == ["b"]
    assert captured["weights"] == [2.0]

    result = bot.choose_search(config, {"a": now - 7200}, now)
    assert result["name"] == "a"
    assert captured["names"] == ["a", "b"]

    cooling = {
        "booru": {
            "searches": [
                {"name": "x", "weight": 1, "min_interval_hours": 2},
            ]
        }
    }
    assert bot.choose_search(cooling, {"x": now - 60}, now) is None


def test_state_persists_cooldowns_and_hashes(tmp_path, monkeypatch):
    monkeypatch.setattr(bot, "STATE_PATH", tmp_path / "state.json")
    bot.save_state(
        {"gelbooru:1"},
        {"gelbooru:1": "f"},
        search_last_posted={"default": 1234.5},
        seen_hashes={"abc123": "gelbooru:1"},
    )
    assert bot.load_state() == (
        {"gelbooru:1"},
        {"gelbooru:1": "f"},
        {"default": 1234.5},
        {"abc123": "gelbooru:1"},
        {},
        set(),
        {},
    )


def test_post_image_deduplicates_hash_and_records_on_success(tmp_path, monkeypatch):
    digest = hashlib.sha256(b"same-bytes").hexdigest()
    uploaded = []

    def fake_download(url, **kwargs):
        path = tmp_path / "generated.bin"
        path.write_bytes(b"same-bytes")
        return str(path), "image.jpg"

    def fake_upload(*args, **kwargs):
        uploaded.append(args[0])
        return "fid"

    monkeypatch.setattr(bot, "download_image", fake_download)
    monkeypatch.setattr(bot, "upload_to_misskey", fake_upload)
    monkeypatch.setattr(
        bot,
        "post_to_misskey",
        lambda *a, **k: {"createdNote": {"id": "note1"}},
    )
    post = {"id": "1", "file_url": "https://example.test/a.jpg", "rating": "general"}

    with pytest.raises(bot.DuplicateMediaError):
        bot.post_image(cfg(), post, seen_hashes={digest: "gelbooru:99"})
    assert uploaded == []

    seen_hashes = {}
    assert bot.post_image(cfg(), post, seen_hashes=seen_hashes) == ("note1", "fid")
    assert seen_hashes == {digest: "gelbooru:1"}
    assert uploaded == [str(tmp_path / "generated.bin")]


def test_download_image_uses_provider_headers_and_timeout(monkeypatch):
    calls = []

    def fake_get(url, headers=None, timeout=None, stream=None):
        calls.append({"headers": headers, "timeout": timeout, "stream": stream})
        return FakeResponse(
            status=200,
            body=b"video-bytes",
            headers={"Content-Type": "video/mp4"},
        )

    monkeypatch.setattr(bot.requests, "get", fake_get)
    monkeypatch.setattr(
        posting, "_process_video", lambda path, cfg: (path, None, False)
    )
    media_cfg = {
        "max_download_mb": 200,
        "download_timeout_seconds": 12,
        "user_agent": "TestAgent/1.0",
        "providers": {"danbooru": {"referer": "https://custom.test/"}},
    }
    path, name = bot.download_image(
        "https://example.test/file.mp4",
        media_cfg=media_cfg,
        provider="danbooru",
    )
    try:
        assert name == "file.mp4"
        assert path.endswith(".mp4")
    finally:
        Path(path).unlink(missing_ok=True)
    assert calls[0]["timeout"] == 12.0
    assert calls[0]["stream"] is True
    assert calls[0]["headers"] == {
        "User-Agent": "TestAgent/1.0",
        "Referer": "https://custom.test/",
    }


def test_download_image_omits_default_danbooru_referer(monkeypatch):
    calls = []

    def fake_get(url, headers=None, timeout=None, stream=None):
        calls.append({"headers": headers, "timeout": timeout, "stream": stream})
        return FakeResponse(
            status=200,
            body=b"video-bytes",
            headers={"Content-Type": "video/mp4"},
        )

    monkeypatch.setattr(bot.requests, "get", fake_get)
    monkeypatch.setattr(
        posting, "_process_video", lambda path, cfg: (path, None, False)
    )
    media_cfg = {
        "max_download_mb": 200,
        "download_timeout_seconds": 12,
        "user_agent": "TestAgent/1.0",
        "providers": {
            "danbooru": {"referer": "", "user_agent": "MoeKey/1.0"},
        },
    }
    path, name = bot.download_image(
        "https://example.test/file.mp4",
        media_cfg=media_cfg,
        provider="danbooru",
    )
    try:
        assert name == "file.mp4"
        assert path.endswith(".mp4")
    finally:
        Path(path).unlink(missing_ok=True)
    assert calls[0]["headers"] == {"User-Agent": "MoeKey/1.0"}


def test_process_video_compresses_with_ffmpeg(tmp_path, monkeypatch):
    source = tmp_path / "clip.webm"
    source.write_bytes(b"input-video" * 100)
    target_bytes = 1000
    calls = []

    def fake_run(command, **kwargs):
        calls.append(command)
        if command[0] == "/usr/bin/ffprobe":
            payload = {
                "streams": [
                    {
                        "codec_type": "video",
                        "width": 1280,
                        "height": 720,
                        "avg_frame_rate": "60/1",
                    },
                    {"codec_type": "audio"},
                ],
                "format": {"duration": "2.0"},
            }
            return subprocess.CompletedProcess(
                command, 0, stdout=json.dumps(payload), stderr=""
            )
        if "-pass" in command and command[command.index("-pass") + 1] == "2":
            Path(command[-1]).write_bytes(b"x" * 500)
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr(
        posting.shutil,
        "which",
        lambda name: f"/usr/bin/{name}" if name in ("ffmpeg", "ffprobe") else None,
    )
    monkeypatch.setattr(posting.subprocess, "run", fake_run)
    out_path, suffix, changed = posting._process_video(
        source,
        {
            "max_dimension": 320,
            "max_file_mb": target_bytes / (1024 * 1024),
        },
    )
    try:
        assert changed is True
        assert suffix == ".mp4"
        assert out_path.exists()
        assert out_path.stat().st_size == 500
    finally:
        out_path.unlink(missing_ok=True)
    assert len(calls) == 3
    pass1, pass2 = calls[1], calls[2]
    assert pass1[pass1.index("-pass") + 1] == "1"
    assert pass2[pass2.index("-pass") + 1] == "2"
    assert pass2[pass2.index("-c:a") + 1] == "aac"
    video_filter = pass2[pass2.index("-vf") + 1]
    assert "fps=30" in video_filter
    assert "min(iw,320)" in video_filter


def test_process_video_long_1080p60_preserves_480p_floor(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.WARNING)
    source = tmp_path / "long.mp4"
    with open(source, "wb") as f:
        f.truncate(9 * 1024 * 1024)
    target_bytes = 8 * 1024 * 1024
    calls = []

    def fake_run(command, **kwargs):
        calls.append(command)
        if command[0] == "/usr/bin/ffprobe":
            payload = {
                "streams": [
                    {
                        "codec_type": "video",
                        "width": 1402,
                        "height": 1080,
                        "avg_frame_rate": "60/1",
                    },
                    {"codec_type": "audio"},
                ],
                "format": {"duration": "375.916667"},
            }
            return subprocess.CompletedProcess(
                command, 0, stdout=json.dumps(payload), stderr=""
            )
        if "-pass" in command and command[command.index("-pass") + 1] == "2":
            with open(command[-1], "wb") as f:
                f.truncate(9 * 1024 * 1024)
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr(
        posting.shutil,
        "which",
        lambda name: f"/usr/bin/{name}" if name in ("ffmpeg", "ffprobe") else None,
    )
    monkeypatch.setattr(posting.subprocess, "run", fake_run)
    out_path, suffix, changed = posting._process_video(
        source,
        {
            "max_dimension": 1920,
            "max_file_mb": target_bytes / (1024 * 1024),
        },
    )
    try:
        assert changed is True
        assert suffix == ".mp4"
        assert out_path.stat().st_size > target_bytes
    finally:
        out_path.unlink(missing_ok=True)
    assert len(calls) == 3
    pass2 = calls[2]
    video_filter = pass2[pass2.index("-vf") + 1]
    assert "fps=30" in video_filter
    scale_value = int(video_filter.split("min(iw,")[1].split(")")[0])
    assert 600 <= scale_value <= 700
    bitrate = pass2[pass2.index("-b:v") + 1]
    assert bitrate.endswith("k")
    assert 400 <= int(bitrate[:-1]) <= 600
    assert pass2[pass2.index("-b:a") + 1] == "64k"
    assert "preserving 480p quality floor" in caplog.text


def test_process_video_downscales_within_budget(tmp_path, monkeypatch):
    source = tmp_path / "normal.mp4"
    with open(source, "wb") as f:
        f.truncate(9 * 1024 * 1024)
    target_bytes = 8 * 1024 * 1024
    calls = []

    def fake_run(command, **kwargs):
        calls.append(command)
        if command[0] == "/usr/bin/ffprobe":
            payload = {
                "streams": [
                    {
                        "codec_type": "video",
                        "width": 1920,
                        "height": 1080,
                        "avg_frame_rate": "30/1",
                    }
                ],
                "format": {"duration": "30.0"},
            }
            return subprocess.CompletedProcess(
                command, 0, stdout=json.dumps(payload), stderr=""
            )
        if "-pass" in command and command[command.index("-pass") + 1] == "2":
            Path(command[-1]).write_bytes(b"x" * 500)
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr(
        posting.shutil,
        "which",
        lambda name: f"/usr/bin/{name}" if name in ("ffmpeg", "ffprobe") else None,
    )
    monkeypatch.setattr(posting.subprocess, "run", fake_run)
    out_path, suffix, changed = posting._process_video(
        source,
        {
            "max_dimension": 1920,
            "max_file_mb": target_bytes / (1024 * 1024),
        },
    )
    try:
        assert changed is True
        assert suffix == ".mp4"
    finally:
        out_path.unlink(missing_ok=True)
    assert len(calls) == 3
    pass2 = calls[2]
    video_filter = pass2[pass2.index("-vf") + 1]
    scale_value = int(video_filter.split("min(iw,")[1].split(")")[0])
    assert 1500 <= scale_value <= 1650
    assert "fps=30" not in video_filter
    bitrate_value = pass2[pass2.index("-b:v") + 1]
    assert bitrate_value.endswith("k")
    assert 2100 <= int(bitrate_value[:-1]) <= 2150


def test_process_video_without_ffmpeg_leaves_original(tmp_path, monkeypatch):
    source = tmp_path / "clip.mp4"
    source.write_bytes(b"video")
    monkeypatch.setattr(posting.shutil, "which", lambda name: None)
    path, suffix, changed = posting._process_video(source, {})
    assert (path, suffix, changed) == (source, None, False)


def test_validate_config_rejects_bad_download_and_search_settings():
    with pytest.raises(bot.ConfigError) as exc:
        bot.validate_config(single_search_cfg(min_interval_hours=-1))
    assert "min_interval_hours" in str(exc.value)

    with pytest.raises(bot.ConfigError) as exc:
        bot.validate_config(cfg(media={"download_timeout_seconds": 0}))
    assert "download_timeout_seconds" in str(exc.value)

    with pytest.raises(bot.ConfigError) as exc:
        bot.validate_config(cfg(media={"user_agent": "  "}))
    assert "user_agent" in str(exc.value)

    with pytest.raises(bot.ConfigError) as exc:
        bot.validate_config(cfg(media={"providers": {"unknown": {"referer": "x"}}}))
    assert "unknown provider" in str(exc.value)


def test_validate_config_drive_settings():
    with pytest.raises(bot.ConfigError) as exc:
        bot.validate_config(cfg(drive={"organize": "yes"}))
    assert "drive.organize" in str(exc.value)

    with pytest.raises(bot.ConfigError) as exc:
        bot.validate_config(cfg(drive={"root_folder": "a/b"}))
    assert "root_folder" in str(exc.value)

    with pytest.raises(bot.ConfigError) as exc:
        bot.validate_config(cfg(drive={"backfill_existing": "yes"}))
    assert "backfill_existing" in str(exc.value)

    valid = cfg(drive={"organize": True, "root_folder": "custom"})
    bot.validate_config(valid)
    assert valid["drive"]["root_folder"] == "custom"


def test_state_persists_drive_maps(tmp_path, monkeypatch):
    monkeypatch.setattr(bot, "STATE_PATH", tmp_path / "state.json")
    bot.save_state(
        {"gelbooru:1"},
        {"gelbooru:1": "f1"},
        file_ratings={"f1": "explicit"},
        organized_files={"f1"},
        drive_folders={"booru-bot/explicit/videos": "folder3"},
    )
    posted, files, last, hashes, ratings, organized, folders = bot.load_state()
    assert posted == {"gelbooru:1"}
    assert files == {"gelbooru:1": "f1"}
    assert ratings == {"f1": "explicit"}
    assert organized == {"f1"}
    assert folders == {"booru-bot/explicit/videos": "folder3"}


def test_drive_organizer_creates_folders_and_moves_file(monkeypatch):
    calls = []
    folders = []
    next_id = {"n": 1}

    def fake_post(url, json=None, **kwargs):
        calls.append((url, json))
        endpoint = url.rsplit("/api/", 1)[1]
        if endpoint == "drive/folders":
            return FakeResponse(json_data=folders)
        if endpoint == "drive/folders/create":
            folder = {
                "id": f"folder{next_id['n']}",
                "name": json["name"],
                "parentId": json.get("parentId"),
            }
            next_id["n"] += 1
            folders.append(folder)
            return FakeResponse(json_data=folder)
        if endpoint == "drive/files/update":
            return FakeResponse(
                json_data={"id": json["fileId"], "folderId": json["folderId"]}
            )
        raise AssertionError(endpoint)

    monkeypatch.setattr(bot.requests, "post", fake_post)
    file_ratings = {}
    organized = set()
    drive_folders = {}
    organizer = bot.DriveOrganizer(
        cfg(drive={"organize": True}),
        file_ratings,
        organized,
        drive_folders,
    )
    assert organizer.organize_file("file1", "explicit", "videos") is True
    assert organized == {"file1"}
    assert file_ratings == {"file1": "explicit"}
    assert drive_folders == {
        "booru-bot": "folder1",
        "booru-bot/explicit": "folder2",
        "booru-bot/explicit/videos": "folder3",
    }
    assert calls[-1][0].endswith("/drive/files/update")
    assert calls[-1][1] == {"i": "t", "fileId": "file1", "folderId": "folder3"}

    calls_before = len(calls)
    assert organizer.organize_file("file2", "explicit", "videos") is True
    assert len(calls[calls_before:]) == 1
    assert calls[-1][0].endswith("/drive/files/update")


def test_drive_organizer_reuses_existing_folders(monkeypatch):
    folders = [
        {"id": "root1", "name": "booru-bot", "parentId": None},
        {"id": "rating1", "name": "general", "parentId": "root1"},
        {"id": "media1", "name": "photos", "parentId": "rating1"},
    ]
    updates = []

    def fake_post(url, json=None, **kwargs):
        endpoint = url.rsplit("/api/", 1)[1]
        if endpoint == "drive/folders":
            return FakeResponse(json_data=folders)
        if endpoint == "drive/folders/create":
            raise AssertionError("should reuse existing folders")
        if endpoint == "drive/files/update":
            updates.append(json)
            return FakeResponse(json_data={"id": json["fileId"]})
        raise AssertionError(endpoint)

    monkeypatch.setattr(bot.requests, "post", fake_post)
    drive_folders = {}
    organizer = bot.DriveOrganizer(
        cfg(drive={"organize": True}), {}, set(), drive_folders
    )
    assert organizer.organize_file("file1", "general", "photos") is True
    assert drive_folders["booru-bot/general/photos"] == "media1"
    assert updates == [{"i": "t", "fileId": "file1", "folderId": "media1"}]


def test_drive_organizer_reuses_cached_nested_folders_after_restart(monkeypatch):
    calls = []

    def fake_post(url, json=None, **kwargs):
        endpoint = url.rsplit("/api/", 1)[1]
        calls.append((endpoint, json))
        if endpoint == "drive/folders":
            return FakeResponse(
                json_data=[{"id": "root1", "name": "booru-bot", "parentId": None}]
            )
        if endpoint == "drive/files/update":
            return FakeResponse(json_data={"id": json["fileId"]})
        raise AssertionError(endpoint)

    monkeypatch.setattr(bot.requests, "post", fake_post)
    cached = {
        "booru-bot": "root1",
        "booru-bot/general": "rating1",
        "booru-bot/general/photos": "media1",
    }
    organizer = bot.DriveOrganizer(cfg(drive={"organize": True}), {}, set(), cached)
    assert organizer.organize_file("file1", "general", "photos") is True
    endpoints = [endpoint for endpoint, _ in calls]
    assert "drive/folders/create" not in endpoints
    assert calls[-1] == (
        "drive/files/update",
        {"i": "t", "fileId": "file1", "folderId": "media1"},
    )
    assert cached["booru-bot/general/photos"] == "media1"


def test_drive_organizer_recovers_stale_cached_folder(monkeypatch):
    folders = [{"id": "root1", "name": "booru-bot", "parentId": None}]
    created = []
    updates = []

    def fake_post(url, json=None, **kwargs):
        endpoint = url.rsplit("/api/", 1)[1]
        if endpoint == "drive/folders":
            return FakeResponse(json_data=folders)
        if endpoint == "drive/folders/create":
            created.append(json)
            folder = {
                "id": f"newfolder{len(created)}",
                "name": json["name"],
                "parentId": json.get("parentId"),
            }
            folders.append(folder)
            return FakeResponse(json_data=folder)
        if endpoint == "drive/files/update":
            updates.append(dict(json))
            if json["folderId"] == "stale_media":
                return FakeResponse(
                    status=404,
                    json_data={
                        "error": {
                            "code": "NO_SUCH_FOLDER",
                            "message": "No such folder",
                        }
                    },
                )
            return FakeResponse(json_data={"id": json["fileId"]})
        raise AssertionError(endpoint)

    monkeypatch.setattr(bot.requests, "post", fake_post)
    cached = {
        "booru-bot": "root1",
        "booru-bot/general": "rating1",
        "booru-bot/general/photos": "stale_media",
    }
    organizer = bot.DriveOrganizer(cfg(drive={"organize": True}), {}, set(), cached)
    assert organizer.organize_file("file1", "general", "photos") is True
    assert len(updates) == 2
    assert updates[0]["folderId"] == "stale_media"
    assert updates[1]["folderId"] == "newfolder1"
    assert [item["name"] for item in created] == ["photos"]
    assert created[0]["parentId"] == "rating1"
    assert cached["booru-bot/general/photos"] == "newfolder1"
    assert cached["booru-bot/general"] == "rating1"
    assert cached["booru-bot"] == "root1"


def test_drive_organizer_failure_is_best_effort(monkeypatch):
    monkeypatch.setattr(
        bot.requests,
        "post",
        lambda *a, **k: FakeResponse(
            status=500,
            json_data={"error": {"code": "INTERNAL", "message": "boom"}},
        ),
    )
    slept = []
    monkeypatch.setattr(bot.time, "sleep", slept.append)
    organizer = bot.DriveOrganizer(cfg(drive={"organize": True}), {}, set(), {})
    assert organizer.organize_file("file1", "general", "photos") is False
    assert len(slept) >= 3


def test_drive_backfill_classifies_and_skips(monkeypatch):
    folders = []
    next_id = {"n": 1}
    updates = []
    folder_paths = {}
    files_metadata = [
        {
            "id": "f1",
            "type": "video/mp4",
            "isSensitive": True,
            "folderId": None,
        },
        {
            "id": "f2",
            "type": "image/png",
            "isSensitive": True,
            "folderId": None,
        },
        {
            "id": "f3",
            "type": "image/jpeg",
            "isSensitive": False,
            "folderId": None,
        },
        {
            "id": "f4",
            "type": "image/jpeg",
            "isSensitive": False,
            "folderId": "already",
        },
    ]

    def fake_post(url, json=None, **kwargs):
        endpoint = url.rsplit("/api/", 1)[1]
        if endpoint == "drive/folders":
            return FakeResponse(json_data=folders)
        if endpoint == "drive/folders/create":
            folder = {
                "id": f"folder{next_id['n']}",
                "name": json["name"],
                "parentId": json.get("parentId"),
            }
            next_id["n"] += 1
            folders.append(folder)
            folder_paths[folder["id"]] = folder["name"]
            return FakeResponse(json_data=folder)
        if endpoint == "drive/files":
            return FakeResponse(json_data=files_metadata)
        if endpoint == "drive/files/show":
            return FakeResponse(
                status=404,
                json_data={"error": {"code": "NO_SUCH_FILE", "message": "missing"}},
            )
        if endpoint == "drive/files/update":
            updates.append(json)
            return FakeResponse(json_data={"id": json["fileId"]})
        raise AssertionError(endpoint)

    monkeypatch.setattr(bot.requests, "post", fake_post)
    file_ratings = {"f1": "explicit"}
    organized = {"f4"}
    drive_folders = {}
    organizer = bot.DriveOrganizer(
        cfg(drive={"organize": True}),
        file_ratings,
        organized,
        drive_folders,
    )
    saved = []
    stats = organizer.backfill(
        {
            "gelbooru:1": "f1",
            "gelbooru:2": "f2",
            "gelbooru:3": "f3",
            "gelbooru:4": "f4",
            "gelbooru:5": "f5",
        },
        save_callback=lambda: saved.append(True),
    )
    assert stats == {"organized": 3, "missing": 1, "failed": 0}
    assert organized == {"f1", "f2", "f3", "f4", "f5"}
    assert file_ratings == {
        "f1": "explicit",
        "f2": "sensitive",
        "f3": "general",
    }
    assert len(updates) == 3
    assert saved
    assert drive_folders["booru-bot/explicit/videos"].startswith("folder")
    assert drive_folders["booru-bot/sensitive/photos"].startswith("folder")
    assert drive_folders["booru-bot/general/photos"].startswith("folder")


def test_post_image_organizes_new_upload(monkeypatch):
    organized_calls = []

    class FakeOrganizer:
        def organize_file(self, file_id, rating, media_type):
            organized_calls.append((file_id, rating, media_type))
            return True

    monkeypatch.setattr(
        bot, "download_image", lambda url, **k: ("/tmp/fake.mp4", "clip.mp4")
    )
    monkeypatch.setattr(bot, "_sha256_file", lambda path: "testhash")
    monkeypatch.setattr(bot, "upload_to_misskey", lambda *a, **k: "fid")
    monkeypatch.setattr(
        bot,
        "post_to_misskey",
        lambda *a, **k: {"createdNote": {"id": "note1"}},
    )
    monkeypatch.setattr(bot.Path, "exists", lambda self: False)
    assert bot.post_image(
        cfg(),
        {"id": "1", "file_url": "u", "rating": "explicit"},
        organizer=FakeOrganizer(),
    ) == ("note1", "fid")
    assert organized_calls == [("fid", "explicit", "videos")]


def test_organize_drive_flag_runs_backfill(tmp_path, monkeypatch):
    settings_file = tmp_path / "settings.yml"
    settings_file.write_text(yaml.safe_dump(settings_data()))
    monkeypatch.setattr(bot, "SETTINGS_PATH", settings_file)
    monkeypatch.setattr(bot, "STATE_PATH", tmp_path / "state.json")
    calls = []

    class FakeOrganizer:
        def __init__(self, cfg, ratings, organized, folders, force=False):
            calls.append(("init", force))

        def backfill(self, file_ids, save_callback=None, progress_callback=None):
            calls.append(("backfill", dict(file_ids)))
            if save_callback:
                save_callback()
            return {"organized": 0, "missing": 0, "failed": 0}

    monkeypatch.setattr(bot, "DriveOrganizer", FakeOrganizer)
    monkeypatch.setattr(bot.sys, "argv", ["bot.py", "--organize-drive"])
    assert bot.main() == 0
    assert calls[0] == ("init", True)
    assert calls[1][0] == "backfill"


def test_run_cycle_records_search_cooldown(monkeypatch):
    posts = [
        {
            "provider": "gelbooru",
            "id": "5",
            "file_url": "u",
            "rating": "general",
            "search": "cats",
        }
    ]
    saved = {}

    def fake_post(cfg, post, stored_file_id=None, seen_hashes=None):
        return "note", "fid"

    def fake_save(posted_ids, file_ids, **kwargs):
        saved.update(kwargs)

    monkeypatch.setattr(bot, "fetch_posts", lambda cfg, **kwargs: posts)
    monkeypatch.setattr(bot, "post_image", fake_post)
    monkeypatch.setattr(bot, "save_state", fake_save)
    monkeypatch.setattr(bot.time, "time", lambda: 5000.0)
    search_last_posted = {}
    seen_hashes = {}
    assert bot.run_cycle(cfg(), set(), {}, search_last_posted, seen_hashes) is True
    assert search_last_posted == {"cats": 5000.0}
    assert saved["search_last_posted"] == {"cats": 5000.0}
    assert saved["seen_hashes"] is seen_hashes


def test_load_config_rejects_legacy_gelbooru_layout(tmp_path):
    data = settings_data()
    data["gelbooru"] = data.pop("booru")
    path = tmp_path / "settings.yml"
    path.write_text(yaml.safe_dump(data))
    with pytest.raises(bot.ConfigError) as exc:
        bot.load_config(path)
    assert "old top-level 'gelbooru:' layout" in str(exc.value)


def test_load_config_rejects_one_sided_danbooru_credentials(tmp_path):
    data = settings_data()
    data["booru"]["provider"] = "danbooru"
    data["booru"]["danbooru"] = {"username": "alice", "api_key": ""}
    path = tmp_path / "settings.yml"
    path.write_text(yaml.safe_dump(data))
    with pytest.raises(bot.ConfigError) as exc:
        bot.load_config(path)
    assert "must be set together" in str(exc.value)


def test_validate_config_resolves_search_inheritance_and_overrides(tmp_path):
    data = settings_data()
    data["booru"]["exclude_tags"] = ["bad_tag"]
    data["booru"]["rating"] = ["general", "sensitive"]
    data["booru"]["searches"] = [
        {"name": "first", "tags": ["cat"]},
        {
            "name": "second",
            "tags": ["dog"],
            "exclude_tags": ["other_tag"],
            "rating": ["explicit"],
            "weight": 2,
        },
    ]
    path = tmp_path / "settings.yml"
    path.write_text(yaml.safe_dump(data))
    loaded = bot.load_config(path)
    bot.validate_config(loaded)
    first, second = loaded["booru"]["searches"]
    assert first["exclude_tags"] == ["bad_tag"]
    assert first["rating"] == ["general", "sensitive"]
    assert first["weight"] == 1.0
    assert second["exclude_tags"] == ["other_tag"]
    assert second["rating"] == ["explicit"]
    assert second["weight"] == 2.0


def test_validate_config_rejects_bad_search_settings():
    with pytest.raises(bot.ConfigError) as exc:
        bot.validate_config(cfg(booru={"searches": []}))
    assert "non-empty list" in str(exc.value)

    duplicate = cfg()
    duplicate["booru"]["searches"] = [
        {"name": "same", "tags": ["cat"]},
        {"name": "same", "tags": ["dog"]},
    ]
    with pytest.raises(bot.ConfigError) as exc:
        bot.validate_config(duplicate)
    assert "Duplicate search name" in str(exc.value)

    with pytest.raises(bot.ConfigError) as exc:
        bot.validate_config(single_search_cfg(weight=0))
    assert "weight" in str(exc.value)

    with pytest.raises(bot.ConfigError) as exc:
        bot.validate_config(
            cfg(
                booru={
                    "provider": "safebooru",
                    "searches": [
                        {
                            "name": "default",
                            "tags": ["cat"],
                            "rating": ["sensitive"],
                        }
                    ],
                }
            )
        )
    assert "Allowed for this provider" in str(exc.value)


def test_validate_config_safebooru_uses_general_default(tmp_path):
    data = settings_data()
    data["booru"] = {
        "provider": "safebooru",
        "searches": [{"name": "safe", "tags": ["cat"]}],
    }
    path = tmp_path / "settings.yml"
    path.write_text(yaml.safe_dump(data))
    loaded = bot.load_config(path)
    bot.validate_config(loaded)
    assert loaded["booru"]["rating"] == ["general"]
    assert loaded["booru"]["searches"][0]["rating"] == ["general"]
    assert isinstance(bot.make_provider(loaded), bot.SafebooruProvider)


def test_choose_search_uses_weights(monkeypatch):
    searches = [
        {"name": "a", "weight": 1},
        {"name": "b", "weight": 3},
    ]
    config = {"booru": {"searches": searches}}
    captured = {}

    def fake_choices(population, weights, k):
        captured["weights"] = weights
        return [population[1]]

    monkeypatch.setattr(bot.random, "choices", fake_choices)
    assert bot.choose_search(config) is searches[1]
    assert captured["weights"] == [1.0, 3.0]


def test_safebooru_provider_uses_no_credentials(monkeypatch):
    calls = []

    def fake_get(url, params=None, **kwargs):
        calls.append((url, params))
        return FakeResponse(
            json_data={
                "@attributes": {"count": 1},
                "post": [
                    {
                        "id": 55,
                        "file_url": "https://img.test/55.jpg",
                        "source": "https://src.test/55",
                        "tags": "cat",
                        "rating": "general",
                    }
                ],
            }
        )

    monkeypatch.setattr(bot.requests, "get", fake_get)
    config = cfg(
        booru={
            "provider": "safebooru",
            "searches": [
                {
                    "name": "safe",
                    "tags": ["cat"],
                    "exclude_tags": [],
                    "rating": ["general"],
                    "weight": 1.0,
                }
            ],
        }
    )
    posts = bot.fetch_posts(config)
    assert len(posts) == 1
    assert posts[0]["provider"] == "safebooru"
    assert posts[0]["id"] == "55"
    url, params = calls[0]
    assert url == "https://safebooru.org/index.php"
    assert "api_key" not in params and "user_id" not in params
    assert params["tags"] == "cat"


def test_danbooru_provider_fetches_random_page_and_maps_ratings(monkeypatch):
    calls = []

    def fake_get(url, params=None, **kwargs):
        calls.append((url, params, kwargs.get("headers")))
        if url.endswith("/counts/posts.json"):
            return FakeResponse(json_data={"counts": {"posts": 250}})
        return FakeResponse(
            json_data=[
                {
                    "id": 101,
                    "file_url": "https://img.test/101.jpg",
                    "source": "https://src.test/101",
                    "tag_string": "cat blue_sky",
                    "rating": "g",
                },
                {
                    "id": 102,
                    "file_url": "https://img.test/102.jpg",
                    "source": "",
                    "tag_string": "cat nsfw",
                    "rating": "e",
                },
            ]
        )

    monkeypatch.setattr(bot.requests, "get", fake_get)
    monkeypatch.setattr(bot.random, "randint", lambda a, b: b)
    search = {
        "name": "cats",
        "tags": ["cat"],
        "exclude_tags": ["bad_tag"],
        "rating": ["general"],
        "weight": 1.0,
    }
    provider = bot.DanbooruProvider()
    posts = provider.fetch(search)
    assert len(posts) == 1
    assert posts[0] == {
        "provider": "danbooru",
        "id": "101",
        "file_url": "https://img.test/101.jpg",
        "source": "https://src.test/101",
        "tags": "cat blue_sky",
        "rating": "general",
    }
    assert calls[0][0] == "https://danbooru.donmai.us/counts/posts.json"
    assert calls[0][1]["limit"] == bot.PAGE_SIZE
    posts_url, params, headers = calls[1]
    assert posts_url == "https://danbooru.donmai.us/posts.json"
    assert params["page"] == 2
    tags = params["tags"].split()
    assert "cat" in tags
    assert "-bad_tag" in tags
    assert "rating:general" in tags
    assert headers["User-Agent"].startswith("MoeKey")


def test_danbooru_provider_sends_auth_when_configured(monkeypatch):
    calls = []

    def fake_get(url, params=None, **kwargs):
        calls.append(params)
        if url.endswith("/counts/posts.json"):
            return FakeResponse(json_data={"counts": {"posts": 0}})
        return FakeResponse(json_data=[])

    monkeypatch.setattr(bot.requests, "get", fake_get)
    provider = bot.DanbooruProvider(username="alice", api_key="secret-key")
    provider.fetch(
        {
            "name": "cats",
            "tags": ["cat"],
            "exclude_tags": [],
            "rating": ["general", "sensitive", "questionable", "explicit"],
        }
    )
    assert calls[0]["login"] == "alice"
    assert calls[0]["api_key"] == "secret-key"
    assert calls[1]["login"] == "alice"


def test_fetch_posts_does_not_inject_download_limit(monkeypatch):
    def fake_get(url, params=None, **kwargs):
        return FakeResponse(
            json_data={
                "@attributes": {"count": 1},
                "post": [
                    {
                        "id": 7,
                        "file_url": "https://img.test/7.jpg",
                        "source": "https://src.test/7",
                        "tags": "cat",
                        "rating": "general",
                    }
                ],
            }
        )

    monkeypatch.setattr(bot.requests, "get", fake_get)
    posts = bot.fetch_posts(cfg())
    assert "max_download_mb" not in posts[0]


def test_character_hashtag_priority_is_opt_in():
    post = {
        "id": "1",
        "rating": "general",
        "source": "",
        "tags": "solo general_one hatsune_miku general_two",
        "character_tags": ["hatsune_miku"],
    }
    posting_cfg = {
        "caption_template": "{hashtags}",
        "max_hashtags": 2,
        "exclude_hashtags": ["solo"],
    }
    assert bot.build_caption(post, posting_cfg) == "#general_one #hatsune_miku"

    prioritized = {**posting_cfg, "prioritize_character_hashtags": True}
    assert bot.build_caption(post, prioritized) == "#hatsune_miku #general_one"


def test_character_hashtags_fill_remaining_slots():
    post = {
        "id": "1",
        "rating": "general",
        "source": "",
        "tags": "general_one general_two general_three",
        "character_tags": ["char_one", "char_two"],
    }
    posting_cfg = {
        "caption_template": "{hashtags}",
        "max_hashtags": 3,
        "exclude_hashtags": [],
        "prioritize_character_hashtags": True,
    }
    assert bot.build_caption(post, posting_cfg) == "#char_one #char_two #general_one"


def test_all_character_hashtags_are_kept_above_max_hashtags():
    post = {
        "id": "1",
        "rating": "general",
        "source": "",
        "tags": "general_one general_two",
        "character_tags": ["char_one", "char_two", "char_three"],
    }
    posting_cfg = {
        "caption_template": "{hashtags}",
        "max_hashtags": 2,
        "exclude_hashtags": [],
        "prioritize_character_hashtags": True,
    }
    assert bot.build_caption(post, posting_cfg) == "#char_one #char_two #char_three"


def test_character_hashtags_normalize_unsupported_punctuation():
    post = {
        "id": "1",
        "rating": "general",
        "source": "",
        "tags": "general",
        "character_tags": [
            "hatsune_miku",
            "saber_(fate)",
            "jeanne_d'arc",
            "foo_(bar",
            "dup'x",
            "dup:x",
        ],
    }
    posting_cfg = {
        "caption_template": "{hashtags}",
        "max_hashtags": 2,
        "exclude_hashtags": [],
        "prioritize_character_hashtags": True,
    }
    caption = bot.build_caption(post, posting_cfg)
    assert caption == ("#hatsune_miku #saber_(fate) #jeanne_d_arc #foo_bar #dup_x")


def test_character_priority_never_overrides_disabled_hashtags():
    post = {
        "id": "1",
        "rating": "general",
        "source": "",
        "tags": "general_one",
        "character_tags": ["hatsune_miku"],
    }
    posting_cfg = {
        "caption_template": "Title\n{hashtags}",
        "max_hashtags": 0,
        "exclude_hashtags": [],
        "prioritize_character_hashtags": True,
    }
    assert bot.build_caption(post, posting_cfg) == "Title"


def test_character_tag_resolution_is_skipped_when_unused_or_disabled(monkeypatch):
    def fail(*args, **kwargs):
        raise AssertionError("character tag lookup should not run")

    monkeypatch.setattr(bot, "resolve_character_tags", fail)
    post = {"id": "1", "tags": "general_one"}
    disabled = cfg(posting={"prioritize_character_hashtags": False})
    assert bot._with_character_tags(disabled, post) is post

    no_placeholder = cfg(
        posting={
            "prioritize_character_hashtags": True,
            "caption_template": "{tags}",
            "alt_text_template": "",
        }
    )
    assert bot._with_character_tags(no_placeholder, post) is post

    hashtags_disabled = cfg(
        posting={
            "prioritize_character_hashtags": True,
            "max_hashtags": 0,
        }
    )
    assert bot._with_character_tags(hashtags_disabled, post) is post


def test_post_image_uses_prioritized_character_tags(monkeypatch):
    seen = {}
    monkeypatch.setattr(
        bot, "resolve_character_tags", lambda cfg, post: ["saber_(fate)"]
    )
    monkeypatch.setattr(bot, "download_image", lambda url, **k: ("/tmp/f.jpg", "f.jpg"))
    monkeypatch.setattr(bot, "_sha256_file", lambda path: "hash")
    monkeypatch.setattr(bot, "upload_to_misskey", lambda *a, **k: "fid")

    def fake_post(file_id, text, instance_url, token, **kwargs):
        seen["text"] = text
        return {"createdNote": {"id": "nid"}}

    monkeypatch.setattr(bot, "post_to_misskey", fake_post)
    monkeypatch.setattr(bot.Path, "exists", lambda self: False)
    config = cfg(
        posting={
            "prioritize_character_hashtags": True,
            "caption_template": "{hashtags}",
        }
    )
    post = {
        "id": "1",
        "file_url": "https://example.test/a.jpg",
        "rating": "general",
        "tags": "solo general_one",
    }
    assert bot.post_image(config, post) == ("nid", "fid")
    assert seen["text"] == "#saber_(fate) #general_one"


def test_danbooru_posts_include_character_tags():
    provider = bot.DanbooruProvider()
    posts = provider._extract_posts(
        [
            {
                "id": 101,
                "file_url": "https://img.test/101.jpg",
                "tag_string": "hatsune_miku blue_sky",
                "tag_string_character": "hatsune_miku",
                "rating": "g",
            }
        ]
    )
    assert posts[0]["character_tags"] == ["hatsune_miku"]


def test_gelbooru_character_tag_lookup_is_cached(monkeypatch):
    providers._clear_tag_metadata_cache()
    calls = []

    def fake_get(url, params=None, **kwargs):
        calls.append((url, params))
        return FakeResponse(
            json_data=[
                {"name": "hatsune_miku", "type": "character"},
                {"name": "blue_sky", "type": 0},
                {"name": "saber", "type": 4},
            ]
        )

    monkeypatch.setattr(providers.requests, "get", fake_get)
    provider = providers.GelbooruProvider(api_key="k", user_id="u")
    tags = ["hatsune_miku", "blue_sky", "saber", "missing"]
    assert provider.resolve_character_tags(tags) == ["hatsune_miku", "saber"]
    assert len(calls) == 1
    url, params = calls[0]
    assert url == "https://gelbooru.com/index.php"
    assert params["s"] == "tag"
    assert params["names"] == "hatsune_miku blue_sky saber missing"
    assert params["api_key"] == "k"
    assert params["user_id"] == "u"

    assert provider.resolve_character_tags(tags) == ["hatsune_miku", "saber"]
    assert len(calls) == 1


def test_character_tag_lookup_failure_does_not_block_or_cache_failure(
    monkeypatch, caplog
):
    providers._clear_tag_metadata_cache()
    responses = [
        FakeResponse(body=b"<html>oops</html>", headers={"Content-Type": "text/html"}),
        FakeResponse(json_data=[{"name": "hatsune_miku", "type": "character"}]),
    ]

    def fake_get(url, params=None, **kwargs):
        return responses.pop(0)

    monkeypatch.setattr(providers.requests, "get", fake_get)
    provider = providers.GelbooruProvider(api_key="k", user_id="u")
    assert provider.resolve_character_tags(["hatsune_miku"]) == []
    assert "continuing without character tags" in caplog.text
    assert provider.resolve_character_tags(["hatsune_miku"]) == ["hatsune_miku"]


def test_danbooru_character_tag_resolution_needs_no_lookup(monkeypatch):
    def fail(*args, **kwargs):
        raise AssertionError("Danbooru character metadata needs no API lookup")

    monkeypatch.setattr(providers.requests, "get", fail)
    config = cfg(booru={"provider": "danbooru"})
    post = {"tags": "solo hatsune_miku", "character_tags": ["hatsune_miku"]}
    assert providers.resolve_character_tags(config, post) == ["hatsune_miku"]
    assert providers.resolve_character_tags(config, {"tags": "solo"}) == []
