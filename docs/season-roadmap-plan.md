# Plan: season-aware player roadmaps

Status: **design draft, 2026-12-28. Nothing here is built.**

Goal: `/detailed roadmap` gives one player a growth plan that fits their
account, their server's current season and how much they spend, using reviewed
guidance rather than statistics alone.

## Why

Hand-written roadmaps for five OnE players (December 2026) showed what the data
can and can't say:

- **It can** show rank, gaps against similar accounts and activity trends.
- **It can't** show that the next hero is a better buy than the next star. Days
  before Season 2, "put hero resources in now" was wrong advice, although
  heroes really were the biggest gap.

So a roadmap needs three things: the player's numbers, the season, and
reviewed game knowledge.

## Decisions

| # | Decision | Why |
|---|---|---|
| 1 | Growth means **permanent power**: Structure + Tech + Hero + Mod Vehicle | Troops are lost in events and rebuilt quickly, so total power misleads |
| 2 | Tech donations, Versus and kills are **activity signals**, never growth targets | Donations don't add power. `TechContribution` is not the `Tech` power component |
| 3 | Near a season start, hold hero resources for a matching season hero | Taking a new hero to 4 stars costs 475 fragments; one hero's fifth star costs 500 [1] |
| 4 | **Code decides, the model only writes** | In a trial, local models copied figures correctly but added weak advice |
| 5 | Playbooks are keyed by season **name**, not number | Lost Divine Realm is Season 6 on early states and Season 5 on newer ones [2] |
| 6 | Guide sites are never read when a command runs | Sites conflict, change and disappear. A person approves every fact |
| 7 | Spend is supplied by the player, never guessed | Power and Versus don't reveal it, and guessing is intrusive |

## How it works

```
Server settings ----> season + phase --+
PlayerDetail ---------> gaps, ranks ---+--> rules --> plan --> card + charts
WeeklyMetrics --------> activity ------+     ^          |
Command options ------> faction, spend +     |          +--> model writes a summary
Playbooks (reviewed facts and advice) -------+               (optional, checked)
```

## Server setup

A state number isn't enough by itself: states start seasons at different times
and nothing the bot can read gives the date. **The season and its start date
are required; the state number is a label** that also allows shared dates later.

| Setting | Required | Used for |
|---|---|---|
| Season (picked from the playbooks) | Yes | Which playbook applies |
| Season start date | Yes | Week and phase |
| Home alliance tag | Yes | Finding "our" players in `PlayerDetail`, which also holds rivals |
| Stats channel | Yes | Activity from `WeeklyMetrics`, which is stored per channel |
| Arena channel | No | Some servers keep arena power in a separate channel, as OnE does |
| State number | No | Label; later, sharing one start date between servers |

- New command `/setup-season` with Manage Server, the same permission as
  `/setup`. It confirms by showing "Everfrost, week 1, opening phase".
- Stored as new nullable `GuildSettings` columns, added the way
  `ReportChannelId` and `DefaultWeek` were: `Season`, `SeasonStart`,
  `HomeAllianceTag`, `StatsChannelId`, `ArenaChannelId`, `StateNumber`.
- Dates use the game's clock (`bot/utils/gametime.py`).
- **Not set up:** the roadmap still works, using only permanent advice, and says
  that season advice needs `/setup-season`.
- **Next season:** an admin can enter the next season early. When a season's end
  date passes with nothing set, admins see a reminder on the roadmap. The bot
  never moves a server to the next season by itself.
- **One state per server** in version 1.

### Phases

| Phase | When | Default stance |
|---|---|---|
| Pre-season | 14 days before the start | Save; free the builders |
| Opening | Weeks 1-2 | Season economy first |
| Middle | Week 3 to the last 2 weeks | Follow the player's gaps |
| Closing | Last 2 weeks | Spend season currency that expires |
| Off-season | After the end | Permanent advice; prepare for the next season |

Each playbook can override these boundaries.

## Playbooks

One JSON file per season plus `permanent.json` for topics that outlast a season
(stars, mythic equipment, HQ), in `bot/playbooks/`. JSON because the trivia
bank already works that way: bundled, validated at startup, changes reviewed in
git.

```json
{
  "season": "everfrost",
  "name": "Everfrost",
  "known_as": ["Season 2", "Winter"],
  "next_season": "dinosaur-origin",
  "heroes": [
    {"name": "Bella", "faction": "Blood Rose", "troops": "Assaulters",
     "release_weeks": [1, 2], "pairs_with": "Licia", "fact": "s2-release-bella"}
  ],
  "facts": [
    {"id": "s2-release-bella", "text": "Bella is released in weeks 1-2.",
     "status": "unconfirmed", "checked": "2026-12-28",
     "sources": ["https://lastz.gg/guides/hero-bella"]}
  ],
  "advice": [
    {"id": "s2-hold-fragments", "phases": ["pre-season"], "spend": ["any"],
     "when": ["hero_gap"], "priority": 10,
     "text": "Hold hero fragments for the season hero that fits your faction.",
     "facts": ["star-costs"]}
  ]
}
```

- **Status** is `confirmed`, `unconfirmed` or `disputed`. Unconfirmed facts are
  worded as such on the card. Disputed facts are never shown.
- **`when`** uses a fixed list of conditions written in Python (`hero_gap`,
  `tech_gap`, `squad_underfunded`...). Playbooks can't contain logic.
- **`next_season`** lets a roadmap look ahead, such as Bella pairing with Licia.
- **A new season is a new file.** Code changes only if it needs new data.
- A test checks that every fact has a source and date, every reference exists,
  and every condition is known.

### Sources

| Source | Status (2026-12-28) |
|---|---|
| Alliance's own Discord season guides | Highest priority; not collected yet |
| lastzguides.com | Best public source: recent, checked with state 403 players |
| lastz.gg | Good on release order and Season 3; some hero details conflict with other guides |
| lastz.stresswar.com, lastzcommand.com | Blocked automated reading. Use only by hand or with permission |
| Players on states already past the season | Best way to settle a disputed fact |

Write facts in our own words with a link; don't copy guide text. Several sites
earn money from top-up links, so treat purchase advice with care.

**Upkeep:** an operator command, `/ops playbooks`, lists unconfirmed facts, facts
not checked for 60 days, and servers with no season set. Detecting changed
source pages is a later addition, and only ever prompts a review.

## Data

| Needed | Have it? |
|---|---|
| Permanent power and state rank | Yes, `PlayerDetail`, in servers with `/detailed` |
| HQ, arena, Versus, kills, donations | Yes, `WeeklyMetrics` |
| Growth in permanent power | Only after two or more weekly `/detailed import` runs |
| Main faction | No. Command option |
| Spend range | No. Command option |
| Hero roster, stars, gear, mythic progress | No. Later, from a new screenshot type or a form |
| Stockpiles | No. Say so on the card |

Known traps:

- **"State" means the captured alliances**, not the whole state. Say so.
- **Names can differ between the two tables**, because each has its own
  matching. Join on the exact name, then a look-alike match, and otherwise show
  the roadmap without activity rather than guess.
- **Renames split history.** Three of the five players had earlier weeks under
  old names. When history starts late or has a gap, suggest checking the name.
- **Partial captures** (`partial_captures`) must be left out of comparisons.
- **Capture time matters.** Weekly numbers depend on the day of the screenshot.

## Rules

All in Python, with no Discord or database code, so they can be tested alone.

1. **Position:** permanent power, state and alliance rank.
2. **Similar accounts:** the 10 players above and 10 below on permanent power.
   Compare each component with their median.
3. **Gaps:** label each component strength, on par, behind or biggest gap, by
   percentage difference. Thresholds to be tuned on real players.
4. **Squad check:** if arena power is well below the median of players with
   similar hero power (within 12%), suggest concentrating on one squad.
5. **Activity:** Versus down with donations steady suggests saving. Both down
   suggests drifting away. Leader notes only.
6. **Stages:** three targets. Stage 1 closes the biggest gap, stage 2 balances
   the account, stage 3 grows evenly. Show the rank each would reach if everyone
   else stood still. No dates until permanent growth can be measured.
7. **Season pass:** apply the playbook's advice for the phase, spend and gaps.
   **Season advice overrides gap advice when they conflict.**

### Spend

| Range | Draft approach for season heroes |
|---|---|
| Free | One hero matching the main faction, to 4 stars before anyone's fifth |
| Low | The same hero sooner, with spending timed to the hero Versus day |
| High | The matching hero at release, then exclusive equipment and the next season's partner |

These are our own drafts. No source found splits advice by weekly or monthly
spend, so the amounts and rules need input from experienced players. The bot
describes trade-offs and never tells anyone to spend money.

## Command and output

`/detailed roadmap player:<name> [faction] [spend]`

- **Card:** position, short summary, four components with status, then "now",
  "next" and first targets. Unconfirmed items are marked.
- **Charts:** player against similar accounts, and power at each stage. Arena
  against the alliance median when there is enough history.
- **Private by default**, like the rest of `/detailed`.
- **Share** posts the player version, without activity concerns or spend.
- **Leader notes** adds activity, privately, and requires Manage Server. Every
  member of a listed server can use `/detailed`, so this check is essential.
- Roadmaps are only for players in the home alliance.

## Model summary (optional)

- Two to four sentences from oMLX, from facts the rules already produced.
- New settings, separate from OCR: `ROADMAP_LLM_ENABLED` (default off) and
  `ROADMAP_LLM_MODEL`. Start with the installed `Qwen3.8-27B-MLX-4bit`, which
  took 16-34 s for a full-length message in the trial. Candidates to compare:
  the 8-bit version, and Qwen4-35B-A3B (needs oMLX 0.8.5 or later).
- Goes through the existing fair queue, because parallel requests have made oMLX
  fail before.
- **Leader-only data is never sent** when writing the player version.
- **Checked before use:** every number must be in the facts, and length and
  banned topics are enforced. Retry once, then use the standard summary.
- The command must work fully with the model off or oMLX down.

## Privacy

- Version 1 doesn't store faction or spend; they apply to one command run. They
  are visible only to the person who ran it, and the logs must leave spend out.
- Saved profiles would link a Discord user to a game account and a spending
  range. That needs opt-in, deletion through `/data delete`, and a change to
  `site/privacy.html` **before** it ships.
- Everything runs on our own hardware, as the privacy policy already says for
  screenshots. If the model summary ships, the policy should mention it.
- `GuildSettings` is deleted with the server's data after the bot is removed, but
  a server-wide `/data delete` leaves it in place today. The new columns hold no
  player data, so that can stay.

## Plans

Suggested: a new `roadmaps` feature key in `bot/utils/tiers.py`, on Command only,
since it depends on `/detailed`. Built but not enforced while `TIERS_ENFORCED`
is off.

## Build order

Each phase is usable by itself.

| Phase | Delivers | Done when |
|---|---|---|
| 1. Rules and card | Gaps, stages, card and charts, permanent advice | Results for the five December players match the agreed roadmaps, or differences are explained |
| 2. Seasons | `/setup-season`, phases, Everfrost, Dinosaur Origin and permanent playbooks | Two servers on different seasons get different, correct advice |
| 3. Sharing and leader notes | Buttons and permission checks | A member without Manage Server can't reach activity notes |
| 4. Model summary | oMLX text with checks and fallback | No invented number or leaked activity note across a test set |
| 5. Later | Saved profiles, hero and gear screenshots, source-change alerts, alliance-wide roadmap | Separate designs |

Tests use made-up players, not real members' stats. Phase boundaries need tests
around the 02:00 UTC reset.

## Risks

| Risk | Response |
|---|---|
| Wrong advice wastes scarce resources | Reviewed facts, visible uncertainty, sources one click away |
| Playbooks go stale | Checked dates, `/ops playbooks`, one owner per season |
| Admin enters the wrong date | Show the resulting week and phase when saving, and on every card |
| Upkeep falls on one person | Start with two seasons; invite players from older states to review |
| Players feel judged | Activity stays in leader notes; player wording is encouraging |

## Open questions

1. State 800's exact Season 2 start date?
2. Everfrost hero release: weeks 1-2, 3-4 and 5-6 [3], or weeks 1, 2 and 3 [4]?
3. How do free players get season heroes, and when?
4. What weekly or monthly amounts define low and high spend?
5. Who approves playbook facts, and who covers Dinosaur Origin?
6. Can any member run a roadmap for any other member, or only officers?
7. Command plan only, or a simpler version for Alliance?

## References

1. Star costs: https://lastzguides.com/heroes.html
2. Season naming: https://lastzguides.com/lost-divine-realm.html
3. Release windows: https://lastz.gg/guides/hero-bella (and the Alma and
   Harleyna pages)
4. Older schedule: https://note.com/joyful_fairy8161/n/n047d7646b2f7
5. Everfrost: https://lastzguides.com/season-2-winter.html
6. Dinosaur Origin: https://lastz.gg/guides/season-3-dinosaur-origin and
   https://lastzguides.com/season-3-dinosaur-origin.html
7. Mythic equipment: https://lastzguides.com/gear.html
