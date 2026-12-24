import json
import logging
import sys
from pathlib import Path

import pytest
import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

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
            yield self.content[i:i + chunk_size]

    def close(self):
        pass


def cfg(**overrides):
    base = {
        "gelbooru": {
            "tags": ["araga_kiwi"],
            "exclude_tags": [],
            "rating": ["general", "sensitive", "questionable", "explicit"],
            "api_key": "k",
            "user_id": "u",
        },
        "misskey": {"instance_url": "https://example.test", "token": "t"},
        "schedule": {"interval_hours": 1, "repost_when_empty": True},
    }
    for key, value in overrides.items():
        base[key].update(value)
    return base


def test_html_200_raises_api_error(monkeypatch):
    monkeypatch.setattr(
        bot.requests, "get",
        lambda *a, **k: FakeResponse(
            body=b"Too deep! Pull it back some.",
            headers={"Content-Type": "text/html"},
        ),
    )
    with pytest.raises(bot.GelbooruAPIError):
        bot.http_json_get("https://x", {})


def test_null_attributes_yields_empty_posts(monkeypatch):
    monkeypatch.setattr(
        bot.requests, "get",
        lambda *a, **k: FakeResponse(json_data={"@attributes": None, "post": None}),
    )
    assert bot.fetch_gelbooru_posts(cfg()) == []


def test_post_dict_is_normalized(monkeypatch):
    payload = {"@attributes": {"count": 1}, "post": {"id": 1, "file_url": "x", "rating": "general"}}
    monkeypatch.setattr(bot.requests, "get", lambda *a, **k: FakeResponse(json_data=payload))
    posts = bot.fetch_gelbooru_posts(cfg())
    assert len(posts) == 1 and posts[0]["id"] == "1"


def test_bad_random_page_falls_back_to_first(monkeypatch):
    calls = []

    def fake_get(url, params=None, **k):
        calls.append(params)
        if params and "pid" in params:
            return FakeResponse(body=b"Too deep!", headers={"Content-Type": "text/html"})
        return FakeResponse(json_data={
            "@attributes": {"count": 500},
            "post": [{"id": 7, "file_url": "u", "rating": "general"}],
        })

    monkeypatch.setattr(bot.requests, "get", fake_get)
    monkeypatch.setattr(bot.random, "randint", lambda a, b: min(2, b))
    posts = bot.fetch_gelbooru_posts(cfg())
    assert [p["id"] for p in posts] == ["7"]
    assert any("pid" in (p or {}) for p in calls)


def test_random_page_capped_by_gelbooru_pid_limit(monkeypatch):
    calls = []

    def fake_get(url, params=None, **k):
        calls.append(params)
        return FakeResponse(json_data={
            "@attributes": {"count": 100000},
            "post": [{"id": 1, "file_url": "u", "rating": "general"}],
        })

    monkeypatch.setattr(bot.requests, "get", fake_get)
    monkeypatch.setattr(bot.random, "randint", lambda a, b: b)
    posts = bot.fetch_gelbooru_posts(cfg())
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
    monkeypatch.setattr(bot.requests, "get", lambda *a, **k: FakeResponse(json_data=payload))
    posts = bot.fetch_gelbooru_posts(cfg(gelbooru={"rating": ["general"]}))
    assert [p["id"] for p in posts] == ["1"]


def test_rating_filter_added_to_query(monkeypatch):
    calls = []

    def fake_get(url, params=None, **k):
        calls.append(params)
        return FakeResponse(json_data={"@attributes": {"count": 0}, "post": []})

    monkeypatch.setattr(bot.requests, "get", fake_get)
    assert bot.fetch_gelbooru_posts(cfg(gelbooru={"rating": ["general"]})) == []
    tags = calls[0]["tags"].split()
    assert "rating:general" in tags
    assert "rating:explicit" not in tags


def test_redacting_formatter_scrubs_secret():
    secret = "super-secret-token-123"
    bot.register_secret(secret)
    record = logging.LogRecord(
        "bot", logging.ERROR, __file__, 1,
        "request failed: %s", (f"https://x?api_key={secret}",), None,
    )
    output = bot.RedactingFormatter("%(message)s").format(record)
    assert secret not in output
    assert "[REDACTED]" in output


def test_misskey_error_payload_raises_api_error(monkeypatch):
    monkeypatch.setattr(
        bot.requests, "post",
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
        bot.requests, "post",
        lambda *a, **k: FakeResponse(json_data={"createdNote": {}}),
    )
    with pytest.raises(bot.MisskeyAPIError):
        bot.post_to_misskey("f", "t", "https://example.test", "tok")


def test_state_roundtrip_atomic(tmp_path, monkeypatch):
    monkeypatch.setattr(bot, "DATA_DIR", tmp_path)
    monkeypatch.setattr(bot, "STATE_PATH", tmp_path / "state.json")
    bot.save_state({3, 1, 2}, {"1": "abc"})
    assert not (tmp_path / "state.json.tmp").exists()
    posted, files = bot.load_state()
    assert posted == {"1", "2", "3"} and files == {"1": "abc"}


def test_load_state_migrates_legacy_integer_ids(tmp_path, monkeypatch):
    monkeypatch.setattr(bot, "DATA_DIR", tmp_path)
    state = tmp_path / "state.json"
    state.write_text(json.dumps({"posted_ids": [1, "2", None], "file_ids": {1: "f"}}))
    monkeypatch.setattr(bot, "STATE_PATH", state)
    assert bot.load_state() == ({"1", "2"}, {"1": "f"})


def test_load_state_corrupt_starts_fresh(tmp_path, monkeypatch):
    monkeypatch.setattr(bot, "DATA_DIR", tmp_path)
    state = tmp_path / "state.json"
    state.write_text("{not json")
    monkeypatch.setattr(bot, "STATE_PATH", state)
    assert bot.load_state() == (set(), {})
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
    monkeypatch.setattr(bot.requests, "get", lambda *a, **k: FakeResponse(json_data=payload))
    monkeypatch.setattr(
        bot, "download_image", lambda url, **k: ("/tmp/fake.jpg", "fake.jpg")
    )
    monkeypatch.setattr(bot, "upload_to_misskey", lambda *a, **k: "fid")
    monkeypatch.setattr(bot, "post_to_misskey", lambda *a, **k: {"createdNote": {"id": "n"}})
    monkeypatch.setattr(bot.Path, "exists", lambda self: False)
    monkeypatch.setattr(bot, "save_state", lambda *a, **k: None)
    posted_ids, file_ids = set(), {}
    posted = bot.run_cycle(cfg(), posted_ids, file_ids)
    assert posted is True
    assert posted_ids == {"2"}


def test_download_rejects_non_media_content_type(monkeypatch):
    monkeypatch.setattr(
        bot.requests, "get",
        lambda *a, **k: FakeResponse(
            status=200, body=b"<html>error</html>",
            headers={"Content-Type": "text/html; charset=utf-8"},
        ),
    )
    with pytest.raises(bot.MediaError):
        bot.download_image("https://example.test/file.jpg")


def test_download_rejects_oversized_body(monkeypatch):
    monkeypatch.setattr(
        bot.requests, "get",
        lambda *a, **k: FakeResponse(
            status=200, body=b"x" * 100,
            headers={"Content-Type": "image/jpeg"},
        ),
    )
    with pytest.raises(bot.MediaTooLargeError):
        bot.download_image("https://example.test/file.jpg", max_bytes=50)


def test_post_image_passes_configured_download_limit(monkeypatch):
    seen = {}

    def fake_download(url, **kwargs):
        seen["max_bytes"] = kwargs["max_bytes"]
        return "/tmp/fake.jpg", "fake.jpg"

    monkeypatch.setattr(bot, "download_image", fake_download)
    monkeypatch.setattr(bot, "upload_to_misskey", lambda *a, **k: "fid")
    monkeypatch.setattr(bot, "post_to_misskey", lambda *a, **k: {"createdNote": {"id": "nid"}})
    monkeypatch.setattr(bot.Path, "exists", lambda self: False)
    note_id, file_id = bot.post_image(
        cfg(gelbooru={"max_download_mb": 2}),
        {"id": "1", "file_url": "https://example.test/a.jpg", "rating": "general"},
    )
    assert (note_id, file_id) == ("nid", "fid")
    assert seen["max_bytes"] == 2 * 1024 * 1024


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


def test_animated_and_transparent_images_not_converted(tmp_path):
    pytest.importorskip("PIL")
    from PIL import Image

    gif = tmp_path / "anim.gif"
    frames = [Image.new("RGB", (20, 20), "red"), Image.new("RGB", (20, 20), "blue")]
    frames[0].save(
        gif, save_all=True, append_images=frames[1:], duration=50, loop=0
    )
    path, converted = bot._compress_large_image(gif, max_dimension=10)
    assert converted is False
    assert path == gif
    assert gif.exists()

    png = tmp_path / "alpha.png"
    Image.new("RGBA", (20, 20), (255, 0, 0, 0)).save(png)
    path, converted = bot._compress_large_image(png, max_dimension=10)
    assert converted is False
    assert path == png
    assert png.exists()


def test_oversized_rgb_image_converted_to_jpeg(tmp_path):
    pytest.importorskip("PIL")
    from PIL import Image

    original = tmp_path / "large.png"
    Image.new("RGB", (40, 20), "red").save(original)
    path, converted = bot._compress_large_image(original, max_dimension=10)
    assert converted is True
    assert path != original
    assert path.suffix == ".jpg"
    with Image.open(path) as img:
        assert img.format == "JPEG"
        assert max(img.size) <= 10
