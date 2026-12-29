# MoeKey

MoeKey is a small bot that fetches images from a booru (Gelbooru, Danbooru, or
Safebooru) and posts them to a Misskey account, reusing uploaded drive files
when reposting.

## Install with one command

```bash
curl -fsSL https://raw.githubusercontent.com/nihil-vt/MoeKey/main/install.sh | bash
```

The installer asks for your Misskey details, booru provider credentials, and
search tags using a reviewable wizard: secrets are shown as `*` while typing,
and before anything is written you can reveal/hide secrets or edit any answer
without restarting. Misskey can be entered as a plain domain such as
`loli.rodeo`; HTTPS and clean trailing slashes are applied automatically. Once
confirmed, it writes a private configuration directory under `~/.moekey/<name>`,
validates the settings, pulls or builds the image, and starts the bot.

If an existing MoeKey bot is detected, the installer **does not overwrite or
restart it**. It lists what it found and shows the management commands instead.
To add a separate bot alongside existing ones:

```bash
moekey install --name second-bot
```

### Managing bots

The bootstrap installs a small `moekey` command in `~/.local/bin`. If that
directory is not already on your `PATH`, it offers to add it to your shell
startup file (bash, zsh, fish, or `.profile`); noninteractive installs can set
`MOEKEY_ADD_TO_PATH=1` to do this automatically.

```bash
moekey list                 # Show discovered bots and config paths
moekey status [name]        # Container state and health
moekey logs -f [name]       # Follow logs
moekey start [name]
moekey stop [name]          # Stops only; removes nothing
moekey restart [name]
moekey update [name]        # Managed installs: pull + validate before restarting
moekey edit [name]          # Open settings in $EDITOR
```

If only one bot exists, `[name]` is optional. Existing manually installed
Compose bots are also listed and can be started, stopped, restarted, and viewed
without changing their files, configuration, or volumes. Automatic `update` is
limited to bots created by `moekey install`.

If the published image cannot be pulled (for example because the GHCR package
is private), the installer automatically downloads the MoeKey source and builds
the image locally. That fallback needs `curl`, `tar`, and Docker. Set
`MOEKEY_BUILD_FROM_SOURCE=1` to skip the registry pull and always build locally.
Bots installed this way are rebuilt from source by `moekey update`.

## Manual install (Docker Compose)

```bash
$EDITOR settings.yml
docker compose build
docker compose run --rm misskey-booru-bot python bot.py --check
docker compose up -d
```

`settings.yml` is tracked and preconfigured with defaults and blank fields for
your credentials and search tags. There is no `.env` file, no copy step, no
host directory to prepare, and no file ownership to fix.

**Never commit real credentials to `settings.yml`.** Enable the local
pre-commit guard once per clone; CI runs the same check:

```bash
git config core.hooksPath .githooks
```

Required fields to edit in `settings.yml`:

| Field | What to enter |
| --- | --- |
| `misskey.instance_url` | Base URL of your Misskey instance, e.g. `https://misskey.io` |
| `misskey.token` | API token for the bot account |
| `booru.provider` | `gelbooru`, `danbooru`, or `safebooru` |
| Provider credentials | Gelbooru: `api_key` + `user_id`; Danbooru: optional username + API key; Safebooru: none |
| `booru.searches[].tags` | At least one search tag to post from |

The `--check` command validates `settings.yml` without posting anything and
prints a summary with secrets omitted. Follow the logs with
`docker compose logs -f`.

The bot posts immediately on startup, then sleeps for
`schedule.interval_hours` between posts. If nothing could be posted, it retries
after at most 5 minutes.

To run a single cycle and exit (exit code `0` if a post was made, `1`
otherwise):

```bash
docker compose run --rm misskey-booru-bot python bot.py --once
```

### Docker state

Docker stores posted IDs and Misskey drive file IDs in a named volume
(`bot-state`) mounted at `/data`. The container runs as non-root UID 1000 and
owns that volume automatically.

Back up the state while the container is running:

```bash
docker compose exec misskey-booru-bot cat /data/state.json > state-backup.json
```

Restore a backup (then restart the bot so it reloads state):

```bash
docker compose exec -T misskey-booru-bot sh -c 'cat > /data/state.json' < state-backup.json
docker compose restart misskey-booru-bot
```

For RunPod, copy the backup file to `/runpod-volume/state.json` (or your
configured `STATE_FILE` path) and restart the Pod.

Reset state (warning: this deletes the history used to avoid reposting the same
images):

```bash
docker compose down -v
```

## RunPod Pod

The bot also runs as a long-lived **RunPod Pod** (CPU is sufficient; no GPU or
exposed port is needed). Use a Pod rather than Serverless, because the bot runs
a continuous post/sleep loop and needs persistent state across restarts.

1. Use the prebuilt image or build and push your own.

   Tagged releases publish multi-arch (`amd64`/`arm64`) images to GHCR:

   ```text
   ghcr.io/nihil-vt/moekey:latest
   ```

   Version tags such as `v1.2.0` also publish `1.2.0` and `1.2` tags. Use that
   image directly in RunPod once available, or build and push a custom image:

   ```bash
   docker build -t <registry-user>/moekey:latest .
   docker push <registry-user>/moekey:latest
   ```

2. Create a network/persistent volume and place a filled-in copy of
   `settings.yml` in it (keep real values out of git). Make sure the volume is
   writable by the container user (UID/GID 1000), for example from a RunPod
   terminal:

   ```bash
   chown -R 1000:1000 /runpod-volume
   ```

3. Create a Pod using that image with the volume mounted at `/runpod-volume`
   (or your chosen mount path), and set these environment variables:

   ```text
   SETTINGS_FILE=/runpod-volume/settings.yml
   STATE_FILE=/runpod-volume/state.json
   ```

   Keep the image's default start command (`python -u bot.py`). The volume
   keeps `settings.yml` and `state.json` across Pod restarts.

4. To validate settings before running, temporarily set the Pod start command
   to `python bot.py --check` (or run it from the Pod terminal), then switch
   back to the default command.

No Docker Compose is needed on RunPod: the image reads the two paths from the
environment variables above.

## Settings reference

All user settings live in the tracked `settings.yml` at the repo root,
preconfigured with defaults and blank fields to fill in. It contains comments
explaining every field inline. Because it is tracked, never commit real
credential values; the pre-commit hook and CI check reject non-empty
credential fields.

### `misskey`

| Setting | Required | Default | Meaning |
| --- | --- | --- | --- |
| `instance_url` | yes | — | Misskey domain or base URL, without `/api` at the end. A bare domain defaults to `https://`, and trailing slashes are removed. |
| `token` | yes | — | API token for the bot account. Needs permission to create drive files and notes. |

### `booru`

| Setting | Required | Default | Meaning |
| --- | --- | --- | --- |
| `provider` | no | `gelbooru` | Active source: `gelbooru`, `danbooru`, or `safebooru`. |
| `gelbooru.api_key`, `gelbooru.user_id` | when provider is `gelbooru` | — | Gelbooru API credentials from your account options page. |
| `danbooru.username`, `danbooru.api_key` | no | empty | Optional Danbooru login and API key. Set both or leave both empty for anonymous access with lower rate limits. |
| `exclude_tags` | no | `[]` | Default excluded tags inherited by every search. Each is sent as `-tag`. |
| `rating` | no | all allowed for provider | Default ratings inherited by every search. Allowed: `general`, `sensitive`, `questionable`, `explicit` (Safebooru only allows `general`). |
| `searches` | yes | — | Non-empty list of search presets. One is chosen each cycle using weighted random selection. |

Each entry in `searches`:

| Setting | Required | Default | Meaning |
| --- | --- | --- | --- |
| `name` | no | `search-<n>` | Unique display name used in logs. |
| `tags` | yes | — | Non-empty list of search tags. Posts must match all tags. |
| `exclude_tags` | no | booru default | Tags excluded from this search. |
| `rating` | no | booru default | Ratings included for this search. |
| `weight` | no | `1` | Positive selection weight; higher values are picked more often. |
| `min_interval_hours` | no | `0` | Minimum hours between successful posts from this search. `0` means no extra cooldown. A cooling-down search is skipped until eligible; if none are eligible, the cycle waits. |

#### Supported providers

| Provider | Credentials | Ratings | Notes |
| --- | --- | --- | --- |
| `gelbooru` | API key + user ID required | All four | Uses Gelbooru DAPI; supports tag exclusions and rating filters. |
| `danbooru` | Optional username + API key | All four | Uses Danbooru JSON API; anonymous access works with lower limits. |
| `safebooru` | None | `general` only | Gelbooru-style API at `safebooru.org`. |

The unified `booru:` section replaces the older top-level `gelbooru:` layout.
If you have an old settings file, move its tags into `booru.searches`, add
`provider: gelbooru`, and move its credentials under `booru.gelbooru`.

### `media`

| Setting | Required | Default | Meaning |
| --- | --- | --- | --- |
| `max_dimension` | no | `1920` | Images are resized so their longest side fits within this many pixels. Must be a positive integer. |
| `max_file_mb` | no | `8` | Target maximum uploaded image size in MB. Compression lowers quality and then dimensions until the file fits. Must be greater than 0. |
| `jpeg_quality` | no | `85` | Starting JPEG/WebP quality from 1 to 100. |
| `max_download_mb` | no | `200` | High safety ceiling for downloads. Normal large files are still downloaded and compressed; only files above this ceiling are rejected. Must be at least `max_file_mb`. |
| `download_timeout_seconds` | no | `60` | Timeout in seconds for downloading media files. Must be greater than 0. |
| `user_agent` | no | browser-like UA | User-Agent header sent when downloading media. Must be non-empty text. |
| `providers.<name>.referer` | no | provider site URL, empty for `danbooru` | Referer header per provider (`gelbooru`, `danbooru`, `safebooru`). Set to `""` to omit the header. Danbooru should normally stay empty because its CDN rejects requests with a Referer. |
| `providers.<name>.user_agent` | no | `media.user_agent`, `MoeKey/1.0` for `danbooru` | Optional per-provider User-Agent override. Danbooru defaults to `MoeKey/1.0` because its CDN rejects browser-like User-Agents. Set to `""` to use `media.user_agent`. |

#### How media processing works

- Files are not skipped for being large. Only downloads exceeding
  `media.max_download_mb` are rejected; everything else is downloaded and
  processed before upload.
- Images larger than `media.max_dimension` on the longest side are resized
  proportionally.
- If an image is still larger than `media.max_file_mb`, compression reduces
  quality from `media.jpeg_quality` down toward 40, then shrinks dimensions in
  steps until the file fits or a minimum size is reached.
- Static RGB/grayscale images are saved as JPEG. Images with transparency are
  saved as WebP (or PNG if WebP is unavailable) with alpha preserved. Animated
  GIF/WebP images are resized frame-by-frame and saved as animated WebP,
  preserving timing and loop settings.
- Images already within both `max_dimension` and `max_file_mb` are uploaded
  unchanged.
- Videos are compressed to MP4 (H.264/AAC) with ffmpeg when available (the
  Docker image includes it), targeting the same `max_dimension` and
  `max_file_mb`. Frame rate is capped at 30 fps; resolution is scaled down to
  match the bitrate budget using two-pass encoding. A **480p short-side quality
  floor** is preserved (sources below 480p are never upscaled): if hitting
  `max_file_mb` would require going below 480p, the video keeps 480p quality
  and may exceed the size target instead of becoming heavily distorted. If
  ffmpeg is unavailable or fails, the original is uploaded with a warning
  instead of dropping the post.
- Provider-appropriate `Referer` headers, timeout, and User-Agent are used for
  downloads (configurable under `media` and `media.providers`).
- Output filenames, extensions, and MIME types are updated to match the
  processed format. If Pillow cannot decode an image, the original is uploaded
  with a warning instead of dropping the post.
- Check your Misskey instance's maximum upload size and keep
  `media.max_file_mb` at or below it.

### `posting`

| Setting | Required | Default | Meaning |
| --- | --- | --- | --- |
| `visibility` | no | `public` | Misskey note visibility: `public`, `home`, or `followers`. |
| `spoiler` | no | `false` | When `true`, add a Misskey content warning/spoiler (`NSFW`) to notes whose rating is in `spoiler_ratings`. Images are still marked sensitive independently via the drive-file `isSensitive` flag. |
| `spoiler_ratings` | no | all sensitive ratings | Ratings that receive the note spoiler when `spoiler: true`. Any subset of `general`, `sensitive`, `questionable`, `explicit`; default `sensitive`, `questionable`, `explicit`. |
| `caption_template` | no | `Sauce: {source}\n{hashtags}` | Caption template with placeholders `{source}`, `{hashtags}`, `{tags}`, `{rating}`, `{id}`. Lines whose placeholder is empty are omitted. |
| `max_hashtags` | no | `10` | Maximum hashtags generated for `{hashtags}`; `0` disables them. When character prioritization is enabled, all character hashtags are included even if they exceed this limit. |
| `prioritize_character_hashtags` | no | `false` | When `true`, put all character tags first as hashtags and keep every one of them, filling remaining slots with general tags. Requires hashtags to be enabled and `{hashtags}` to be used in a template. |
| `max_caption_chars` | no | `3000` | Maximum caption length in characters; longer captions are truncated with an ellipsis. Must be a positive integer. |
| `max_alt_text_chars` | no | `1500` | Maximum drive-file alt text length in characters; longer text is truncated. Must be a positive integer. |
| `exclude_hashtags` | no | common metadata tags | Tag names excluded from hashtags and `{tags}`. |
| `alt_text_template` | no | empty | Optional drive-file alt text template using the same placeholders. |

#### Sensitivity vs. note spoiler

- **Drive file sensitivity**: `sensitive`, `questionable`, and `explicit` media
  uploads are always marked with Misskey's drive-file `isSensitive` flag. This
  is independent of note-level spoilers.
- **Note spoiler**: disabled by default (`posting.spoiler: false`). When
  `posting.spoiler: true`, notes with a rating listed in `spoiler_ratings`
  receive a Misskey content warning (`cw: "NSFW"`). You can choose any subset
  of ratings, e.g. only `questionable` and `explicit`.
- `posting.content_warning` was removed; migrate to `spoiler` and
  `spoiler_ratings`.

#### Captions, hashtags, and alt text

Every post (including video/media posts) uses `posting.caption_template`. The
default is:

```yaml
caption_template: |-
  Sauce: {source}
  {hashtags}
```

Available placeholders:

| Placeholder | Meaning |
| --- | --- |
| `{source}` | Cleaned post source URL; empty if the post has none. |
| `{hashtags}` | Generated space-separated hashtags such as `#tag1 #tag2`. |
| `{tags}` | Filtered post tags as a comma-separated list without `#`. |
| `{rating}` | `general`, `sensitive`, `questionable`, or `explicit`. |
| `{id}` | Provider post ID. |

Behavior:

- Hashtags come from the post's tags as `#tag`. Tags listed in
  `exclude_hashtags` are removed, and only valid hashtag tokens (letters,
  digits, underscores, including Unicode) are included; tags with punctuation
  such as parentheses or colons are skipped.
- `{hashtags}` is capped at `max_hashtags` entries. Set `max_hashtags: 0` to
  disable hashtags.
- When `prioritize_character_hashtags: true`, character tags are emitted first
  and every character hashtag is kept, even if there are more than
  `max_hashtags`. General tags fill any remaining slots. Character tags that
  cannot be represented verbatim as Misskey hashtags are normalized to
  underscores. Danbooru character tags come from the post response;
  Gelbooru/Safebooru character categories are looked up and cached, with
  graceful fallback if the lookup fails. Explicit `exclude_hashtags` still
  apply, and `max_hashtags: 0` or a template without `{hashtags}` still disables
  hashtags completely.
- If a placeholder resolves to empty, any line containing it is omitted. With
  the default template, posts without a source or usable tags won't leave empty
  `Sauce:` or hashtag lines.
- `alt_text_template` supports the same placeholders and sets the Misskey
  drive-file alt text/description. Leave it empty to disable alt text.

Examples:

```yaml
# Full tag list and source, with no hashtags
posting:
  caption_template: |-
    {tags}
    Source: {source}
  max_hashtags: 0

# Alt text like "tag1, tag2 (general)"
  alt_text_template: "{tags} ({rating})"
```

### `drive`

| Setting | Required | Default | Meaning |
| --- | --- | --- | --- |
| `organize` | no | `false` | Organize bot uploads into Misskey Drive folders (best effort). Requires token permission to create folders and update drive files. |
| `root_folder` | no | `booru-bot` | Root folder name. Must be non-empty text without `/`. |
| `backfill_existing` | no | `true` | On startup, organize existing tracked drive files that aren't organized yet. Resumable and safe to interrupt. |

When enabled, uploads are placed under:

```text
<root_folder>/<rating>/<photos|videos>
```

Ratings are `general`, `sensitive`, `questionable`, and `explicit`. New uploads
use their exact post rating. Existing tracked files without a recorded rating
use the boolean fallback: `isSensitive=false` → `general`, `isSensitive=true` →
`sensitive`. Folder/move failures only log a warning and never block posting;
unrelated drive files are never touched. Folder IDs and organized file IDs are
cached in state.

### `state`

| Setting | Required | Default | Meaning |
| --- | --- | --- | --- |
| `max_file_ids` | no | `0` | Maximum number of cached Misskey drive file IDs to keep. `0` means unlimited. When exceeded, the oldest cached drive IDs are dropped; posted IDs are always kept to prevent duplicate posts. |

State also records per-search last-posted timestamps for `min_interval_hours`
cooldowns, SHA-256 hashes of processed uploads for duplicate-image skipping,
file ratings, organized file IDs, and cached drive folder IDs. These are
managed automatically in `state.json`.

### `schedule`

| Setting | Required | Default | Meaning |
| --- | --- | --- | --- |
| `interval_hours` | no | `1` | Hours between posts. Decimals are allowed (`0.25` = every 15 minutes). Must be greater than 0. |
| `repost_when_empty` | no | `true` | If every fetched post was already posted, repost a stored drive file from Misskey. Set to `false` to wait instead. |

### Preview and operations commands

```bash
# Validate settings and print a safe summary
docker compose run --rm misskey-booru-bot python bot.py --check

# Fetch one page for each configured search without downloading or posting
docker compose run --rm misskey-booru-bot python scripts/check_providers.py

# Preview one candidate post and caption without downloading or posting
docker compose run --rm misskey-booru-bot python bot.py --dry-run

# Post one cycle and exit
docker compose run --rm misskey-booru-bot python bot.py --once

# Organize tracked existing drive files once and exit (works even if organize is off)
docker compose run --rm misskey-booru-bot python bot.py --organize-drive

# Print the bot version
docker compose run --rm misskey-booru-bot python bot.py --version
```

- Edit `settings.yml` while the bot is running: changes are picked up
  automatically, or immediately with
  `docker compose kill -s HUP misskey-booru-bot`. Invalid edits are logged and
  the previous settings stay active.
- The image includes a Docker `HEALTHCHECK` based on a heartbeat file written
  next to `state.json`; it becomes unhealthy if cycles stop completing.

### Advanced path overrides

Container defaults are `/config/settings.yml` and `/data/state.json`. Set
`SETTINGS_FILE` and/or `STATE_FILE` environment variables to override them
(used by the RunPod setup above).

## Behavior notes

- Each cycle picks a weighted random eligible search preset (respecting
  per-search `min_interval_hours` cooldowns) and fetches a random page from the
  active provider.
- Persists posted IDs, drive file IDs, search cooldown times, and media hashes
  atomically in `state.json`, keyed by `provider:id`. Legacy numeric Gelbooru
  state entries are migrated to `gelbooru:<id>` automatically.
- Skips candidates whose processed upload bytes match a previously posted
  SHA-256 hash and tries the next candidate.
- Tries the next unposted candidate in the same cycle when a candidate's media
  is rejected or fails to decode; instance/auth/network errors still abort the
  cycle.
- Cleans up a newly uploaded Misskey drive file if note creation fails, so
  failed posts don't leave orphaned uploads. Reused drive files are never
  deleted.
- Reuses previously uploaded drive files when reposting, and re-uploads
  automatically if a stored drive file is stale.
- Truncates captions and alt text to configured character limits before
  posting.
- When `drive.organize` is enabled, places new uploads under
  `<root_folder>/<rating>/<photos|videos>` and automatically backfills tracked
  existing files on startup (or on demand with `--organize-drive`). Drive
  organization is best effort and never blocks posting.
- Resizes and recompresses Pillow-supported images before upload to fit
  `media.max_dimension` and `media.max_file_mb`: static images become JPEG,
  transparency-preserving images use WebP/PNG, and animated GIF/WebP files are
  resized and preserved as animated WebP. Small images already within both
  targets are left untouched. Videos are compressed to MP4 with ffmpeg when
  available, falling back to the original if encoding fails.
- Files are not skipped for being large: only downloads above the high
  `media.max_download_mb` safety ceiling are rejected.
- Retries transient Misskey upload/note failures with backoff and
  `Retry-After` support.
- Scrubs configured credentials from all log output.
- Invalid or placeholder settings produce direct instructions instead of a
  traceback.

## Security notes

- `settings.yml` is tracked with blank defaults. Fill in your local copy, but
  never commit real tokens, keys, user IDs, or your private instance URL. The
  included `.githooks/pre-commit` hook and CI check reject non-empty credential
  fields and instance URLs; enable the hook with
  `git config core.hooksPath .githooks`.
- CI also runs a gitleaks scan across the repository with an allowlist for
  deliberately fake test fixtures.
- Docker excludes `settings.yml` from the image build context and mounts the
  project read-only at `/config` only to read it; secrets are not baked into
  images.
- The Compose service runs hardened: read-only root filesystem, `/tmp` tmpfs,
  dropped capabilities, and `no-new-privileges`.
- Logs redact the Misskey token, booru API key, user ID, and Danbooru
  credentials before output.
- Report security issues privately as described in [SECURITY.md](SECURITY.md).

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) for local test/lint setup and pull
request guidelines, and [RELEASING.md](RELEASING.md) for the release process.

## License

MIT — see [LICENSE](LICENSE).
