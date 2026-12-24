# misskey-booru-bot

A small bot that fetches images from Gelbooru and posts them to a Misskey
account, reusing uploaded drive files when reposting.

## Quick start (Docker Compose)

```bash
cp settings.example.yml settings.yml
$EDITOR settings.yml
docker compose build
docker compose run --rm misskey-booru-bot python bot.py --check
docker compose up -d
```

That is the entire setup. There is no `.env` file, no host directory to
prepare, and no file ownership to fix.

Required fields to edit in `settings.yml`:

| Field | What to enter |
| --- | --- |
| `misskey.instance_url` | Base URL of your Misskey instance, e.g. `https://misskey.io` |
| `misskey.token` | API token for the bot account |
| `gelbooru.api_key` | Your Gelbooru API key |
| `gelbooru.user_id` | Your Gelbooru user ID |
| `gelbooru.tags` | At least one search tag to post from |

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

Reset state (warning: this deletes the history used to avoid reposting the same
images):

```bash
docker compose down -v
```

## RunPod Pod

The bot also runs as a long-lived **RunPod Pod** (CPU is sufficient; no GPU or
exposed port is needed). Use a Pod rather than Serverless, because the bot runs
a continuous post/sleep loop and needs persistent state across restarts.

1. Build and push the image to a registry RunPod can pull from:

   ```bash
   docker build -t <registry-user>/misskey-booru-bot:latest .
   docker push <registry-user>/misskey-booru-bot:latest
   ```

2. Create a network/persistent volume and place your `settings.yml` in it. Make
   sure the volume is writable by the container user (UID/GID 1000), for
   example from a RunPod terminal:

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

All user settings, including credentials, live in `settings.yml` at the repo
root. It is gitignored. Start from `settings.example.yml`, which contains
comments explaining every field inline.

### `misskey`

| Setting | Required | Default | Meaning |
| --- | --- | --- | --- |
| `instance_url` | yes | — | Base URL of your Misskey instance, without `/api` at the end. Must start with `http://` or `https://`. |
| `token` | yes | — | API token for the bot account. Needs permission to create drive files and notes. |

### `gelbooru`

| Setting | Required | Default | Meaning |
| --- | --- | --- | --- |
| `api_key` | yes | — | Gelbooru API key from your account options page. |
| `user_id` | yes | — | Gelbooru user ID from your account options page. |
| `tags` | yes | — | Non-empty list of search tags. Posts must match all listed tags. |
| `exclude_tags` | no | `[]` | List of tags to exclude. Each is sent as `-tag` in the Gelbooru query. |
| `rating` | no | all four ratings | Ratings to include. Allowed values: `general`, `sensitive`, `questionable`, `explicit`. `sensitive`, `questionable`, and `explicit` posts are uploaded with Misskey's sensitive flag. |
| `max_download_mb` | no | `25` | Maximum download size in MB. Larger files are skipped. Must be greater than 0. |

### `schedule`

| Setting | Required | Default | Meaning |
| --- | --- | --- | --- |
| `interval_hours` | no | `1` | Hours between posts. Decimals are allowed (`0.25` = every 15 minutes). Must be greater than 0. |
| `repost_when_empty` | no | `true` | If every fetched post was already posted, repost a stored drive file from Misskey. Set to `false` to wait instead. |

### `posting`

| Setting | Required | Default | Meaning |
| --- | --- | --- | --- |
| `visibility` | no | `public` | Misskey note visibility: `public`, `home`, or `followers`. |
| `content_warning` | no | `questionable`/`explicit` = `NSFW` | Optional content warning text per rating (`sensitive`, `questionable`, `explicit`). Empty string disables the warning. |
| `caption_template` | no | `Sauce: {source}\n{hashtags}` | Caption template with placeholders `{source}`, `{hashtags}`, `{tags}`, `{rating}`, `{id}`. Lines whose placeholder is empty are omitted. |
| `max_hashtags` | no | `10` | Maximum hashtags generated for `{hashtags}`; `0` disables them. |
| `exclude_hashtags` | no | common metadata tags | Tag names excluded from hashtags and `{tags}`. |
| `alt_text_template` | no | empty | Optional drive-file alt text template using the same placeholders. |

### Preview and operations commands

```bash
# Validate settings and print a safe summary
docker compose run --rm misskey-booru-bot python bot.py --check

# Preview one candidate post and caption without downloading or posting
docker compose run --rm misskey-booru-bot python bot.py --dry-run

# Post one cycle and exit
docker compose run --rm misskey-booru-bot python bot.py --once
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

- Fetches a random page of Gelbooru posts matching configured tags, exclusions,
  and ratings.
- Persists posted IDs and drive file IDs atomically in `state.json`.
- Reuses previously uploaded drive files when reposting, and re-uploads
  automatically if a stored drive file is stale.
- Preserves animated GIFs, transparency, and videos; only oversized static
  RGB/grayscale images are resized and converted to JPEG.
- Scrubs configured credentials from all log output.
- Invalid or placeholder settings produce direct instructions instead of a
  traceback.

## Security notes

- `settings.yml` contains tokens and keys and is ignored by both git and
  Docker. Only commit `settings.example.yml`.
- Logs redact the Misskey token, Gelbooru API key, and user ID before output.
- Docker mounts the project read-only at `/config` only to read
  `settings.yml`; secrets are not copied into the built image.

## License

MIT — see [LICENSE](LICENSE).
