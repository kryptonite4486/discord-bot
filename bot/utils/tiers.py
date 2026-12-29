"""Subscription tiers: what each tier allows, and which tier a server has.

A server's tier is the highest tier among its active entitlements (paid,
gifted, trial or code; see GuildEntitlement), or Free with none. Limits are
only enforced when TIERS_ENFORCED is on; otherwise every check passes and
the bot logs what it would have blocked, so tiers can be rolled out (and
gifts granted) before anyone loses access.

Each tier also caps how many channels (datasets) hold data. A server over
its cap after a downgrade keeps all its data, and keeps adding data in its
most recently used channels; see writable_channels.

See docs/monetization-plan.md, sections 3 and 5.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone

from discord import app_commands

from bot.utils.gametime import game_today

log = logging.getLogger(__name__)

# Features gated by tier. Only features that exist in the bot are listed;
# add a key here and to the tiers below when a new paid feature ships.
FEATURE_NAMES = {
    "zip_batch": "`/ingest zip` and `/ingest batch`",
    "advanced_reports": "`/report player`, `/report trend` and `/report growth`",
    "name_tools": "`/admin duplicates` and `/admin rename-player`",
    "auto_names": "automatic matching of misread player names and `/admin name-review`",
    "multi_channel_reports": "reports covering more than one channel",
    "clean_charts": "charts without the Free-plan watermark",
    "export": "CSV and JSON exports (`/data export`)",
    "cross_server_trivia": "cross-server trivia matches",
    "detailed_stats": "detailed player stats (`/detailed`)",
    "roadmaps": "player roadmaps (`/report roadmap`)",
}

# Features that need their plan even while TIERS_ENFORCED is off.
ALWAYS_ENFORCED = frozenset({"detailed_stats", "roadmaps"})


@dataclass(frozen=True)
class TierPolicy:
    key: str  # stored in GuildEntitlement.Tier ('free' is never stored)
    name: str  # shown to users
    rank: int
    ocr_images_per_week: int
    # /detailed screenshots, counted apart from the ones above: one per player,
    # so tracking many alliances would otherwise use up /ingest's.
    detailed_images_per_week: int = 0
    # Weeks of history reports show, counting the current week; None = all.
    # Older weeks are hidden, never deleted.
    history_weeks: int | None = None
    max_channels: int | None = None  # tracked channels (datasets); None = unlimited
    features: frozenset[str] = field(default_factory=frozenset)
    # OCR queue level: 0 Standard, 1 Priority, 2 Highest (bot/utils/fair_queue.py).
    queue_priority: int = 0

    def allows(self, feature: str) -> bool:
        return feature in self.features

    def min_week(self, today: date | None = None) -> str | None:
        """Oldest week start (Sunday, ISO) reports may show; None = no limit."""
        if self.history_weeks is None:
            return None
        start = quota_week_start_of(today or game_today())
        return (start - timedelta(weeks=self.history_weeks - 1)).isoformat()


FREE = TierPolicy("free", "Free", 0, ocr_images_per_week=25, history_weeks=4, max_channels=1)
MID = TierPolicy(
    "mid",
    "Alliance",
    1,
    ocr_images_per_week=250,
    history_weeks=26,
    max_channels=3,
    features=frozenset(
        {"zip_batch", "advanced_reports", "name_tools", "auto_names", "clean_charts", "export"}
    ),
    queue_priority=1,
)
FULL = TierPolicy(
    "full",
    "Command",
    2,
    ocr_images_per_week=1000,
    detailed_images_per_week=2500,
    max_channels=None,
    features=MID.features | {"multi_channel_reports", "cross_server_trivia", "detailed_stats", "roadmaps"},
    queue_priority=2,
)
TIERS = {t.key: t for t in (FREE, MID, FULL)}
PAID_TIERS = (MID, FULL)

# The free trial: once per server, started from /premium (bot/cogs/premium.py).
TRIAL_TIER = FULL
TRIAL_DAYS = 14

SOURCE_NAMES = {
    "discord": "subscribed",
    "stripe": "subscribed",
    "gift": "gifted",
    "trial": "trial",
    "code": "from a gift code",
}


def lowest_tier_with(feature: str) -> TierPolicy:
    return next(t for t in (FREE, MID, FULL) if t.allows(feature))


def lowest_tier_with_channels(count: int) -> TierPolicy:
    """Cheapest tier that can take new data in ``count`` channels."""
    return next(
        t for t in (FREE, MID, FULL) if t.max_channels is None or t.max_channels >= count
    )


def writable_channels(tracked: list[str], policy: TierPolicy) -> list[str]:
    """Tracked channels that may take new data under ``policy``.

    ``tracked`` is ordered most recently written first. A server over its
    limit (after a downgrade) keeps writing to its most recently used
    channels; the rest stay readable in reports but take no new data.
    """
    if policy.max_channels is None:
        return list(tracked)
    return tracked[: policy.max_channels]


def channel_allowed(channel_id: str, tracked: list[str], policy: TierPolicy) -> bool:
    """Whether a write to ``channel_id`` fits the tier's channel limit."""
    if policy.max_channels is None:
        return True
    if channel_id in tracked:
        return channel_id in writable_channels(tracked, policy)
    return len(tracked) < policy.max_channels


def quota_week_start(now: datetime | None = None) -> date:
    """Sunday (game time) that starts the current OCR quota week."""
    return quota_week_start_of(game_today(now))


def quota_week_start_of(day: date) -> date:
    """Sunday that starts ``day``'s week (same weeks as WeeklyMetrics)."""
    return day - timedelta(days=(day.weekday() + 1) % 7)


def lowest_tier_showing(week_start: str, today: date | None = None) -> TierPolicy:
    """Cheapest tier whose history window includes ``week_start``."""
    for tier in (FREE, MID):
        if week_start >= tier.min_week(today):
            return tier
    return FULL


def hidden_weeks_note(hidden: list[str], status: TierStatus, today: date | None = None) -> str:
    """Report footer for weeks left out by the server's history window."""
    if not hidden:
        return ""
    needed = lowest_tier_showing(min(hidden), today)
    n = len(hidden)
    return (
        f"🔒 {n} older week{'s' if n != 1 else ''} hidden: the **{status.policy.name}** plan "
        f"shows the last {status.policy.history_weeks} weeks. "
        f"The **{needed.name}** plan shows {'it' if n == 1 else 'them'}; see `/premium`."
    )


@dataclass(frozen=True)
class TierStatus:
    policy: TierPolicy
    source: str | None = None  # source of the entitlement giving the tier
    ends_at: str | None = None  # None: no end date (or Free)

    def describe(self) -> str:
        """e.g. 'Command — gifted until 2027-01-01' or 'Free'."""
        if self.source is None:
            return self.policy.name
        how = SOURCE_NAMES.get(self.source, self.source)
        until = f" until {self.ends_at[:10]}" if self.ends_at else ""
        return f"{self.policy.name} — {how}{until}"

    def time_left(self, now: datetime | None = None) -> str | None:
        """e.g. '13 days left'; None without an end date."""
        if self.ends_at is None:
            return None
        ends = datetime.strptime(self.ends_at, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
        left = ends - (now or datetime.now(timezone.utc))
        if left < timedelta(days=1):
            return "less than a day left" if left > timedelta(0) else "ended"
        days = left.days + (left % timedelta(days=1) > timedelta(0))
        return f"{days} days left"


def status_from_entitlements(rows: list[dict]) -> TierStatus:
    """Highest active entitlement wins; ties go to the one lasting longest."""
    best: TierStatus = TierStatus(FREE)
    for row in rows:
        policy = TIERS.get(row["Tier"])
        if policy is None or policy is FREE:
            continue
        candidate = TierStatus(policy, row["Source"], row["EndsAt"])
        if policy.rank > best.policy.rank or (
            policy.rank == best.policy.rank and _lasts_longer(candidate, best)
        ):
            best = candidate
    return best


def _lasts_longer(a: TierStatus, b: TierStatus) -> bool:
    if a.ends_at is None:
        return b.ends_at is not None
    return b.ends_at is not None and a.ends_at > b.ends_at


class Tiers:
    """Tier lookups with a short cache, feature checks and the OCR quota."""

    CACHE_SECONDS = 60.0

    def __init__(self, db, *, enforced: bool) -> None:
        self.db = db
        self.enforced = enforced
        self._cache: dict[str, tuple[float, TierStatus]] = {}
        self._ocr_in_flight: dict[tuple[str, bool], int] = {}  # (guild, detailed)

    def invalidate(self, guild_id: str | None = None) -> None:
        if guild_id is None:
            self._cache.clear()
        else:
            self._cache.pop(guild_id, None)

    async def status(self, guild_id: str) -> TierStatus:
        hit = self._cache.get(guild_id)
        if hit and time.monotonic() - hit[0] < self.CACHE_SECONDS:
            return hit[1]
        now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        status = status_from_entitlements(await self.db.active_entitlements(guild_id, now))
        self._cache[guild_id] = (time.monotonic(), status)
        return status

    async def check_feature(self, guild_id: str, feature: str) -> tuple[bool, TierStatus]:
        """(allowed, status). Not enforced: allowed but logged, except for
        the ALWAYS_ENFORCED features."""
        status = await self.status(guild_id)
        if status.policy.allows(feature):
            return True, status
        if not self.enforced and feature not in ALWAYS_ENFORCED:
            log.info(
                "Tier check (not enforced): guild %s on %s would need %s for %s",
                guild_id,
                status.policy.name,
                lowest_tier_with(feature).name,
                feature,
            )
            return True, status
        return False, status

    async def history_window(self, guild_id: str) -> tuple[str | None, TierStatus]:
        """(min_week, status) for reports. min_week None: show every week.

        Not enforced: always None, so reports are unchanged.
        """
        status = await self.status(guild_id)
        if not self.enforced:
            return None, status
        return status.policy.min_week(), status

    async def check_channel(
        self, guild_id: str, channel_id: str
    ) -> tuple[bool, TierStatus, list[str]]:
        """(allowed, status, tracked) for a write that adds data in ``channel_id``.

        ``tracked`` lists the server's channels with data, most recently
        written first. Not enforced: always allowed, but logged.
        """
        status = await self.status(guild_id)
        if status.policy.max_channels is None:
            return True, status, []
        tracked = await self.db.tracked_channels(guild_id)
        if channel_allowed(channel_id, tracked, status.policy):
            return True, status, tracked
        if not self.enforced:
            log.info(
                "Channel limit (not enforced): guild %s on %s would be refused data in "
                "channel %s (%d channel(s) tracked, limit %d)",
                guild_id,
                status.policy.name,
                channel_id,
                len(tracked),
                status.policy.max_channels,
            )
            return True, status, tracked
        return False, status, tracked

    async def queue_priority(self, guild_id: str) -> int:
        """OCR queue level for a new request. Not enforced: everyone is Standard."""
        if not self.enforced:
            return 0
        return (await self.status(guild_id)).policy.queue_priority

    async def chart_watermark(self, guild_id: str) -> bool:
        """Whether this server's PNG charts get the Free-plan watermark.

        Never while tiers aren't enforced. If Free stops getting charts at
        all (open decision 4), drop "clean_charts" and this method.
        """
        if not self.enforced:
            return False
        return not (await self.status(guild_id)).policy.allows("clean_charts")

    async def trivia_tier(self, guild_id: str) -> TierPolicy:
        """Whose trivia questions this server gets (bot/trivia/questions.py pool_for).

        Not enforced: Command's, so every server gets every question.
        """
        if not self.enforced:
            return FULL
        return (await self.status(guild_id)).policy

    async def ocr_used_this_week(self, guild_id: str, *, detailed: bool = False) -> int:
        """Images counted against this week's /detailed allowance, or against
        the one for everything else."""
        since = quota_week_start().isoformat()
        in_detailed = await self.db.usage_total(guild_id, since, "detailed_images")
        if detailed:
            return int(in_detailed)
        # ocr_images is every image, /detailed's included.
        return int(await self.db.usage_total(guild_id, since, "ocr_images") - in_detailed)

    async def reserve_ocr(
        self, guild_id: str, wanted: int, *, detailed: bool = False
    ) -> tuple[int, int, int]:
        """Reserve up to ``wanted`` OCR images; return (allowed, used, limit).

        ``detailed`` uses /detailed's own weekly allowance. ``used`` counts
        this week's finished images plus ones still being processed. Call
        release_ocr with ``allowed`` and the same ``detailed`` once the batch
        is done.
        """
        status = await self.status(guild_id)
        policy, key = status.policy, (guild_id, detailed)
        limit = policy.detailed_images_per_week if detailed else policy.ocr_images_per_week
        used = await self.ocr_used_this_week(guild_id, detailed=detailed)
        used += self._ocr_in_flight.get(key, 0)
        allowed = max(0, min(wanted, limit - used))
        if allowed < wanted and not self.enforced:
            log.info(
                "%s quota (not enforced): guild %s on %s would get %d of %d image(s) "
                "(%d/%d used this week)",
                "Detailed" if detailed else "OCR",
                guild_id,
                status.policy.name,
                allowed,
                wanted,
                used,
                limit,
            )
            allowed = wanted
        self._ocr_in_flight[key] = self._ocr_in_flight.get(key, 0) + allowed
        return allowed, used, limit

    def release_ocr(self, guild_id: str, reserved: int, *, detailed: bool = False) -> None:
        key = (guild_id, detailed)
        left = self._ocr_in_flight.get(key, 0) - reserved
        if left > 0:
            self._ocr_in_flight[key] = left
        else:
            self._ocr_in_flight.pop(key, None)


def upgrade_message(feature: str, status: TierStatus) -> str:
    needed = lowest_tier_with(feature)
    return (
        f"🔒 {FEATURE_NAMES.get(feature, feature)} need the **{needed.name}** plan "
        f"or higher. This server is on **{status.describe()}**. "
        f"Run `/premium` to see what each plan includes."
    )


def _channel_list(channel_ids: list[str]) -> str:
    return ", ".join(f"<#{c}>" for c in channel_ids)


def channel_limit_message(channel_id: str, tracked: list[str], status: TierStatus) -> str:
    """Why new data can't go in ``channel_id``, naming the channels that can take it."""
    policy = status.policy
    limit = policy.max_channels or 0
    writable = writable_channels(tracked, policy)
    needed = lowest_tier_with_channels(len(tracked) + (channel_id not in tracked))
    plural = "channel" if limit == 1 else "channels"
    lines = [
        f"🔒 The **{policy.name}** plan adds new data in up to **{limit}** {plural}. "
        f"This server is on **{status.describe()}**."
    ]
    if channel_id in tracked:
        lines.append(
            "This channel's data is kept and still shows in reports, but new data "
            f"can only be added in the {limit} most recently used {plural}: "
            f"{_channel_list(writable)}."
        )
    else:
        lines.append(f"Add data in {_channel_list(writable)} instead.")
    lines.append(
        f"The **{needed.name}** plan takes data here too. "
        "Run `/premium` to see what each plan includes."
    )
    return "\n".join(lines)


async def ensure_channel(interaction) -> bool:
    """Reply and return False if new data can't go in this channel on this plan.

    Same reply rules as ensure_feature. Call before writing data.
    """
    tiers = getattr(getattr(interaction, "client", None), "tiers", None)
    if tiers is None or interaction.guild_id is None or interaction.channel_id is None:
        return True
    channel_id = str(interaction.channel_id)
    allowed, status, tracked = await tiers.check_channel(str(interaction.guild_id), channel_id)
    if allowed:
        return True
    text = channel_limit_message(channel_id, tracked, status)
    needed = lowest_tier_with_channels(len(tracked) + (channel_id not in tracked))
    await _send_locked(interaction, text, needed)
    return False


async def ensure_feature(interaction, feature: str) -> bool:
    """Reply with an upgrade message and return False if the server lacks ``feature``.

    Works whether or not the interaction was already deferred. Without a
    tier service (tests, or tiers not set up) everything is allowed.
    """
    tiers = getattr(interaction.client, "tiers", None)
    if tiers is None or interaction.guild_id is None:
        return True
    allowed, status = await tiers.check_feature(str(interaction.guild_id), feature)
    if allowed:
        return True
    await _send_locked(interaction, upgrade_message(feature, status), lowest_tier_with(feature))
    return False


async def _send_locked(interaction, text: str, needed: TierPolicy) -> None:
    """Send a "needs a higher plan" reply, with subscribe buttons for
    ``needed`` and up while BILLING_ENABLED is on."""
    from bot.utils.skus import send_with_subscribe, subscribe_view  # skus imports this module

    view = subscribe_view(
        getattr(interaction, "client", None), [t for t in PAID_TIERS if t.rank >= needed.rank]
    )
    if interaction.response.is_done():
        send = interaction.followup.send
    else:
        send = interaction.response.send_message
    if view is None:
        await send(text, ephemeral=True)
    else:
        await send_with_subscribe(send, text, view, ephemeral=True)


def requires_feature(feature: str):
    """Slash-command check: run the command only if the server has ``feature``.

    The upgrade message is sent by the check, so a refusal raises
    FeatureLocked, which error handlers should ignore.
    """

    async def predicate(interaction) -> bool:
        if await ensure_feature(interaction, feature):
            return True
        raise FeatureLocked(feature)

    predicate.feature = feature  # read by command_features (the /help 🔒 marks)
    return app_commands.check(predicate)


def command_features(commands) -> dict[str, str]:
    """{qualified name: feature} for the commands gated by requires_feature."""
    return {
        cmd.qualified_name: check.feature
        for cmd in commands
        for check in getattr(cmd, "checks", ())
        if hasattr(check, "feature")
    }


class FeatureLocked(app_commands.CheckFailure):
    """Raised after the upgrade message has been sent."""

    def __init__(self, feature: str) -> None:
        super().__init__(f"feature {feature} needs a higher plan")
        self.feature = feature
