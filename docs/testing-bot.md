# Build, test, promote

Every change to the bot goes through a second Discord application,
**LastZ Assistant - Testing**, before it reaches real servers.

| Step | Where | Command |
|---|---|---|
| **Build** | A branch in its own worktree | Commit there, with `master` merged in |
| **Test** | The testing bot | `scripts/release.sh test`, try it in #test-bot-testing, then `scripts/release.sh pass "what was tested"` |
| **Promote** | Production | `scripts/release.sh promote` |

Run the commands from the branch's worktree.

- **`test`** builds the committed branch and starts it as the testing bot. There
  is one testing bot, so it refuses to replace another branch's test unless you
  pass `--take-over`.
- **`pass`** records that the exact version now running passed. Run it only after
  checking the change in Discord. Any later commit, or new work on `master`,
  needs another test.
- **`promote`** checks for that pass, runs the test suite, merges into `master`,
  restarts production, waits until it's healthy, then pushes. Changes that never
  reach the running bot (assets, docs, site, tests, scripts) skip the testing bot and the
  restart. If production doesn't become healthy, it stops before pushing and
  prints the roll-back command.
- **`promote --untested "reason"`** is for emergencies. The reason goes in the
  merge commit.
- **`status`**, **`logs`** and **`stop`** act on the testing bot only.

Don't merge into `master` by hand: production runs the `bot/` folder of the main
checkout, so a merge changes its files at once and any restart or `/ops reload`
picks them up.

## How it's kept apart from production

It has its own token, container (`lastz-assistant-testing`), Compose project
(`lastz-testing`), database and backup folder. `release.sh test` refuses to start
with production's token or folders. The bot itself refuses to start with
`BOT_INSTANCE=testing` unless `DEV_GUILD_ID` is set, so its commands never
register globally. Its alert DMs and `/ops health` start with `[testing]`.

Both bots share the OCR server, so keep large test uploads away from reset day.

## One-time setup

1. **Discord application.** In the [Developer Portal](https://discord.com/developers/applications),
   create the application with a bot. Leave all privileged intents and **Public
   Bot** off. Invite it to the testing server with the `bot` and
   `applications.commands` scopes.
2. **Settings.** In the main checkout, copy `.env.testing.example` to
   `.env.testing` and fill it in. Every worktree uses that one file. Git ignores it.
3. **Emojis.** `scripts/upload_emojis.py --env-file .env.testing`
4. **Subscriptions.** The app has its own copies of the two paid plans, for test
   purchases. Their IDs are under `apps` in `bot/utils/skus.json`; check them with
   `scripts/sync_skus.py --env-file .env.testing`.

## Database changes

The testing database is kept between branches. If a branch changed the database
in a way another branch can't read, stop the testing bot and delete the folder
in `.env.testing`'s `BOT_DATA_DIR`; the next `test` starts with an empty one.
