"""Data ingestion: manual add, CSV paste, and OCR image upload."""

from __future__ import annotations

import asyncio
import logging
import tempfile
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path, PurePosixPath

import discord
from discord import app_commands
from discord.ext import commands

from bot.config import DATASET_KINDS, resolve_metric
from bot.ocr import OCRResult, VisionOCR, extract_metrics_from_image
from bot.ocr.pipeline import NOT_SAVED
from bot.ocr.vision import VisionOCRError
from bot.utils.abuse import ensure_ocr_allowed
from bot.utils.archive import (
    MAX_ZIP_IMAGES,
    ArchiveError,
    ImageSource,
    extract_images_from_zip,
    is_image_name,
    is_zip_upload,
)
from bot.utils.guild import (
    channel_id_from_interaction,
    guild_id_from_interaction,
)
from bot.utils import name_backfill
from bot.utils.fair_queue import FairQueue
from bot.utils.gametime import game_today
from bot.utils.name_review import MAX_SUGGESTION_ROWS, suggestion_line, suggestion_view
from bot.utils.names import (
    NameMatch,
    applied_renames,
    match_names,
    reconcile_names,
    suggested_names,
)
from bot.utils.renames import RENAME_WEEKS, RenameCandidate, RenameSuggestion, detect_renames
from bot.utils.tiers import ensure_channel, lowest_tier_with, requires_feature
from bot.utils.parallel import KeyedLocks, for_each
from bot.utils.plausibility import check_batch
from bot.utils.parsing import (
    format_value,
    parse_metric_value,
    parse_pasted_rows,
    parse_week_start,
)

log = logging.getLogger(__name__)

# Soft cap for OCR images in one batch session.
MAX_INGEST_IMAGES = 20
# Discord's hard limit on attachments per message / slash interaction.
MAX_ATTACHMENTS_PER_MESSAGE = 10
# Cap for one run once a .zip is involved (loose images still cap at 20).
MAX_BATCH_IMAGES = MAX_ZIP_IMAGES
# Refuse to download zips larger than this (Discord's own upload cap is lower
# on most servers; this is a sanity bound).
MAX_ZIP_UPLOAD_BYTES = 50 * 1024 * 1024

ProgressCallback = Callable[[int, int, str], Awaitable[None]]

DATASET_CHOICES = [
    app_commands.Choice(name="Versus", value="versus"),
    app_commands.Choice(name="Tech", value="tech"),
    app_commands.Choice(name="General (HQ+Power)", value="general"),
    app_commands.Choice(name="Arena Power (member cards)", value="arena"),
    app_commands.Choice(name="Kills leaderboard", value="kills"),
]
# Refused values listed per screenshot (or paste) in the reply.
MAX_REFUSED_LINES = 5
DATASET_USAGE = ", ".join(DATASET_KINDS)


def _refused_lines(warnings: Sequence[str]) -> list[str]:
    """Reply lines for values parse_metric_value refused (they have no row)."""
    refused = [w for w in warnings if w.startswith(NOT_SAVED)]
    lines = [f"⚠️ {w}" for w in refused[:MAX_REFUSED_LINES]]
    if len(refused) > MAX_REFUSED_LINES:
        lines.append(f"⚠️ …and {len(refused) - MAX_REFUSED_LINES} more not saved")
    return lines


def _is_image_attachment(attachment: discord.Attachment) -> bool:
    if attachment.content_type and attachment.content_type.startswith("image/"):
        return True
    return is_image_name(attachment.filename)


def _is_zip_attachment(attachment: discord.Attachment) -> bool:
    return is_zip_upload(attachment.filename, attachment.content_type)


BATCH_DONE_WORDS = {"done", "finish", "go", "process"}


def mentions_user(message: discord.Message, user_id: int) -> bool:
    """True if ``message`` @mentions this user (not a role named like it).

    Without the Message Content intent, Discord only gives the bot the text
    and attachments of messages that mention it directly.
    """
    return any(u.id == user_id for u in message.mentions)


def batch_word(content: str | None, user_id: int) -> str:
    """Message text with the bot's mention removed, lowercased."""
    text = (content or "").replace(f"<@{user_id}>", "").replace(f"<@!{user_id}>", "")
    return text.strip().lower()


def quota_exhausted_message(used: int, limit: int) -> str:
    return (
        f"⚠️ This server has used its **{limit}** screenshots for this week "
        f"({used} so far), so nothing was processed. The limit resets with the "
        f"game's new week (Sunday 02:00 UTC). Run `/premium` to see plans with more, or use `/add` or "
        f"`/ingest text` meanwhile."
    )


def _summary_head(summary: str) -> str:
    """Batch header + outcome line(s), without the per-file breakdown."""
    return summary.split("\n\n**Per file:**", 1)[0]


# Weeks of history name matching compares values with, and treats as the
# roster when looking for players missing from a batch (plan Part 1 uses 8).
NAME_HISTORY_WEEKS = 8


@dataclass
class NameResolution:
    """Batch-wide outcome of name matching, applied to every image before saving."""

    renames: dict[str, str] = field(default_factory=dict)  # read -> stored name
    suggestions: dict[str, str] = field(default_factory=dict)  # read -> stored name to confirm
    scores: dict[str, float] = field(default_factory=dict)  # read -> suggestion's score
    # In-game renames (plan Part 4): new read -> stored player it may be,
    # renamed. Only suggested; the rows stay under the read.
    renamed_from: dict[str, str] = field(default_factory=dict)
    rename_scores: dict[str, float] = field(default_factory=dict)
    # Free plan (shadow mode): reads the auto_names matcher would have
    # matched, and renames it would have suggested.
    missed: int = 0
    missed_renames: int = 0

    def alerts_for(self, reads: Iterable[str], shown: set[str]) -> list[str]:
        """🔤/❓/🔁 lines for ``reads``, each read once per batch (``shown`` tracks it)."""
        lines: list[str] = []
        for read in dict.fromkeys(reads):
            if read in shown:
                continue
            if read in self.renames:
                lines.append(f"🔤 matched `{read}` → `{self.renames[read]}`")
            elif read in self.suggestions:
                lines.append(f"❓ `{read}` may be `{self.suggestions[read]}`")
            elif read in self.renamed_from:
                lines.append(
                    suggestion_line(
                        {"Kind": "rename", "ReadName": read, "SuggestedName": self.renamed_from[read]}
                    )
                )
            else:
                continue
            shown.add(read)
        return lines

    def upsell_line(self) -> str | None:
        parts: list[str] = []
        if n := self.missed:
            parts.append(
                f"{n} more name{'s' if n != 1 else ''} could have been matched to "
                "stored players automatically"
            )
        if n := self.missed_renames:
            parts.append(
                f"{n} possible in-game rename{'s' if n != 1 else ''} could have "
                "been flagged for review"
            )
        if not parts:
            return None
        plan = lowest_tier_with("auto_names").name
        return f"🔒 {' and '.join(parts)} on the **{plan}** plan. See `/premium`."


class IngestReport(str):
    """An ingest summary (a plain str to everything that reads it), carrying
    the NameSuggestion rows stored for it, so the reply can attach their
    answer buttons."""

    suggestions: tuple[dict, ...] = ()

    def __new__(cls, text: str, suggestions: Iterable[dict] = ()) -> "IngestReport":
        report = super().__new__(cls, text)
        report.suggestions = tuple(suggestions)
        return report


def suggestion_notes(suggestions: Sequence[dict]) -> list[str]:
    """Lines above the answer buttons in an ingest reply."""
    if not suggestions:
        return []
    shown = min(len(suggestions), MAX_SUGGESTION_ROWS)
    lines = [
        f"❓ **{len(suggestions)}** possible name match(es) to confirm"
        + (" below" if shown == len(suggestions) else f"; the first {shown} are below")
        + ". The uploader or a server admin can answer; until then the rows "
        "stay under the name as read."
    ]
    if len(suggestions) > shown:
        lines.append(
            f"…and **{len(suggestions) - shown}** more: answer them with `/admin name-review`."
        )
    return lines


class Ingest(commands.Cog):
    """Commands for adding weekly player metrics."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        s = bot.settings
        self._ocr = VisionOCR(
            base_url=s.ocr_vision_base_url,
            model=s.ocr_vision_model,
            api_key=s.ocr_vision_api_key,
            timeout=s.ocr_vision_timeout,
        )
        # Bot-wide OCR queue: every request (image, zip, batch) waits here.
        # OCR_MAX_CONCURRENCY requests run at a time, each sending up to
        # OCR_IMAGES_PER_UPLOAD images to the vision server at once. Servers
        # take turns, one whole request each.
        self.ocr_queue = FairQueue(s.ocr_max_concurrency)
        self._images_per_upload = s.ocr_images_per_upload
        # Uploads into one channel can overlap. Matching names and saving them
        # is one step per channel, so neither misses players the other adds.
        self._save_locks = KeyedLocks()

    async def _default_week(
        self, week: str | None, guild_id: str, *, context: str = "ingest"
    ) -> str:
        """The week to save into: the user's, else the server's /setup
        default, else DEFAULT_WEEK_START, else the current week."""
        server_default = None
        if not week:
            server_default = (await self.bot.db.guild_settings(guild_id))["default_week"]
        if week:
            source = "user"
            raw = week
        elif server_default:
            source = "server"
            raw = server_default
        elif self.bot.settings.default_week_start:
            source = "DEFAULT_WEEK_START"
            raw = self.bot.settings.default_week_start
        else:
            source = "current"
            raw = None
        week_start = parse_week_start(raw)
        log.info(
            "Resolved week_start=%s (source=%s raw=%r context=%s)",
            week_start,
            source,
            raw,
            context,
        )
        return week_start

    @staticmethod
    def _filter_images(
        attachments: list[discord.Attachment] | tuple[discord.Attachment | None, ...],
        *,
        limit: int = MAX_INGEST_IMAGES,
    ) -> list[discord.Attachment]:
        images = [a for a in attachments if a is not None and _is_image_attachment(a)]
        seen: set[int] = set()
        unique: list[discord.Attachment] = []
        for image in images:
            if image.id in seen:
                continue
            seen.add(image.id)
            unique.append(image)
        return unique[:limit]

    @staticmethod
    def _filter_uploads(
        attachments: Sequence[discord.Attachment | None],
        *,
        limit: int = MAX_ATTACHMENTS_PER_MESSAGE,
    ) -> list[discord.Attachment]:
        """Images and .zip archives, de-duplicated, in upload order."""
        seen: set[int] = set()
        out: list[discord.Attachment] = []
        for a in attachments:
            if a is None or a.id in seen:
                continue
            if not (_is_image_attachment(a) or _is_zip_attachment(a)):
                continue
            seen.add(a.id)
            out.append(a)
        return out[:limit]

    async def _load_sources(
        self, attachments: Sequence[discord.Attachment]
    ) -> tuple[list[ImageSource], list[str]]:
        """Download attachments, expanding .zip files into their images."""
        sources: list[ImageSource] = []
        notes: list[str] = []
        for a in attachments:
            if _is_zip_attachment(a):
                if a.size > MAX_ZIP_UPLOAD_BYTES:
                    notes.append(
                        f"Skipped `{a.filename}` "
                        f"({a.size // (1024 * 1024)} MB is over the "
                        f"{MAX_ZIP_UPLOAD_BYTES // (1024 * 1024)} MB zip limit)."
                    )
                    continue
                try:
                    blob = await a.read()
                    images, warnings = await asyncio.to_thread(
                        extract_images_from_zip,
                        blob,
                        archive_name=a.filename,
                        key_prefix=f"zip:{a.id}",
                    )
                except ArchiveError as exc:
                    notes.append(f"Skipped {exc}.")
                    continue
                except discord.HTTPException as exc:
                    notes.append(f"Could not download `{a.filename}`: {exc}")
                    continue
                notes.extend(warnings)
                if not images:
                    notes.append(f"No images found in `{a.filename}`.")
                log.info(
                    "Expanded zip %s -> %d image(s)", a.filename, len(images)
                )
                sources.extend(images)
            elif _is_image_attachment(a):
                try:
                    blob = await a.read()
                except discord.HTTPException as exc:
                    notes.append(f"Could not download `{a.filename}`: {exc}")
                    continue
                sources.append(
                    ImageSource(key=f"att:{a.id}", filename=a.filename, data=blob)
                )
        return sources, notes

    @staticmethod
    def _merge_sources(
        collected: list[ImageSource],
        new: list[ImageSource],
        *,
        limit: int,
        loose_limit: int = MAX_INGEST_IMAGES,
    ) -> list[ImageSource]:
        """Append unseen sources; loose images stop at ``loose_limit``."""
        seen = {s.key for s in collected}
        out = list(collected)
        loose = sum(1 for s in out if not s.from_archive)
        for source in new:
            if len(out) >= limit:
                break
            if source.key in seen:
                continue
            if not source.from_archive:
                if loose >= loose_limit:
                    continue
                loose += 1
            seen.add(source.key)
            out.append(source)
        return out

    @staticmethod
    def _cap_sources(
        sources: list[ImageSource],
    ) -> list[ImageSource]:
        """Apply the per-run caps to a single upload's sources."""
        return Ingest._merge_sources([], sources, limit=MAX_BATCH_IMAGES)

    @staticmethod
    def _progress_editor(
        message: discord.Message, label: str, *, min_interval: float = 5.0
    ) -> ProgressCallback:
        """Throttled callback that edits ``message`` with OCR progress."""
        last = 0.0

        async def update(index: int, total: int, filename: str) -> None:
            # index 0 is a queue notice; ``filename`` carries the text.
            nonlocal last
            now = time.monotonic()
            if index and now - last < min_interval:
                return
            last = now
            line = (
                f"⏳ {filename}" if index == 0 else f"OCR **{index}/{total}** — `{filename}`"
            )
            try:
                await message.edit(content=f"{label}\n{line}")
            except discord.HTTPException:
                pass

        return update

    add = app_commands.Group(name="add", description="Manually add weekly metrics")
    ingest = app_commands.Group(name="ingest", description="Ingest metrics from files/images")

    @add.command(name="versus", description="Add Versus Points for a player")
    @app_commands.describe(
        week="Week start YYYY-MM-DD / current / last",
        player="Player name",
        value="Versus points value",
    )
    async def add_versus(
        self,
        interaction: discord.Interaction,
        player: str,
        value: str,
        week: str | None = None,
    ) -> None:
        await self._add_single(interaction, "VersusPoints", player, value, week)

    @add.command(name="tech", description="Add Tech Contribution for a player")
    @app_commands.describe(
        week="Week start YYYY-MM-DD / current / last",
        player="Player name",
        value="Tech contribution value",
    )
    async def add_tech(
        self,
        interaction: discord.Interaction,
        player: str,
        value: str,
        week: str | None = None,
    ) -> None:
        await self._add_single(interaction, "TechContribution", player, value, week)

    @add.command(name="arena", description="Add Arena Power for a player")
    @app_commands.describe(
        week="Week start YYYY-MM-DD / current / last",
        player="Player name",
        value="Arena Power value",
    )
    async def add_arena(
        self,
        interaction: discord.Interaction,
        player: str,
        value: str,
        week: str | None = None,
    ) -> None:
        await self._add_single(interaction, "ArenaPower", player, value, week)

    @add.command(name="kills", description="Add total Kills for a player")
    @app_commands.describe(
        week="Week start YYYY-MM-DD / current / last",
        player="Player name",
        value="Total kills (lifetime count)",
    )
    async def add_kills(
        self,
        interaction: discord.Interaction,
        player: str,
        value: str,
        week: str | None = None,
    ) -> None:
        await self._add_single(interaction, "Kills", player, value, week)

    @add.command(name="general", description="Add HQ Level and Power for a player")
    @app_commands.describe(
        week="Week start YYYY-MM-DD / current / last",
        player="Player name",
        hq="HQ level",
        power="Power (supports 65.4M)",
    )
    async def add_general(
        self,
        interaction: discord.Interaction,
        player: str,
        hq: str,
        power: str,
        week: str | None = None,
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        if not await ensure_channel(interaction):
            return
        try:
            guild_id = guild_id_from_interaction(interaction)
            channel_id = channel_id_from_interaction(interaction)
            week_start = await self._default_week(week, guild_id)
            hq_val = parse_metric_value("HQLevel", hq)
            power_val = parse_metric_value("Power", power)
            await self.bot.db.upsert_metric(
                guild_id,
                week_start,
                player,
                "HQLevel",
                hq_val,
                channel_id=channel_id,
            )
            await self.bot.db.upsert_metric(
                guild_id,
                week_start,
                player,
                "Power",
                power_val,
                channel_id=channel_id,
            )
        except Exception as exc:
            log.exception("add general failed")
            await interaction.followup.send(f"Failed: `{exc}`", ephemeral=True)
            return

        log.info(
            "Added general %s guild=%s week=%s hq=%s power=%s by %s",
            player,
            guild_id,
            week_start,
            hq_val,
            power_val,
            interaction.user,
        )
        await interaction.followup.send(
            f"Saved **{player}** for `{week_start}` — "
            f"HQ **{format_value('HQLevel', hq_val)}**, "
            f"Power **{format_value('Power', power_val)}**.",
            ephemeral=True,
        )

    async def _add_single(
        self,
        interaction: discord.Interaction,
        metric_type: str,
        player: str,
        value: str,
        week: str | None,
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        if not await ensure_channel(interaction):
            return
        try:
            guild_id = guild_id_from_interaction(interaction)
            channel_id = channel_id_from_interaction(interaction)
            week_start = await self._default_week(week, guild_id)
            numeric = parse_metric_value(metric_type, value)
            await self.bot.db.upsert_metric(
                guild_id,
                week_start,
                player,
                metric_type,
                numeric,
                channel_id=channel_id,
            )
        except Exception as exc:
            log.exception("add %s failed", metric_type)
            await interaction.followup.send(f"Failed: `{exc}`", ephemeral=True)
            return

        log.info(
            "Added %s=%s for %s guild=%s week=%s by %s",
            metric_type,
            numeric,
            player,
            guild_id,
            week_start,
            interaction.user,
        )
        await interaction.followup.send(
            f"Saved **{player}** `{metric_type}` = "
            f"**{format_value(metric_type, numeric)}** for `{week_start}`.",
            ephemeral=True,
        )

    @ingest.command(
        name="image",
        description="OCR up to 10 images on this command (use /ingest batch for more)",
    )
    @app_commands.describe(
        dataset="Data type in the images",
        week="Week start YYYY-MM-DD / current / last",
        image="Screenshot 1",
        image2="Screenshot 2",
        image3="Screenshot 3",
        image4="Screenshot 4",
        image5="Screenshot 5",
        image6="Screenshot 6",
        image7="Screenshot 7",
        image8="Screenshot 8",
        image9="Screenshot 9",
        image10="Screenshot 10",
    )
    @app_commands.choices(dataset=DATASET_CHOICES)
    async def ingest_image(
        self,
        interaction: discord.Interaction,
        image: discord.Attachment,
        dataset: app_commands.Choice[str],
        week: str | None = None,
        image2: discord.Attachment | None = None,
        image3: discord.Attachment | None = None,
        image4: discord.Attachment | None = None,
        image5: discord.Attachment | None = None,
        image6: discord.Attachment | None = None,
        image7: discord.Attachment | None = None,
        image8: discord.Attachment | None = None,
        image9: discord.Attachment | None = None,
        image10: discord.Attachment | None = None,
    ) -> None:
        images = self._filter_images(
            (
                image,
                image2,
                image3,
                image4,
                image5,
                image6,
                image7,
                image8,
                image9,
                image10,
            ),
            limit=MAX_ATTACHMENTS_PER_MESSAGE,
        )
        if not images:
            await interaction.response.send_message(
                "Please upload at least one image file.\n"
                f"Tip: Discord allows **{MAX_ATTACHMENTS_PER_MESSAGE}** attachments "
                f"per message. For larger sets use `/ingest zip` (up to "
                f"{MAX_BATCH_IMAGES} in one .zip) or `/ingest batch`.\n"
                "Fill **image / image2 / …** separately — multi-select on one "
                "slot usually only sends the first file.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True)
        if not await ensure_channel(interaction):
            return
        if not await ensure_ocr_allowed(interaction, len(images)):
            return
        guild_id = guild_id_from_interaction(interaction)
        channel_id = channel_id_from_interaction(interaction)
        kind = dataset.value
        week_start = await self._default_week(week, guild_id)

        names = ", ".join(f"`{img.filename}`" for img in images)
        tip = ""
        if len(images) == 1:
            tip = (
                "\n_Only **1** image was received. Discord multi-select on a single "
                "attachment slot usually keeps one file. Fill image2…image10, or use "
                f"`/ingest batch` for up to {MAX_INGEST_IMAGES} across messages._"
            )
        await interaction.followup.send(
            f"Received **{len(images)}** image(s) for `{kind}` / `{week_start}`: "
            f"{names}.{tip}\nProcessing…",
            ephemeral=True,
        )

        sources, notes = await self._load_sources(images)
        summary = await self._process_attachments(
            sources, kind, week_start, guild_id, channel_id, notes=notes,
            uploader_id=interaction.user.id,
        )
        await self._reply_with_suggestions(interaction, summary)
        self._queue_name_backfill(interaction, guild_id, channel_id)

    @ingest.command(
        name="zip",
        description=f"OCR every image inside a .zip (up to {MAX_BATCH_IMAGES})",
    )
    @app_commands.describe(
        archive=".zip file of screenshots",
        dataset="Data type in the images",
        week="Week start YYYY-MM-DD / current / last",
    )
    @app_commands.choices(dataset=DATASET_CHOICES)
    @requires_feature("zip_batch")
    async def ingest_zip(
        self,
        interaction: discord.Interaction,
        archive: discord.Attachment,
        dataset: app_commands.Choice[str],
        week: str | None = None,
    ) -> None:
        if not _is_zip_attachment(archive):
            await interaction.response.send_message(
                f"`{archive.filename}` isn't a .zip file. "
                "Use `/ingest image` for individual screenshots.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        if not await ensure_channel(interaction):
            return
        # Refuse before downloading if this person can't start OCR at all.
        if not await ensure_ocr_allowed(interaction, 1, start=False):
            return
        guild_id = guild_id_from_interaction(interaction)
        channel_id = channel_id_from_interaction(interaction)
        kind = dataset.value
        week_start = await self._default_week(week, guild_id, context="ingest_zip")

        sources, notes = await self._load_sources([archive])
        sources = self._cap_sources(sources)
        if not sources:
            detail = "\n".join(f"• {n}" for n in notes) or "No images found."
            await interaction.followup.send(
                f"Nothing to process from `{archive.filename}`.\n{detail}",
                ephemeral=True,
            )
            return
        if not await ensure_ocr_allowed(interaction, len(sources)):
            return

        await interaction.followup.send(
            f"Unpacked **{len(sources)}** image(s) from `{archive.filename}` "
            f"for `{kind}` / `{week_start}`. Progress is posted in the channel.",
            ephemeral=True,
        )

        # A regular channel message stays editable past the 15-minute
        # interaction window, so long runs can keep reporting progress.
        status: discord.Message | None = None
        label = (
            f"{interaction.user.mention} — OCR `{archive.filename}` "
            f"({len(sources)} image(s), `{kind}` → `{week_start}`)"
        )
        channel = interaction.channel
        if channel is not None and hasattr(channel, "send"):
            try:
                status = await channel.send(  # type: ignore[union-attr]
                    f"{label}\nStarting…",
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except discord.HTTPException:
                status = None

        summary = await self._process_attachments(
            sources,
            kind,
            week_start,
            guild_id,
            channel_id,
            progress=self._progress_editor(status, label) if status else None,
            notes=notes,
            uploader_id=interaction.user.id,
        )
        if status is not None:
            short = _summary_head(summary)
            try:
                await status.edit(content=f"{label}\n{short}"[:1900])
            except discord.HTTPException:
                pass
        await self._reply_with_suggestions(interaction, summary)
        self._queue_name_backfill(interaction, guild_id, channel_id)

    @ingest.command(
        name="batch",
        description=(
            f"Collect images/.zips from messages that @mention me (up to "
            f"{MAX_INGEST_IMAGES} images, {MAX_BATCH_IMAGES} with zips), then OCR"
        ),
    )
    @app_commands.describe(
        dataset="Data type in the images",
        week="Week start YYYY-MM-DD / current / last",
        timeout_minutes="How long to wait for uploads (1–15)",
    )
    @app_commands.choices(dataset=DATASET_CHOICES)
    @requires_feature("zip_batch")
    async def ingest_batch(
        self,
        interaction: discord.Interaction,
        dataset: app_commands.Choice[str],
        week: str | None = None,
        timeout_minutes: app_commands.Range[int, 1, 15] = 10,
    ) -> None:
        if not await ensure_channel(interaction):
            return
        # Refuse before arming if this person can't start OCR at all.
        if not await ensure_ocr_allowed(interaction, 1, start=False):
            return
        guild_id = guild_id_from_interaction(interaction)
        channel_id = channel_id_from_interaction(interaction)
        kind = dataset.value
        week_start = await self._default_week(week, guild_id, context="ingest_batch")
        log.info(
            "Batch OCR starting guild=%s channel=%s kind=%s week_start=%s timeout_min=%s",
            guild_id,
            channel_id,
            kind,
            week_start,
            timeout_minutes,
        )
        bot_user = self.bot.user
        assert bot_user is not None
        bot_mention, bot_name = bot_user.mention, bot_user.display_name
        await interaction.response.send_message(
            f"**Batch OCR armed** — `{kind}` → week `{week_start}`\n"
            f"Send images or `.zip` files in this channel, **@mentioning "
            f"{bot_mention}** in each message (Discord max "
            f"**{MAX_ATTACHMENTS_PER_MESSAGE}** files each). Messages without "
            f"the mention are ignored.\n"
            f"I'll queue up to **{MAX_INGEST_IMAGES}** loose images, or "
            f"**{MAX_BATCH_IMAGES}** in total once a zip is included.\n"
            f"Send `@{bot_name} done` when finished (or wait until the cap / "
            f"{timeout_minutes} min timeout)."
        )

        channel = interaction.channel
        if channel is None:
            await interaction.followup.send("No channel available for batch upload.")
            return

        collected: list[ImageSource] = []
        notes: list[str] = []

        def cap() -> int:
            if any(src.from_archive for src in collected):
                return MAX_BATCH_IMAGES
            return MAX_INGEST_IMAGES

        # Without the Message Content intent Discord still reports that a
        # message arrived, just not its text or attachments. A message from
        # this user that doesn't @mention the bot (or mentions its role) is
        # invisible to the batch, so say so once instead of failing silently.
        missed = 0
        hint_tasks: set[asyncio.Task[None]] = set()

        async def send_missed_mention_hint() -> None:
            try:
                await interaction.followup.send(
                    f"⚠️ I can't see messages that don't @mention me. Re-post your "
                    f"screenshots with {bot_mention} in the message (pick the bot "
                    f"from the list, not the role with the same name). "
                    f"Finish with `@{bot_name} done`.",
                    ephemeral=True,
                )
            except discord.HTTPException:
                log.exception("Failed to send missed-mention hint")

        def check(message: discord.Message) -> bool:
            nonlocal missed
            if message.author.id != interaction.user.id:
                return False
            if message.channel.id != channel.id:
                return False
            if not mentions_user(message, bot_user.id):
                missed += 1
                log.info(
                    "Batch ignored a message without a bot mention "
                    "(guild=%s channel=%s user=%s, miss %d)",
                    guild_id,
                    channel_id,
                    interaction.user.id,
                    missed,
                )
                if missed == 1:
                    task = asyncio.get_running_loop().create_task(
                        send_missed_mention_hint()
                    )
                    hint_tasks.add(task)
                    task.add_done_callback(hint_tasks.discard)
                return False
            if batch_word(message.content, bot_user.id) in BATCH_DONE_WORDS:
                return True
            return bool(self._filter_uploads(list(message.attachments)))

        deadline = asyncio.get_running_loop().time() + (timeout_minutes * 60)
        while len(collected) < cap():
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                break
            try:
                message = await self.bot.wait_for(
                    "message", check=check, timeout=remaining
                )
            except asyncio.TimeoutError:
                break

            content = batch_word(message.content, bot_user.id)
            new_sources, new_notes = await self._load_sources(
                self._filter_uploads(list(message.attachments))
            )
            notes.extend(new_notes)
            before = len(collected)
            collected = self._merge_sources(
                collected, new_sources, limit=MAX_BATCH_IMAGES
            )
            added = len(collected) - before

            if content in BATCH_DONE_WORDS:
                break

            try:
                await message.add_reaction("✅")
            except discord.HTTPException:
                pass
            dropped = len(new_sources) - added
            extra = "\n".join(f"⚠️ {n}" for n in new_notes)
            if dropped > 0:
                extra += (
                    f"\n⚠️ {dropped} image(s) not queued (duplicate or over the cap)."
                )
            await interaction.followup.send(
                f"Queued **{added}** image(s) "
                f"(**{len(collected)}/{cap()}** total).{extra}"[:1900],
                ephemeral=True,
            )

        # Deliver a pending hint before the batch's own replies, so it's never lost.
        if hint_tasks:
            await asyncio.gather(*hint_tasks, return_exceptions=True)
        if missed:
            log.info(
                "Batch ended with %d message(s) ignored for a missing bot mention "
                "(guild=%s channel=%s user=%s)",
                missed,
                guild_id,
                channel_id,
                interaction.user.id,
            )
        if not collected:
            reason = (
                f" {missed} message(s) were ignored because they didn't @mention me."
                if missed
                else ""
            )
            await interaction.followup.send(
                f"No images received — batch cancelled.{reason}",
                ephemeral=True,
            )
            return
        if not await ensure_ocr_allowed(interaction, len(collected)):
            return

        label = (
            f"{interaction.user.mention} — batch OCR "
            f"({len(collected)} image(s), `{kind}` → `{week_start}`)"
        )
        # Channel message (not a follow-up) so it stays editable after the
        # 15-minute interaction window.
        try:
            status: discord.Message | None = await channel.send(  # type: ignore[union-attr]
                f"{label}\nStarting…",
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except discord.HTTPException:
            status = None
        summary = await self._process_attachments(
            collected,
            kind,
            week_start,
            guild_id,
            channel_id,
            progress=self._progress_editor(status, label) if status else None,
            notes=notes,
            uploader_id=interaction.user.id,
        )
        if status is not None:
            short = _summary_head(summary)
            try:
                await status.edit(content=f"{label}\n{short}"[:1900])
            except discord.HTTPException:
                pass
        await self._reply_with_suggestions(interaction, summary)
        self._queue_name_backfill(interaction, guild_id, channel_id)

    @ingest.command(name="text", description="Ingest pasted CSV/text rows")
    @app_commands.describe(
        dataset="Row format",
        data="Paste rows: player,value  OR  player,hq,power",
        week="Week start YYYY-MM-DD / current / last",
    )
    @app_commands.choices(dataset=DATASET_CHOICES)
    async def ingest_text(
        self,
        interaction: discord.Interaction,
        dataset: app_commands.Choice[str],
        data: str,
        week: str | None = None,
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        if not await ensure_channel(interaction):
            return
        guild_id = guild_id_from_interaction(interaction)
        channel_id = channel_id_from_interaction(interaction)
        week_start = await self._default_week(week, guild_id)
        try:
            count, notes, suggestions = await self._ingest_pasted(
                guild_id, channel_id, dataset.value, data, week_start,
                uploader_id=interaction.user.id,
            )
        except Exception as exc:
            log.exception("Text ingest failed")
            await interaction.followup.send(f"Failed: `{exc}`", ephemeral=True)
            return
        text = "\n".join(
            [f"Ingested **{count}** metric row(s) for `{week_start}` ({dataset.value}).", *notes]
        )
        await self._reply_with_suggestions(interaction, IngestReport(text, suggestions))
        self._queue_name_backfill(interaction, guild_id, channel_id)

    async def _ingest_pasted(
        self,
        guild_id: str,
        channel_id: str,
        dataset: str,
        data: str,
        week_start: str,
        *,
        uploader_id: int | None = None,
    ) -> tuple[int, list[str], list[dict]]:
        """Save pasted rows; return (rows saved, 🔤/❓/🔒 name-matching lines,
        the name suggestions stored for them).

        Pasted names go through the same matching as screenshots: typed
        names have typos too.
        """
        rows = parse_pasted_rows(data)
        payload: list[tuple[str, str, str, float]] = []
        rejected: list[str] = []

        def add(name: str, metric: str, raw: str) -> None:
            try:
                payload.append((week_start, name, metric, parse_metric_value(metric, raw)))
            except ValueError as exc:
                rejected.append(f"{NOT_SAVED}{metric} for {name.strip()}: {exc}")

        if dataset == "general":
            for row in rows:
                if len(row) < 3:
                    continue
                if len(row) == 3:
                    name, hq, power = row
                else:
                    power = row[-1]
                    hq = row[-2]
                    name = " ".join(row[:-2])
                add(name, "HQLevel", hq)
                add(name, "Power", power)
        else:
            metric = resolve_metric(dataset)
            for row in rows:
                if len(row) < 2:
                    continue
                value = row[-1]
                name = " ".join(row[:-1])
                add(name, metric, value)

        reads = [name.strip() for _, name, _, _ in payload]
        resolution = await self._resolve_names(
            guild_id,
            channel_id,
            week_start,
            [(read, metric, value, None) for read, (_, _, metric, value) in zip(reads, payload)],
        )
        payload = [
            (week, resolution.renames.get(read, read), metric, value)
            for read, (week, _, metric, value) in zip(reads, payload)
        ]
        count = await self.bot.db.upsert_metrics(guild_id, payload, channel_id=channel_id)
        notes = _refused_lines(rejected) + resolution.alerts_for(reads, set())
        if upsell := resolution.upsell_line():
            notes.append(upsell)
        suggestions = await self._store_suggestions(
            guild_id, channel_id, week_start, resolution, uploader_id
        )
        return count, notes, suggestions

    async def _process_attachments(
        self,
        images: list[ImageSource],
        kind: str,
        week_start: str,
        guild_id: str,
        channel_id: str,
        *,
        progress: ProgressCallback | None = None,
        notes: Sequence[str] = (),
        uploader_id: int | None = None,
    ) -> str:
        """OCR and save a batch; the summary is an IngestReport carrying the
        name suggestions stored for it (by ``uploader_id``)."""
        if not images:
            return "No images to process."

        truncated = ""
        if len(images) > MAX_BATCH_IMAGES:
            images = images[:MAX_BATCH_IMAGES]
            truncated = f"\n_(Capped at {MAX_BATCH_IMAGES} images.)_"

        # Weekly OCR quota for the server's plan. Images over the quota are
        # skipped (only when tiers are enforced) and the summary says why.
        tiers = getattr(self.bot, "tiers", None)
        reserved = len(images)
        if tiers is not None:
            reserved, used, limit = await tiers.reserve_ocr(guild_id, len(images))
            if reserved == 0:
                return quota_exhausted_message(used, limit)
            if reserved < len(images):
                skipped = [img.filename for img in images[reserved:]]
                images = images[:reserved]
                truncated += (
                    f"\n⚠️ Weekly screenshot limit: {len(skipped)} image(s) not "
                    f"processed ({limit} per week on this plan; resets Sunday 02:00 UTC). "
                    f"Skipped: {', '.join(f'`{PurePosixPath(n).name}`' for n in skipped[:10])}"
                    + (" …" if len(skipped) > 10 else "")
                    + ". Run `/premium` for plans with more."
                )
        try:
            return await self._run_ocr_batch(
                images, kind, week_start, guild_id, channel_id,
                progress=progress, notes=notes, truncated=truncated,
                uploader_id=uploader_id,
            )
        finally:
            if tiers is not None:
                tiers.release_ocr(guild_id, reserved)

    async def _run_ocr_batch(
        self,
        images: list[ImageSource],
        kind: str,
        week_start: str,
        guild_id: str,
        channel_id: str,
        *,
        progress: ProgressCallback | None,
        notes: Sequence[str],
        truncated: str,
        uploader_id: int | None = None,
    ) -> str:
        """OCR every image, match names across the whole batch, then save.

        Names are matched once over all images rather than per screenshot:
        scrolling screenshots of one leaderboard share a roster, so a stored
        name read exactly on any of them can't also be another row's misread.
        """
        engine_label = self._ocr.label

        log.info(
            "OCR batch start: %d image(s) engine=%s kind=%s week=%s "
            "guild=%s channel=%s files=%s",
            len(images),
            engine_label,
            kind,
            week_start,
            guild_id,
            channel_id,
            [img.filename for img in images],
        )

        # Users only hear about their own server's requests, never others':
        # waiting behind another server says nothing at all.
        async def on_queued(own_ahead: int) -> None:
            if progress is not None and own_ahead:
                await progress(0, len(images), f"{own_ahead} queued ahead")

        # Paid plans get a bigger share of OCR turns (Standard when not enforced).
        tiers = getattr(self.bot, "tiers", None)
        priority = await tiers.queue_priority(guild_id) if tiers is not None else 0

        # Fetched once for the whole batch: every image gets the same roster.
        roster = await self._prompt_roster(guild_id, channel_id)

        # 1. OCR, holding a queue slot only for the vision model's work.
        read: list[tuple[int, ImageSource, OCRResult | Exception]] = []

        async def read_one(item: tuple[int, ImageSource]) -> None:
            index, image = item
            if progress is not None:
                await progress(index, len(images), image.filename)
            try:
                result = await self._ocr_attachment(image, kind, roster=roster)
            except Exception as exc:
                if isinstance(exc, VisionOCRError):
                    log.error("OCR failed for %s: %s", image.filename, exc)
                else:
                    log.exception("OCR failed for %s", image.filename)
                read.append((index, image, exc))
                return
            read.append((index, image, result))
            log.info(
                "OCR batch progress %d/%d file=%s rows=%d",
                index,
                len(images),
                image.filename,
                len(result.metrics),
            )

        queued_at = time.monotonic()
        started_at: float | None = None
        try:
            async with self.ocr_queue.slot(
                guild_id, priority=priority, on_queued=on_queued
            ):
                started_at = time.monotonic()
                await for_each(
                    enumerate(images, start=1), self._images_per_upload, read_one
                )
        finally:
            await self._record_usage(
                guild_id,
                queued_at=queued_at,
                started_at=started_at,
                images=len(read),
                failed=sum(1 for _, _, r in read if isinstance(r, Exception)),
            )

        read.sort(key=lambda item: item[0])  # images finish in any order

        async with self._save_locks(f"{guild_id}/{channel_id}"):
            return await self._match_and_save(
                read, kind, week_start, guild_id, channel_id,
                notes=notes, truncated=truncated, uploader_id=uploader_id,
            )

    async def _match_and_save(
        self,
        read: Sequence[tuple[int, ImageSource, OCRResult | Exception]],
        kind: str,
        week_start: str,
        guild_id: str,
        channel_id: str,
        *,
        notes: Sequence[str],
        truncated: str,
        uploader_id: int | None,
    ) -> str:
        """Steps 2 and 3 of a batch: match its names, save it, and write the
        summary. Hold the channel's save lock around it."""
        engine_label = self._ocr.label
        total = len(read)

        # 2. Match every read name in the batch at once.
        rows = [
            (m.player_name, m.metric_type, m.value, getattr(m, "model_match", None))
            for _, _, r in read
            if isinstance(r, OCRResult)
            for m in r.metrics
        ]
        try:
            resolution = await self._resolve_names(guild_id, channel_id, week_start, rows)
        except Exception:
            # Saving under the names as read loses nothing; a split can be
            # fixed with /admin rename-player.
            log.exception("Name matching failed; saving names as read (guild=%s)", guild_id)
            resolution = NameResolution()

        # 3. Check and save each image.
        header = [
            f"**OCR batch** — {total} image(s), engine `{engine_label}`, "
            f"`{kind}` → week `{week_start}`",
            "",
        ]
        sections: list[str] = []
        per_file: list[str] = []
        total_rows = 0
        players: set[str] = set()
        saved = 0
        empty = 0
        failed: list[str] = []
        shown: set[str] = set()
        for index, image, outcome in read:
            if isinstance(outcome, Exception):
                failed.append(image.filename)
                per_file.append(f"• `{image.filename}` — ❌ **failed** ({engine_label})")
                sections.append(
                    f"### {index}/{total} — `{image.filename}`\n"
                    f"**OCR failed** (`{engine_label}`): `{outcome}`"
                )
                continue
            try:
                detail, count, names, alerts = await self._save_result(
                    image, outcome, week_start, guild_id, channel_id, resolution, shown
                )
            except Exception as exc:
                log.exception("Saving OCR rows failed for %s", image.filename)
                failed.append(image.filename)
                per_file.append(f"• `{image.filename}` — ❌ **failed** (saving)")
                sections.append(
                    f"### {index}/{total} — `{image.filename}`\n"
                    f"**Saving failed**: `{exc}`"
                )
                continue
            total_rows += count
            players.update(names)
            if count:
                saved += 1
                status = f"**{count}** row(s)"
            else:
                empty += 1
                refused = any(w.startswith(NOT_SAVED) for w in outcome.warnings)
                status = "⚠️ nothing saved" if refused else "⚠️ no players found"
            per_file.append(
                f"• `{image.filename}` — {status}" + "".join(f"\n  {a}" for a in alerts)
            )
            sections.append(f"### {index}/{total} — `{image.filename}`\n{detail}")

        summary_line = (
            f"Batch complete: **{total_rows}** metric row(s) across "
            f"**{len(players)}** player name(s) from **{total}** image(s) — "
            f"✅ {saved} saved · ⚠️ {empty} no players found · ❌ {len(failed)} failed."
        )
        retry_lines = []
        if failed:
            names = ", ".join(f"`{PurePosixPath(f).name}`" for f in failed)
            retry_lines = [f"Re-upload the failed image(s): {names}"]
        upsell = resolution.upsell_line()
        file_rollups = "\n".join(per_file)
        note_lines = [f"⚠️ {n}" for n in notes]
        # After saving: a suggestion needs both names to have rows.
        suggestions = await self._store_suggestions(
            guild_id, channel_id, week_start, resolution, uploader_id
        )
        return IngestReport(
            "\n".join(
                header
                + [summary_line, *retry_lines, truncated, *note_lines]
                + ([upsell] if upsell else [])
                + ["", "**Per file:**", file_rollups, ""]
                + sections
            ).strip(),
            suggestions,
        )

    def _queue_name_backfill(
        self, interaction: discord.Interaction, guild_id: str, channel_id: str
    ) -> None:
        """After the reply: queue the one-off bulk name clean-up for this
        channel (plan Part 5; NAME_BACKFILL_ENABLED, servers with auto_names,
        channels that haven't had it). It runs in the background and can't
        delay or fail the ingest."""
        user = getattr(interaction, "user", None)
        name_backfill.queue_after_ingest(
            self.bot,
            guild_id,
            channel_id,
            uploader_id=getattr(user, "id", None),
            channel=getattr(interaction, "channel", None),
        )

    async def _auto_names(self, guild_id: str) -> bool:
        """Whether this server gets the auto_names matcher (always, while
        tiers aren't enforced or without a tier service)."""
        tiers = getattr(self.bot, "tiers", None)
        if tiers is None:
            return True
        allowed, _ = await tiers.check_feature(guild_id, "auto_names")
        return allowed

    async def _name_aliases(self, guild_id: str, channel_id: str) -> dict[str, str | None]:
        """This channel's learned aliases (PlayerAlias), for tier 2."""
        return await self.bot.db.player_aliases(guild_id, channel_id)

    async def _resolve_names(
        self,
        guild_id: str,
        channel_id: str,
        week_start: str,
        rows: Sequence[tuple[str, str, float, str | None]],
    ) -> NameResolution:
        """
        Match one batch's read names (``rows``: name, metric, value, model's
        pick) to the players stored in this channel.

        Servers with auto_names get match_names, then rename detection on the
        reads it left as new players (renames are only ever suggested).
        Others keep reconcile_names, and both run in shadow mode only to count
        what they would have added (the upsell line). Nothing here looks
        outside this channel.
        """
        if not rows:
            return NameResolution()
        db = self.bot.db
        known = await db.player_name_counts(guild_id, channel_id)
        reads = [name for name, _, _, _ in rows]
        premium = await self._auto_names(guild_id)
        free = reconcile_names(reads, known)
        if not known:
            return NameResolution(renames=free)

        values: dict[str, dict[str, float]] = {}
        model_matches: dict[str, str | None] = {}
        for name, metric, value, picked in rows:
            values.setdefault(name, {})[metric] = value
            if picked:
                model_matches[name] = picked
        since = (
            date.fromisoformat(week_start) - timedelta(weeks=NAME_HISTORY_WEEKS)
        ).isoformat()
        last_values: dict[str, dict[str, float]] = {}
        week_values: dict[str, dict[str, float]] = {}
        for metric in sorted({metric for _, metric, _, _ in rows}):
            last = await db.last_metric_values(
                guild_id, channel_id, metric, before_week=week_start, since_week=since
            )
            for name, value in last.items():
                last_values.setdefault(name, {})[metric] = value
            for row in await db.get_week_metrics(
                guild_id, week_start, metric, channel_id=channel_id
            ):
                week_values.setdefault(row["PlayerName"], {})[metric] = float(row["Value"])
        aliases = await self._name_aliases(guild_id, channel_id)
        rejected = await db.rejected_aliases(guild_id, channel_id)
        matches = await asyncio.to_thread(
            match_names,
            reads,
            known,
            aliases=aliases,
            rejected=rejected,
            model_matches=model_matches,
            values=values,
            last_values=last_values,
            week_values=week_values,
        )

        found_renames = await self._detect_renames(
            guild_id,
            channel_id,
            week_start,
            matches,
            values,
            aliases=aliases,
            rejected=rejected,
            claimed=set(free.values()),
        )

        if premium:
            suggestions = suggested_names(matches)
            resolution = NameResolution(
                renames=applied_renames(matches),
                suggestions=suggestions,
                scores={read: matches[read].score for read in suggestions},
                renamed_from={read: s.old for read, s in found_renames.items()},
                rename_scores={read: s.score for read, s in found_renames.items()},
            )
        else:
            missed = sum(
                1 for read, m in matches.items() if m.applied and free.get(read) != m.final
            )
            resolution = NameResolution(
                renames=free, missed=missed, missed_renames=len(found_renames)
            )
        log.info(
            "Name matching guild=%s channel=%s mode=%s reads=%d tiers=%s "
            "applied=%d suggested=%d renames=%d missed_on_free=%d",
            guild_id,
            channel_id,
            "auto_names" if premium else "free+shadow",
            len(matches),
            dict(Counter(m.kind for m in matches.values())),
            len(resolution.renames),
            len(resolution.suggestions),
            len(found_renames),
            resolution.missed,
        )
        if found_renames:
            log.info(
                "Possible in-game renames (%s): %s",
                "suggested" if premium else "shadow",
                {read: (s.old, s.score, s.evidence) for read, s in found_renames.items()},
            )
        if resolution.renames:
            log.info("Matched names to stored players: %s", resolution.renames)
        try:
            await db.add_usage(
                guild_id,
                game_today().isoformat(),
                {
                    "names_auto": len(resolution.renames),
                    "names_suggested": len(resolution.suggestions),
                },
            )
        except Exception:
            log.exception("Failed to record name-matching usage for guild %s", guild_id)
        return resolution

    async def _detect_renames(
        self,
        guild_id: str,
        channel_id: str,
        week_start: str,
        matches: Mapping[str, NameMatch],
        values: Mapping[str, Mapping[str, float]],
        *,
        aliases: Mapping[str, str | None],
        rejected: Mapping[str, Collection[str]],
        claimed: Collection[str] = (),
    ) -> dict[str, RenameSuggestion]:
        """
        In-game renames among the batch's new players (plan Part 4): {read:
        RenameSuggestion}. Candidates are this channel's players seen in the
        last RENAME_WEEKS weeks but not this week, and not in the batch (read,
        matched or suggested, or in ``claimed``). Never raises: a missed
        rename is only a split, fixed with /admin rename-player.
        """
        new_reads = {
            read: values.get(read, {}) for read, m in matches.items() if m.kind == "new"
        }
        if not new_reads:
            return {}
        db = self.bot.db
        try:
            in_batch = set(claimed) | {m.final for m in matches.values()} | {
                m.candidate for m in matches.values() if m.kind == "suggest" and m.candidate
            }
            since = (
                date.fromisoformat(week_start) - timedelta(weeks=RENAME_WEEKS)
            ).isoformat()
            stored = await db.rename_candidates(
                guild_id, channel_id, week_start, since_week=since
            )
            candidates = [
                RenameCandidate(name, entry["last_week"], entry["values"])
                for name, entry in stored.items()
                if name not in in_batch
            ]
            if not candidates:
                return {}
            # A rename still waiting for an answer links its two names, so a
            # chain (A -> B, then B -> C) offers only the newest name.
            linked = {
                s["SuggestedName"]: s["ReadName"]
                for s in await db.open_name_suggestions(guild_id, channel_id)
                if s["Kind"] == "rename"
            }
            return detect_renames(
                new_reads, candidates, aliases=aliases, rejected=rejected, linked=linked
            )
        except Exception:
            log.exception("Rename detection failed (guild=%s channel=%s)", guild_id, channel_id)
            return {}

    async def _store_suggestions(
        self,
        guild_id: str,
        channel_id: str,
        week_start: str,
        resolution: NameResolution,
        uploader_id: int | None,
    ) -> list[dict]:
        """Store the batch's suggestions as NameSuggestion rows (an open one
        for the same pair is reused) and return them. Never raises: without
        them the reply still shows the ❓ lines, just no buttons."""
        stored: list[dict] = []
        pending = [
            (read, suggested, "misread", resolution.scores.get(read))
            for read, suggested in resolution.suggestions.items()
        ] + [
            (read, old, "rename", resolution.rename_scores.get(read))
            for read, old in resolution.renamed_from.items()
        ]
        for read, suggested, kind, score in pending:
            try:
                row, _ = await self.bot.db.create_name_suggestion(
                    guild_id,
                    channel_id,
                    read,
                    suggested,
                    kind=kind,
                    score=score,
                    week_start=week_start,
                    uploader_id=uploader_id,
                )
            except Exception:
                log.exception("Storing name suggestion %r -> %r failed", read, suggested)
                continue
            stored.append(row)
        return stored

    async def _reply_with_suggestions(
        self, interaction: discord.Interaction, summary: str
    ) -> None:
        """Send an ingest summary, with answer buttons for its name suggestions
        on the last message, and remember which message carries them."""
        suggestions = list(getattr(summary, "suggestions", ()))
        if not suggestions:
            await self._send_long_followup(interaction, summary, ephemeral=True)
            return
        text = "\n".join([summary, "", *suggestion_notes(suggestions)])
        message = await self._send_long_followup(
            interaction, text, ephemeral=True, view=suggestion_view(suggestions)
        )
        if message is None:
            return
        channel = getattr(message, "channel", None)
        try:
            await self.bot.db.set_name_suggestion_message(
                [s["SuggestionId"] for s in suggestions[:MAX_SUGGESTION_ROWS]],
                message.id,
                getattr(channel, "id", None) or interaction.channel_id,
            )
        except Exception:
            log.exception("Recording the name-suggestion message failed")

    async def _record_usage(
        self,
        guild_id: str,
        *,
        queued_at: float,
        started_at: float | None,
        images: int,
        failed: int,
        detailed: bool = False,
    ) -> None:
        """Add one OCR batch to the server's usage counters (never raises)."""
        now = time.monotonic()
        ran_from = started_at if started_at is not None else now
        try:
            await self.bot.db.add_usage(
                guild_id,
                game_today().isoformat(),
                {
                    "ocr_batches": 1,
                    "ocr_images": images,
                    "detailed_images": images if detailed else 0,
                    "ocr_failed": failed,
                    "ocr_seconds": now - ran_from,
                    "ocr_wait_seconds": ran_from - queued_at,
                },
            )
        except Exception:
            log.exception("Failed to record OCR usage for guild %s", guild_id)

    async def _send_long_followup(
        self,
        interaction: discord.Interaction,
        text: str,
        *,
        ephemeral: bool = True,
        view: discord.ui.View | None = None,
    ) -> discord.Message | None:
        """Send ``text`` in as many messages as it needs; ``view`` goes on the
        last one, which is returned (None if nothing was sent with it)."""
        limit = 1900
        # Interaction follow-ups stop working 15 minutes after the command; long
        # batches fall back to plain channel messages addressed to the user.
        fallback = interaction.channel if interaction.is_expired() else None
        if fallback is not None and hasattr(fallback, "send"):
            text = f"{interaction.user.mention} — your OCR results:\n{text}"

        async def send(chunk: str, last: bool = False) -> discord.Message | None:
            extra = {"view": view} if last and view is not None else {}
            if fallback is not None and hasattr(fallback, "send"):
                return await fallback.send(  # type: ignore[union-attr]
                    chunk, allowed_mentions=discord.AllowedMentions(users=True), **extra
                )
            return await interaction.followup.send(chunk, ephemeral=ephemeral, **extra)

        if len(text) <= limit:
            return await send(text, last=True)
        chunks: list[str] = []
        buf: list[str] = []
        size = 0
        for line in text.splitlines(keepends=True):
            if size + len(line) > limit and buf:
                chunks.append("".join(buf))
                buf = []
                size = 0
            buf.append(line)
            size += len(line)
        if buf:
            chunks.append("".join(buf))
        if len(chunks) > 8 and view is None:
            for chunk in chunks[:8]:
                await send(chunk)
            await send(f"_…truncated {len(chunks) - 8} more chunk(s)._")
            return None
        if len(chunks) > 8:
            # Keep the end (the buttons and their notes) when truncating.
            for chunk in chunks[:7]:
                await send(chunk)
            await send(f"_…truncated {len(chunks) - 8} more chunk(s)._")
            return await send(chunks[-1], last=True)
        for chunk in chunks[:-1]:
            await send(chunk)
        return await send(chunks[-1], last=True)

    async def _prompt_roster(self, guild_id: str, channel_id: str) -> list[str] | None:
        """
        The channel's known players for the OCR prompt (name-matching plan,
        Part 1), or None for the plain prompt. Only with OCR_ROSTER_HINTS on
        and for servers with auto_names: the roster prompt is premium.
        """
        if not getattr(self.bot.settings, "ocr_roster_hints", False):
            return None
        try:
            if not await self._auto_names(guild_id):
                return None
            roster = await self.bot.db.roster_for_prompt(guild_id, channel_id)
        except Exception:
            # The plain prompt loses nothing but the hint.
            log.exception("Roster for the OCR prompt failed (guild=%s)", guild_id)
            return None
        return roster or None

    async def _ocr_attachment(
        self, source: ImageSource, kind: str, *, roster: Sequence[str] | None = None
    ) -> OCRResult:
        """Read one screenshot with the vision model (nothing is saved).

        ``roster`` comes from _prompt_roster, fetched once per batch."""
        with tempfile.NamedTemporaryFile(suffix=source.suffix, delete=False) as tmp:
            tmp_path = Path(tmp.name)
        try:
            await asyncio.to_thread(tmp_path.write_bytes, source.data)
            return await asyncio.to_thread(
                extract_metrics_from_image,
                tmp_path,
                kind=kind,  # type: ignore[arg-type]
                ocr=self._ocr,
                source_name=source.filename,
                roster=roster,
            )
        finally:
            tmp_path.unlink(missing_ok=True)

    async def _save_result(
        self,
        source: ImageSource,
        result: OCRResult,
        week_start: str,
        guild_id: str,
        channel_id: str,
        resolution: NameResolution,
        shown: set[str],
    ) -> tuple[str, int, set[str], list[str]]:
        """Apply the batch's name matches to one image's rows, check them
        against stored history, and save them. Returns (detail, rows saved,
        player names, alert lines)."""
        reads = [m.player_name for m in result.metrics]
        for m in result.metrics:
            m.player_name = resolution.renames.get(m.player_name, m.player_name)

        payload = [
            (week_start, m.player_name, m.metric_type, m.value)
            for m in result.metrics
        ]
        # Check against stored history before saving, so this upload's own
        # rows don't become the reference.
        by_metric: dict[str, dict[str, float]] = {}
        for m in result.metrics:
            by_metric.setdefault(m.metric_type, {})[m.player_name] = m.value
        alerts = [
            f"🚩 {alert}"
            for metric_type, values in by_metric.items()
            for alert in await check_batch(
                self.bot.db,
                guild_id,
                channel_id,
                week_start,
                metric_type,
                values,
            )
        ]
        alerts.extend(_refused_lines(result.warnings))
        alerts.extend(resolution.alerts_for(reads, shown))
        count = await self.bot.db.upsert_metrics(
            guild_id, payload, channel_id=channel_id
        )
        names = {m.player_name for m in result.metrics}

        lines = [
            f"**OCR ingest complete** (`{self._ocr.label}` / `{result.kind}` → week `{week_start}`)",
            f"Saved **{count}** metric row(s) from **{len(names)}** player(s).",
            *alerts,
            "",
        ]
        lines.extend(f"⚠️ {w}" for w in result.warnings if not w.startswith(NOT_SAVED))
        for m in result.metrics[:20]:
            lines.append(
                f"• {m.player_name} — {m.metric_type}: "
                f"{format_value(m.metric_type, m.value)}"
            )
        if len(result.metrics) > 20:
            lines.append(f"_…and {len(result.metrics) - 20} more_")
        log.info(
            "OCR saved %d rows kind=%s week=%s guild=%s channel=%s file=%s",
            count,
            result.kind,
            week_start,
            guild_id,
            channel_id,
            source.filename,
        )
        return "\n".join(lines), count, names, alerts


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Ingest(bot))
