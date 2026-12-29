# Changelog

All notable changes to this project will be documented in this file. The
format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

### Added

- One-command installer (`install.sh`) plus `moekey` manager CLI for new and
  existing Docker bots, including discovery, status, logs, start/stop/restart,
  safe updates, and multi-instance installs without overwriting existing files.
  The installer can add `~/.local/bin` to the shell `PATH` after confirmation,
  falls back to a local source build when the prebuilt image is unavailable,
  and provides a review/edit wizard with masked secret input. Misskey domains
  are accepted without a scheme and normalized to `https://` automatically.
- Optional `posting.prioritize_character_hashtags` to include all character
  tags first as Misskey hashtags.

### Fixed

- Danbooru downloads now omit the `Referer` header and use a `MoeKey/1.0`
  User-Agent by default, avoiding 403 responses from the Danbooru CDN.
- CI gitleaks installation now downloads the archive under the filename expected
  by the published checksum file.

## [0.1.0] - 2026-12-24

### Added

- `--version` CLI flag and package version.
- Posting reliability: retry the next candidate when a candidate's media
  fails, clean up newly uploaded drive files when note creation fails, and
  configurable caption/alt-text character limits.
- Optional `state.max_file_ids` pruning plus state backup/restore instructions.
- Content features: per-search `min_interval_hours` cooldowns, SHA-256
  deduplication of processed uploads, provider-aware download headers/timeout/
  User-Agent settings, and ffmpeg video compression (H.264/AAC MP4) in the
  Docker image with upload-original fallback.
- Optional Misskey Drive organization (`drive:` settings): exact-rating and
  photos/videos folders, best-effort upload placement, resumable automatic
  backfill for tracked files, folder/state caching, and `--organize-drive`.
- Quality-aware video encoding: 30fps cap, bitrate-budget resolution scaling,
  480p short-side quality floor with controlled oversize, and two-pass H.264
  encoding to avoid bitrate-starved distorted videos.
- Security hardening: settings guard now also blocks private instance URLs,
  gitleaks CI secret scanning with checksum-verified binary, SHA-pinned GitHub
  Actions, and a read-only/capability-dropped Compose container.
- Non-posting provider smoke-check script: `scripts/check_providers.py`.
- CI Docker job that validates Compose config, builds the image, and runs
  container `--check`/`--healthcheck` smoke tests.
- `RELEASING.md` release checklist and post-publish repository settings guide.
- Preconfigured tracked `settings.yml` with defaults prefilled and blank
  credential/tag fields, so no copy step is needed.
- Credential-commit guard: `.githooks/pre-commit`, reusable
  `scripts/check_settings_safe.py`, and a matching CI check that reject real
  credentials in tracked `settings.yml`.
- Single self-documenting `settings.yml` file with inline explanations and
  placeholder validation; Docker Compose and RunPod Pod deployment instructions.
- Unified `booru:` settings with weighted search presets, inherited defaults,
  and per-search overrides.
- Gelbooru, Danbooru (optional credentials), and Safebooru providers with a
  normalized post format and provider-scoped state keys.
- Posting controls: visibility, optional note spoiler (`posting.spoiler` +
  `posting.spoiler_ratings`), caption templates, hashtag limits/exclusions, and
  optional drive-file alt text. Drive-file sensitivity is always applied based
  on rating and does not add a note-level content warning unless spoiler is
  enabled.
- `media:` settings for space-efficient uploads: resize/recompress all
  Pillow-supported images (static, transparent, and animated) to fit a maximum
  dimension and target file size before upload.
- Operations commands: `--dry-run`, `--healthcheck`, automatic live settings
  reload (plus `SIGHUP`), atomic heartbeat file, and Docker `HEALTHCHECK`.
- Misskey request retries with backoff and `Retry-After` support.
- GHCR multi-arch image publishing workflow, Dependabot, dependency auditing,
  coverage reporting, contribution/security guides, and issue/PR templates.

### Changed

- Replaced the 25 MB download-skip limit with iterative image compression;
  `max_download_mb` now lives under `media` as a high safety ceiling only.
- Replaced the split `data/config.yml` + `data/.env` layout and local Python
  runtime instructions with a Docker-only workflow and named state volume.
- Replaced `gelbooru:` top-level settings with `booru:` (`provider`,
  credentials, defaults, and `searches`). Legacy numeric state IDs migrate to
  `gelbooru:<id>` automatically.
- Pinned Python dependencies to tested versions and formatted the codebase
  with `ruff format`.

### Fixed

- Drive organization now trusts cached nested folder IDs and recovers stale
  folders on move errors instead of recreating duplicate folders after
  restarts.
- Secrets are scrubbed from all log output and heartbeat error fields.
- Misskey uploads validate response JSON/errors and no longer drop animated
  GIFs or transparency during image processing.
- Downloads are content-type checked and guarded by a configurable safety
  ceiling; temp files are cleaned up on failure.
