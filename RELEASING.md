# Releasing

Releases are cut from the `main` branch. The container publishing workflow
builds multi-arch images (`linux/amd64`, `linux/arm64`) and pushes them to
`ghcr.io/nihil-vt/moekey` when a `v*` tag is pushed.

## Checklist

1. Make sure the working tree is clean and all CI checks pass:
   ```bash
   ruff check .
   ruff format --check .
   pytest --cov=bot --cov=boorubot --cov-report=term-missing
   ```
2. Update `CHANGELOG.md`: turn `[Unreleased]` into `[X.Y.Z] - YYYY-MM-DD`
   and add a fresh empty `[Unreleased]` section.
3. Bump `__version__` in `boorubot/__init__.py` to `X.Y.Z` and commit.
4. Confirm the commit author identity and remote are correct:
   ```bash
   git log -1 --format='%an <%ae>'
   git remote -v
   ```
5. Tag and push:
   ```bash
   git tag -a vX.Y.Z -m "vX.Y.Z"
   git push origin main
   git push origin vX.Y.Z
   ```
6. Watch the **Publish container image** GitHub Actions workflow. On success,
   verify the tags at `ghcr.io/nihil-vt/moekey`:
   - `X.Y.Z`
   - `X.Y`
   - `latest`
   Make sure the `moekey` GHCR package visibility is **Public** so the
   one-command installer can pull it without credentials.
7. Create a GitHub Release from the tag using the matching changelog section.
8. Smoke-test the installer on a clean machine with no existing bot, then run it
   again to confirm it detects the existing bot and does not overwrite or
   restart anything.

## Repository settings after first publish

Enable these in GitHub repository settings:

- Secret scanning and push protection
- Private vulnerability reporting (referenced by `SECURITY.md`)
- Branch protection on `main` requiring CI checks
- Dependabot alerts and security updates
- Actions workflow permissions restricted to the minimum needed
