# Contributing

Thanks for helping improve misskey-booru-bot.

## Development setup

Python 3.11 or newer is required for running tests locally. Docker is the
supported runtime for deployments.

```bash
python -m venv .venv
. .venv/bin/activate
pip install -r requirements-dev.txt

# Enable the credential guard pre-commit hook once per clone
git config core.hooksPath .githooks

# Fill in settings.yml for dry-run checks; never commit real credentials
python bot.py --check
python bot.py --dry-run

ruff check .
ruff format --check .
pytest --cov=bot --cov=boorubot --cov-report=term-missing
```

Tests use mocked HTTP responses and do not require real Misskey or booru
credentials. `settings.yml` is tracked with blanks; keep real credentials out
of git and leave the credential fields blank when committing settings changes.

## Pull requests

- Keep changes focused and describe the behavior being changed.
- Add or update tests for new settings, providers, and failure paths.
- Update `settings.yml` and `README.md` when adding or changing user
  settings or CLI flags.
- Never include real tokens, API keys, instance URLs, state files, or
  unredacted logs in commits, issues, or pull requests.
- Make sure lint, formatting, and tests pass before opening a PR.
- See [RELEASING.md](RELEASING.md) for version/tag and GHCR publishing steps.

## Reporting bugs and security issues

Use the GitHub issue templates for bugs and feature requests. Report security
issues privately as described in [SECURITY.md](SECURITY.md).
