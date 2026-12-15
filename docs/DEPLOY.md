# Deploying pyks-smart-bot

This is the complete runbook: preparing the server, configuring and starting the bot, checking that everything works, and running it afterwards. Follow it top to bottom.

- **Parts 1–2** prepare the server and the configuration.
- **Part 3** builds and starts everything, with checks.
- **Parts 4–5** cover running it afterwards and fixing problems.

All commands run on the server, from the repository folder, unless a step says otherwise.

## What will be running

| Service | What it is | Memory (approx.) |
| --- | --- | --- |
| `postgres` | The database: Postgres 17, data kept in the `pgdata` volume. Reachable only from the server itself (`127.0.0.1:5432`). | 50–100 MB |
| `migrate` | Applies database migrations, then exits. Runs before the bot starts, every time. | — |
| `bot` | The Discord bot, plus a `/healthz` endpoint on `PORT` for the Docker healthcheck. | 100–150 MB, +50 MB during `!listen` |
| `clip-worker` | The separate transcription app. Its Whisper model loads only while there are clips to transcribe. | ~40–60 MB idle, ~200–350 MB while transcribing |
| `pyks_short_worker` | The separate YouTube Shorts app: checks the channel's Shorts every 30 minutes and records them. The bot posts new ones and serves `!short`. | ~40 MB |

---

## Part 1 — Prepare the server

### 1.1 Check the requirements

- **A Linux server with Docker Engine and Docker Compose v2.24 or newer** (the compose file uses `env_file: required: false`). Check with:
  ```sh
  docker --version
  docker compose version
  ```
- **Disk:** about 3 GB free, covering the images (about 0.5 GB for the bot and 0.6 GB for the clip worker, plus build cache), the model (75 MB for `tiny.en`) and the database.
- **Memory:** about 1 GB free is comfortable.
- **Outbound HTTPS** to:
  - `discord.com`, `gateway.discord.gg`, `cdn.discordapp.com` and `media.discordapp.net` (Discord)
  - your podcast feed hosts (`MAIN_FEED_RSS` / `BONUS_FEED_RSS`)
  - `huggingface.co`, for the clip worker's first model download
  - Docker Hub, `ghcr.io` and `pypi.org`, while building the images
- **Ports:** `PORT` (3000 by default) must be free on the host.

### 1.2 Get the code

```sh
git clone https://github.com/avehlies/pyks-smart-bot.git
cd pyks-smart-bot
git checkout main
git pull
```

### 1.3 Check the Discord application

Check these in the [Discord Developer Portal](https://discord.com/developers/applications) → your application → **Bot**:

1. **Privileged Gateway Intents:**
   - **Server Members Intent: ON.** Welcome messages and `!newmember` need it.
   - **Message Content Intent: ON.** `!` commands and the easter eggs need it.
   - Presence Intent isn't needed.
2. **Copy the token** for `AUTH_TOKEN`. If you ever reset the token, update `.env` and restart the bot.

The bot needs these permissions in the server:
- View Channels
- Send Messages
- Embed Links
- Attach Files
- Add Reactions
- Read Message History
- Use External Emojis
- Use Application Commands
- In voice channels, for `!listen`: Connect and Speak

If you re-invite the bot, use the scopes `bot` and `applications.commands`.

### 1.4 Find your Discord user ID

The owner-only commands (`!sync`, `!ping`, `!newmember`, `!backfillclips`) and the owner's freedom from cooldowns go to `OWNER_ID`. It defaults to `293571605081358336`. If that isn't you, get your ID: Discord → Settings → Advanced → turn on **Developer Mode**, then right-click your name → **Copy User ID**.

---

## Part 2 — Configure

### 2.1 Create `.env`

```sh
cp .env.example .env
chmod 600 .env        # it holds the bot token and passwords
```

### 2.2 Fill it in

| `.env` variable | Value |
| --- | --- |
| `AUTH_TOKEN` | Bot token |
| `OWNER_ID` | Your Discord user ID (step 1.4), or leave blank for the default |
| `YKS_GUILD_ID` | The YKS server's ID |
| `YKS_CLIP_CHANNEL_ID` | The clip channel's ID |
| `YKS_MAILBAG_CHANNEL_ID` | The mailbag channel's ID |
| `YKS_KICKSTARTER_BOT_CHANNEL_ID` | The kickstarter-bot channel's ID |
| `YKS_FOOD_CHANNEL_ID` | The food channel's ID (`682325132127371341`), where recipe links get a nyetcook.ing reply |
| `YKS_SHORTS_CHANNEL_ID` | `#yks-shit` (`672146620275621918`): the bot posts new YouTube Shorts here, and `!short` only answers here. The bot needs **Send Messages** and **Embed Links** there. |
| `MAIN_FEED_RSS` | Main podcast feed URL |
| `BONUS_FEED_RSS` | Patreon feed URL |
| `PORT` | Host port for the `/healthz` endpoint |
| `POSTGRES_PASSWORD` | **A new, strong password** (see 2.3) |
| `BOT_TIMEZONE` | Timezone for `!today` and `{days_since:...}` in simple commands. Default `America/Chicago`. |
| `WHISPER_MODEL` | `tiny.en` (recommended; see the clip worker's README for others) |
| `WHISPER_IDLE_UNLOAD_SECONDS` | `300`: free the model after 5 idle minutes |
| `GATHER_ALL_CLIPS` | Leave `false` (use `!backfillclips` if needed) |
| `BLOCKED_USER_IDS` | Comma-separated user IDs to ignore (optional) |

Leave `DATABASE_URL` as it is. Docker Compose sets the right one for its containers, and the line in `.env` is only for running the bot outside Docker.

### 2.3 Choose the Postgres password now

Set `POSTGRES_PASSWORD` **before the first start**. Postgres only reads it when it creates the `pgdata` volume, so changing it in `.env` later doesn't change the real password, and the bot can no longer log in. If you need to change it later, see Part 5.

---

## Part 3 — Build and start

### 3.1 Build the images

```sh
docker compose build
```

This takes several minutes the first time; the clip worker's speech libraries are large.

### 3.2 Start only the database and apply the migrations

```sh
docker compose up -d postgres migrate
docker compose ps -a
docker compose logs migrate
```

`postgres` should be **healthy**, and `migrate` should show **Exited (0)**. Its log should end with:
```
Running upgrade  -> fb111a7391c0, initial schema
Running upgrade fb111a7391c0 -> 0c4342cb8e82, clip retry_at
```

### 3.3 Start the bot and the workers

```sh
docker compose up -d
docker compose ps
```

After about a minute, `bot`, `clip-worker` and `pyks_short_worker` should all show **healthy**.

### 3.4 Read the startup logs

```sh
docker compose logs --tail=50 bot
docker compose logs --tail=50 clip-worker
docker compose logs --tail=50 pyks_short_worker
```

**The bot** should log, in order:
- `Connected to the database.`
- `HTTP API listening on port 3000`
- one `Loaded extension yks.bot.cogs.…` line per cog
- `Logged in as <bot name> (…) in N guild(s)`

If `MAIN_FEED_RSS` / `BONUS_FEED_RSS` are empty, it also logs a warning that the new-episode watcher is disabled.

**The clip worker** should log `Clip worker ready; queue: {...}`, showing how many clips are in each status. If any are `pending`, it continues with `Starting the transcription process.` and `Loaded Whisper model tiny.en …`; the first time, loading includes downloading the model into the `whisper-models` volume. After that come `Transcribing clip …` and `Clip … done` lines. With an empty queue it just waits; that's normal.

**The short worker** should log `Short worker ready; scanning @YourKickstarterSucks every 30 minutes.`, then `Found 48 new short(s): …` on its first scan. **Nothing is posted on the first scan**: the shorts already on the channel are recorded as not to be posted, and the bot only posts ones uploaded after that. When it does, the bot logs `Posted short …`. A `Couldn't read the RSS feed` or `Couldn't read the Shorts page` warning means one of its two sources failed; it carries on with the other.

### 3.5 Register the slash command

In any channel, as the owner:

```
!sync
```

The bot replies `Synced 1 command(s) globally.` It can take a while for `/findtheclimp` to show up for everyone. To use it straight away in the current server, send `!sync here`.

### 3.6 Smoke-test everything

Use a member account that isn't the owner; the owner skips cooldowns, which can hide problems.

| Try | Expect |
| --- | --- |
| `!ping` (as the owner) | `Pong. Gateway … ms, database ok (… ms).` |
| `!help` | Help embed with the three categories |
| `!help other` | List of other commands, mentioning the clip channel |
| `!bongo` | `https://ghostbongo.bigcartel.com` |
| `garm` (just the word) | The bot replies `garm` (at most once per 3 hours per server) |
| `!mug` | One of the mug pictures |
| `!burgy` | `Burgy left N days ago.` |
| `!latest` | Two embeds: the newest main episode and the newest Patreon-only episode |
| `!today` | Episodes released on this date in past years, or `Nothing happened on this date.` |
| `!best` | `Top N Episodes` |
| `!topmail` | Top mailbag messages from the last 30 days, or the "No mailbag messages…" line |
| `!topks` | Top kickstarters, if there are any |
| `!climp` | A random clip from the clip channel |
| `!short` in `#yks-shit` | A reply to you with a random YKS YouTube Short link (Discord shows its preview). In any other channel, no reply. |
| `/findtheclimp` + a word from a known clip | Suggestions appear; picking one shows a private preview with **Post it** / **Don't post it** |
| Join a voice channel, `!listen play 1` | `Downloading episode...`, then the bot joins and a **Now playing** embed with ⏸ ⏹ ▶️ appears. Try ⏸, then ▶️, then `!listen stop`. |
| `!newmember <your user ID>` (as the owner) | Usually nothing: you've already been welcomed, and each member is only welcomed once per server. To see the welcome image, use the ID of a member who joined recently, or run it on a test server. |
| `!welcome` twice (as a mod) | `Welcome message disabled.` then `Welcome message enabled.` (leave it enabled) |

### 3.7 Check the healthcheck endpoint

```sh
curl -i http://<this server>:<PORT>/healthz
# HTTP 200 {"ok": true, "discord": true, "disconnected_for": 0}
```

### 3.8 Record older clips

As the owner:

```
!backfillclips
```

It walks the whole clip channel's history, records any audio or video the database doesn't have yet, and ends with `Clip backfill done: N new clip(s).` Clips already recorded are skipped, so it's safe to run any time.

---

## Part 4 — Running it

### 4.1 Let the clip worker catch up

Clips without a transcript, including anything `!backfillclips` found, are queued. Follow the progress:

```sh
docker compose logs -f clip-worker
docker compose exec postgres psql -U yks -d yks -c "SELECT status, count(*) FROM clips GROUP BY status;"
```

With `tiny.en` on a typical CPU, a short clip takes a few seconds. New clips always go to the front of the queue. Once the queue is empty, the worker frees the model after `WHISPER_IDLE_UNLOAD_SECONDS`.

Clips marked `failed` have the reason in `last_error`. To retry them all:
```sh
docker compose exec postgres psql -U yks -d yks -c "UPDATE clips SET status='pending', attempts=0, retry_at=NULL WHERE status='failed';"
```

### 4.2 Watch the first day

```sh
docker compose ps        # all running; bot, clip-worker and pyks_short_worker "healthy"
docker stats --no-stream # memory per container
docker compose logs --since 1h bot | grep -E "ERROR|WARNING"
```

When the next episode comes out, check that it's announced once, in the `!rssChannel` channel, with the "oh no they did another" reactions.

### 4.3 Set up backups

Back up Postgres daily. For example, add this to the server's crontab (`crontab -e`), adjusting the path:

```cron
15 4 * * * cd /path/to/pyks-smart-bot && docker compose exec -T postgres pg_dump -U yks -d yks --format=custom > backups/yks-$(date +\%F).dump && find backups -name 'yks-*.dump' -mtime +14 -delete
```

Create the `backups` folder first (`mkdir backups`). To restore a backup, with the bot and worker stopped:

```sh
docker compose stop bot clip-worker pyks_short_worker
docker compose exec -T postgres pg_restore -U yks -d yks --clean --if-exists < backups/yks-YYYY-MM-DD.dump
docker compose up -d
```

### 4.4 Update to a new version

```sh
git pull
docker compose up -d --build
```

Database migrations run automatically through the `migrate` service before the bot starts. After an update that changes slash commands, send `!sync` again.

---

## Part 5 — Troubleshooting

| Symptom | Likely cause and fix |
| --- | --- |
| The bot is online but ignores `!` commands | **Message Content Intent** is off (step 1.3). Turn it on, then `docker compose restart bot`. |
| No welcome messages | **Server Members Intent** is off, `!welcome` was toggled off, or the server has no system channel set (Server Settings → Overview → System Messages Channel). |
| Every command is answered twice | Another process is running with the same `AUTH_TOKEN`. Stop it. |
| `/findtheclimp` doesn't appear | Run `!sync`. Global registration can take a while; `!sync here` is instant for the current server. |
| `!sync` / `!ping` do nothing | `OWNER_ID` isn't your user ID (step 1.4). Fix it in `.env`, then `docker compose up -d bot`. |
| `bot` exits with `password authentication failed` | `POSTGRES_PASSWORD` was changed after the database was created (step 2.3). Either put the old value back, or change the real password: `docker compose exec postgres psql -U yks -d yks -c "ALTER USER yks PASSWORD 'new-password';"`, then `docker compose up -d`. |
| `migrate` fails | Read `docker compose logs migrate`. It's usually the same password problem, or Postgres not being healthy yet; run `docker compose up -d migrate` again. |
| `bind: address already in use` on port 3000 | Something else is using `PORT`. Stop it, or set a different `PORT` in `.env`. |
| `bot` shows `unhealthy` | `docker compose logs bot`. The HTTP API didn't start, the process is stuck, or the bot has been disconnected from Discord for over 2 minutes (`/healthz` answers 503 with `"discord": false`). `curl localhost:$PORT/healthz` on the server shows which. |
| `clip-worker` shows `unhealthy` | `docker compose exec clip-worker yks-clip-worker-health` says why. `docker compose logs clip-worker` shows a warning: the database check failed, or no progress for too long (a clip stuck past `TRANSCRIBE_TIMEOUT_SECONDS`). Restart it with `docker compose restart clip-worker`. |
| `pyks_short_worker` shows `unhealthy` | It can't reach the database: `docker compose logs pyks_short_worker`. (YouTube being down doesn't make it unhealthy.) |
| New shorts aren't posted | Posting is the bot's job: `docker compose logs bot` showing `Couldn't post short …` means Discord refused it (often missing **Send Messages** in `YKS_SHORTS_CHANNEL_ID`), and it's retried every minute. If the short isn't in the table at all, check `docker compose logs pyks_short_worker`: if both YouTube sources fail, YouTube may have changed its pages; see [short-worker/README.md](../short-worker/README.md). |
| The clip worker logs `AUTH_TOKEN is not set` | `.env` is missing the token, or isn't next to `docker-compose.yml`. |
| Many clips fail with `Discord API error … HTTP 403` | The bot can't read the clip channel. It needs **View Channel** and **Read Message History** there. |
| The clip worker can't download the model | The server can't reach `huggingface.co`. Allow it, at least for the first start; after that the model is cached in the `whisper-models` volume. |
| The new episode wasn't announced | No `!rssChannel` is set (check `SELECT * FROM guild_settings;`), the feed URLs are wrong, or the episode was more than 7 days old when the bot first saw it. `SELECT * FROM episode_announcements ORDER BY created_at DESC LIMIT 10;` shows what was queued: `message_id` is set once it's posted. With `claimed_at` empty it's still waiting (retried every 5 minutes for 24 hours; the bot's log says why). With `claimed_at` set but no `message_id`, Discord failed mid-post, and it isn't retried because it may have gone out. A numbered episode that reaches Patreon before the main feed is held for up to 24 hours. |
| `!listen` says `Failed to join the voice channel` | The bot is missing Connect/Speak in that channel, or voice traffic is blocked. Voice uses UDP to Discord's voice servers, so the server must allow outbound UDP. |

To get help, include `docker compose ps -a` and the last 100 lines of `docker compose logs <service>`.
