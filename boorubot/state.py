import json
import os
from pathlib import Path

from .config import log

STATE_PATH = Path(os.getenv("STATE_FILE") or "/data/state.json")


def _state_key(value):
    key = str(value)
    if ":" not in key:
        return f"gelbooru:{key}"
    return key


def write_json_atomic(path, payload):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(path.name + ".tmp")
    with open(tmp_path, "w") as f:
        json.dump(payload, f, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_path, path)


def load_state(path=None):
    state_path = Path(path) if path is not None else STATE_PATH
    if not state_path.exists():
        return set(), {}, {}, {}, {}, set(), {}

    try:
        with open(state_path) as f:
            data = json.load(f)
        if not isinstance(data, dict):
            raise ValueError("state root is not an object")
    except (ValueError, OSError) as e:
        backup = state_path.with_suffix(".json.corrupt")
        log.warning("Could not read state file (%s); starting fresh", e)
        try:
            os.replace(state_path, backup)
            log.warning("Moved unreadable state to %s", backup)
        except OSError:
            pass
        return set(), {}, {}, {}, {}, set(), {}

    raw_posted = data.get("posted_ids") or []
    if isinstance(raw_posted, list):
        posted_ids = {_state_key(v) for v in raw_posted if v is not None}
    else:
        log.warning("state posted_ids is not a list; ignoring it")
        posted_ids = set()
    file_ids = data.get("file_ids") or {}
    if not isinstance(file_ids, dict):
        log.warning("state file_ids is not a mapping; ignoring it")
        file_ids = {}
    file_ids = {_state_key(k): v for k, v in file_ids.items()}

    raw_last_posted = data.get("search_last_posted") or {}
    search_last_posted = {}
    if isinstance(raw_last_posted, dict):
        for key, value in raw_last_posted.items():
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                search_last_posted[str(key)] = float(value)
    else:
        log.warning("state search_last_posted is not a mapping; ignoring it")

    raw_hashes = data.get("seen_hashes") or {}
    seen_hashes = {}
    if isinstance(raw_hashes, dict):
        seen_hashes = {str(k): str(v) for k, v in raw_hashes.items()}
    else:
        log.warning("state seen_hashes is not a mapping; ignoring it")

    raw_ratings = data.get("file_ratings") or {}
    file_ratings = {}
    if isinstance(raw_ratings, dict):
        file_ratings = {str(k): str(v) for k, v in raw_ratings.items()}
    else:
        log.warning("state file_ratings is not a mapping; ignoring it")

    raw_organized = data.get("organized_files") or []
    organized_files = set()
    if isinstance(raw_organized, list):
        organized_files = {str(v) for v in raw_organized if v is not None}
    else:
        log.warning("state organized_files is not a list; ignoring it")

    raw_folders = data.get("drive_folders") or {}
    drive_folders = {}
    if isinstance(raw_folders, dict):
        drive_folders = {str(k): str(v) for k, v in raw_folders.items()}
    else:
        log.warning("state drive_folders is not a mapping; ignoring it")

    return (
        posted_ids,
        file_ids,
        search_last_posted,
        seen_hashes,
        file_ratings,
        organized_files,
        drive_folders,
    )


def prune_file_ids(file_ids, max_file_ids):
    if not max_file_ids or len(file_ids) <= max_file_ids:
        return dict(file_ids)
    items = list(file_ids.items())
    return dict(items[-max_file_ids:])


def save_state(
    posted_ids,
    file_ids,
    path=None,
    max_file_ids=0,
    search_last_posted=None,
    seen_hashes=None,
    file_ratings=None,
    organized_files=None,
    drive_folders=None,
):
    state_path = Path(path) if path is not None else STATE_PATH
    last_posted = search_last_posted or {}
    hashes = seen_hashes or {}
    ratings = file_ratings or {}
    organized = organized_files or set()
    folders = drive_folders or {}
    payload = {
        "posted_ids": sorted({str(v) for v in posted_ids if v is not None}),
        "file_ids": {
            str(k): v for k, v in prune_file_ids(file_ids, max_file_ids).items()
        },
        "search_last_posted": {
            str(k): float(v) for k, v in sorted(last_posted.items())
        },
        "seen_hashes": {str(k): str(v) for k, v in sorted(hashes.items())},
        "file_ratings": {str(k): str(v) for k, v in sorted(ratings.items())},
        "organized_files": sorted({str(v) for v in organized if v is not None}),
        "drive_folders": {str(k): str(v) for k, v in sorted(folders.items())},
    }
    write_json_atomic(state_path, payload)
