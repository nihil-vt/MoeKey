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
        return set(), {}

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
        return set(), {}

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
    return posted_ids, file_ids


def prune_file_ids(file_ids, max_file_ids):
    if not max_file_ids or len(file_ids) <= max_file_ids:
        return dict(file_ids)
    items = list(file_ids.items())
    return dict(items[-max_file_ids:])


def save_state(posted_ids, file_ids, path=None, max_file_ids=0):
    state_path = Path(path) if path is not None else STATE_PATH
    payload = {
        "posted_ids": sorted({str(v) for v in posted_ids if v is not None}),
        "file_ids": {
            str(k): v for k, v in prune_file_ids(file_ids, max_file_ids).items()
        },
    }
    write_json_atomic(state_path, payload)
