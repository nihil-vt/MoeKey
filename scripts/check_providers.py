#!/usr/bin/env python3
"""Fetch one page for each configured search without downloading or posting."""

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from boorubot import config, providers  # noqa: E402


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "settings",
        nargs="?",
        default=None,
        help="Path to settings.yml (default: SETTINGS_FILE or /config/settings.yml)",
    )
    args = parser.parse_args(argv)

    try:
        cfg = config.load_config(args.settings)
        config.validate_config(cfg)
    except config.ConfigError as e:
        for line in str(e).splitlines():
            print(f"ERROR: {line}", file=sys.stderr)
        return 1

    provider = providers.make_provider(cfg)
    print(f"Provider: {provider.name}; searches: {len(cfg['booru']['searches'])}")
    failures = 0
    for search in cfg["booru"]["searches"]:
        try:
            posts = provider.fetch(search)
        except Exception as e:
            failures += 1
            print(f"[FAIL] {search['name']}: {type(e).__name__}: {e}")
        else:
            print(f"[ OK ] {search['name']}: {len(posts)} post(s)")
    print(
        "Provider check passed."
        if not failures
        else f"Provider check failed for {failures} search(es)."
    )
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
