"""Operator-only: detailed player stats of whole alliances (/detailed).

Imports the zips of the vm-bot's ``detailed`` mode, one per alliance and one
picture per member, and reports on them: total power, its five parts and
kills, for the operator's own alliance and rivals alike.

Like /ops, the group is registered only in CONTROL_GUILD_ID and works only
for BOT_OWNER_IDS. It isn't part of any plan. The data has its own tables
(AllianceCapture, PlayerDetail), so it never mixes with WeeklyMetrics.
"""

from __future__ import annotations

import asyncio
import io
import logging
import tempfile
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from pathlib import Path, PurePosixPath
from typing import Any

import discord
from discord import app_commands
from discord.ext import commands

from bot.cogs.ingest import MAX_ZIP_UPLOAD_BYTES, _is_zip_attachment
from bot.cogs.ops import NOT_OPERATOR_MESSAGE, is_operator
from bot.ocr.detailed import (
    AllianceSummary,
    DetailedReadError,
    PlayerDetails,
    clean_tag,
    read_alliance,
    read_player,
)
from bot.ocr.vision import VisionOCRError
from bot.reporting import detailed as reports
from bot.utils.archive import ArchiveError, ImageSource, extract_images_from_zip
from bot.utils.guild import guild_id_from_interaction
from bot.utils.names import applied_renames, match_names, suggested_names
from bot.utils.parsing import chunk_fenced_md, parse_week_start
from bot.utils.plausibility import continuity

log = logging.getLogger(__name__)

# A full alliance is 100 members plus its summary, and members whose card
# changed during the capture can be in the zip twice (112 images seen).
MAX_DETAILED_IMAGES = 200
# The same name twice in one zip is one player captured twice if the power is
# this close; further apart it's probably two players, one of them misread.
SAME_PLAYER_TOLERANCE = 0.05
# How far back names are compared with stored ones.
NAME_HISTORY_WEEKS = 8
MAX_LISTED = 15

METRIC_CHOICES = [
    app_commands.Choice(name=label, value=key) for key, (label, _) in reports.METRICS.items()
]


@dataclass
class ReadBatch:
    """What was read from one alliance's pictures."""

    players: dict[str, PlayerDetails] = field(default_factory=dict)
    failed: list[str] = field(default_factory=list)  # "file: reason"
    warnings: list[str] = field(default_factory=list)
    repeats: int = 0

    def add(self, details: PlayerDetails, filename: str) -> None:
        earlier = self.players.get(details.player)
        if earlier is not None:
            self.repeats += 1
            if abs(details.power - earlier.power) > earlier.power * SAME_PLAYER_TOLERANCE:
                self.warnings.append(
                    f"{details.player} was read twice with very different power "
                    f"({earlier.power:,} and {details.power:,}); only the one from "
                    f"{filename} was saved. One name may be misread."
                )
        self.players[details.player] = details


def split_images(images: Sequence[ImageSource]) -> tuple[ImageSource | None, list[ImageSource]]:
    """(the alliance summary, the member pictures) of one zip."""
    summary = None
    members = []
    for image in images:
        if PurePosixPath(image.filename).stem.lower().endswith("_alliance"):
            summary = summary or image
        else:
            members.append(image)
    return summary, members


def match_players(
    read: dict[str, PlayerDetails], stored: Sequence[dict[str, Any]], week: str
) -> tuple[dict[str, PlayerDetails], dict[str, str], dict[str, str], list[str]]:
    """
    Match names to the alliance's stored players: (players to save by name,
    names corrected, possible matches left alone, kills warnings).
    """
    known: dict[str, int] = {}
    last: dict[str, dict[str, float]] = {}
    this_week: dict[str, dict[str, float]] = {}
    for row in sorted(stored, key=lambda r: r["week"]):
        known[row["player"]] = known.get(row["player"], 0) + 1
        values = {"Power": row["power"], "Kills": row["kills"]}
        if row["week"] < week:
            last[row["player"]] = values
        elif row["week"] == week:
            this_week[row["player"]] = values
    matches = match_names(
        read,
        known,
        values={n: {"Power": p.power, "Kills": p.kills} for n, p in read.items()},
        last_values=last,
        week_values=this_week,
    )
    renames = applied_renames(matches)
    players = {}
    odd_kills = []
    for name, details in read.items():
        final = renames.get(name, name)
        players[final] = replace(details, player=final)
        before = last.get(final, {}).get("Kills")
        if continuity("Kills", details.kills, before) == "conflict":
            odd_kills.append(f"{final}: {int(before):,} before, {details.kills:,} now")
    return players, renames, suggested_names(matches), odd_kills


def too_big_message(archive: discord.Attachment) -> str:
    """Only seen on boosted servers: elsewhere Discord refuses the file first."""
    return (
        f"`{archive.filename}` is {archive.size / 2**20:.0f} MB; the limit is "
        f"{MAX_ZIP_UPLOAD_BYTES // 2**20} MB, and nothing was imported.\n"
        "• The current vm-bot keeps its zips under 10 MB. If this one holds .png files, "
        "it's from an older version: update `bot.py` and capture the alliance again.\n"
        "• Or put the images in smaller zips and import each one, with the `alliance` "
        "option set to the tag for those without the `001_alliance` picture."
    )


def _listed(title: str, items: Sequence[str]) -> list[str]:
    if not items:
        return []
    more = [f"…and {len(items) - MAX_LISTED} more"] if len(items) > MAX_LISTED else []
    return ["", title, *(f"• {i}" for i in [*items[:MAX_LISTED], *more])]


class Detailed(commands.Cog):
    """Detailed player stats (operator only, control server only)."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    detailed = app_commands.Group(
        name="detailed", description="Detailed player stats of whole alliances"
    )

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        allowed = interaction.guild_id == self.bot.settings.control_guild_id and (
            is_operator(self.bot, interaction.user.id)
        )
        if allowed:
            return True
        log.warning(
            "Refused /detailed from user %s in guild %s",
            interaction.user.id,
            interaction.guild_id,
        )
        if interaction.type is not discord.InteractionType.autocomplete:
            await interaction.response.send_message(NOT_OPERATOR_MESSAGE, ephemeral=True)
        return False

    async def cog_app_command_error(
        self, interaction: discord.Interaction, error: app_commands.AppCommandError
    ) -> None:
        if isinstance(error, app_commands.CheckFailure):
            return  # interaction_check already replied
        cause = getattr(error, "original", error)
        if isinstance(cause, ValueError):
            text = str(cause)  # e.g. an invalid week
        else:
            log.exception("Detailed command error: %s", error, exc_info=error)
            text = f"Error: `{error}`"
        if interaction.response.is_done():
            await interaction.followup.send(text, ephemeral=True)
        else:
            await interaction.response.send_message(text, ephemeral=True)

    # ---- import

    @detailed.command(name="import", description="Import one alliance's zip from the vm-bot's detailed mode")
    @app_commands.describe(
        archive="The alliance's .zip",
        week="Week start YYYY-MM-DD / current / last",
        alliance="Alliance tag; only needed if the zip has no 001_alliance picture or it was misread",
    )
    async def detailed_import(
        self,
        interaction: discord.Interaction,
        archive: discord.Attachment,
        week: str | None = None,
        alliance: str | None = None,
    ) -> None:
        if not _is_zip_attachment(archive):
            await interaction.response.send_message(
                f"`{archive.filename}` isn't a .zip file. Pick the zip the vm-bot made "
                "for one alliance.",
                ephemeral=True,
            )
            return
        if archive.size > MAX_ZIP_UPLOAD_BYTES:
            await interaction.response.send_message(too_big_message(archive), ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        # Shares /ingest's queue (one vision request at a time, bot-wide) and
        # its progress, usage and long-reply helpers.
        ingest = self.bot.get_cog("Ingest")
        if ingest is None:
            await interaction.followup.send("The ingest module isn't loaded.", ephemeral=True)
            return
        guild_id = guild_id_from_interaction(interaction)
        week_start = await ingest._default_week(week, guild_id, context="detailed_import")
        try:
            images, notes = await asyncio.to_thread(
                extract_images_from_zip,
                await archive.read(),
                archive_name=archive.filename,
                key_prefix=f"zip:{archive.id}",
                max_images=MAX_DETAILED_IMAGES,
            )
        except (ArchiveError, discord.HTTPException) as exc:
            await interaction.followup.send(f"Couldn't open the zip: {exc}", ephemeral=True)
            return

        progress = None
        label = f"Detailed stats `{archive.filename}` → `{week_start}`"
        status = await interaction.followup.send(f"{label}\nStarting…", ephemeral=True, wait=True)
        progress = ingest._progress_editor(status, label)
        text = await self.import_images(
            ingest, images, notes, guild_id, week_start, tag=alliance, progress=progress
        )
        await ingest._send_long_followup(interaction, text, ephemeral=True)

    async def import_images(
        self,
        ingest: Any,
        images: Sequence[ImageSource],
        notes: Sequence[str],
        guild_id: str,
        week_start: str,
        *,
        tag: str | None = None,
        progress: Any = None,
    ) -> str:
        """Read, check and save one alliance; returns the summary to show."""
        summary_image, members = split_images(images)
        tag = clean_tag(tag)
        if not members:
            return "\n".join(["No member pictures found in the zip.", *notes])
        if summary_image is None and not tag:
            return (
                "The zip has no `001_alliance` picture, so I can't tell whose members "
                "these are. Run it again with the `alliance` option set to the tag."
            )

        async def on_queued(ahead: int) -> None:
            if progress is not None and ahead:
                await progress(0, len(images), f"{ahead} queued ahead")

        batch = ReadBatch()
        summary = AllianceSummary(tag=tag, name="", leader="", power=None, members=None)
        queued_at = time.monotonic()
        started_at: float | None = None
        sent = 0
        failed_reads = 0
        try:
            async with ingest.ocr_queue.slot(guild_id, priority=0, on_queued=on_queued):
                started_at = time.monotonic()
                if summary_image is not None:
                    sent += 1
                    try:
                        read = await self._read(read_alliance, summary_image, ingest._ocr)
                        summary = replace(read, tag=tag or read.tag)
                    except (VisionOCRError, DetailedReadError) as exc:
                        failed_reads += 1
                        if not tag:
                            return (
                                f"Couldn't read the alliance's summary picture ({exc}), so "
                                "nothing was imported. Run it again with the `alliance` "
                                "option set to the tag."
                            )
                        batch.warnings.append(f"Alliance summary not read: {exc}")
                for index, image in enumerate(members, start=1):
                    name = PurePosixPath(image.filename).name
                    if progress is not None:
                        await progress(index, len(members), name)
                    sent += 1
                    try:
                        batch.add(await self._read(read_player, image, ingest._ocr), name)
                    except (VisionOCRError, DetailedReadError) as exc:
                        failed_reads += 1
                        batch.failed.append(f"`{name}`: {exc}")
                    except Exception as exc:
                        log.exception("Reading %s failed", image.filename)
                        failed_reads += 1
                        batch.failed.append(f"`{name}`: {exc}")
        finally:
            await ingest._record_usage(
                guild_id,
                queued_at=queued_at,
                started_at=started_at,
                images=sent,
                failed=failed_reads,
            )

        if not batch.players:
            return "\n".join(["No member could be read; nothing was saved.",
                              *_listed("**Not read:**", batch.failed)])
        return await self._save(batch, summary, guild_id, week_start, notes)

    @staticmethod
    async def _read(reader: Callable[..., Any], image: ImageSource, ocr: Any) -> Any:
        def run() -> Any:
            with tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / f"image{image.suffix}"
                path.write_bytes(image.data)
                return reader(path, ocr, source_name=image.filename)

        return await asyncio.to_thread(run)

    async def _save(
        self,
        batch: ReadBatch,
        summary: AllianceSummary,
        guild_id: str,
        week_start: str,
        notes: Sequence[str],
    ) -> str:
        db = self.bot.db
        # Same alliance, other capitals: a misread, so keep the stored spelling.
        tags = {a["tag"] for a in await db.detailed_alliances(guild_id)}
        same = [t for t in tags if t.casefold() == summary.tag.casefold()]
        if summary.tag not in tags and len(same) == 1:
            summary = replace(summary, tag=same[0])
        since = date.fromisoformat(week_start) - timedelta(weeks=NAME_HISTORY_WEEKS)
        stored = [
            r for r in await db.detailed_players(
                guild_id, since=since.isoformat(), until=week_start
            )
            if r["tag"] == summary.tag
        ]
        players, renames, possible, odd_kills = await asyncio.to_thread(
            match_players, batch.players, stored, week_start
        )
        await db.save_detailed(guild_id, week_start, summary, players.values())
        log.info(
            "Detailed import guild=%s week=%s alliance=%s players=%d failed=%d",
            guild_id, week_start, summary.tag, len(players), len(batch.failed),
        )
        md = reports.md
        of = f" of {summary.members}" if summary.members else ""
        lines = [
            f"**[{md(summary.tag)}] {md(summary.name)}**, week `{week_start}`: saved "
            f"**{len(players)}**{of} members. For each, the five parts add up to the total.",
        ]
        if batch.repeats:
            lines.append(f"{batch.repeats} member(s) were in the zip twice; the later picture counts.")
        if summary.members and len(players) < summary.members * reports.COMPLETE_SHARE:
            lines.append(
                "⚠️ Under 80% of the members, so reports mark this alliance as partly "
                "captured and leave it out of the averages for the state."
            )
        lines += [f"⚠️ {n}" for n in [*notes, *map(md, batch.warnings)]]
        lines += _listed("**Not saved** (import the zip again, or capture them again):", batch.failed)
        lines += _listed(
            "**Names matched to stored players:**",
            [f"{md(a)} → {md(b)}" for a, b in renames.items()],
        )
        lines += _listed(
            "**Possibly the same player** (saved under the name as read):",
            [f"{md(a)} may be {md(b)}" for a, b in possible.items()],
        )
        lines += _listed(
            "**Check these kills** (they went down or jumped 5x since the last capture):",
            [md(k) for k in odd_kills],
        )
        return "\n".join(lines)

    # ---- reports

    async def _send(
        self,
        interaction: discord.Interaction,
        text: str,
        *,
        headline: str = "",
        chart: io.BytesIO | None = None,
    ) -> None:
        """Reports are private: they cover rival alliances."""
        if headline:
            await interaction.followup.send(headline[:2000], ephemeral=True)
        # Backticks in a name would close the code block early.
        for chunk in chunk_fenced_md(text.replace("```", "'''"), lang="md"):
            await interaction.followup.send(chunk, ephemeral=True)
        if chart is not None:
            await interaction.followup.send(
                file=discord.File(chart, filename="detailed.png"), ephemeral=True
            )

    async def _tag(self, guild_id: str, text: str | None) -> str | None:
        """The stored spelling of an alliance tag the user typed."""
        tag = clean_tag(text)
        if not tag:
            return None
        tags = {a["tag"] for a in await self.bot.db.detailed_alliances(guild_id)}
        if tag in tags:
            return tag
        same = [t for t in tags if t.casefold() == tag.casefold()]
        if len(same) != 1:
            raise ValueError(
                f"No detailed stats for alliance '{tag}'. "
                f"Stored: {', '.join(sorted(tags)) or 'none yet'}."
            )
        return same[0]

    async def _week_rows(
        self, guild_id: str, week: str | None
    ) -> tuple[str, list[dict[str, Any]], list[dict[str, Any]]]:
        """(week, players, alliances); the latest captured week by default."""
        alliances = await self.bot.db.detailed_alliances(guild_id)
        if week:
            week_start = parse_week_start(week)
        else:
            week_start = max((a["week"] for a in alliances), default=parse_week_start(None))
        rows = await self.bot.db.detailed_players(guild_id, since=week_start, until=week_start)
        return week_start, rows, alliances

    async def _recent_rows(self, guild_id: str, weeks: int) -> list[dict[str, Any]]:
        since = date.fromisoformat(parse_week_start(None)) - timedelta(weeks=weeks - 1)
        return await self.bot.db.detailed_players(guild_id, since=since.isoformat())

    @detailed.command(name="alliances", description="Alliances side by side: averages, and the best in each category")
    @app_commands.describe(week="Week start YYYY-MM-DD / current / last (default: latest captured)")
    async def detailed_alliances(
        self, interaction: discord.Interaction, week: str | None = None
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        week_start, rows, alliances = await self._week_rows(
            guild_id_from_interaction(interaction), week
        )
        headline, text = reports.alliances_text(week_start, rows, alliances)
        chart = await asyncio.to_thread(reports.alliances_chart, week_start, rows, alliances)
        await self._send(interaction, text, headline=headline, chart=chart)

    @detailed.command(name="top", description="Top players in one category")
    @app_commands.describe(
        metric="Category to rank",
        alliance="Alliance tag (default: all captured alliances)",
        week="Week start YYYY-MM-DD / current / last (default: latest captured)",
        limit="How many players (default 25)",
    )
    @app_commands.choices(metric=METRIC_CHOICES)
    async def detailed_top(
        self,
        interaction: discord.Interaction,
        metric: app_commands.Choice[str],
        alliance: str | None = None,
        week: str | None = None,
        limit: app_commands.Range[int, 5, 200] = 25,
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        guild_id = guild_id_from_interaction(interaction)
        tag = await self._tag(guild_id, alliance)
        week_start, rows, _ = await self._week_rows(guild_id, week)
        if tag:
            rows = [r for r in rows if r["tag"] == tag]
        await self._send(
            interaction, reports.top_text(week_start, rows, metric.value, tag=tag, limit=limit)
        )

    @detailed.command(name="trend", description="One category over time: alliances and the state, or one alliance's members")
    @app_commands.describe(
        metric="Category to follow",
        alliance="Alliance tag, to see its members (default: every alliance's average)",
        weeks="How many weeks back (default 12)",
    )
    @app_commands.choices(metric=METRIC_CHOICES)
    async def detailed_trend(
        self,
        interaction: discord.Interaction,
        metric: app_commands.Choice[str],
        alliance: str | None = None,
        weeks: app_commands.Range[int, 2, 104] = 12,
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        guild_id = guild_id_from_interaction(interaction)
        tag = await self._tag(guild_id, alliance)
        rows = await self._recent_rows(guild_id, weeks)
        label = reports.METRICS[metric.value][0]
        if tag:
            title = f"{label} of {tag}'s members, last {weeks} weeks"
            series = reports.member_series([r for r in rows if r["tag"] == tag], metric.value)
        else:
            title = f"Average {label} per member, last {weeks} weeks"
            series = reports.alliance_series(
                rows, await self.bot.db.detailed_alliances(guild_id), metric.value
            )
        chart = await asyncio.to_thread(reports.trend_chart, title, series)
        await self._send(interaction, reports.trend_text(title, series, limit=100), chart=chart)

    @detailed.command(name="growth", description="Who grew the most in one category")
    @app_commands.describe(
        metric="Category to compare",
        alliance="Alliance tag (default: all captured alliances)",
        weeks="How many weeks back (default 12)",
        limit="How many players (default 25)",
    )
    @app_commands.choices(metric=METRIC_CHOICES)
    async def detailed_growth(
        self,
        interaction: discord.Interaction,
        metric: app_commands.Choice[str],
        alliance: str | None = None,
        weeks: app_commands.Range[int, 2, 104] = 12,
        limit: app_commands.Range[int, 5, 200] = 25,
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        guild_id = guild_id_from_interaction(interaction)
        tag = await self._tag(guild_id, alliance)
        rows = await self._recent_rows(guild_id, weeks)
        await self._send(
            interaction, reports.growth_text(rows, metric.value, tag=tag, limit=limit)
        )

    @detailed.command(name="player", description="One player's power breakdown, growth and standing")
    @app_commands.describe(name="Player name", weeks="How many weeks back (default 26)")
    async def detailed_player(
        self,
        interaction: discord.Interaction,
        name: str,
        weeks: app_commands.Range[int, 1, 104] = 26,
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        guild_id = guild_id_from_interaction(interaction)
        rows = await self._recent_rows(guild_id, weeks)
        mine = [r for r in rows if r["player"] == name] or [
            r for r in rows if r["player"].casefold() == name.strip().casefold()
        ]
        if not mine:
            await interaction.followup.send(
                f"No detailed stats for {reports.md(name)} in the last {weeks} week(s).",
                ephemeral=True,
            )
            return
        alliances = await self.bot.db.detailed_alliances(guild_id)
        player = mine[-1]["player"]
        chart = await asyncio.to_thread(reports.player_chart, player, mine)
        await self._send(
            interaction, reports.player_text(player, mine, rows, alliances), chart=chart
        )

    # ---- autocomplete

    @detailed_top.autocomplete("alliance")
    @detailed_trend.autocomplete("alliance")
    @detailed_growth.autocomplete("alliance")
    async def _alliance_choices(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        latest = {
            a["tag"]: a["name"]
            for a in await self.bot.db.detailed_alliances(str(interaction.guild_id))
        }
        wanted = current.strip().casefold()
        return [
            app_commands.Choice(name=f"{tag} {name}".strip()[:100], value=tag)
            for tag, name in sorted(latest.items())
            if wanted in f"{tag} {name}".casefold()
        ][:25]

    @detailed_player.autocomplete("name")
    async def _player_choices(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        rows = await self._recent_rows(str(interaction.guild_id), 26)
        latest = {r["player"]: r["tag"] for r in rows}
        wanted = current.strip().casefold()
        found = sorted(
            (n for n in latest if wanted in n.casefold()),
            key=lambda n: (not n.casefold().startswith(wanted), n.casefold()),
        )
        return [
            app_commands.Choice(name=f"{n} [{latest[n]}]"[:100], value=n[:100])
            for n in found[:25]
        ]


async def setup(bot: commands.Bot) -> None:
    s = bot.settings
    if not s.bot_owner_ids or not s.control_guild_id:
        log.info("BOT_OWNER_IDS or CONTROL_GUILD_ID is not set; /detailed is disabled")
        return
    # Control server only, as for /ops (see bot/cogs/ops.py).
    await bot.add_cog(
        Detailed(bot), guild=discord.Object(id=s.control_guild_id), override=True
    )
