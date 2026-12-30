"""Detailed player stats of whole alliances (/detailed), on the Command plan.

Imports screenshots of players' Details panels, one alliance at a time: a zip
of them, however it was made, or a single picture. Reports on them: total
power, its five parts and kills, for the server's own alliance and rivals alike.

It needs Command even while TIERS_ENFORCED is off (ALWAYS_ENFORCED in
bot/utils/tiers.py), and its screenshots have their own weekly allowance. Every
member of such a server can use it, like /ingest, unless the server limits it
in Discord's Integrations settings; only rename needs Administrator, like
/admin rename-player. In CONTROL_GUILD_ID, also the public support server, it's
for BOT_OWNER_IDS only. The data has its own tables (AllianceCapture,
PlayerDetail, DetailedAlias), so it never mixes with WeeklyMetrics, and each server has its
own.
"""

from __future__ import annotations

import asyncio
import io
import logging
import re
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from pathlib import Path, PurePosixPath
from typing import Any

import discord
from discord import app_commands
from discord.ext import commands

from bot.cogs.ingest import MAX_ZIP_UPLOAD_BYTES, _is_image_attachment, _is_zip_attachment
from bot.cogs.ops import NOT_OPERATOR_MESSAGE, is_operator
from bot.cogs.reports import ShareReportView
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
from bot.utils.abuse import ensure_ocr_allowed
from bot.utils.archive import (
    MAX_ZIP_MEMBER_BYTES,
    ArchiveError,
    ImageSource,
    extract_images_from_zip,
    is_readable_image,
)
from bot.utils.backup import create_backup
from bot.utils.guild import guild_id_from_interaction
from bot.utils.names import applied_renames, match_names, suggested_names
from bot.utils.parallel import KeyedLocks, for_each
from bot.utils.parsing import chunk_fenced_md, parse_week_start
from bot.utils.plausibility import continuity
from bot.utils.tiers import requires_feature

log = logging.getLogger(__name__)

# A full alliance is 100 members plus its summary, and a member can be in the
# zip twice (112 images seen).
MAX_DETAILED_IMAGES = 200
# The optional picture of the alliance's own screen: "alliance.png", or with
# something before it, like "001_alliance.jpg".
_SUMMARY_NAME_RE = re.compile(r"(?:.*[\W_])?alliance", re.IGNORECASE | re.DOTALL)
# The same name twice in one zip is one player captured twice if the power is
# this close; further apart it's probably two players, one of them misread.
SAME_PLAYER_TOLERANCE = 0.05
# How far back names are compared with stored ones.
NAME_HISTORY_WEEKS = 8
MAX_LISTED = 15

HELP_TEXT = """\
**Detailed player stats**
Total power, its five parts (Structure, Tech, Troop, Hero, Mod Vehicle) and kills, read from \
screenshots of a player's **Details** panel. Only you see a report until you press **Share in this channel**.

**Add data: `/detailed import`**
• **One player:** upload the screenshot as `file` and set `alliance` to the player's alliance tag.
• **A whole alliance:** upload a `.zip` with one screenshot per player, all from the same \
alliance, and set `alliance`. Rival alliances work too.
• **Optional in a zip:** a screenshot of the alliance's own screen, named `alliance` (like \
`alliance.png`). It gives the tag and member count, so you can leave `alliance` out.
• Show the whole Details panel in each screenshot. Other file names don't matter.
• Uploads for the same alliance and week add up; a player sent again is updated.
• Up to 200 pictures per zip and 2,500 a week per server, separate from `/ingest`'s \
weekly screenshots. A full alliance can be over the per-person upload limit; \
members with Manage Server have a higher one.

**Reports**
• `/detailed player`: one player's power by week, growth and rank
• `/detailed top`: top players in one category
• `/detailed leaderboard`: players ranked by permanent power, total power and each of the five parts
• `/detailed growth`: who gained the most (needs two weeks of data)
• `/detailed trend`: one category over time, by alliance or for one alliance's members
• `/detailed alliances`: alliances side by side, with the best in each category

"State" means every alliance uploaded here, not the whole game state. Alliances marked `*` have \
under 80% of their members uploaded and are left out of the state average.

**Fix a name:** `/detailed rename` corrects a misread name in every week (Administrator).
"""

METRIC_CHOICES = [
    app_commands.Choice(name=label, value=key) for key, (label, _) in reports.METRICS.items()
]

# /detailed leaderboard's ranges, for one alliance and for all of them.
# None is everyone. The first is the default.
ALLIANCE_RANGES: dict[str, int | None] = {"Top 25": 25, "Top 10": 10, "Top 50": 50, "All": None}
STATE_RANGES: dict[str, int | None] = {"Top 50": 50, "Top 10": 10, "Top 100": 100, "Top 500": 500}
RANKS_PER_PAGE = 100  # two pictures; more ranks get Previous and Next buttons


def parse_range(text: str | None, *, one_alliance: bool) -> int | None:
    """How many ranks to show; None for everyone."""
    ranges = ALLIANCE_RANGES if one_alliance else STATE_RANGES
    if not text or not text.strip():
        return next(iter(ranges.values()))
    # The other view's sizes work too: the range may be picked before the alliance.
    known = {**STATE_RANGES, **ALLIANCE_RANGES}
    if not one_alliance:
        del known["All"]
    wanted = text.casefold().replace("top", "").strip()
    for label, count in known.items():
        if wanted == label.casefold().replace("top", "").strip():
            return count
    raise ValueError(
        f"`range` can be {', '.join(_range_labels(ranges))} "
        f"for {'one alliance' if one_alliance else 'all alliances'}."
    )


def _range_labels(ranges: Mapping[str, int | None]) -> list[str]:
    """Smallest first."""
    return sorted(ranges, key=lambda label: ranges[label] or 10**6)


class LeaderboardView(ShareReportView):
    """Under a leaderboard: page through it, and share the page on screen."""

    def __init__(
        self, content: str, count: int, draw: Callable[[int, int], list[bytes]]
    ) -> None:
        super().__init__([content], [])
        self.count = count  # ranks to show
        self.draw = draw  # (start, end) -> pictures; slow, so run in a thread
        self.page = 0
        self.shared: set[int] = set()
        self._turning = asyncio.Lock()
        if self.pages == 1:
            self.remove_item(self.previous)
            self.remove_item(self.next)
        # Inherited, so it would come first; it belongs after the page buttons.
        self.remove_item(self.share)
        self.add_item(self.share)
        self._update_buttons()

    @property
    def pages(self) -> int:
        return max(1, -(-self.count // RANKS_PER_PAGE))

    def _update_buttons(self) -> None:
        self.previous.disabled = self.page == 0
        self.next.disabled = self.page == self.pages - 1
        self.share.disabled = self.page in self.shared
        self.share.label = "Shared" if self.share.disabled else (
            "Share in this channel" if self.pages == 1 else "Share this page in this channel"
        )

    async def load(self, page: int) -> None:
        start = page * RANKS_PER_PAGE
        images = await asyncio.to_thread(
            self.draw, start, min(start + RANKS_PER_PAGE, self.count)
        )
        self.files = [(f"leaderboard-{page + 1}-{i}.png", d) for i, d in enumerate(images, 1)]
        self.page = page
        self._update_buttons()

    def discord_files(self) -> list[discord.File]:
        return [discord.File(io.BytesIO(d), filename=n) for n, d in self.files]

    async def _turn(self, interaction: discord.Interaction, step: int) -> None:
        await interaction.response.defer()
        async with self._turning:  # quick clicks: one page each, in order
            page = min(max(self.page + step, 0), self.pages - 1)
            if page == self.page:
                return
            await self.load(page)
            # Also moves the timeout's edit to this click's newer token.
            self.message = await interaction.edit_original_response(
                attachments=self.discord_files(), view=self
            )

    @discord.ui.button(label="Previous", style=discord.ButtonStyle.secondary)
    async def previous(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._turn(interaction, -1)

    @discord.ui.button(label="Next", style=discord.ButtonStyle.secondary)
    async def next(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._turn(interaction, 1)

    @discord.ui.button(label="Share in this channel", style=discord.ButtonStyle.primary)
    async def share(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if self._turning.locked() or self.page in self.shared:
            await interaction.response.defer()
            return
        self.shared.add(self.page)
        files = self.discord_files()  # before a page turn can replace them
        self._update_buttons()
        await interaction.response.edit_message(view=self)
        try:
            await interaction.followup.send(
                content=f"Shared by {interaction.user.mention}\n{self.chunks[0]}",
                files=files, allowed_mentions=discord.AllowedMentions.none(),
            )
        except discord.HTTPException:
            log.exception("Couldn't share a leaderboard")
            await interaction.followup.send(
                "I couldn't post the leaderboard in this channel.", ephemeral=True
            )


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
    """(the alliance's own screen if there is one, the member pictures)."""
    summary = None
    members = []
    for image in images:
        if _SUMMARY_NAME_RE.fullmatch(PurePosixPath(image.filename).stem):
            summary = summary or image
        else:
            members.append(image)
    return summary, members


def match_players(
    read: dict[str, PlayerDetails],
    stored: Sequence[dict[str, Any]],
    week: str,
    aliases: Mapping[str, str] | None = None,
) -> tuple[dict[str, PlayerDetails], dict[str, str], dict[str, str], list[str]]:
    """
    Match names to the alliance's stored players: (players to save by name,
    names corrected, possible matches left alone, kills warnings).

    ``aliases`` are the alliance's /detailed rename corrections. They come
    before the matcher, which then leaves the corrected names alone.
    """
    corrected: dict[str, str] = {}
    clashes: dict[str, str] = {}
    named: dict[str, PlayerDetails] = {}
    for name, details in read.items():
        target = (aliases or {}).get(name)
        if target is None:
            named[name] = details
        elif target in read or target in named:
            # Both are in this upload, so this may really be someone else.
            clashes[name] = target
            named[name] = details
        else:
            corrected[name] = target
            named[target] = replace(details, player=target)
    read = named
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
    for name in corrected.values():
        known.setdefault(name, 1)  # a person chose this name: not a misread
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
    return players, {**corrected, **renames}, {**suggested_names(matches), **clashes}, odd_kills


def upload_problem(file: discord.Attachment) -> str | None:
    """Why this file can't be imported, and what to do; None if it can."""
    if _is_zip_attachment(file):
        limit = MAX_ZIP_UPLOAD_BYTES
        # Mostly seen on boosted servers: elsewhere Discord refuses it first.
        advice = (
            "\n• Saving the screenshots as JPEG instead of PNG makes the zip much smaller."
            "\n• Or split them over several zips and import each one with the same "
            "`alliance` and `week`; they add up."
        )
    elif _is_image_attachment(file):
        limit, advice = MAX_ZIP_MEMBER_BYTES, ""
    else:
        return (
            f"`{file.filename}` isn't a .zip file or a picture. Upload a zip of "
            "screenshots of players' Details panels, or one such screenshot."
        )
    if file.size <= limit:
        return None
    return (
        f"`{file.filename}` is {file.size / 2**20:.0f} MB; the limit is "
        f"{limit // 2**20} MB, and nothing was imported.{advice}"
    )


async def load_images(file: discord.Attachment) -> tuple[list[ImageSource], list[str]]:
    """(pictures, notes) of the uploaded zip or single picture."""
    data = await file.read()
    if _is_zip_attachment(file):
        return await asyncio.to_thread(
            extract_images_from_zip,
            data,
            archive_name=file.filename,
            key_prefix=f"zip:{file.id}",
            max_images=MAX_DETAILED_IMAGES,
        )
    if not await asyncio.to_thread(is_readable_image, data):
        raise ArchiveError("it isn't a readable picture (PNG, JPEG or WebP work)")
    return [ImageSource(key=f"att:{file.id}", filename=file.filename, data=data)], []


def _listed(title: str, items: Sequence[str]) -> list[str]:
    if not items:
        return []
    more = [f"…and {len(items) - MAX_LISTED} more"] if len(items) > MAX_LISTED else []
    return ["", title, *(f"• {i}" for i in [*items[:MAX_LISTED], *more])]


class Detailed(commands.Cog):
    """Detailed player stats (Command plan)."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self._save_locks = KeyedLocks()

    detailed = app_commands.Group(
        name="detailed",
        description="Detailed player stats of whole alliances",
    )

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        refusal = self.refusal(interaction.guild_id, interaction.user.id)
        if refusal is None:
            return True
        log.warning(
            "Refused /detailed from user %s in guild %s",
            interaction.user.id,
            interaction.guild_id,
        )
        if interaction.type is not discord.InteractionType.autocomplete:
            await interaction.response.send_message(refusal, ephemeral=True)
        return False

    def refusal(self, guild_id: int | None, user_id: int) -> str | None:
        """Why this person can't use /detailed here whatever the plan; None if
        they can. The plan itself is checked by requires_feature."""
        if guild_id is not None and guild_id == self.bot.settings.control_guild_id:
            return None if is_operator(self.bot, user_id) else NOT_OPERATOR_MESSAGE
        return None

    async def cog_app_command_error(
        self, interaction: discord.Interaction, error: app_commands.AppCommandError
    ) -> None:
        if isinstance(error, app_commands.CheckFailure) and not isinstance(
            error, app_commands.MissingPermissions
        ):
            return  # interaction_check already replied
        cause = getattr(error, "original", error)
        if isinstance(cause, app_commands.MissingPermissions):
            text = "Only server admins (the Administrator permission) can rename players."
        elif isinstance(cause, ValueError):
            text = str(cause)  # e.g. an invalid week
        else:
            log.exception("Detailed command error: %s", error, exc_info=error)
            text = f"Error: `{error}`"
        if interaction.response.is_done():
            await interaction.followup.send(text, ephemeral=True)
        else:
            await interaction.response.send_message(text, ephemeral=True)

    @detailed.command(name="help", description="How to upload one player or a whole alliance, and what each report shows")
    @requires_feature("detailed_stats")
    async def detailed_help(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_message(HELP_TEXT, ephemeral=True)

    # ---- import

    @detailed.command(name="import", description="Import players' Details screenshots: a zip for one alliance, or one picture")
    @app_commands.describe(
        file="A .zip of Details screenshots from one alliance, or a single screenshot",
        week="Week start YYYY-MM-DD / current / last",
        alliance="Alliance tag; needed unless the zip has a screenshot of the alliance named alliance",
    )
    @requires_feature("detailed_stats")
    async def detailed_import(
        self,
        interaction: discord.Interaction,
        file: discord.Attachment,
        week: str | None = None,
        alliance: str | None = None,
    ) -> None:
        if problem := upload_problem(file):
            await interaction.response.send_message(problem, ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        # Shares /ingest's queue (a few uploads at a time, bot-wide) and
        # its progress, usage and long-reply helpers.
        if not await ensure_ocr_allowed(interaction, 1, start=False):
            return
        ingest = self.bot.get_cog("Ingest")
        if ingest is None:
            await interaction.followup.send("The ingest module isn't loaded.", ephemeral=True)
            return
        guild_id = guild_id_from_interaction(interaction)
        week_start = await ingest._default_week(week, guild_id, context="detailed_import")
        try:
            images, notes = await load_images(file)
        except (ArchiveError, discord.HTTPException) as exc:
            await interaction.followup.send(f"Couldn't open `{file.filename}`: {exc}", ephemeral=True)
            return

        if images and not await ensure_ocr_allowed(interaction, len(images)):
            return
        # All or nothing: part of an alliance would only give wrong averages.
        tiers = getattr(self.bot, "tiers", None)
        reserved = 0
        if tiers is not None:
            reserved, used, limit = await tiers.reserve_ocr(guild_id, len(images), detailed=True)
            if reserved < len(images):
                tiers.release_ocr(guild_id, reserved, detailed=True)
                await interaction.followup.send(
                    f"This upload has {len(images)} image(s), but only {max(0, limit - used)} of "
                    f"this server's {limit:,} weekly `/detailed` screenshots are left (resets Sunday 02:00 UTC). "
                    "Nothing was imported.",
                    ephemeral=True,
                )
                return

        label = f"Detailed stats `{file.filename}` → `{week_start}`"
        status = await interaction.followup.send(f"{label}\nStarting…", ephemeral=True, wait=True)
        progress = ingest._progress_editor(status, label)
        try:
            text = await self.import_images(
                ingest, images, notes, guild_id, week_start, tag=alliance, progress=progress
            )
        finally:
            if tiers is not None:
                tiers.release_ocr(guild_id, reserved, detailed=True)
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
            return "\n".join(["No player pictures found in the upload.", *notes])
        if summary_image is None and not tag:
            return (
                "I can't tell which alliance this is for. Run it again with the "
                "`alliance` option set to its tag, or add a screenshot of the alliance's "
                "own screen to the zip, named `alliance` (for example `alliance.png`)."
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
        outcomes: dict[int, tuple[str, PlayerDetails | Exception]] = {}

        async def read_one(item: tuple[int, ImageSource]) -> None:
            nonlocal sent, failed_reads
            index, image = item
            name = PurePosixPath(image.filename).name
            if progress is not None:
                await progress(index, len(members), name)
            sent += 1
            try:
                outcomes[index] = name, await self._read(read_player, image, ingest._ocr)
            except Exception as exc:
                if not isinstance(exc, (VisionOCRError, DetailedReadError)):
                    log.exception("Reading %s failed", image.filename)
                failed_reads += 1
                outcomes[index] = name, exc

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
                                f"Couldn't read the alliance picture ({exc}), so "
                                "nothing was imported. Run it again with the `alliance` "
                                "option set to the tag."
                            )
                        batch.warnings.append(f"Alliance picture not read: {exc}")
                await for_each(
                    enumerate(members, start=1),
                    self.bot.settings.ocr_images_per_upload,
                    read_one,
                )
        finally:
            await ingest._record_usage(
                guild_id,
                queued_at=queued_at,
                started_at=started_at,
                images=sent,
                failed=failed_reads,
                detailed=True,
            )

        # In the upload's order, whichever finished first: the later picture of a
        # member counts.
        for _, (name, outcome) in sorted(outcomes.items()):
            if isinstance(outcome, Exception):
                batch.failed.append(f"`{name}`: {outcome}")
            else:
                batch.add(outcome, name)

        if not batch.players:
            return "\n".join(["No member could be read; nothing was saved.",
                              *_listed("**Not read:**", batch.failed)])
        # One at a time per server: overlapping imports of an alliance must
        # each see the names the other stored.
        async with self._save_locks(guild_id):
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
            match_players, batch.players, stored, week_start,
            await db.detailed_aliases(guild_id, summary.tag),
        )
        await db.save_detailed(guild_id, week_start, summary, players.values())
        log.info(
            "Detailed import guild=%s week=%s alliance=%s players=%d failed=%d",
            guild_id, week_start, summary.tag, len(players), len(batch.failed),
        )
        # Everything stored for the week counts, not only this upload.
        rows = [
            r for r in await db.detailed_players(guild_id, since=week_start, until=week_start)
            if r["tag"] == summary.tag
        ]
        captures = [
            a for a in await db.detailed_alliances(guild_id)
            if a["week"] == week_start and a["tag"] == summary.tag
        ]
        total = captures[0]["members"]
        md = reports.md
        of = f" of {summary.members}" if summary.members else ""
        lines = [
            f"**{md(f'[{summary.tag}] {summary.name}'.strip())}**, week `{week_start}`: saved "
            f"**{len(players)}**{of} members. For each, the five parts add up to the total.",
        ]
        if batch.repeats:
            lines.append(f"{batch.repeats} player(s) were in the upload twice; the later picture counts.")
        if reports.partial_captures(rows, captures):
            known = f"{len(rows)} of {total} members" if total else f"{len(rows)} player(s)"
            lines.append(
                f"ℹ️ This week now has {known}, so reports mark this alliance as partly "
                "captured and leave it out of the averages for the state."
            )
            if not total:
                lines.append(
                    "I don't know how many members it has, so I assume "
                    f"{reports.FULL_ALLIANCE}. If this is everyone, include a screenshot "
                    "of the alliance's own screen in the zip, named `alliance`."
                )
        lines += [f"⚠️ {n}" for n in [*notes, *map(md, batch.warnings)]]
        lines += _listed("**Not saved** (try these again with a clearer screenshot):", batch.failed)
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

    # ---- corrections

    @detailed.command(name="rename", description="Correct a player's misread name in one alliance, in every week")
    @app_commands.describe(
        alliance="Alliance tag",
        old_name="The name as stored now",
        new_name="The correct name, exactly as in the game",
    )
    @app_commands.checks.has_permissions(administrator=True)
    @requires_feature("detailed_stats")
    async def detailed_rename(
        self, interaction: discord.Interaction, alliance: str, old_name: str, new_name: str
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        db, md = self.bot.db, reports.md
        guild_id = guild_id_from_interaction(interaction)
        tag = await self._tag(guild_id, alliance)
        if tag is None:
            raise ValueError("Give the alliance's tag.")
        old, new = old_name.strip(), new_name.strip()
        if not new:
            raise ValueError("Give the correct name.")
        if old == new:
            raise ValueError("Those two names are the same.")
        old_weeks = await db.detailed_name_weeks(guild_id, tag, old)
        if not old_weeks:
            raise ValueError(
                f"No player {md(old)} in [{md(tag)}]. Names are case-sensitive; "
                "pick one from the suggestions."
            )
        new_weeks = await db.detailed_name_weeks(guild_id, tag, new)
        if both := sorted(old_weeks & new_weeks):
            raise ValueError(
                f"Nothing changed: [{md(tag)}] has both {md(old)} and {md(new)} in "
                f"week(s) {', '.join(both)}, so they look like two players."
            )

        note = "⚠️ No backup taken (backups are disabled)."
        if getattr(self.bot, "backups_enabled", False):
            settings = self.bot.settings
            try:
                path = await create_backup(
                    db, settings.backup_dir, "manual", keep=settings.backup_keep
                )
            except Exception as exc:
                log.exception("Backup before detailed rename failed")
                await interaction.followup.send(
                    f"Rename cancelled: the safety backup failed (`{exc}`).", ephemeral=True
                )
                return
            note = f"Backup saved first: `{path.name}`."
        changed = await db.rename_detailed(guild_id, tag, old, new)
        log.info(
            "Detailed rename guild=%s alliance=%s %r -> %r weeks=%d by %s",
            guild_id, tag, old, new, changed, interaction.user.id,
        )
        joined = (
            f" Joined with the {len(new_weeks)} week(s) already under that name."
            if new_weeks else ""
        )
        await interaction.followup.send(
            f"Renamed {md(old)} → {md(new)} in [{md(tag)}], {changed} week(s).{joined}\n"
            f"Later imports of [{md(tag)}] that read {md(old)} will be saved as {md(new)}.\n"
            f"{note}",
            ephemeral=True,
        )

    # ---- reports

    async def _send(
        self,
        interaction: discord.Interaction,
        text: str,
        *,
        headline: str = "",
        chart: io.BytesIO | None = None,
    ) -> None:
        """Reports are private, whatever /setup report_visibility says, with a
        button under the last message to share the whole report."""
        # Backticks in a name would close the code block early.
        chunks = chunk_fenced_md(text.replace("```", "'''"), lang="md")
        if headline:
            chunks.insert(0, headline[:2000])
        files = [("detailed.png", chart.getvalue())] if chart is not None else []
        messages: list[dict[str, Any]] = [
            {"content": c, "allowed_mentions": discord.AllowedMentions.none()} for c in chunks
        ]
        messages += [{"file": discord.File(io.BytesIO(d), filename=n)} for n, d in files]
        view = ShareReportView(chunks, files)
        messages[-1]["view"] = view
        for message in messages:
            sent = await interaction.followup.send(**message, ephemeral=True, wait=True)
        view.message = sent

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
        self, guild_id: str, week: str | None, *, tag: str | None = None
    ) -> tuple[str, list[dict[str, Any]], list[dict[str, Any]]]:
        """(week, players, alliances); the latest captured week by default, or
        with ``tag`` the latest of that alliance."""
        alliances = await self.bot.db.detailed_alliances(guild_id)
        if week:
            week_start = parse_week_start(week)
        else:
            week_start = max(
                (a["week"] for a in alliances if tag in (None, a["tag"])),
                default=parse_week_start(None),
            )
        rows = await self.bot.db.detailed_players(guild_id, since=week_start, until=week_start)
        return week_start, rows, alliances

    async def _recent_rows(self, guild_id: str, weeks: int) -> list[dict[str, Any]]:
        since = date.fromisoformat(parse_week_start(None)) - timedelta(weeks=weeks - 1)
        return await self.bot.db.detailed_players(guild_id, since=since.isoformat())

    @detailed.command(name="alliances", description="Alliances side by side: averages, and the best in each category")
    @app_commands.describe(week="Week start YYYY-MM-DD / current / last (default: latest captured)")
    @requires_feature("detailed_stats")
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
    @requires_feature("detailed_stats")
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

    @detailed.command(
        name="leaderboard",
        description="Players ranked by permanent and total power, Structure, Tech, Hero, Vehicle and Troop",
    )
    @app_commands.describe(
        alliance="Alliance tag (default: all captured alliances)",
        top="How many ranks (default: Top 25 for one alliance, Top 50 for all)",
        week="Week start YYYY-MM-DD / current / last (default: latest captured)",
    )
    @app_commands.rename(top="range")
    @requires_feature("detailed_stats")
    async def detailed_leaderboard(
        self,
        interaction: discord.Interaction,
        alliance: str | None = None,
        top: str | None = None,
        week: str | None = None,
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        guild_id = guild_id_from_interaction(interaction)
        tag = await self._tag(guild_id, alliance)
        limit = parse_range(top, one_alliance=tag is not None)
        week_start, rows, _ = await self._week_rows(guild_id, week, tag=tag)
        if tag:
            rows = [r for r in rows if r["tag"] == tag]
        where = f"[{reports.md(tag)}]" if tag else "all captured alliances"
        if not rows:
            await interaction.followup.send(
                f"No detailed stats for {where}, week {week_start}.", ephemeral=True
            )
            return
        ranking = reports.leaderboard_ranking(rows)
        count = min(limit or len(rows), len(rows))
        size = "all" if count == len(rows) else f"top {count} of"
        alliances = "" if tag else f" in {len({r['tag'] for r in rows})} alliance(s)"
        content = (
            f"**Leaderboard, {where}**, week {week_start}: {size} {len(rows):,} players{alliances}"
        )
        if count < len(rows):
            content += "\nEach column has its own top players, so not everyone is in all seven."
        title = f"Leaderboard: {tag or 'all alliances'}"

        def draw(start: int, end: int) -> list[bytes]:
            return reports.leaderboard_images(
                title, week_start, ranking, start, end, tags=tag is None
            )

        view = LeaderboardView(content, count, draw)
        await view.load(0)
        view.message = await interaction.followup.send(
            content=content, files=view.discord_files(), view=view,
            allowed_mentions=discord.AllowedMentions.none(), ephemeral=True, wait=True,
        )

    @detailed.command(name="trend", description="One category over time: alliances and the state, or one alliance's members")
    @app_commands.describe(
        metric="Category to follow",
        alliance="Alliance tag, to see its members (default: every alliance's average)",
        weeks="How many weeks back (default 12)",
    )
    @app_commands.choices(metric=METRIC_CHOICES)
    @requires_feature("detailed_stats")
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
    @requires_feature("detailed_stats")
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
    @requires_feature("detailed_stats")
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

    @detailed_import.autocomplete("alliance")
    @detailed_top.autocomplete("alliance")
    @detailed_leaderboard.autocomplete("alliance")
    @detailed_trend.autocomplete("alliance")
    @detailed_growth.autocomplete("alliance")
    @detailed_rename.autocomplete("alliance")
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

    @detailed_leaderboard.autocomplete("top")
    async def _range_choices(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        """Depends on whether an alliance is picked."""
        one = bool(clean_tag(getattr(interaction.namespace, "alliance", None)))
        wanted = current.strip().casefold()
        return [
            app_commands.Choice(name=label, value=label)
            for label in _range_labels(ALLIANCE_RANGES if one else STATE_RANGES)
            if wanted in label.casefold()
        ]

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

    @detailed_rename.autocomplete("old_name")
    async def _stored_name_choices(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        """Every stored name, of any week, in the alliance picked so far."""
        tag = clean_tag(getattr(interaction.namespace, "alliance", None)).casefold()
        rows = await self.bot.db.detailed_players(str(interaction.guild_id))
        wanted = current.strip().casefold()
        found = {
            r["player"] for r in rows
            if wanted in r["player"].casefold() and (not tag or r["tag"].casefold() == tag)
        }
        return [
            app_commands.Choice(name=n[:100], value=n[:100])
            for n in sorted(found, key=lambda n: (not n.casefold().startswith(wanted), n.casefold()))
        ][:25]


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Detailed(bot))
