"""Running the bulk name clean-up (docs/name-matching-plan.md Part 5).

Upgrades come from several places (Discord purchases, gift codes, trials,
admin grants), so instead of hooking each one the pass runs **lazily**: the
first ingest into a channel by a server with ``auto_names`` queues it, after
the ingest reply has gone out, for any channel without a NameBackfill row.
The row is written when the pass completes, even if it found nothing, and
it is kept when a plan lapses, so a re-upgrade doesn't run the pass again.
``/admin name-review rescan:true`` runs it on demand.

The scanner (bot/utils/name_scan.py) only finds pairs; they are stored as
NameSuggestion rows (the triggering uploader as UploaderId, so they can
answer them too) and a summary with a **Review** button is posted in the
channel. Nothing is merged here.

While TIERS_ENFORCED is off every server counts as premium, so every
existing server would get the pass on its next ingest. To keep that safe:
NAME_BACKFILL_ENABLED (off by default) must be turned on for the automatic
pass, passes run one at a time bot-wide, and one pass stores at most
name_scan.MAX_SUGGESTIONS suggestions per channel.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Any

import discord

from bot.utils.name_review import ReviewButton, detached
from bot.utils.name_scan import MAX_SUGGESTIONS, ScanResult, scan_history

log = logging.getLogger(__name__)

# One pass at a time, bot-wide: the scan is CPU work (in a thread) and a
# burst of first ingests after a deploy must not pile up.
_pass_lock = asyncio.Lock()
# (guild, channel) pairs with a pass queued or running.
_queued: set[tuple[str, str]] = set()
# Strong references to running passes (asyncio keeps only weak ones).
_tasks: set[asyncio.Task[Any]] = set()


@dataclass
class BackfillOutcome:
    """One pass over one channel: what the scanner found, and the
    suggestions it stored (an open one for the same pair is not counted)."""

    result: ScanResult
    created: list[dict[str, Any]] = field(default_factory=list)

    @property
    def misreads(self) -> int:
        return sum(1 for s in self.created if s["Kind"] == "misread")

    @property
    def renames(self) -> int:
        return sum(1 for s in self.created if s["Kind"] == "rename")

    @property
    def high(self) -> int:
        return sum(1 for s in self.created if s.get("Confidence") == "high")


def enabled(bot: Any) -> bool:
    """The operator's switch for the automatic pass (NAME_BACKFILL_ENABLED)."""
    return bool(getattr(getattr(bot, "settings", None), "name_backfill_enabled", False))


async def premium(bot: Any, guild_id: str) -> bool:
    """Whether the server has auto_names (always, while tiers aren't enforced)."""
    tiers = getattr(bot, "tiers", None)
    if tiers is None:
        return True
    allowed, _ = await tiers.check_feature(guild_id, "auto_names")
    return allowed


async def scan_channel(
    db: Any, guild_id: str, channel_id: str, *, uploader_id: int | str | None
) -> BackfillOutcome:
    """Scan one channel's history and store what it finds as suggestions.
    Callers hold ``_pass_lock`` (``run_pass``)."""
    history = await db.channel_history(guild_id, channel_id)
    result = await asyncio.to_thread(
        scan_history,
        history,
        aliases=await db.player_aliases(guild_id, channel_id),
        rejected=await db.rejected_aliases(guild_id, channel_id),
        answered=await db.answered_name_pairs(guild_id, channel_id),
        open_suggestions=await db.open_name_suggestions(guild_id, channel_id),
        cap=MAX_SUGGESTIONS,
    )
    outcome = BackfillOutcome(result)
    for pair in result.pairs:
        try:
            row, created = await db.create_name_suggestion(
                guild_id,
                channel_id,
                pair.read,
                pair.suggested,
                kind=pair.kind,
                score=pair.score,
                week_start=pair.week,
                uploader_id=uploader_id,
                confidence=pair.confidence,
            )
        except Exception:
            log.exception("Storing bulk name suggestion %r -> %r failed", pair.read, pair.suggested)
            continue
        if created:
            outcome.created.append(row)
    log.info(
        "Bulk name clean-up guild=%s channel=%s: %d misread pair(s) (%d high), "
        "%d rename(s) (%d chained), %d left out for a shared week+metric, "
        "%d over the cap; %d suggestion(s) stored",
        guild_id,
        channel_id,
        len(result.misreads),
        result.high,
        len(result.renames),
        result.chains,
        result.excluded_same_slot,
        result.over_cap,
        len(outcome.created),
    )
    return outcome


def summary_message(
    outcome: BackfillOutcome, channel_id: str, uploader_id: int | str | None
) -> tuple[str, discord.ui.View] | None:
    """The channel summary and its Review button; None when nothing new was
    stored (nothing is posted then)."""
    if not outcome.created:
        return None
    misreads, renames = outcome.misreads, outcome.renames
    lines = [
        f"🧹 **Name clean-up:** found **{misreads}** possible duplicate name"
        f"{'s' if misreads != 1 else ''} and **{renames}** possible rename"
        f"{'s' if renames != 1 else ''} from before you upgraded.",
    ]
    if outcome.high:
        lines.append(
            f"⭐ **{outcome.high}** of the duplicates look certain (the matcher "
            "would have matched them by itself, and their values agree); the review "
            "can merge those in one go."
        )
    if outcome.result.over_cap:
        lines.append(
            f"Only the strongest {MAX_SUGGESTIONS} are listed; answer them, then run "
            "`/admin name-review rescan:true` to look for the rest."
        )
    who = f"<@{uploader_id}> or a server admin" if uploader_id else "A server admin"
    lines.append(
        f"Nothing has changed yet. {who} can review them below or with "
        "`/admin name-review`; each merge can be checked first, and a backup is "
        "taken before the first one."
    )
    view = discord.ui.View(timeout=None)
    view.add_item(ReviewButton(channel_id))
    return "\n".join(lines), detached(view)


def rescan_note(outcome: BackfillOutcome | None) -> str:
    """The reply line for ``/admin name-review rescan:true``."""
    if outcome is None:
        return "The rescan didn't run."
    if not outcome.created:
        return "🧹 Rescan: no new possible duplicates or renames."
    note = (
        f"🧹 Rescan: **{outcome.misreads}** new possible duplicate name(s) "
        f"(⭐ {outcome.high} high confidence) and **{outcome.renames}** possible rename(s)."
    )
    if outcome.result.over_cap:
        note += f" Only the strongest {MAX_SUGGESTIONS} were stored; rescan after answering them."
    return note


async def run_pass(
    bot: Any,
    guild_id: str,
    channel_id: str,
    *,
    uploader_id: int | str | None,
    channel: Any = None,
    force: bool = False,
) -> BackfillOutcome | None:
    """One pass over one channel, one pass at a time bot-wide. Without
    ``force`` (the automatic trigger) it does nothing if the channel already
    had its pass. Posts the summary in ``channel`` when anything new was
    stored, then records the pass. None if it didn't run."""
    db = bot.db
    async with _pass_lock:
        if not force and await db.name_backfill_at(guild_id, channel_id) is not None:
            return None
        outcome = await scan_channel(db, guild_id, channel_id, uploader_id=uploader_id)
        message = summary_message(outcome, channel_id, uploader_id)
        if message is not None and channel is not None and hasattr(channel, "send"):
            content, view = message
            try:
                await channel.send(
                    content, view=view, allowed_mentions=discord.AllowedMentions.none()
                )
            except discord.HTTPException:
                log.exception(
                    "Posting the name clean-up summary failed (guild=%s channel=%s); "
                    "the suggestions are in /admin name-review",
                    guild_id,
                    channel_id,
                )
        await db.set_name_backfill(guild_id, channel_id)
        return outcome


async def _automatic(
    bot: Any, guild_id: str, channel_id: str, uploader_id: int | str | None, channel: Any
) -> None:
    try:
        if await bot.db.name_backfill_at(guild_id, channel_id) is not None:
            return
        if not await premium(bot, guild_id):
            return
        await run_pass(bot, guild_id, channel_id, uploader_id=uploader_id, channel=channel)
    except Exception:
        # The ingest is long done; the pass runs again on the next ingest.
        log.exception("Bulk name clean-up failed (guild=%s channel=%s)", guild_id, channel_id)
    finally:
        _queued.discard((guild_id, channel_id))


def queue_after_ingest(
    bot: Any,
    guild_id: str,
    channel_id: str,
    *,
    uploader_id: int | str | None,
    channel: Any,
) -> asyncio.Task[Any] | None:
    """Queue the automatic pass for a channel after an ingest reply (call it
    once the reply is sent). Cheap and never raises into the ingest: the
    channel's state and plan are checked in the background task. Returns
    the task, or None when nothing was queued."""
    try:
        if not enabled(bot) or not guild_id or not channel_id:
            return None
        key = (str(guild_id), str(channel_id))
        if key in _queued:
            return None
        task = asyncio.get_running_loop().create_task(
            _automatic(bot, key[0], key[1], uploader_id, channel)
        )
        _queued.add(key)  # no await in between: the task can't finish first
    except Exception:
        log.exception("Queueing the bulk name clean-up failed (guild=%s)", guild_id)
        return None
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    return task
