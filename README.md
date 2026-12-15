# pyks-smart-bot

A Python rewrite of [yks-smart-bot](https://github.com/avehlies/yks-smart-bot), the Your Kickstarter Sucks Discord bot. See [PLAN.md](PLAN.md) for the roadmap.

## Running with Docker

```sh
cp .env.example .env   # then fill in AUTH_TOKEN and the IDs
docker compose up --build
```

This starts Postgres, applies migrations (`migrate` service), the bot, the **clip worker** and the **short worker**. The clip worker is a separate application that transcribes clips for `/findtheclimp`; see [clip-worker/README.md](clip-worker/README.md). The first time the worker starts, it downloads its speech model (about 75 MB for `tiny.en`) into the `whisper-models` volume. The short worker (the `pyks_short_worker` service) watches the show's YouTube Shorts and records them; the bot posts new ones in `YKS_SHORTS_CHANNEL_ID` and serves `!short`. See [short-worker/README.md](short-worker/README.md).

After the first deploy (and whenever slash commands change), send `!sync` as the bot owner to register `/findtheclimp`. Global registration can take a while to appear; `!sync here` registers it in the current server instantly.

## Deploying

See **[docs/DEPLOY.md](docs/DEPLOY.md)** for the full runbook:
- server requirements and Discord settings
- `.env`
- first start, with checks
- backups, updates and troubleshooting

## Local development

Requires Python 3.12+ and [uv](https://docs.astral.sh/uv/).

```sh
uv sync                               # the bot only; add --all-packages for the workers too
docker compose up -d postgres         # or point DATABASE_URL at your own Postgres
uv run alembic upgrade head
uv run yks-bot
```

The repository is a [uv workspace](https://docs.astral.sh/uv/concepts/projects/workspaces/): the bot is the root package (`src/yks`), the clip worker is `clip-worker/` (`yks_clip_worker`), the short worker is `short-worker/` (`yks_short_worker`), and the code the two workers share (settings, heartbeat, healthcheck) is `worker-common/` (`yks_worker_common`). They share one `uv.lock` but are installed into separate images, and the workers never import bot code.

In the Discord Developer Portal, the bot needs the **Server Members** and **Message Content** privileged intents enabled.

### Tests and linting

```sh
uv run ruff check . && uv run ruff format --check .
# Database tests run against a throwaway database (its schema is dropped and rebuilt):
TEST_DATABASE_URL=postgresql://yks:yks@localhost:5432/yks_test uv run pytest
```

Without `TEST_DATABASE_URL`, the database tests are skipped.

### Continuous integration

`.github/workflows/ci.yml` runs on every push to `main` and on every pull request:

- **Lint:** `ruff check` and `ruff format --check`.
- **Tests:** applies the migrations to a Postgres service container, runs `alembic check` (fails if the models changed without a migration), then runs `pytest` for the bot and both workers.
- **Docker build:** builds the bot, clip-worker and short-worker images (without pushing), and checks that each contains only its own application.

### Adding a simple command

Fixed-response commands (`!music`, `!mug`, the regex easter eggs, ...) are entries in [`config/simple_commands.yaml`](config/simple_commands.yaml), with no Python changes needed; the top of that file lists every option. Put any images in `assets/`. The bot reads the file at startup, so restart it after an edit. `uv run pytest tests/test_simple_commands.py` checks the file: that it's valid, that ids and aliases are unique, and that every image exists and is under Discord's 10 MB upload limit.

The file is baked into the Docker image. To change commands without rebuilding, mount your own copy and point `SIMPLE_COMMANDS_FILE` at it.

### Database migrations

After changing `src/yks/db/models.py`:

```sh
uv run alembic revision --autogenerate -m "describe the change"
uv run alembic upgrade head
```

Review the generated file in `migrations/versions/` before committing.

## Layout

```
src/yks/
  config.py             settings from environment / .env
  feeds.py              podcast RSS fetching, parsing and caching
  db/                   SQLAlchemy models, engine, and queries (guilds, state, votes, tallies)
  bot/
    client.py           bot class: prefix, intents, global checks, extension loading
    checks.py           per-user cooldowns and per-guild rate gate
    triggers.py         regex "easter egg" triggers on ordinary messages
    simple_commands.py  loads config/simple_commands.yaml and sends its responses
    welcome_image.py    the "JF has blessed your timeline" image (Pillow)
    episodes.py         embeds for !latest, !today and new-episode announcements
    cogs/               one module per feature
assets/                 images the bot posts, plus the bundled DejaVu Sans font
config/                 simple_commands.yaml: the fixed-response commands
clip-worker/            the transcription sidecar (own package and tests)
short-worker/           the YouTube Shorts sidecar (own package and tests)
worker-common/          code both sidecars share: settings, heartbeat, healthcheck (own package and tests)
migrations/             Alembic migrations
tests/                  data/ holds sample RSS feeds used by the tests
```
