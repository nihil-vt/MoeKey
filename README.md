# misskey-booru-bot

A small bot that fetches images from Gelbooru and posts them to a Misskey
account, reusing uploaded drive files when reposting.

## Features

- Fetches a random page of Gelbooru posts matching configured tags, exclusions,
  and ratings.
- Posts one image per scheduled interval, or once with `--once`.
- Uploads images to the Misskey drive as sensitive when the rating is
  `sensitive`, `questionable`, or `explicit`.
- Reuses previously uploaded drive files when all fetched posts have already
  been posted, and re-uploads automatically if a stored drive file is stale.
- Persists posted IDs and drive file IDs atomically in `state.json`.
- Preserves animated GIFs, transparency, and videos; only oversized static
  RGB/grayscale images are resized and converted to JPEG.
- Redacts configured credentials from all log output.

## Configuration

Deployment data lives in a `data/` directory (default `/data` in Docker):

| File | Purpose |
| --- | --- |
| `data/config.yml` | Tags, ratings, Misskey instance URL, schedule, media limit |
| `data/.env` | `MISSKEY_TOKEN`, `GELBOORU_API_KEY`, `GELBOORU_USER_ID` |
| `data/state.json` | Generated state; do not edit or commit |

Start from the examples and fill in your values:

```bash
mkdir -p data
cp config.example.yml data/config.yml
cp .env.example data/.env
```

Set the data directory for local runs with `DATA_DIR` (defaults to `/data`).

### `config.yml` reference

```yaml
gelbooru:
  tags:
    - your_tag_here       # required, non-empty list of tag strings
  exclude_tags: []         # tags prefixed with "-" in the Gelbooru query
  rating:                  # subset of general/sensitive/questionable/explicit
    - general
    - sensitive
    - questionable
    - explicit
  max_download_mb: 25      # reject larger downloads

misskey:
  instance_url: https://misskey.example.com  # required http(s) URL

schedule:
  interval_hours: 1        # positive number
  repost_when_empty: true  # repost a stored drive file when nothing is new
```

When a rating subset is configured, the bot adds `rating:<name>` filters to
the Gelbooru query as well as filtering the returned posts.

The Misskey token needs permission to create drive files and notes. The
Gelbooru API key and user ID are available from your Gelbooru account options.

## Running with Docker Compose

```bash
mkdir -p data
cp config.example.yml data/config.yml
cp .env.example data/.env
# edit data/config.yml and data/.env

# The container runs as UID/GID 1000. Make the bind mount writable by that user:
sudo chown -R 1000:1000 data

docker compose up -d --build
docker compose logs -f
```

The bot posts immediately on startup, then sleeps for `schedule.interval_hours`
between posts. If nothing could be posted, it retries after at most 5 minutes.

To run a single cycle and exit (exit code `0` if a post was made, `1`
otherwise):

```bash
docker compose run --rm misskey-booru-bot python bot.py --once
```

## Local development

Requires Python 3.11+.

```bash
python -m venv .venv
. .venv/bin/activate
pip install -r requirements-dev.txt

# Point the bot at a local data directory containing config.yml and .env
DATA_DIR=./data python bot.py --once

ruff check .
pytest -q
```

## Security notes

- `data/.env` contains secrets and `data/state.json` contains account-specific
  drive IDs. Keep the entire `data/` directory out of version control; it is in
  `.gitignore`.
- Logs scrub the Misskey token, Gelbooru API key, and user ID before output.
- Only commit the placeholder examples (`config.example.yml`, `.env.example`).

## License

MIT — see [LICENSE](LICENSE).
