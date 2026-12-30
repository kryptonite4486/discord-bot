# LastZ Assistant

Discord bot for Last Z alliances: a modular **discord.py** bot that ingests weekly player metrics (Versus Points, Tech Contribution, HQ Level, Power, Arena Power, Kills), stores them in SQLite, and generates analytical reports on demand. Designed to run in Docker on a local Mac Studio.

## Features

- Slash commands only, via cogs (`admin`, `data`, `ingest`, `ops`, `reports`, `trivia`)
- No privileged intents: the bot can't read ordinary messages; `/ingest batch` collects messages that @mention it
- SQLite fact table `WeeklyMetrics` at `/app/data/weekly.db`, **partitioned per Discord server** (`GuildId`)
- Manual `/add`, pasted CSV/text `/ingest text`, OCR `/ingest image` / `/ingest zip` / `/ingest batch`
- Reports: weekly summary, player trends, growth, leaderboards, PNG charts
- **Server-only**: DMs are rejected; every command runs in a guild context
- Trivia matches in one channel, or across every server that joins (`/trivia`)

## Quick start (Docker)

1. Create a Discord application/bot. No privileged intents are needed; leave **Message Content Intent** off.
2. Invite the bot with `applications.commands` + `bot` scopes (View Channels, Send Messages, Embed Links, Attach Files, Read Message History).
3. Configure env:

```bash
cp .env.example .env
# edit DISCORD_TOKEN (and optional DEV_GUILD_ID / LEGACY_GUILD_ID)
# set BOT_DATA_DIR and BOT_BACKUP_DIR to absolute host paths outside the repo
mkdir -p ~/DiscordBot/data ~/Documents/DiscordBot-dataBackup
```

4. Build and run:

```bash
docker compose up --build -d
docker compose logs -f
```

Changes are tried on a second, private **testing** bot before they reach this one: see [Build, test, promote](docs/testing-bot.md).

## Data and backups

Runtime data lives **outside the repo**, so deleting or re-cloning the code never touches it:

| Host folder (`.env`) | In container | Contents |
|---|---|---|
| `BOT_DATA_DIR`, e.g. `~/DiscordBot/data` | `/app/data` | Live database `weekly.db` (+ `-wal`/`-shm` while running) |
| `BOT_BACKUP_DIR`, e.g. `~/Documents/DiscordBot-dataBackup` | `/app/backups` | Backup copies; safe to sync (e.g. iCloud) |
| `BOT_OFFSITE_BACKUP_DIR` (optional), e.g. an iCloud Drive, Dropbox or NAS folder | `/app/offsite-backups` | A second copy of each daily backup |

`docker-compose.yml` refuses to start if either variable is unset. Inside the container, the bot also refuses to start if `/app/data` isn't a mounted folder (override with `ALLOW_UNMOUNTED_DATA=1`), and disables backups if `/app/backups` isn't mounted.

**Backups.** The bot writes `weekly-YYYYMMDD-HHMMSS-daily.db` once a day (checked hourly, so restarts or a sleeping Mac delay it by at most an hour) and keeps the newest `BACKUP_KEEP` (default 14). `/ops backup` (operator only) writes a `-manual.db` copy on demand, as do the safety copies taken before renames and deletions; the newest 10 are kept. **No backup is kept longer than `BACKUP_MAX_AGE_DAYS` (default 30)**, checked hourly, except that the single newest backup is never removed, so a stretch without new backups can't leave none at all. Backups go through SQLite's `VACUUM INTO`, so they're consistent even while the bot is writing, and appear only once complete. Timestamps are UTC.

**Offsite copy (optional).** After each daily backup the bot can copy it to a second folder that leaves the machine: iCloud Drive, Dropbox, or a mounted NAS share. No cloud SDK or credentials are involved; the sync client or the mount does the moving. The same retention applies there (newest `BACKUP_KEEP` daily copies, nothing older than `BACKUP_MAX_AGE_DAYS`, checked hourly), so data deleted from the bot is gone from the offsite copies within the same 30 days. The copy is retried every hour until it succeeds, and a failure DMs the operator (see [Monitoring](#monitoring)). With Docker:

1. Create the folder on the Mac, e.g. `mkdir -p ~/Library/Mobile\ Documents/com~apple~CloudDocs/DiscordBot-offsite` (iCloud Drive) or `~/Dropbox/DiscordBot-offsite`. For a NAS, mount the share in Finder first. Docker Desktop must be allowed to share the location (Settings → Resources → File sharing; `/Users` is shared by default).
2. Set `BOT_OFFSITE_BACKUP_DIR=/Users/you/...` in `.env` (absolute path; quote it if it has spaces).
3. Uncomment the `BOT_OFFSITE_BACKUP_DIR` volume line in `docker-compose.yml`, then `docker compose up -d`.

The folder must already exist: if the drive isn't mounted the bot reports an error rather than quietly writing the "offsite" copy to the local disk. Without Docker, set `OFFSITE_BACKUP_DIR` to the folder instead.

**Don't open or copy the live `weekly.db` from the Mac while the bot is running.** The database uses WAL mode, whose locking doesn't work across Docker Desktop's VM boundary, and a plain copy can miss recent writes. Open a backup instead, or stop the bot first.

**Restore a backup:**

```bash
docker compose down
cd ~/DiscordBot/data
mkdir -p ../replaced && mv weekly.db* ../replaced/   # keep the current files, just in case
cp ~/Documents/DiscordBot-dataBackup/weekly-YYYYMMDD-HHMMSS-daily.db weekly.db
cd - && docker compose up -d
```

## Monitoring

The bot runs on a home Mac, so it watches itself and tells the operator when something breaks. Nothing here sends screenshots, OCR replies or player data anywhere: alerts name the failing part and a short reason (an HTTP status or error type).

**Outside uptime check (heartbeat).** Set `HEARTBEAT_URL` to a dead-man's-switch ping URL and the bot GETs it every 5 minutes, but only while it's connected to Discord and its database answers. If the Mac sleeps or goes offline, Docker stops, or the bot crashes or loses Discord, the pings stop and the service alerts you (email, phone push, Slack, etc.). Empty means off. To set up a free check on [healthchecks.io](https://healthchecks.io) (the free plan covers this; Better Stack and similar services work the same way):

1. Sign up and create a project, then **Add Check**.
2. Set **Period** to 5 minutes and **Grace** to 10 minutes (a sleeping Mac or a short Wi-Fi drop within the grace time won't alert).
3. Copy the check's ping URL (`https://hc-ping.com/<uuid>`) into `.env` as `HEARTBEAT_URL=...`, then `docker compose up -d`.
4. Under **Integrations**, choose how you want to be told (email is on by default).

The ping URL is a secret: anyone with it can keep your check green. The bot never logs or shows it.

**Docker healthcheck.** Every minute that the bot is connected and its database works, it touches `/tmp/lastz-assistant.healthy` in the container; `docker-compose.yml`'s healthcheck fails once that file is 3 minutes old, so `docker compose ps` shows `(unhealthy)`. It only reports; Compose doesn't restart unhealthy containers (`restart: unless-stopped` already restarts a crashed bot).

**Alert DMs.** Users in `BOT_OWNER_IDS` get a DM when:

- the OCR server fails 3 checks or OCR calls in a row (the bot probes `GET {OCR_VISION_BASE_URL}/models` every 2 minutes and checks `OCR_VISION_MODEL` is listed; real OCR calls that fail after their retries count too, unreadable model replies don't), and again when it recovers;
- the daily backup or the offsite copy fails, and again when it works;
- the bot comes back after being away at least 10 minutes: disconnected from Discord, the Mac asleep, or the container down (measured from the health file at startup).

Each problem alerts once and sends one "recovered" message. Messages of the same kind are at least 30 minutes apart, so a flapping server can't spam: if it fails again within 30 minutes of the last message, the incident is recorded quietly and the alert goes out when the 30 minutes are up, only if it's still failing. A DM that can't be delivered isn't retried; `/ops health` still shows the incident.

**Ops channel.** Set `OPS_CHANNEL_ID` to a private channel in the `CONTROL_GUILD_ID` server and the bot posts there when:

- a server adds the bot, adds it back or removes it (name, size, plan including a free trial, and how many servers the bot is now in);
- a server subscribes, or its subscription ends, is refunded, resumes or changes plan. Test entitlements are labelled.

If it's empty, isn't in the control server, or can't be posted in, `BOT_OWNER_IDS` get the message as a DM. Changes made while the bot was offline are reported when it reconnects: `KnownGuild (GuildId, Name, JoinedAt, RemovedAt)` holds the servers it's in, and Discord's entitlement list covers subscriptions. The first start only records the current servers. Discord sends nothing when a subscription renews or someone cancels, so a cancellation shows up when the paid month ends. The code is in `bot/cogs/installs.py` and `bot/utils/ops_channel.py`.

**`/ops health`** (operator only, in the control server) shows uptime, Discord latency, the OCR server's status and last error, the last daily backup and offsite copy, the heartbeat's last ping, and open incidents.

## Local run (without Docker)

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
export DISCORD_TOKEN=...
export DATABASE_PATH=./data/weekly.db
python -m bot.main
```

### Vision OCR (oMLX / Qwen2.5-VL)

Screenshots are read by a local OpenAI-compatible vision server (e.g. oMLX). This is the only OCR engine; `OCR_ENGINE` is no longer needed, and values other than `vision` are rejected at startup.

| Variable | Default | Notes |
|----------|---------|--------|
| `OCR_VISION_BASE_URL` | `http://127.0.0.1:8000/v1` | Use `http://host.docker.internal:8000/v1` when the bot runs in Docker on Mac |
| `OCR_VISION_MODEL` | `Qwen2.5-VL-7B-Instruct` | Must match the name registered in oMLX |
| `OCR_VISION_API_KEY` | _(empty)_ | Put your oMLX API token here; requests still send `Authorization` if blank |
| `OCR_VISION_TIMEOUT` | `120` | Seconds |
| `OCR_MAX_CONCURRENCY` | `2` | Uploads read at once, bot-wide |
| `OCR_IMAGES_PER_UPLOAD` | `4` | Images read at once within one upload. Times `OCR_MAX_CONCURRENCY`, this is the most requests the vision server gets together |
| `ROADMAP_LLM_ENABLED` | `false` | Let a local model write `/report roadmap` summaries, through the same server and API key as the screenshots |
| `ROADMAP_LLM_MODEL` | _(empty)_ | The model for that, as named in oMLX: `Qwen4-35B-A3B-6bit` (46 GB). Don't use the OCR model: it invented advice when tested |
| `OCR_ROSTER_HINTS` | `false` | Send the channel's known players in the OCR prompt, for servers with automatic name matching (see **Player names**) |
| `NAME_BACKFILL_ENABLED` | `false` | Run the one-off name clean-up (possible duplicates and renames in older data, offered for review) on the first upload into each channel by a server with automatic name matching. While `TIERS_ENFORCED` is off that is every server, so turn it on deliberately. `/admin name-review rescan:true` works either way (see **Name suggestions**) |

**Reliability.** The bot keeps one bot-wide OCR queue. Two uploads run at a time, each reading up to four images at once, so oMLX gets at most 8 requests together. Older oMLX versions garbled Qwen2.5-VL replies when they batched requests (broken JSON, runaway generations, `metal::malloc` errors). With 0.8.9, replies at up to 16 at once were identical to one at a time (tested 2026-12-28). If an oMLX update brings the problem back, set `OCR_MAX_CONCURRENCY=1` and `OCR_IMAGES_PER_UPLOAD=1` and recreate the container. Each upload command is one request (a single image, an `/ingest image` set, a zip, or an `/ingest batch`), and it holds its place until every image in it is read. Two uploads from one server can run together; matching names and saving still happen one upload at a time per channel. Servers take turns: when a request finishes, the next one comes from the next server with something waiting, so one server's backlog can't hold up another's. Within a server, requests run in the order they were sent. Users only see their own server's backlog: an upload waiting behind earlier uploads from the same server shows "N queued ahead", and one waiting only on other servers shows nothing extra. Other servers' requests are never mentioned. `/ops queue` shows the whole queue. Each request is capped at 1024 output tokens (1536 with `OCR_ROSTER_HINTS`), and dropped connections, server errors and unreadable replies are retried twice. Batch summaries count images as saved, no players found, or failed, and list failed files to re-upload. Unreadable replies are logged (first 500 characters) for diagnosis.

`docker-compose.yml` maps `host.docker.internal` to the host gateway so the container can reach oMLX on the Mac. After setting the key, rebuild/restart:

```bash
docker compose up --build -d
```

## Commands

### Admin (server administrators; affects only this server)

`/admin` and `/data` are hidden from members without Administrator, and each command also checks the permission, so widening access under Server Settings → Integrations doesn't let others run them.

| Command | Description |
|---------|-------------|
| `/admin stats` | Datastore stats |
| `/admin duplicates` | List player names stored under several spellings |
| `/admin rename-player` | Move a player's rows to the correct spelling, and remember the fix (per channel) so the same misread is matched automatically next time |
| `/admin name-review [channel] [rescan]` | List the channel's open name suggestions (❓ possible misreads, 🔁 possible in-game renames), a page at a time, with the same answer buttons as the ingest reply plus **Skip**, and **Merge all high-confidence** when there are ⭐ ones. `rescan:true` first looks through all of the channel's stored names for duplicates and renames (the bulk clean-up, see **Name suggestions**), e.g. after a big import. Alliance and Command |
| `/data delete [scope] [channel]` | Permanently delete this channel's metrics, or the entire server's with `scope:Entire server`, with their learned name fixes and suggestions. `channel` deletes another channel's instead: it lists every channel in the server that has data, including ones deleted in Discord (shown as `#unknown-1234 (deleted channel)`), so their data doesn't linger in reports. Shows what will be deleted and asks for confirmation; a backup is taken first |
| `/data export [scope] [format] [from_week] [to_week]` | Download this channel's metrics, or the entire server's with `scope:Entire server`, as CSV (default) or JSON: player, metric, value, week, channel name and ID, and when the row was last updated. Weeks are inclusive and accept `YYYY-MM-DD`, `current` or `last`. A whole-server export adds a second file with the detailed player stats (`/detailed`), if there are any. Sent privately to you; zipped if it's over the server's upload limit. Alliance and Command plans; it shows the same weeks as reports, so older weeks outside the plan's history window are left out and named |

### Setup (Manage Server)

| Command | Description |
|---------|-------------|
| `/setup` | Show this server's settings |
| `/setup trivia_channel:<#channel>` | Make that the trivia channel |
| `/setup clear_trivia_channel:True` | Remove the trivia channel |
| `/setup report_channel:<#channel>` | Where the bot posts notices for this server, such as a gifted plan |
| `/setup clear_report_channel:True` | Remove the report channel and turn notices off: the bot then never posts on its own |
| `/setup report_visibility:<Private\|Public>` | Who sees `/report` replies: only the person who ran it (default), or everyone in the channel |
| `/setup state:<number>` | Your game state, so the bot can estimate when its season starts (`0` removes it) |
| `/setup season:<season> season_start:<YYYY-MM-DD>` | The real start date, if you know it. `season:Clear` goes back to the estimate |
| `/setup default_week:<Current week\|Last week\|Bot default>` | The week `/add`, `/ingest` and `/report week` use when you don't give one |

**We recommend a dedicated trivia channel** (e.g. `#trivia`), so matches stay out of the channels that hold your alliance's stats. Once one is set:

- `/trivia start` and `/trivia join` work only there (or in a thread inside it); elsewhere they reply privately with a pointer to it.
- `/add` and `/ingest` are refused there, so stats are never added to the trivia channel. Reports still work, since they only read data.
- Invitations to other servers' cross-server matches are posted there.

With no trivia channel, trivia runs anywhere and nothing is restricted. Commands still appear in the `/` menu in every channel; the bot can't hide them per channel. Server admins can, under **Server Settings → Integrations → LastZ Assistant**: pick a command and add channel overrides. `/setup` is hidden from members without Manage Server and also checks the permission. **Report channel.** The bot posts there only when it has something for the server on its own: the thank-you when a plan is gifted (`/ops grant ... notify:True`) and a heads-up 3 days before a gifted plan or free trial ends; later, scheduled reports. With none set it never posts unprompted. `/setup` checks the bot can view the channel, send messages and embed links there before saving it, and every post checks again.

**Default week.** Weeks start on Sunday in game (Apocalypse) time, a fixed UTC-2 with no daylight saving: the new week begins at the game's reset, 02:00 UTC, which is Saturday 9 PM EST or 10 PM EDT (`bot/utils/gametime.py`). The time the command runs decides the week, so stats captured before the reset but uploaded after it need `week:last`. With no `week` given, `/add` and `/ingest` save into, and `/report week` shows, the server's default week: the current week, or last week for alliances that post stats after the weekly reset. Unset, it's the current week (for `/add` and `/ingest`, the operator's `DEFAULT_WEEK_START` comes first if set). Leaderboards (`/report versus`, `/report tech`, `/report leaderboard`) still default to the latest week that has data.

Settings are stored in `GuildSettings (GuildId, TriviaChannelId, ReportChannelId, DefaultWeek, ReportVisibility, UpdatedAt)`; `DefaultWeek` is `current`, `last` or NULL, and `ReportVisibility` is `public` or NULL (private).

### Operator (`/ops`)
These act on the whole bot, so only users in `BOT_OWNER_IDS` can run them, and the `/ops` group appears only in the private `CONTROL_GUILD_ID` server. If either variable is unset, `/ops` is disabled.

| Command | Description |
|---------|-------------|
| `/ops reload <cog>` | Reload a cog |
| `/ops sync` | Register commands globally, `/ops` in the control server, and remove duplicate per-server copies everywhere |
| `/ops backup` | Write a database backup now |
| `/ops health` | Uptime, Discord latency, OCR server status and last error, last daily backup and offsite copy, heartbeat, open incidents. See [Monitoring](#monitoring) |
| `/ops queue` | Live OCR queue: requests running and waiting per server, and how long the oldest has waited |
| `/ops purges` | Servers that removed the bot and when their data will be deleted |
| `/ops export <server> [format]` | Every week and channel of a server's metrics as CSV or JSON, whatever its plan, for deletion and access requests. Works after the bot has been removed, until the data is purged |
| `/ops grant <server> <tier> <duration> <reason> [notify]` | Gift Alliance or Command to a server for 30 days, 90 days, 1 year or permanently. `notify:True` posts a thank-you in the server's report channel (the reason isn't shown); if it can't (no report channel, or no permission), the reply says why and the gift still applies |
| `/ops revoke <server> <reason> [entitlement]` | Revoke a server's active gifts (or one entitlement); paid subscriptions can't be revoked here |
| `/ops extend <entitlement> <duration>` | Extend a gift, or make it permanent |
| `/ops show <server>` | A server's plan, all its entitlements (trials included), whether it has used its free trial, this week's screenshots and recent changes |
| `/ops trial-reset <server> <reason>` | Let a server start the free trial again (audited). A trial still running isn't touched; `/ops revoke` it if needed |
| `/ops list [expiring_within]` | Active entitlements across servers, soonest-ending first |
| `/ops code create <tier> <duration> <uses> [expires] [note]` | Make a gift code that up to `uses` servers can redeem with `/redeem`; `expires` is the number of days it stays redeemable (default: until used up or revoked). The code is shown once: only its hash is stored |
| `/ops code list [include_inactive]` | Codes by number and last four characters, with uses and status |
| `/ops code revoke <code_id> <reason> [revoke_redeemed]` | Stop a code being redeemed; `revoke_redeemed` also revokes the plans servers already got from it |
| `/ops states [state]` | The shared reference of state dates: each known date, how it compares with the estimate, and ⚠️ on dates not used until confirmed. With `state`: that state's dates, estimated where unknown |
| `/ops state-date <state> <what> [day]` | Record the day a state opened or a season started there; your date wins over servers' dates. Without `day`: remove it |
| `/ops usage [days]` | OCR usage per server for the last N days (default 7): batches, images, failures, OCR minutes, seconds per image, average queue wait, and the busiest day |
| `/ops abuse` | Abuse controls: the people who started the most OCR requests in the current rate-limit window (requests, images, refusals; per server), and people who use OCR in more than `FREE_SERVERS_PER_OWNER` Free servers, with those servers |
| `/ops capacity [days] [utilization] [seconds_per_image]` | OCR capacity from the usage ledger (default 28 days): seconds per image overall and per server, images per weekday, busiest days, queue wait, failure rate, and how many Free, Alliance and Command servers at full quota fit at the peak day. `scripts/benchmark_ocr.py` times the OCR on the sample screenshots offline. See `docs/monetization-plan.md` §2 item 14 |

### Ingestion
| Command | Description |
|---------|-------------|
| `/add versus <player> <value> [week]` | Add versus points |
| `/add tech <player> <value> [week]` | Add tech contribution |
| `/add arena <player> <value> [week]` | Add Arena Power |
| `/add kills <player> <value> [week]` | Add total Kills |
| `/add general <player> <hq> <power> [week]` | Add HQ + Power |
| `/ingest image <image…> <dataset> [week]` | OCR up to 10 screenshots on this command |
| `/ingest zip <archive> <dataset> [week]` | OCR every image inside one `.zip` (up to 50) |
| `/ingest batch <dataset> [week]` | Collect images or `.zip` files from messages that @mention the bot (20 images; 50 once a zip is included), then OCR |
| `/ingest text <dataset> <data> [week]` | Paste CSV/text rows |

Week accepts `YYYY-MM-DD`, `current`, or `last` (normalized to that week's Sunday, in game time).

**Rate limit.** Screenshot reading runs on one shared OCR server, so each person can start up to **6** OCR requests (`/ingest image`, `zip` or `batch`) and **60** screenshots per **10** minutes in each server (`INGEST_RATE_REQUESTS`, `INGEST_RATE_IMAGES`, `INGEST_RATE_WINDOW_MINUTES`; 0 turns a cap off). One full `/ingest image` per dataset on reset day fits comfortably; a single 50-image zip always fits an empty window. Members with Manage Server get 3× as much (`INGEST_RATE_ADMIN_MULTIPLIER`) rather than no limit, because they're the ones uploading the whole roster but a server's own admins can also be the ones hammering it. Operators (`BOT_OWNER_IDS`) are exempt. The check runs before anything is downloaded or queued, and the ephemeral reply says when to try again. `/ingest zip` and `/ingest batch` are checked again once the image count is known. This applies whether or not tiers are enforced. `/add` and `/ingest text` aren't limited: they never reach the OCR server and each is one small database write. The counts are kept in memory, so a restart clears them.

`/ingest image` accepts up to **10** attachment slots (`image` … `image10`) — Discord’s per-message limit. Multi-select on a single slot usually only sends the first file; fill slots separately or use **`/ingest batch`** for larger Versus/Tech dumps: send several messages of up to 10 images, each @mentioning the bot (on a phone you can pick 10 photos at once), then send `@LastZ Assistant done`. Messages that don't @mention the bot are ignored: without the Message Content intent, Discord only shows the bot messages that mention it. Mention the bot itself, not its role.

**Player names.** Each channel's players are matched by name, and the vision model sometimes misreads one (`Guogilla` for `GuoGilla`). Before saving, every name read in one request (all the screenshots of an `/ingest image`, `zip` or `batch`, or all the rows of `/ingest text`) is matched against the names already stored in that channel, never other channels:

- **Every plan:** differences only in capitalisation, look-alike characters (`0`/`o`, `1`/`l`/`i`, `5`/`s`) or stray symbols are saved under the stored spelling, and the reply says so (🔤 `matched`). Genuinely different names such as `Player1` and `Player2` never merge.
- **Alliance and Command (automatic name matching):** the same, plus accents (`Wild Béard`/`Wild Bèard`) and letter-like symbols (`HaxØTeK`, `SEL£NE`), and close misspellings scored by an edit distance that knows OCR's usual confusions (`rn`/`m`, `vv`/`w`, `cl`/`d`, `8`/`b`, `2`/`z`). A close match with a clear lead over the next-closest stored name (similarity 0.88+, 0.08 ahead) is applied (🔤). A weaker or contested one is saved under the name as read and listed as ❓ `` `Guogila` may be `GuoGilla` `` with buttons to answer it (see **Name suggestions** below). When several stored players differ only in case, accents or look-alikes (`KBeezCONC` and `kbeezconc`), a read is applied only if stored values single one out; otherwise it is suggested. Even when only one stored player matches that way, a read whose values conflict with or are far from that player's (below) is suggested rather than applied, so a new `kbeezconc` isn't folded into a stored `KBeezCONC`; with no stored values to compare, it is applied as on every plan. Stored values are a second opinion: Power or Arena Power within 40% of the player's last value adds confidence; further off, or a value the plausibility checks would flag (Power jumping 5x or collapsing, Kills going down, or a different value than the player already has this week), turns a match into a suggestion. A stored player missing from the upload whose values agree and who is the only close name can be matched with a lower score. Names of 4 characters or fewer, and names whose numbers differ (`Louis153`/`Louis154`, `zippyfinny`/`zippyfinny2`), are never matched this way.
- **Within one request** a stored name is used once: if it is read exactly on any screenshot, no other name is folded into it, and two names claiming the same player are both only suggested. A wrong merge can't be undone with a rename, while a split shows up in `/admin duplicates` and takes one rename to fix, so the matcher leaves anything uncertain to a person.

**Learned fixes.** `/admin rename-player old→new` also records `old` (by its look-alike key) as an alias of `new` in each channel the rename covered, and repoints older aliases that named `old`. Later uploads that read `old` are saved as `new` before any fuzzy matching, so a manual fix is needed once. Aliases are kept in `PlayerAlias (GuildId, ChannelId, AliasKey, PlayerName, Source, CreatedAt, RejectedName)`. With `RejectedName` empty, `PlayerName` is the stored name the key means, or NULL for "this read is no stored player" (it stops all fuzzy matching for that read). A rejected pair has `RejectedName` set and `PlayerName` NULL: the read is not that one player, and it can still match anyone else.

**Name suggestions.** Each ❓ suggestion is stored in `NameSuggestion` (read name, suggested name, kind `misread` or `rename`, score, week, uploader, the reply that carries its buttons, and status `open`, `accepted`, `rejected` or `stale`), and the ingest reply gets a row of buttons for each, up to Discord's 5 rows; any more are listed with `/admin name-review`. The same pair is never stored twice while one is open. Only the person who uploaded the data or a server admin (Administrator) can answer; anyone else gets a private "only the uploader or an admin can answer this".

- **Same player** moves the read name's rows in that channel to the stored player, exactly as `/admin rename-player read→stored` would: a backup first (one per review session: answers in the same server within 15 minutes of that backup share it), then the rename, and the alias (`Source` `suggestion_accept`) so the misread matches automatically next time. If both names have a value for the same week and metric, nothing changes, the suggestion stays open and the reply points to `/admin rename-player` and its `on_conflict` options.
- **New player** records the pair as rejected (`suggestion_reject`), so that pair is never suggested or matched again.
- **Renamed — merge history** / **Different player** answer an in-game rename (🔁, below): the old name's rows move to the new name, which becomes the stored spelling (`Source` `rename`), with the same backup, conflict check and alias repointing; older screenshots that still show the old name then land on the new one. **Different player** records the pair as rejected, so it isn't offered again.

**In-game renames (Alliance and Command).** A player who renames themselves in the game shows up as a brand-new name in the same week that a known player stops appearing. After matching, each name still left as a new player is compared with the channel's players who have rows in the last 2 weeks but none in the upload's week (and aren't in the upload). The reply lists a likely pair as 🔁 `` `NewName` may be `OldName` renamed `` with **Renamed — merge history** / **Different player** buttons; it is never merged automatically. A pair needs stats that fit, on every metric both have:

- member cards: HQ level equal or one higher, and Power (or Arena Power) within 10% of the old name's last value;
- Kills leaderboard: within 10%, and never lower;
- VS and Tech points swing too much week to week, so they never suggest a rename on their own (a VS or Tech upload suggests none).

It is suggested only when it is unambiguous: the new name fits exactly one missing player, and no other new name in the upload fits that player. That rule is what keeps a leaver and an unrelated joiner apart: two leavers with similar Power and one joiner, or one leaver and two joiners, give no suggestion. Pairs answered **Different player**, names with a "no stored player" alias, and old names already merged into someone else are skipped. A chain (A renamed to B, later to C) leaves both A and B missing when C appears; unless the A→B suggestion is still open (then only B, the newest, is offered), that's ambiguous and nothing is suggested. `/admin rename-player` remains the manual path. Pasted rows (`/ingest text`) are checked the same way. On Free, the 🔒 line also counts the renames that would have been flagged.

The answered row is replaced by its outcome (✅ merged into `GuoGilla` by …, ❌ kept separate by …). When a merge moves a name that other open suggestions mention, they are pointed at the name it moved to instead of going stale: with a chain (Tango renamed to Uniform, then to Victor), accepting "Victor may be Uniform renamed" first turns "Uniform may be Tango renamed" into "Victor may be Tango renamed", so both orders end with everything under Victor. A suggestion whose names no longer both have rows in the channel (after a deletion, say) closes as stale when it is clicked or listed. The buttons carry the suggestion ID (`names:sug:<id>:yes|no|skip`), so they work after a restart, after Discord's 15-minute interaction window, and on results posted to the channel instead of privately.

**Reviewing.** `/admin name-review` shows four suggestions at a time, each with its answer buttons and **Skip** (leaves it open and moves past it; **◀ Back to start** comes back to it). **Next ▶** continues after the last suggestion shown, so answering or skipping never hides one. A server admin can review any channel; the uploader of open suggestions there can review and answer their own. **Merge all high-confidence** merges every ⭐ suggestion the clicker may answer, one after another after a single backup, and stops at the first conflict or error, leaving the rest open.

**Bulk clean-up (Alliance and Command).** A server that ran on Free has probably collected splits the Free matcher missed and renames nobody merged. So the first upload into a channel by a server with automatic name matching queues a one-off pass over that channel's stored history (nothing is re-read), after the upload's reply. It finds:

- **possible duplicates**: stored names the automatic matcher would match to each other (same name but for case, look-alikes, accents or symbols; or a close misspelling). The name with more rows is kept. Two names with a value for the same metric in the same week are two players on one leaderboard and are left out, but rows in the same week under different metrics are not: a misread name often shows up in one dataset of a week while the right spelling is in another;
- **possible renames**: a name whose first week follows, within 2 weeks, the last week of a name that never appears again, with the in-game rename rules above, over everything stored that week. A chain (A renamed to B, then C) is offered as A→C and B→C.

Pairs already answered (either way), names in open suggestions, and pairs with a learned alias are skipped, and a name is moved by at most one suggestion. Everything is stored as suggestions (with the uploader whose upload started the pass, who can answer them alongside admins); nothing is merged automatically. A duplicate is ⭐ **high confidence** only when the matcher would have applied it by itself (same name but for case/look-alikes/accents, or a close misspelling with a clear lead), the stored Power or Arena Power agree, the names' numbers are the same, one isn't a cut-off version of the other, and (for a misspelling) it turns up within the kept name's weeks rather than after them. Renames and weaker matches are never high confidence. The pass stores at most 50 suggestions per channel, strongest first, and posts one message in the channel: "🧹 Found N possible duplicate names and M possible renames from before you upgraded", with a **Review** button. If it finds nothing new, nothing is posted. The pass is recorded per channel (`NameBackfill`) when it completes, so it runs once, and not again if the plan lapses and comes back; `/admin name-review rescan:true` runs it again on demand. Passes run one at a time across the bot. The automatic pass only runs with `NAME_BACKFILL_ENABLED=true` (off by default): while `TIERS_ENFORCED` is off, every server counts as premium and would get it on its next upload. `NameSuggestion.Confidence` holds the band (`high` or `normal`; upload-time suggestions are `normal`). `/data delete` and the removal purge delete the channel's pass record with its suggestions.

**Roster hints (`OCR_ROSTER_HINTS`, off by default).** With it on, servers with automatic matching send the channel's known players to the vision model with each screenshot: the names with rows in the last 8 weeks, most recently seen first, up to 150, plus every name from the latest member-card (`general`) upload of the last 2 weeks, sorted alphabetically as a JSON array. The roster is fetched once per request; a channel with no players yet gets the plain prompt. The model returns each row's name as read (`read`) and the known member it thinks that is (`player`, or null). Rows are still saved under the read name and go through the matcher above; the model's pick is used only when it is in the roster and close to its own read (similarity 0.80+, or the same look-alike key), and never for short or differently numbered names. A row with no `read` is treated as an ordinary read with no pick.

On Free, the reply adds a 🔒 line when automatic matching would have matched more names or flagged a rename. While `TIERS_ENFORCED` is off, every server gets automatic matching. Each request logs its counts per tier (`Name matching ... tiers=`), and `names_auto` / `names_suggested` are added to the usage ledger (`/ops usage`). The design and its later steps are in `docs/name-matching-plan.md`; `scripts/eval_names.py --matcher scored` measures it against the samples.

**Zip uploads.** `/ingest zip` and `/ingest batch` accept `.zip` archives of screenshots. Images are processed in filename order, and folders, `__MACOSX/`, dotfiles and non-image files are skipped. Limits: 50 images per run, 20 MB per image and 200 MB in total after unzipping. The zip itself must fit your server's Discord upload limit (10 MB without boosts). Screenshots barely compress, so large sets may need splitting across several zips in `/ingest batch`. Progress is posted as a channel message, and results that finish after Discord's 15-minute interaction window are posted to the channel with a mention.

### Detailed player stats (Command)

`/detailed` reads screenshots of a player's Details panel: total power, kills, and Structure, Tech, Troop, Hero and Mod Vehicle Power. Upload a zip of them for one alliance (yours or a rival's), or a single screenshot of one player. How the zip was made doesn't matter: by hand or with your own capture tool. It needs the **Command** plan, even while `TIERS_ENFORCED` is off (`ALWAYS_ENFORCED` in `bot/utils/tiers.py`). In `CONTROL_GUILD_ID` only `BOT_OWNER_IDS` can use it. On Command every member can use it, imports included, as with `/ingest` (only `/detailed rename` needs Administrator); the server can limit that under Server Settings → Integrations. A full alliance (about 100 images) is over the per-person rate limit of 60 images, so in practice importing one takes Manage Server (180) or being an operator (exempt). Each server has its own data. Replies are visible only to the person who runs the command (reports have the same **Share in this channel** button as `/report`, and stay private first even with `/setup report_visibility:Public`), except that an import finishing more than 15 minutes after the command posts its summary in the channel.

| Command | Description |
|---------|-------------|
| `/detailed help` | How to upload one player or a whole alliance, and what each report shows |
| `/detailed import <file> [week] [alliance]` | Import a zip of one alliance's Details screenshots, or one screenshot. `alliance` is the tag; it can be left out if the zip has an alliance picture (see below) |
| `/detailed alliances [week]` | Alliances side by side: average per member in every category, the state average, and the best alliance and player in each, with a chart |
| `/detailed top <metric> [alliance] [week] [limit]` | Top players in one category, in one alliance or all of them |
| `/detailed leaderboard [alliance] [range] [week]` | Players ranked in seven columns, as a picture: Permanent Power (Structure, Tech, Hero and Vehicle together), Total Power (those four plus Troop), Structure, Tech, Hero, Vehicle and Troop. A note under the columns explains the two totals. Each column has its own order. `range` for one alliance: Top 10, Top 25 (default), Top 50 or All; for all of them: Top 10, Top 50 (default), Top 100 or Top 500. Top 500 comes 100 ranks at a time, and Share posts the page on screen |
| `/detailed trend <metric> [alliance] [weeks]` | One category over time: each alliance's average and the state's, or one alliance's members (default 12 weeks, up to 104), with a chart |
| `/detailed growth <metric> [alliance] [weeks] [limit]` | Who gained the most between their first and latest capture in the period. Players who changed alliance keep their history |
| `/detailed rename <alliance> <old_name> <new_name>` | Correct a misread name in every captured week of one alliance (Administrator only) |
| `/detailed player <name> [weeks]` | One player's breakdown by week, growth, and rank in their alliance and the state, with a chart |

**Making a zip.** One screenshot per player, each showing the whole Details panel, all from the same alliance. File names don't matter, with one exception: a screenshot of the alliance's own screen (tag, name, leader, power, members), if you add one, must be named `alliance` or end in `_alliance`, like `alliance.png` or `001_alliance.jpg`. It gives the tag, so the `alliance` option isn't needed, and the member count. Uploads for the same alliance and week add up, so members can come in several zips or one at a time.

Reports use the latest captured week unless you name one. "State" means all captured alliances together, not the whole game state.

**Checks.** The five parts always add up to the total exactly, so a misread digit in them is caught: the picture is read again at twice the size, and if it still doesn't add up, that member isn't saved and the reply lists the file. Kills aren't part of the sum; they are only flagged when they fall or jump 5x since the last capture. Names are matched to the same alliance's players of the last 8 weeks with the automatic matcher described above. Doubtful matches are listed but saved as read; there are no buttons for them.

**Correcting names.** The matcher follows the first stored spelling, so a name misread in its first import stays wrong until someone runs `/detailed rename` (`/admin rename-player` only covers the weekly metrics). It takes a backup first and changes nothing if both names are in the same week, since those look like two players. If the names are in different weeks, their history is joined. The correction is remembered per alliance (`DetailedAlias`), and later imports that read the old name are saved under the new one, unless both names are in the same upload. Renaming back undoes it.

**Partial captures.** With under 80% of an alliance's members read, reports mark it `*` and leave it out of the state average, the best-alliance picks and the alliance trends, because a few members (often the top ranks) say little about the whole. The alliance picture says how many members there are; without one, 100 is assumed. Player reports and one alliance's own trend work with any number of players.

**Limits.** Up to 200 images per zip, about 2 seconds each (a full alliance takes about 4 minutes), in the same OCR queue as `/ingest`. The images count towards the per-person rate limit like any other, but have their own weekly allowance: 2,500 per server (`detailed_images_per_week` in `bot/utils/tiers.py`), apart from the 1,000 for `/ingest`. When limits are enforced, an upload that doesn't fit in what's left is refused whole. The file must fit Discord's upload limit (10 MB without boosts; the bot takes zips up to 50 MB). JPEG screenshots keep a full alliance to about 7 MB; otherwise split it over several zips, giving the `alliance` option for those without the alliance picture. Discord refuses an oversized file before the bot sees it, so the bot can't comment on those. Importing the same alliance and week again updates it.

### Reports
| Command | Description |
|---------|-------------|
| `/report week [week]` | Full weekly summary |
| `/report player <name>` | Player history + chart |
| `/report versus [week]` | Versus leaderboard |
| `/report tech [week]` | Tech leaderboard |
| `/report trend <metric> [weeks]` | Multi-week trends |
| `/report growth <metric> [weeks]` | Growth rates |
| `/report leaderboard <metric>` | Ranked list + chart |
| `/report roadmap <player> [faction] [spend]` | One player's growth plan (Command; uses `/detailed` data) |

**Private by default.** Only the person who runs a report sees it, so many members can use `/report` without filling the channel. **Share in this channel**, under the report, posts all of it (text, chart and CSV) once, with who shared it; the button goes away after 12 minutes. Discord removes private replies after a while, so share or re-run a report to keep it. `/setup report_visibility:Public` posts every report for everyone instead, except `/report roadmap`, which is always private first. This only cuts noise: anyone who can use `/report` can still look up the same data.

**Roadmaps.** `/report roadmap` compares a player's permanent power (Structure, Tech, Hero and Mod Vehicle; never troops) with the 20 closest captured players, finds the biggest gap, checks arena power against alliance members with similar hero power, and gives advice and three targets. All figures and advice come from code (`bot/roadmap/rules.py`) and reviewed playbooks (`bot/roadmap/playbooks/*.json`); see `docs/season-roadmap-plan.md`.

- **Who can use it:** servers on **Command**, even while `TIERS_ENFORCED` is off (`ALWAYS_ENFORCED` in `bot/utils/tiers.py`). It reads `/detailed` data, and in the control server only operators can use it.
- **Private first:** only the person who runs it sees the card. **Share in this channel** posts it without the advice that depends on `spend`. **Leader notes** (activity from Versus, donations and kills) shows only to people with Manage Server. `faction` and `spend` aren't stored or logged.
- **Season advice:** set your state's number with `/setup state:`, and the season's start is estimated; or give the real day with `season:` and `season_start:`. With neither, roadmaps give only advice that suits any season. A new season is a new playbook file.
- **State dates** (`bot/roadmap/states.py`): the game publishes no dates. `bot/roadmap/states.json` holds the operator's real season start and end dates for states 648, 700 and 800, which are used as given. Other states are estimated: opening days are read off a line through the known ones, because each state opens once the one before is full. Each later start or end is then worked out from the one before it in that state, using how long the season or break lasted in the nearest known states. Breaks vary (21 to 49 days so far), so they aren't assumed to be equal. Everfrost lasts 77 days and Dinosaur Origin 70. Advice for Moonlit Elegy and for the break between seasons is drafted but not shown: lines marked `"draft": true` in the playbooks wait for approval (`docs/season-advice-review.md`).
- **Master reference:** every date given with `/setup` or `/ops state-date` goes in the `StateDate` table, is compared with the estimate, and improves the estimates for nearby states. Two servers within 3 days of each other, or the operator, confirm a date. The operator's dates win: first `/ops state-date`, then `states.json`. A single date more than 28 days from the estimate still applies in the server that gave it, but isn't used for others until confirmed. States more than 150 away from a known one get no estimate: older states had their seasons in another order.
- **Summary:** with `ROADMAP_LLM_ENABLED=true`, a local model picks the lead findings and writes the summary. It gets the calculated findings only: no player name, leader notes or spend. Replies are checked for invented numbers and banned topics. If the model is off, slow (over 60 seconds) or fails the checks twice, the card uses a standard summary.

### Plans

| Command | Description |
|---------|-------------|
| `/premium` | This server's plan, screenshots used this week, channels with data, and what each plan includes. Server admins (Manage Server) also get a **Start free trial** button while the server can have one |
| `/redeem <code>` | Redeem a gift code for this server (Manage Server) |

Each server is on **Free**, **Alliance** or **Command**: the highest plan among its active entitlements (paid, gifted, trial or from a gift code, in `GuildEntitlement`). Plans differ in screenshots per week (25 / 250 / 1,000, Sunday to Sunday, from the game's reset at 02:00 UTC), in how many weeks of history reports show (the last 4 / 26 weeks including this one / all), in how many channels can hold data (1 / 3 / any), and in these features:

| Feature | Plan needed |
|---|---|
| `/ingest zip`, `/ingest batch` | Alliance |
| `/report player`, `/report trend`, `/report growth` | Alliance |
| `/admin duplicates`, `/admin rename-player` | Alliance |
| Automatic name matching (close misspellings, name suggestions, `/admin name-review`; see Ingestion) | Alliance |
| `/data export` | Alliance |
| Reports over more than one channel | Command |
| `/detailed`, with 2,500 screenshots a week of its own | Command (always enforced) |
| `/report roadmap` | Command (always enforced) |

Older weeks are hidden from reports, never deleted: upgrading shows them again. When a report leaves weeks out it ends with a 🔒 note saying how many and which plan shows them. `/data export` follows the same window (`/ops export` doesn't).

**Channel limit.** Each channel is its own dataset. `/add` and every `/ingest` command refuse to start data in a channel past the plan's limit, and the reply names the channels that can take data. Data is never deleted for being over the limit. A server with more channels than its plan allows (after a downgrade, or data added before limits were on) keeps reports for all of them, but only its most recently written channels take new data: the 1 (Free) or 3 (Alliance) whose latest row is newest. Upgrading makes every channel writable again. Rows without a channel (legacy leftovers) don't count.

**Free servers per person.** To stop one person farming the Free quota across many servers, someone can use screenshot reading in at most `FREE_SERVERS_PER_OWNER` (default 3) Free servers at a time, counting both the servers they own (`guild.owner_id`) and the ones where they run the OCR commands. Servers on a paid, gifted, code or trial plan don't count. A person's servers are taken in order of first OCR use, so the newest is the one refused, with a message pointing to `/premium`; a server drops out after 30 days without OCR. The default of 3 covers an R5 with a main and a farm alliance plus a spare; anyone with a real need for more (say an officer who reads screenshots for several alliances) can be gifted a plan on the extra servers, which takes them out of the count. Operators are exempt. Who used OCR where is kept in `FreeOcrLink (UserId, GuildId, Role, FirstAt, LastAt)`: just the Discord user IDs of the owner and the person running the command, for Free servers only; rows are deleted 30 days after their last use, and a server's rows go with `/data delete` (whole server) and the removal purge.

Everything else is free. **Limits are only enforced when `TIERS_ENFORCED=true`**, except `/detailed` and `/report roadmap`, which always need Command. Until then nothing else is blocked; the log records what would have been (`Tier check (not enforced)`, `OCR quota (not enforced)`, `Channel limit (not enforced)`, `Free-server cap (not enforced)`), so you can gift plans with `/ops grant` and check the log before switching enforcement on. Every grant, revoke and extend, every gift code created, revoked or redeemed, and every trial started or reset is recorded in `EntitlementAudit`.

**Free trial.** Each server can try **Command** free for 14 days, once, and each server owner gets one trial across all their servers. While `TIERS_ENFORCED` is on, it **starts by itself when the bot joins a new server** (`AUTO_TRIAL=true`, the default): the bot posts a welcome in the server's system channel (or the first text channel it can post in) saying what's unlocked, when it ends and what to run first. A server that has had the bot before, or whose owner already had a trial on another server, gets no trial and no post. The bot only sees joins while it's running, so a server added while it's down can still start the trial from `/premium`, like servers that joined before this. The owner is the server's owner when the trial starts (`TrialClaim.OwnerId`); operators (`BOT_OWNER_IDS`) are exempt, so test servers don't use up anything. Otherwise a server admin starts it with the **Start free 14-day Command trial** button on `/premium`, which only appears to members with Manage Server while the server can start one (and the click checks the permission again). A button rather than a `/premium trial` subcommand keeps `/premium` a single command and puts the offer next to what it unlocks. Starting it creates a `GuildEntitlement` with `Source='trial'`, `Tier='full'` and `EndsAt` 14 days out, records the server in `TrialClaim (GuildId, ClaimedAt, OwnerId)` and writes an `EntitlementAudit` row (`trial`), all in one transaction; `TrialClaim`'s key means two admins clicking at once still get one trial. `/premium` then shows "Command — trial until YYYY-MM-DD (N days left)". A server that already has an active Command plan (paid, gifted or from a code) is told the trial would add nothing and keeps it for later; a server on Alliance can start it and goes back to Alliance afterwards. Revoking a trial doesn't make the server eligible again, and neither does `/data delete` or the purge after the bot is removed: `TrialClaim` is kept, holding only the server ID, the start date and the owner's user ID. Only `/ops trial-reset` clears it. Three days before a trial ends the server gets a heads-up in its report channel (or, if none is set, the channel the welcome went to, unless an admin turned notices off with `/setup clear_report_channel:True`) listing what changes (screenshots, history, channels and features); there's no operator DM for trials. While `TIERS_ENFORCED` is off, trials are still recorded and shown, and `/premium` says a trial changes nothing yet.

**Gift codes.** Codes look like `ABCD-EFGH-JKMN-PQRS`: 16 random characters (80 bits) without I, L, O or U, and `/redeem` ignores case, spaces and dashes and reads O as 0 and I or L as 1. The `GiftCode` table keeps only a SHA-256 hash of each code (and its last four characters, for `/ops code list`). Each server can redeem a code once, and a redemption creates a `GuildEntitlement` with `Source='code'` and `ExternalId` set to the code's hash. Use counts and expiry are checked in the same transaction that records the redemption, so two servers redeeming the last use at once can't both get it. To stop codes being guessed, a user who makes 5 failed `/redeem` attempts within 15 minutes must wait before trying again.

### Planner
| Command | Description |
|---------|-------------|
| `/planner` | Post buttons linking the [territory planner](https://lastz-territory-planner.pages.dev) and [SvS planner](https://lastz-territory-planner.pages.dev/svs) web apps |
| `/planner plan:<link>` | Repost a plan from either planner's **Share link** button so the channel can open it |

Both planners are pages of a separate static site (repo `territory-planner`, hosted on Cloudflare Pages); the bot only links to them. Plans live in the link itself, so the bot stores nothing. `plan` only accepts links on the planner's own address. Override the address with `PLANNER_URL`; the SvS planner is always `/svs` under it.

### Trivia
| Command | Description |
|---------|-------------|
| `/trivia start [mode] [questions] [seconds] [category] [difficulty]` | Start a match in this channel: 3–20 questions (default 10), 10–60 s each (default 20) |
| `/trivia join` | Join the open cross-server match from this channel |
| `/trivia stop` | Stop the match here. In a cross-server match only this channel leaves; the rest play on |
| `/trivia leaderboard [scope]` | All-time totals for this server, or `scope:Cross-server` |
| `/trivia settings [cross_server]` | Turn cross-server play on or off (Manage Server); no options shows the current settings |
| `/trivia reset` | Delete this server's trivia scores, with confirmation (Administrator) |

**Two ways to play, chosen by `mode`:**

- **This server** (default): the match runs in the channel where it was started, 5 seconds after the command.
- **Cross-server**: opens a lobby for 45 seconds. Other servers join with `/trivia join` (or `/trivia start mode:Cross-server`, which joins the open lobby instead of opening another), from their trivia channel if they've set one with `/setup` or any channel if not. Servers with a trivia channel get an invitation with a **Join** button there. Every joined channel then gets the same questions at the same moment, answers from all of them go into one scoreboard, and the results also total points per server. Only one lobby is open at a time, a match holds up to 20 channels, and each server can open a lobby once every 5 minutes so invitations can't be spammed.

Everyone in a joined channel can answer. Answers are buttons (A–D), so the bot still needs no Message Content intent; the first press counts and can't be changed, and the reply is visible only to the person who pressed. A correct answer scores 100 points plus up to 50 for speed, shrinking over the answer window. A question ends early once everyone who answered the previous question has answered this one, across every channel in the match. The first question always runs its full time, since nobody is known to be playing yet, and someone who skips a question isn't waited for on the next. Whoever started or joined the match in a channel, or anyone with Manage Messages there, can stop it. Matches live in memory: a restart ends them with a notice, and nothing is recorded for them.

Cross-server play shows players' Discord display names and server names to the other servers in the match and on the cross-server leaderboard. A server that turns it off with `/trivia settings cross_server:False` can't open or join cross-server matches and is left off that leaderboard.

**Plans.** Free servers get the 25 Last Z questions (heroes, factions, troop types, buildings) and play in their own server. Alliance adds the standard bank (89 general-knowledge questions across 8 categories). Command adds the extended bank and cross-server play: opening, joining and being invited to cross-server matches; a cross-server match asks the host's questions. `/premium` shows each plan's question count, and the category list only offers the server's own categories. While `TIERS_ENFORCED` is off, every server gets every question and cross-server play.

**Questions** are bundled with the bot (no third-party service at run time): our own in `bot/trivia/questions.json`, and Command's extended bank in `bot/trivia/questions_opentdb.json`, a filtered copy of [Open Trivia DB](https://opentdb.com). Each entry's `tier` is the cheapest plan that gets it (`free`, `mid` for Alliance, `full` for Command; untagged means `mid`).

**Open Trivia DB credit.** Its questions are under [CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0/), which needs credit where players see them and keeps our edited copy under the same license. So each one carries `"source": "opentdb"`, which adds "via Open Trivia DB (CC BY-SA 4.0)" to its footer; `/help`, the site's home page and its Terms carry the full credit with links; and the file starts with the source, license, retrieval date and what we changed. Don't add terms that stop people reusing those questions. Our own questions aren't affected.

**Refreshing it.** `.venv/bin/python scripts/import_opentdb.py --save-raw /tmp/opentdb_raw.json` fetches every verified question (about ten minutes: the API allows one request per 5 seconds), keeps the ones that work as Discord buttons (answers up to 76 characters, no "all of the above" or picture questions, no repeats of our own), renames the categories (e.g. "Entertainment: Video Games" becomes Gaming) and rewrites the file in a stable order, so the diff shows only real changes. `--from-raw` reruns the conversion on a saved download. To drop a question for good, add `{"id": "<id>", "question": "...", "reason": "..."}` to `bot/trivia/opentdb_exclude.json` (the id is `_question_id` in `bot/trivia/questions.py`) and run it again. Each server remembers its last 300 questions asked: unasked ones come first, and once a server has seen them all, the ones asked longest ago are reused first, so a small bank cycles through every question before repeating one. To use your own bank, set `TRIVIA_QUESTIONS_PATH` to a JSON file in the same format (one to three wrong answers per question, so true/false works; a bank that tags nothing `free` is used whole on every plan). The file is checked at startup; if it's missing or any entry is invalid, the error is logged and the bundled questions are used instead.

## Dataset is always named

Every image import names its dataset: `versus`, `tech`, `general`, `arena` or `kills`. There is no channel that reads posted screenshots automatically; use `/ingest image`, `/ingest zip` or `/ingest batch`.

### Screenshot types

| Dataset | Typical UI | Extracted metrics |
|---------|------------|-------------------|
| **general** | Member cards / profile (HQ icon + Power `65.4M`) | `HQLevel`, `Power` |
| **versus** | Ranked list with points | `VersusPoints` |
| **tech** | Same layout as versus | `TechContribution` |
| **kills** | Ranked list with lifetime kill totals | `Kills` |
| **arena** | Same member cards as general, lower power figure (arena power) | `ArenaPower` (HQ level is ignored) |

**Power comes from member cards only.** The in-game Power leaderboard used to be a dataset of its own (`power`), but it wrote the same `Power` metric as `general`, so whichever was uploaded last won and week-to-week charts mixed two sources. It was removed; stored values and the Power reports are unaffected.

**Refused values.** Every number is copied from the screen as text and converted by the bot. A value that can't be right is not saved, and the reply lists it (⚠️ Not saved): a decimal without its K/M/B suffix (`65.4` for `65.4M`), or Power or Arena Power under 1M. The rest of the screenshot is saved. `/add` and `/ingest text` follow the same rule.

There is no auto-detect: every image import names its dataset. General and arena member cards look identical (and the Power leaderboard, which isn't imported, looks like the Kills one), so after OCR the bot compares each upload with stored history and flags (🚩) likely mix-ups. Arena Power is part of total Power, so within the same week it can never be higher. Whichever of a week's General and Arena uploads arrives second is checked against the other: a player whose Arena Power is more than 5% above their total Power is named as a likely misread (value or name), and many players with equal values (within 5%) are flagged as a probable dataset mix-up. Comparisons stay within one week, so player growth can't cause false alarms. Across weeks, it flags Power that drops 75%+ or jumps 5x or more (usually a dropped decimal, e.g. 38.5M read as 385M; real weekly growth has peaked around +75%), and Kills totals that go down or jump 5x or more. A screenshot is flagged when at least 3 rows (or 30% of comparable rows) trip a check. Flagged data is still saved. If a flag is right, re-upload under the correct dataset; the rows saved under the wrong metric remain until removed from the database by hand (there is no delete command yet).

`ArenaPower` and `Kills` are snapshots like `Power`: each week stores the latest value, and multi-week reports show the change. For Kills, that change is kills gained over the period.

## Data model

Metrics are scoped by Discord **server** (`GuildId`) and **channel** (`ChannelId`).
Two servers never share rows; within a server, each channel is its own dataset.

```sql
WeeklyMetrics (
  GuildId    TEXT,   -- Discord guild snowflake (string)
  ChannelId  TEXT,   -- Discord channel snowflake (empty only for legacy leftovers)
  WeekStart  TEXT,   -- Sunday YYYY-MM-DD
  PlayerName TEXT,   -- identity key
  MetricType TEXT,   -- VersusPoints | TechContribution | HQLevel | Power | ArenaPower | Kills
  Value      REAL,
  PRIMARY KEY (GuildId, ChannelId, WeekStart, PlayerName, MetricType)
)
```

Detailed player stats have their own tables, by server and week but not by channel, so rival players never reach the reports, exports or name matching of `WeeklyMetrics`: `AllianceCapture (GuildId, WeekStart, AllianceTag, AllianceName, Leader, Power, Members, UpdatedAt)` and `PlayerDetail (GuildId, WeekStart, AllianceTag, PlayerName, Power, Kills, Structure, Tech, Troop, Hero, ModVehicle, UpdatedAt)`, plus `DetailedAlias (GuildId, AllianceTag, ReadName, PlayerName, CreatedAt)` for corrected names. They are deleted with the whole server's data, not with one channel's. `/data export scope:Entire server` and `/ops export` send them as a second file.

### Data retention and deletion

When the bot is removed from a server (kicked, banned, or the server deleted), that server's metrics are **kept for `DATA_RETENTION_DAYS` (default 30) days**, then deleted. Adding the bot back within that window cancels the deletion and all history is still there, so removing it by accident loses nothing.

**Subscriptions extend this.** While the server has an active subscription (paid, gifted or trial, from `GuildEntitlement`), its data is kept however long the bot has been gone. The 30 days start from the later of the removal and the end of the last subscription, so a subscription that lapses while the bot is removed starts the clock on the day it lapses.

`PendingPurge (GuildId, RemovedAt)` records removals; the deletion date is worked out from it and the server's subscriptions at each hourly check, so renewals and cancellations apply without rescheduling. A backup is taken before each scheduled deletion, and if the backup fails the deletion waits for the next hour. Servers that removed the bot while it was offline are found at startup and treated as removed from then. `/ops purges` lists removed servers and their deletion dates ("kept: subscribed" while a subscription is active).

Server admins can delete data immediately with `/data delete` (one channel, or the whole server), and download it first with `/data export`. Exports hold metrics (`WeeklyMetrics`) and, for the whole server, detailed player stats; trivia scores, settings, entitlements and usage counters aren't included. For a deletion or access request, `/ops export` gives the operator the full history of any server.

Trivia keeps totals per player per server in `TriviaScore (GuildId, UserId, Mode, DisplayName, GuildName, Points, Correct, Answered, Games, Wins)`, with `Mode` `server` or `global` (a cross-server player's points count for the server they played from), and the cross-server switch in `TriviaSettings (GuildId, AllowGlobal)`; the trivia channel is in `GuildSettings` (see `/setup`). All three follow the same removal retention as metrics. `/trivia reset` deletes a server's trivia scores; `/data delete` doesn't touch them.

Deleted data still exists in backups until they age out, at most `BACKUP_MAX_AGE_DAYS` (default 30) days after the deletion, while the bot is running. So with the defaults, a removed server's data is fully gone within about 60 days of the bot's removal (30 days' retention plus 30 days of backups), or 30 days after `/data delete`. Usage counters (`UsageLedger`) are not deleted; they hold only per-day counts, no player data. Nor are subscription records (`GuildEntitlement`, `EntitlementAudit`) or `TrialClaim` (server ID, trial start date and the owner's user ID), which keeps the free trial to once per server and once per owner. Learned name aliases (`PlayerAlias`) and name suggestions (`NameSuggestion`) go with `/data delete` (the channel's, or the whole server's, even when it has no metrics left) and the removal purge; they aren't in exports. `FreeOcrLink` (who used OCR in which Free server, for the Free-server cap) is deleted with the server's data, and otherwise 30 days after its last use.

OCR usage is counted per server in `UsageLedger (GuildId, Day, Kind, Amount)`, one row per game day (from 02:00 UTC) per measure: `ocr_batches`, `ocr_images` (every image sent to the vision model, failed ones included), `detailed_images` (how many of those were `/detailed`'s), `ocr_failed`, `ocr_seconds`, `ocr_wait_seconds` (time batches spent queued behind other batches), and `names_auto` / `names_suggested` (names matched to stored players automatically, or suggested; see Ingestion). `/ops usage` reports it. The weekly screenshot quota reads it (when tiers are enforced); the per-user rate limit and Free-server cap are separate (see Ingestion and Plans) and `/ops abuse` shows them.

Ingest always writes the current channel’s ID. Default reports filter to the current
channel. Pass `scope: Entire server` on report commands for a multi-channel breakout
(one row per player+channel; values are **not** merged across channels).

### Channel backfill (before Phase 2)

If you still have rows with empty `ChannelId` from Phase 1:

1. Stay on the Phase 1 deploy and run `/admin assign-channel` in each server.
2. Confirm `/admin stats` shows **Unassigned channel rows = 0**.
3. Then deploy this Phase 2 build (strict channel filter; `assign-channel` removed).

Phase 2 logs a startup warning if any unassigned rows remain (they are hidden from
channel-scoped reports).

### Migrating an existing database

On startup, if `WeeklyMetrics` exists without `GuildId`, the bot rebuilds the table and assigns every existing row a guild:

1. Set `LEGACY_GUILD_ID` to your Discord server’s snowflake ID (Developer Mode → right-click server → Copy Server ID) **before** the first upgraded start.
2. If `LEGACY_GUILD_ID` is unset, rows are tagged `GuildId=legacy` and a warning is logged (you can still query them only under that literal id).

If the table has `GuildId` but no `ChannelId`, startup adds `ChannelId` default `''` (unassigned) for all existing rows — backfill those before relying on Phase 2 isolation.

Fresh databases skip migration and create the new schema directly.

## Custom emojis

`assets/emojis/` holds the bot's own emoji art (128x128 PNGs, listed with previews in its `README.md`), all drawn by `scripts/make_emojis.py`. They're uploaded to the bot's application, not to any server, so the bot can use them everywhere. At startup it fetches them by name (`bot/utils/emojis.py`). Reports put a short headline above their code block, with metric icons, a 1-2-3 podium and growth arrows. Custom emojis don't render inside code blocks, so the tables stay plain. If an emoji is missing, the headline drops it or uses a standard emoji instead.

To add or redraw emojis, edit the generator, rerun it, then upload:

```bash
.venv/bin/python scripts/make_emojis.py
.venv/bin/python scripts/upload_emojis.py --dry-run
.venv/bin/python scripts/upload_emojis.py              # new names only
.venv/bin/python scripts/upload_emojis.py --replace kills,zombie   # redrawn ones
```

The upload uses `DISCORD_TOKEN` from `.env` (`--env-file .env.testing` for the testing bot). Restart the bot afterwards to pick up new IDs.

## Discord SKUs

The paid plans are sold as two guild-subscription SKUs (Alliance, Command). Discord's API can list SKUs but not create or edit them, so they're kept by hand in the Developer Portal (Monetization → Manage SKUs). `bot/utils/skus.json` records what each one should be: name, monthly price, description and up to 6 benefits. Its `apps` section holds the SKU IDs for each Discord app, because production and the testing bot sell the same plans under different IDs. Each benefit names the tier limits and features it promises, and the tests fail if those stop matching `bot/utils/tiers.py`, if the text breaks Discord's length limits, or if the site's prices differ.

To change a listing, edit `skus.json` first, then copy it into the portal and check:

```bash
.venv/bin/python scripts/sync_skus.py portal                 # what to type into the portal
.venv/bin/python scripts/sync_skus.py                        # portal matches skus.json?
.venv/bin/python scripts/sync_skus.py --require-published    # ...and both are on sale
.venv/bin/python scripts/sync_skus.py entitlements grant --guild <server id> --tier mid
.venv/bin/python scripts/sync_skus.py entitlements list
.venv/bin/python scripts/sync_skus.py entitlements remove --id <entitlement id>
```

These use the production bot's token from `.env`. For the testing bot, add `--env-file .env.testing` right after `sync_skus.py`.

The check sees only names, types and published state; price, description and benefits are compared by eye. A published SKU has to be unpublished to edit anything but its price, and a price change applies to new subscribers only. Test entitlements give a server a SKU without paying, and the bot treats them like a real subscription until they're removed.

**Subscriptions.** The bot records each Discord entitlement for one of these SKUs as a `GuildEntitlement` row (`Source='discord'`, `ExternalId` = the entitlement ID), so a paid plan works like a gift or trial: the highest active plan wins, and a lapsed subscription falls back to any gift. Subscribing adds the row with no end date; Discord doesn't touch it on renewal or cancellation, and only sets an end when the subscription actually runs out. The bot keeps the plan for `PAID_GRACE_DAYS` (7) after that end, because Discord doesn't say whether it was cancelled or a payment failed. A refund deletes the entitlement and the plan goes at once. Each new gateway session (startup, or a reconnect that couldn't resume) fetches the full list and reconciles, so events missed while the bot was down are caught up, and a row whose entitlement is no longer listed is revoked. Every change is in `EntitlementAudit` (`discord_add`, `discord_update`, `discord_revoke`). A new subscription posts a thank-you in the same place as a trial's heads-up. The code is in `bot/utils/billing.py` and `bot/cogs/billing.py`.

**Selling.** `BILLING_ENABLED=true` adds Discord's subscribe buttons to `/premium` (plans above the server's current subscription) and to every "needs a higher plan" reply (the plan needed and up). Leave it off until the SKUs are published: Discord rejects messages with an unpublished SKU's button, so the bot falls back to sending the reply without buttons. Subscriptions are recorded either way.

## Branding

`assets/branding/` holds the bot's icon, profile banner, support server icon and the website's link preview, drawn by `scripts/make_branding.py`. Its `README.md` says where each one is uploaded.

## Policy site

`site/` holds the public website: a home page, the Privacy Policy (`privacy.html`) and the Terms of Service (`terms.html`). It's plain static HTML with no build step, published as the Cloudflare Pages project **`lastz-assistant`** (`https://lastz-assistant.pages.dev`). Pages serves `privacy.html` at `/privacy`; use those URLs in the Discord Developer Portal (General Information → Privacy Policy URL and Terms of Service URL).

**Before publishing**, replace every highlighted placeholder (`[OPERATOR NAME]`, `[CONTACT EMAIL]`, `[COUNTRY]`). This lists any that are left:

```bash
grep -rn 'class="todo"' site/
```

**Deploy:** either connect this repo in the Cloudflare dashboard (Workers & Pages → Create → Pages → Connect to Git, framework preset *None*, no build command, build output directory `site`), or upload directly:

```bash
npx wrangler pages deploy site --project-name lastz-assistant
```

**Keep it in step with the bot.** The policy describes real behaviour (30-day retention after removal, subscriptions extending it, 30-day backups, size-limited logs). `tests/test_site.py` fails if the retention defaults change without the policy changing too; update the "Last updated" date with any edit.

## Tests

```bash
python -m unittest discover -s tests
```

The suite includes `tests/test_vision_samples.py`, which runs every screenshot in `samples/` through the configured vision model (the same entry point and prompts the bot uses) and checks the extracted names and values. It reads `OCR_VISION_*` from `.env` and swaps `host.docker.internal` for `127.0.0.1` when run outside Docker (or set `OCR_VISION_TEST_BASE_URL`). If the server is unreachable those tests are skipped with a reason; set `RUN_VISION_TESTS=0` to skip them deliberately. Everything else runs offline.

### Name-matching eval

`scripts/eval_names.py` measures how well OCR'd names are mapped to stored players (`docs/name-matching-plan.md`, Part 6). Each sample has a hand-checked `samples/<name>.truth.json`; `samples/roster.json` is a fake channel roster with a few true names left out (new players) and decoys one character, case or look-alike away from a true name. It reports accuracy, **false merges** (mapped onto a different stored player; the gating metric, target 0), new-player recall and splits, per sample and overall.

```bash
python scripts/eval_names.py                                  # offline, model replies in samples/ocr_cache/
python scripts/eval_names.py --cache samples/ocr_cache/synthetic   # truth with injected misreads
python scripts/eval_names.py --record                         # re-run the vision model, refresh the cache
python scripts/eval_names.py --live --matcher pkg.mod:func    # fresh OCR, another matcher
python scripts/eval_names.py --roster-hints --record         # roster in the prompt, cache in samples/ocr_cache/roster/
python scripts/eval_names.py --matcher scored --decoys-only   # true name gone, only its case/look-alike decoy stored
python scripts/eval_names.py --renames                        # rename detection on tests/fixtures/name_renames.json
python scripts/benchmark_ocr.py --runs 3 --roster samples/roster.json   # latency with the roster in the prompt
```

`--roster-hints` sends `samples/roster.json`'s names in the prompt (as `OCR_ROSTER_HINTS` does), scores with `--matcher scored` by default, and adds how often the model's `player` pick was right, wrong, put a new player on a stored name, or named someone not on the screenshot.

`--decoys-only` drops each true name that a decoy shares its case/look-alike key with (`KBeezCONC`, `MiniAB`), so only the decoy is stored: merging into it is a false merge. `--renames` scores in-game rename detection over the rename fixtures: true renames suggested, near misses suggested (target 0) and the chain, which upload-time detection leaves alone.

`--matcher baseline` is today's `reconcile_names`; register new matchers in `MATCHERS`. `tests/test_name_eval.py` runs the eval offline and checks the misread corpus (`tests/fixtures/name_misreads.json`) and rename fixtures (`tests/fixtures/name_renames.json`).

### End-to-end tests in Discord

`.claude/skills/discord-e2e/SKILL.md` lets Claude Code test the bot in real Discord through its built-in browser pane, signed in as you, in the control server's test channel only, against the testing bot. It runs `/help`, `/ingest batch` (with and without the @mention), the `/ops` views and a clean-up, then checks each result against the bot's logs and database. Uploads use the small fixture `tests/e2e/general_profile_small.jpg` (PrincessPea, HQ 24, Power 65.4M). Ask Claude to "run the Discord end-to-end tests"; sign in yourself if asked, with the QR code from the Discord app.

## Project layout

```
bot/
  main.py           # entrypoint
  config.py         # env settings
  cogs/             # admin, detailed, health, help, ingest, ops, planner, reports, trivia
  db/               # SQLite helpers
  ocr/              # Vision-model OCR (oMLX) and response parsing
  reporting/        # markdown + matplotlib
  trivia/           # question bank (questions.json) and match scoring
  utils/            # logging, parsing
data/               # placeholder only; the database lives in BOT_DATA_DIR
Dockerfile
docker-compose.yml
docker-compose.testing.yml  # the testing bot, used by scripts/release.sh
```

## Discord developer checklist

1. [Discord Developer Portal](https://discord.com/developers/applications) → New Application → Bot
2. Copy token → `DISCORD_TOKEN`
3. Privileged Gateway Intents: leave all **off** (the bot requests none)
4. OAuth2 URL Generator: scopes `bot` + `applications.commands`
5. Permissions: View Channels, Send Messages, Embed Links, Attach Files, Read Message History (`117760`)
6. Commands register globally on every start. If they are missing or listed twice, run `/ops sync` in the control server. Set `DEV_GUILD_ID` only on a development bot: commands then go to that one server instead, for instant updates
