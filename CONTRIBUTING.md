# Contributing

Thanks for helping improve misskey-booru-bot.

## Development setup

Python 3.11 or newer is required for running tests locally. Docker is the
supported runtime for deployments.

```bash
python -m venv .venv
. .venv/bin/activate
pip install -r requirements-dev.txt

cp settings.example.yml settings.yml
# edit settings.yml for dry-run checks; never commit this file
python bot.py --check
python bot.py --dry-run

ruff check .
ruff format --check .
pytest --cov=bot --cov=boorubot --cov-report=term-missing
```

Tests use mocked HTTP responses and do not require real Misskey or booru
credentials. If you create a local `settings.yml`, keep it out of git.

## Pull requests

- Keep changes focused and describe the behavior being changed.
- Add or update tests for new settings, providers, and failure paths.
- Update `settings.example.yml` and `README.md` when adding or changing user
  settings or CLI flags.
- Never include real tokens, API keys, instance URLs, state files, or
  unredacted logs in commits, issues, or pull requests.
- Make sure lint, formatting, and tests pass before opening a PR.

## Reporting bugs and security issues

Use the GitHub issue templates for bugs and feature requests. Report security
issues privately as described in [SECURITY.md](SECURITY.md).
