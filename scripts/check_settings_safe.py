#!/usr/bin/env python3
"""Block committing real credentials in the tracked settings.yml file."""

import argparse
import subprocess
import sys
from pathlib import Path

import yaml

SAFE_VALUES = {"", "YOUR_TOKEN_HERE", "YOUR_API_KEY_HERE", "YOUR_USER_ID_HERE"}
SAFE_INSTANCE_URLS = {"https://misskey.example.com"}
SENSITIVE_PATHS = (
    ("misskey", "instance_url"),
    ("misskey", "token"),
    ("booru", "gelbooru", "api_key"),
    ("booru", "gelbooru", "user_id"),
    ("booru", "danbooru", "username"),
    ("booru", "danbooru", "api_key"),
)


def _lookup(data, path):
    current = data
    for key in path:
        if not isinstance(current, dict) or key not in current:
            return False, None
        current = current[key]
    return True, current


def find_unsafe_credentials(text):
    try:
        data = yaml.safe_load(text) or {}
    except yaml.YAMLError as e:
        return [f"invalid YAML: {e}"]
    if not isinstance(data, dict):
        return ["settings root must be a mapping"]

    unsafe = []
    for path in SENSITIVE_PATHS:
        found, value = _lookup(data, path)
        if not found or value is None:
            continue
        if isinstance(value, str) and value.strip() in SAFE_VALUES:
            continue
        if (
            path == ("misskey", "instance_url")
            and isinstance(value, str)
            and value.strip().rstrip("/") in SAFE_INSTANCE_URLS
        ):
            continue
        unsafe.append(".".join(path))
    return unsafe


def _read_from_git_index(path):
    try:
        result = subprocess.run(
            ["git", "show", f":{path}"],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return None
    if result.returncode != 0:
        return None
    return result.stdout


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path", nargs="?", default="settings.yml")
    parser.add_argument(
        "--git-index",
        action="store_true",
        help="Check the staged version from git instead of the working tree",
    )
    args = parser.parse_args(argv)

    if args.git_index:
        text = _read_from_git_index(args.path)
        if text is None:
            return 0
    else:
        try:
            text = Path(args.path).read_text()
        except OSError as e:
            print(f"Could not read {args.path}: {e}", file=sys.stderr)
            return 1

    unsafe = find_unsafe_credentials(text)
    if unsafe:
        print(
            f"Refusing real credentials in tracked {args.path}:",
            file=sys.stderr,
        )
        for path in unsafe:
            print(
                f"  - {path} must be blank or a placeholder value",
                file=sys.stderr,
            )
        print(
            "Set those fields back to blank/placeholder values before committing.",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
