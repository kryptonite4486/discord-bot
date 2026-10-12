# Plan: roster-aware OCR name matching

Goal: map every OCR'd row to the right player automatically once a channel has
an established roster, without ever merging two different players.

## Where things stand

- `bot/ocr/vision.py` `_prompt_for_kind` asks the vision model for
  `{"player", "value"}` rows. The model has no idea who is in the alliance.
- `bot/cogs/ingest.py` `_process_attachment` runs `reconcile_names` (in
  `bot/utils/names.py`) per screenshot against `player_name_counts`. It only
  fixes capitalisation, look-alikes (`0/o`, `1/l/i`, `5/s`) and stray symbols.
  Anything else (a dropped letter, `rn`→`m`, a truncated name) becomes a new
  player.
- Splits are cleaned up later by hand: `/admin duplicates` (`group_variants`)
  and `/admin rename-player`. Those manual fixes aren't remembered, so the same
  misread can come back next week.
- Pasted data (`_ingest_pasted`) skips reconciliation entirely.

## Decisions

- **Premium feature.** Add a new feature key, `auto_names`, in
  `bot/utils/tiers.py` and grant it to Alliance and Command. On Free, a server
  keeps exactly what it has today (`reconcile_names`: capitalisation,
  look-alikes and stray symbols), so nothing gets worse. Everything new in this
  plan is gated: the player list in the prompt, fuzzy matching, learned
  aliases, suggestions and rename detection. Free ingests add one upsell line
  when the premium matcher would have done more, e.g. "3 names could have been
  matched automatically on the Alliance plan." Leave the matcher running in
  shadow mode on Free to count this, without applying anything. While
  `TIERS_ENFORCED` is off, `check_feature` passes as it does for every other
  feature.
- **In-game renames get consolidated.** When a player changes their name in
  the game, it is still the same account, so all of their history moves to the
  new name (see Part 4).
- **Players are channel-specific.** Candidate pools, the player list sent in
  the prompt, aliases and rename detection all stay within one guild + channel.
  Matching never looks at other channels.

## Guiding rule

**A wrong merge is worse than a split.** A split is visible in
`/admin duplicates` and fixed with one rename. A wrong merge silently corrupts
two players' history, and `rename_player` can't pull rows apart again. So the
model's output is a hint, deterministic code makes the final call, and anything
uncertain goes to a person.

## Part 1: roster in the prompt

### Which names to send
- New DB method `roster_for_prompt(guild_id, channel_id)`: names with rows in
  the last 8 weeks, most recent first, capped at 150 (an alliance holds 100, so
  this leaves room for recent leavers). Sorted alphabetically before sending so
  the prompt doesn't change between runs.
- The latest `general` (member-card) upload is the best roster because it lists
  the whole alliance. When one exists from the last 2 weeks, always include all
  of its names.
- Cold start (no roster yet): use today's prompt unchanged.

### Prompt change
Add the roster as a JSON array so unusual characters arrive intact, and ask for
**two** name fields:

```
Known members of this alliance (JSON): ["Alice", "KyoKilla", ...]
For each row return:
  "read":   the name exactly as shown on screen,
  "player": the known member it matches, copied exactly from the list,
            or null if none clearly matches (new players do appear),
  "value":  ...
Never output a known member who is not visible in the screenshot.
```

We ask for `read` as well because small local models tend to force a name onto
the closest roster entry. With the raw read we can check the model's choice
(Part 2, tier 4) and fall back to it when the two disagree.

### Cost and limits
- About 150 names × ~5 tokens ≈ 750 extra input tokens per image. That is fine
  for oMLX, but measure it with `scripts/benchmark_ocr.py` because prefill time
  on the local model is the cost that matters.
- Output roughly doubles for names, so raise `MAX_TOKENS` from 1024 to about
  1536.
- `_player_name` and `_rows_to_metrics` carry both fields. `ExtractedMetric`
  gets `read_name: str | None` and `model_match: str | None`.
- The dedup in `extract_metrics_via_vision` currently keys on
  `player_name.lower()`. Make it key on the resolved name instead.
- Gate it behind `OCR_ROSTER_HINTS` (default off) until the evaluation in
  Part 6 shows it helps on our model.

### Built (step 7)
- `Database.roster_for_prompt` picks the names. "From a member-card upload"
  means the latest week with `HQLevel` rows (only `general` stores HQLevel).
- `ExtractedMetric.player_name` is always the read. `model_match` is the
  model's pick, kept only if it is in the roster. When a reply omits `read`,
  its `player` becomes the name with `read_name`/`model_match` None, so tier 4
  never sees an unverifiable claim.
- Ingest fetches the roster once per request, only with the flag on and
  `auto_names`. `scripts/eval_names.py --roster-hints` and
  `scripts/benchmark_ocr.py --roster` measure it.
- First measurement (Qwen2.5-VL-7B-4bit, 6 samples, 89-name roster): no
  accuracy change (100% → 100% with the scored matcher; the samples read
  cleanly either way), 0 false merges either way, 4/4 new players kept, every
  model pick on a new player was null. Latency rose by about a third (1.52 s →
  2.01 s mean per image; 2.21 s with 150 names). With true names removed from
  the roster so that only decoys remained, the model's pick was wrong 10 of 21
  times, but tier 4 rejected every bad pick. So the flag stays off until real
  misreads show a gain.

## Part 2: deterministic post-processing (the authority)

Replace `reconcile_names` with a scored matcher in `bot/utils/names.py`. For
each read row the candidates are the channel's stored names plus learned
aliases. Tiers are checked in order and the first hit wins:

| Tier | Signal | Action |
|---|---|---|
| 1 | Exact stored name | accept |
| 2 | Learned alias (Part 3) maps the read to a name | auto-apply |
| 3 | Same casefold or `lookalike_key` (today's logic) | auto-apply |
| 4 | Model's `player` is in the roster **and** close to its own `read` (same `lookalike_key`, or similarity ≥ 0.80) | auto-apply |
| 5 | Fuzzy: best stored candidate with similarity ≥ 0.88 and a lead of ≥ 0.08 over the runner-up | auto-apply |
| 6 | Fuzzy: 0.70–0.88, or a narrow lead | **suggest** (Part 3) and save under the read name |
| 7 | Nothing close | new player, saved as read |

Details:
- **Similarity:** Damerau-Levenshtein ratio on `lookalike_key`, using stdlib
  `difflib` or a small in-house function so we don't add a dependency. Add OCR
  confusions to `_LOOKALIKES` and as multi-character rules: `rn↔m`, `vv↔w`,
  `cl↔d`, `8↔b`, `2↔z`.
- **Short names** (key of 4 characters or fewer) never take tiers 5 and 6.
  A single edit is too large a share of the name.
- **One-to-one assignment over the whole batch**, not one screenshot at a time.
  Scrolling screenshots of one leaderboard share a roster. Score every
  (read, candidate) pair across the batch, then assign greedily by score.
  A stored name already read exactly anywhere in the batch is taken. Two reads
  competing for one name fall to "suggest". This extends today's per-image
  ambiguity rule, so `_run_ocr_batch` must reconcile after all images are read
  and before saving.
- **Value continuity** as a confidence adjustment. Use the candidate's most
  recent stored value for the same metric:
  - Power or Arena within ±40% of last week: +0.05.
  - Power changed more than 5×, or Kills went down: the match is demoted to
    "suggest". This reuses the thresholds in `bot/utils/plausibility.py`.
  - This is especially useful for telling apart similar names such as
    `Player1` and `Player2`, which tiers 1–3 must never merge.
- **The absence pool:** roster members who are missing from the batch are the
  most likely targets for an unmatched read. When exactly one missing member is
  in the fuzzy range and nobody else is, move that candidate up one band (from
  suggest to auto-apply only if continuity also agrees).
- Run the same matcher in `_ingest_pasted`. Pasted text has typos too.

Output per row: `(final_name, tier, score, runner_up)`. The ingest summary keeps
`🔤 matched` lines for auto-applies and adds a line for suggestions.

## Part 3: learning from corrections

New table:

```sql
CREATE TABLE IF NOT EXISTS PlayerAlias (
    GuildId TEXT NOT NULL,
    ChannelId TEXT NOT NULL,
    AliasKey TEXT NOT NULL,        -- lookalike_key of the misread
    PlayerName TEXT,               -- canonical name; NULL = "this is NOT an alias"
    Source TEXT NOT NULL,          -- 'admin_rename' | 'suggestion_accept' | 'suggestion_reject'
    CreatedAt TEXT NOT NULL,
    PRIMARY KEY (GuildId, ChannelId, AliasKey)
);
```

How it gets filled:
- `/admin rename-player old→new` records `old`'s key → `new`, so a manual fix is
  only needed once.
- **Suggestion review:** for tier 6, the ingest reply adds
  `❓ `Kyokila` looks like `KyoKilla`` with **Same player** and **New player**
  buttons:
  - **Same player** runs `rename_player` for that read name in that channel and
    records the alias.
  - **New player** records a negative alias (`PlayerName = NULL`), so the pair
    is never suggested again.
  - With no answer, the data stays under the read name, and
    `/admin duplicates` still finds it later.
- **Who can answer:** only the user who uploaded the data and server admins
  (the same check `/admin` uses). Anyone else who clicks gets an ephemeral
  "only the uploader or an admin can answer this".
- **Suggestions are stored, not just shown.** A new `NameSuggestion` table
  holds the guild, channel, read name, suggested name, kind
  (`misread` | `rename`), score, `UploaderId`, the message it was posted in,
  and a status (`open` | `accepted` | `rejected` | `stale`). Buttons use
  `discord.ui.DynamicItem` with the suggestion id in `custom_id`, so they keep
  working after a bot restart or after the 15-minute interaction window.
  `/admin name-review` (premium) lists open suggestions for a channel. A
  suggestion goes `stale` if a rename makes it irrelevant, for example if either
  name no longer has rows.
- Aliases are checked at tier 2, before fuzzy matching, and a negative alias
  blocks tiers 4–6 for that pair.
- **As built (step 4):** a negative alias keyed only by `AliasKey` would block
  the read against *every* stored player, and a second rejection for the same
  key would overwrite the first. So `PlayerAlias` gained `RejectedName`
  (part of the primary key, `''` for the key's own answer). **New player** /
  **Different player** store `RejectedName = <suggested name>` with
  `PlayerName = NULL`; `match_names(rejected=...)` drops just that player from
  tiers 3–6 for the read. A row with `RejectedName = ''` and `PlayerName = NULL`
  keeps the old "nobody stored" meaning. Rejections follow `repoint_aliases`.

## Part 4: in-game renames

A rename looks different from a misread. The new name is usually nothing like
the old one, so string similarity can't catch it. What gives it away is the
data around it: an unknown name appears in the same week that one known player
stops appearing, and the two have matching stats.

### Detection
This runs after Part 2, on reads that ended as "new player" (tier 7).

- **Candidates:** players in this channel who have rows in the last 2 weeks
  but none in the current week, and who aren't in this batch.
- **Evidence by metric:**
  - **Member cards (General/Arena):** HQ level equal, or +1. Power within ±10%
    of the candidate's last value. This is the strongest signal.
  - **Power / Kills leaderboards:** value within ±10%, and Kills not lower than
    the last stored value.
  - **VS / Tech:** points swing a lot from week to week, so these never start a
    rename suggestion on their own. They only add support when another dataset
    in the same channel already points at the same pair.
- **When to suggest:** exactly one candidate fits the evidence, and no other
  new name in the batch fits the same candidate. Anything ambiguous is left
  alone, and `/admin rename-player` remains the manual path.
- **Never automatic.** A rename is always a suggestion. A wrong consolidation
  merges two real players, which is the worst outcome.

### Consolidation
The ingest reply shows:

```
🔁 `NewName` may be `OldName` renamed
[Renamed — merge history] [Different player]
```

**Renamed — merge history:**
- Runs `rename_player(old → new)` for the channel. The **new** name becomes the
  stored spelling, because it is what future screenshots will show. This is
  the opposite of a misread fix, where the stored spelling wins.
- Records an alias from `lookalike_key(old)` to `new`, so late uploads of older
  screenshots land on the right player.
- Repoints existing aliases for `old` to `new`, so no alias chain is left
  pointing at a name with no rows.
- Same-week collisions are handled by `rename_player`'s existing conflict
  handling. One isn't expected here, because a candidate must have no rows in
  the current week.
- `PlayerAlias.Source` gets a new value, `rename`.

**Different player** records a negative alias for the pair, so the suggestion
doesn't come back.

Admins doing a rename by hand use `/admin rename-player` as today, and it now
records the alias as well (Part 3).

### As built (step 5)
- `bot/utils/renames.py` `detect_renames` is a pure function. It takes the
  batch's tier-7 reads with their values, and the candidates from
  `Database.rename_candidates`, which returns the channel's players with rows
  in the last `RENAME_WEEKS = 2` weeks and none in the upload's week, with
  their latest value per metric. Ingest also drops every name the batch
  claims: exact reads, applied matches and suggestion targets.
- **Fit rules:** `rename_fit` uses `RENAME_TOLERANCE = 0.10` for Power, Arena
  Power and Kills, and `RENAME_HQ_STEP = 1` (HQ equal or one higher).
  - Kills going down and Power collapsing or jumping 5× come from
    `plausibility.continuity` ("conflict").
  - Every metric both sides have must fit, and at least one of
    `STARTING_METRICS` (Power, ArenaPower, Kills) must be among them.
  - HQ alone, VS and Tech never start a pair, and VS/Tech never veto one.
    Within one batch a read carries one dataset's metrics, so a VS or Tech
    upload suggests nothing. Cross-dataset support from earlier uploads is
    left to step 6.
- **Unambiguous:** the read fits exactly one candidate, and every candidate
  it fits is fitted by no other new read. **This near-miss rule is what keeps
  leavers and joiners apart.** Two leavers fitting one joiner, one leaver
  fitting two joiners, or a joiner whose values miss the window (or whose
  Kills or HQ went down) gives no suggestion. Because the names give no
  support at all, the tolerance is 10%, against 40% for misread continuity.
- **Skipped:**
  - pairs rejected with **Different player** (`rejected_aliases`, keyed by
    the new name);
  - reads with a "nobody stored" alias;
  - candidates whose own key aliases to another name (already consolidated).
- **Chains (A→B→C):** at C's week both A and B can be candidates. Of a pair
  linked by an *open* rename suggestion (A→B still unanswered), only the
  newest name (B) stays a candidate. Without such a link, A and B are two
  leavers fitting one read: ambiguous, so nothing is suggested. If A→B was
  accepted, A has no rows left and isn't a candidate. So
  `bulk-rename-chain` is left alone at upload time, and collapsing chains
  is step 6's job.
- **Ingest:** detection runs inside `_resolve_names` after `match_names`,
  wrapped so a failure only loses the suggestion.
  - Premium stores `NameSuggestion(kind="rename", ReadName=new,
    SuggestedName=old, Score=1 - largest relative gap)` through
    `_store_suggestions`, and the reply shows the 🔁 line from
    `suggestion_line()` with the existing buttons.
  - Free counts the renames for the 🔒 upsell line only (shadow mode).
  - Pasted rows go through the same path.
- **Tier-3 safety fix (same step):** a read whose key matches exactly one
  stored name used to be applied regardless of values. It now falls to a
  suggestion when `continuity` says "conflict" or "doubt" (or a different
  value is already stored this week). With agreeing values or no history it
  is applied as before. `reconcile_names` (Free) is unchanged.
- **Eval:**
  - `scripts/eval_names.py --renames` scores the 14 fixtures: 5/5 true
    renames suggested, 0/8 near misses, 0 wrong, and the chain left alone.
  - `--decoys-only` removes the true names that case or look-alike decoys
    imitate. With the old tier 3, the scored matcher merged 6 rows (live
    cache) and 5 rows (synthetic cache) into decoys; with the fix it merges
    0, and the normal eval numbers are unchanged.

## Part 5: bulk clean-up on upgrade

A server that ran on Free has probably built up splits that today's narrow
matcher missed, and renames that were never merged. When it gains
`auto_names`, run the premium matcher once over each channel's existing data
and present the results for review.

### Trigger
Upgrades come from several places: Discord purchases (`billing.py`
`on_entitlement_create`), gift codes, trials, and admin grants
(`premium.py`). Rather than hooking each one, run the pass **lazily**:

- Add a column `NameBackfillAt` per guild + channel (a small new table, or
  `GuildSettings` keyed by channel).
- On the first premium ingest into a channel where it is unset, queue the pass
  for that channel after the ingest reply. Set the column when the pass
  finishes, even if it found nothing.
- `/admin name-review rescan:true` re-runs it on demand, for example after a
  big manual import.
- If the premium tier lapses and comes back, don't run the pass again
  automatically. Merges already confirmed stay, because they are fixes to the
  data, not a premium feature.

### What it looks for
It only looks at names that already exist in the channel; nothing is re-OCR'd.

- **Misread pairs:** stored names that tiers 3–6 in Part 2 would match to each
  other. The name with more rows is the target. Pairs with a value **for the
  same metric in the same week** are left out, because two names on one
  leaderboard are two players. (Corrected in step 6: the first draft left out
  any pair with rows in the same week, but real misreads usually share a week
  with their target under another dataset; see "As built (step 6)".)
- **Renames:** name A's last week is directly followed by name B's first week,
  with the Part 4 stat evidence. Chains (A→B→C) collapse to the newest name.
- Pairs already answered (positive or negative aliases) are skipped.
- Everything uses the one-to-one rule: a name appears in at most one
  suggestion, and the strongest pair wins.

### Presenting it
- Post one summary message in the channel: "Found N possible duplicate names
  and M possible renames from before you upgraded". It has a **Review** button
  that opens the suggestions in pages, each with **Merge** / **Not the same** /
  **Skip**.
- The page also has **Merge all high-confidence**, for tier 3–5 misreads only.
  It never covers renames or tier 6, which stay one-by-one.
- **Who can answer:** server admins, plus the user whose upload triggered the
  pass. This is the same uploader-or-admin check as per-ingest suggestions.
- Take one backup before the first merge of a review session (the same backup
  `/admin rename-player` takes), not one per merge.
- Every suggestion is a `NameSuggestion` row, so the review can be closed and
  reopened later with `/admin name-review`.

### As built (step 6)
- **Scanner:** `bot/utils/name_scan.py` `scan_history(history, aliases=,
  rejected=, answered=, open_suggestions=, cap=)` is a pure function over
  `Database.channel_history` (week → player → metric → value). It returns
  `ScanPair`s in `NameSuggestion` terms (misread: `read` → `suggested`;
  rename: old `suggested` → new `read`) with a band, plus counts.
- **Misreads** reuse the matcher's constants and helpers (`match_key`,
  `AUTO_MIN`, `AUTO_LEAD`, `SUGGEST_MIN`, `SHORT_KEY_MAX`, the numbers rule).
  Tier 4 needs the model's pick, so it doesn't apply.
  - **Same-week correction:** a pair is left out only when both names have
    a value for the same metric in the same week. In the production dry run
    50 of the 70 pairs found share a week with their target under another
    metric (a member-card misread beside the right spelling on the VS board),
    so the first draft's rule would have dropped most real misreads.
  - **Continuity:** each of the variant's values is compared with the
    target's nearest values for that metric the week before and the week
    after (`plausibility.continuity`). Agreement adds `CONTINUITY_BONUS` to
    a fuzzy score, as at ingest. A conflict drops a fuzzy pair and turns a
    tier-3 pair into a tier-6 question.
  - Several stored spellings sharing a key: as in `match_names`, only the
    values can single out the target (the name with most rows), else tier 6.
- **Bands:** `NameSuggestion.Confidence` (`normal` | `high`, new column,
  default `normal`; upload-time suggestions stay `normal`). High needs all of:
  tier 3 or 5, values that agree, the same digits, not a truncation (one key
  the start or end of the other), and, for tier 5, the variant's weeks inside
  the target's first..last weeks. The last rule was added after the dry run:
  a fuzzy pair whose names follow one another may as well be a rename to a
  similar name. Renames and tier 6 are never high.
- **One-to-one:** greedy, high first, then tier, then score. A name is moved
  by at most one pair, and a moved name is never a target. A target may take
  several variants (one player misread several ways), but if two of them
  share a slot, none of that target's pairs stays high. Names in open
  suggestions aren't moved again.
- **Renames:** misread variants count as their target. Then, week by week,
  the names first seen that week are run through `detect_renames` against
  the names last seen in the `RENAME_WEEKS` before it, over everything stored
  that week (all datasets combined). Every compared starting metric must fit,
  and the near-miss rule applies within that week. A name already given a
  successor is dropped from later weeks' candidates, and an open rename
  suggestion links its pair as at ingest.
  - **Chains** collapse to the newest name: A→B, B→C are stored as A→C and
    B→C (score: the weakest link). `name_renames.json` `bulk-rename-chain`
    gives Tango→Victor and Uniform→Victor.
  - **VS/Tech** still neither start nor veto a rename (`rename_fit` ignores
    them), and they add no extra support either.
- **Skipped:** pairs answered either way (`NameSuggestion` accepted/rejected,
  in either direction), rejected pairs and positive aliases between the two
  names, and "nobody stored" aliases for fuzzy tiers.
- **Cap:** at most `MAX_SUGGESTIONS = 50` per pass: high misreads first, then
  renames, then the rest by score. `over_cap` is reported, and a rescan after
  answering finds the rest (open suggestions block their names).
- **Trigger:** `NameBackfill (GuildId, ChannelId, CompletedAt)` is a new table
  (not a `GuildSettings` column, which is per server). `bot/utils/name_backfill.py`
  `queue_after_ingest` is called after the reply of `/ingest image`, `zip`,
  `batch` and `text`. It creates a background task and never raises into
  the ingest. The task checks the state and `auto_names`, then `run_pass`
  takes a bot-wide lock (one pass at a time; the scan runs in a thread),
  scans, stores the suggestions (`UploaderId` = the triggering uploader),
  posts the summary, and records the pass. A failed scan leaves the state
  unset, so the next ingest retries. A failed post still records the pass,
  because the suggestions are in `/admin name-review`. `NAME_BACKFILL_ENABLED`
  (default off) gates only the automatic pass.
- **`/admin name-review rescan:true`** runs `run_pass(force=True)` with the
  admin as uploader, and replies privately (no channel post).
- **Review UI** (`bot/utils/name_review.py`):
  - **Skip** is `names:sug:<id>:skip`. It stores nothing and replaces the
    row with a disabled "skipped, still open" button.
  - Pages became a cursor, `names:from:<channel>:<after id>` (**Next ▶**
    after the last shown, **◀ Back to start**). With page numbers, answering
    or skipping on one page pushed unseen suggestions past the next page.
    Old `names:page:` buttons open the review from the start.
  - The summary's **Review** is `names:review:<channel>`. Paging is open to
    admins and to uploaders of open suggestions in the channel.
  - **Merge all high-confidence** is `names:all:<channel>`. It covers the
    high misreads the clicker `can_answer`, one at a time, each under its
    suggestion lock. It stops at the first conflict, backup failure or
    error, reports, and refreshes the page.
- **One backup per review session:** `rename_with_alias(session=True)` skips
  the backup when the same server took one in the last
  `BACKUP_SESSION_SECONDS = 15 min` (in memory). Every suggestion answer uses
  it (`merge_suggestion`); `/admin rename-player` still always takes one.
- **Re-point instead of stale:** after any merge through `rename_with_alias`
  (answers and `/admin rename-player`), `Database.repoint_name_suggestions`
  points open suggestions naming the old name at the new one in the alias
  channels, excluding the one being accepted. A pair that would name one
  player twice, or duplicate an open pair, closes as stale. Accepting
  Uniform→Victor before Tango→Uniform now turns the latter into Tango→Victor.
- **Dry run** (a copy of the production database; 6 channels, 2–6 weeks,
  100–225 names each; about 1 s per scan for 225 names):
  - 12 high and 55 normal misread pairs, 3 renames, 0 chains, 0 over the cap.
  - 5 pairs left out by the same-metric-same-week rule.
  - The high pairs checked by hand were all plausible: an accent or symbol
    misread, a doubled or dropped letter, or a pair whose datasets
    complement each other in the same week.
  - Normal pairs include likely different players, e.g. two names sharing a
    long prefix and different suffixes. These are tier-6 questions, as
    intended.
  - One of the 3 renames looks doubtful: Power fell 9% while HQ rose by one,
    which is inside the ±10% window.
  - One excluded pair had the **same** value in the shared slot: the same
    row read under two names from overlapping screenshots. It is left out;
    see step 8.

## Part 6: measuring it (do this first)

1. **Ground truth.** For each image in `samples/`, add
   `samples/<name>.truth.json` with the correct names and values, plus
   `samples/roster.json`. The roster holds the true names plus decoys that
   differ by one character, to test false merges.
2. **Eval script** `scripts/eval_names.py`. It runs each sample with and without
   roster hints and reports:
   - name accuracy: final name equals truth;
   - **false-merge rate**: mapped to a different existing player. The target is
     0, and this is the gating metric;
   - new-player recall: a truth name missing from the roster stays unmapped;
   - each tier's share and the suggestion rate;
   - rename detection: fixture weeks where one player's name changes, plus
     near-miss cases (a leaver and a joiner with similar Power on the same
     week). The second kind must not produce a confident suggestion.
3. **Misread corpus.** Collect real misread → correct pairs from
   `Matched OCR names` log lines and existing `/admin rename-player` history.
   Unit-test the matcher offline against them in `tests/test_names.py`, with no
   model needed.
4. **Production counters.** Log per-batch tier counts. Optionally add
   `names_auto` and `names_suggested` keys through `add_usage` so drift is
   visible in `/ops`.

Only turn on `OCR_ROSTER_HINTS` if the eval shows better accuracy, **no rise in
false merges**, and acceptable latency.

## Rollout order

1. Eval harness and ground truth: a baseline for today's pipeline.
2. Matcher upgrade (Part 2) with batch-level assignment, continuity, and the
   paste path. Gate it with `auto_names`, keeping `reconcile_names` for Free,
   and add the shadow-mode upsell counter. No model change, so it is safe to
   ship alone.
3. `PlayerAlias` table and the alias hook in `/admin rename-player`.
4. `NameSuggestion` table, restart-safe buttons limited to the uploader and
   admins, and `/admin name-review`, starting with misreads.
5. Rename detection and consolidation (Part 4).
6. Bulk clean-up on upgrade (Part 5). This reuses the matcher, rename
   detection and review UI from steps 2–5.
7. Roster prompt behind the flag. A/B it with the eval, then enable it for
   `auto_names` servers.
8. Tune thresholds from production counters and accepted/rejected suggestions.
   Open questions from step 6:
   - A shared slot holding the **same** value under both names is a
     duplicate read rather than two players. It could become a suggestion
     merged with `on_conflict="keep_target"`.
   - Renames could require Power not to fall while HQ rises.
   - Watch the accept rate of high-confidence pairs before making
     **Merge all** more prominent.

Each step is its own branch, following the one-branch-per-feature convention.
Update `FEATURE_NAMES` and the plan comparison in `docs/monetization-plan.md`
when `auto_names` ships.

## Settled decisions (log)

- Automatic matching is premium (`auto_names`); Free keeps today's matcher.
- In-game renames are consolidated under the new name after confirmation.
- Players are channel-specific; nothing matches across channels.
- Only the uploader and server admins can answer suggestions.
- Upgrading runs a one-off bulk clean-up over existing data in each channel.
- The bulk clean-up excludes a pair only for a shared week **and metric**,
  not any shared week (step 6).
