"""Analytical report commands."""

from __future__ import annotations

import asyncio
import io
import logging
from collections import OrderedDict
from dataclasses import dataclass, replace

import discord
from discord import app_commands
from discord.ext import commands

from bot.config import resolve_metric
from bot.reporting import charts, formatters
from bot.reporting import roadmap as roadmap_report
from bot.reporting.detailed import partial_captures
from bot.roadmap import playbook, rules, states, writer
from bot.roadmap.data import find_player, latest_week, player_labels, weekly_metrics
from bot.utils.fair_queue import FairQueue
from bot.utils.gametime import game_today
from bot.utils.guild import (
    channel_id_from_interaction,
    channel_name_map,
    guild_id_from_interaction,
)
from bot.utils.parsing import chunk_fenced_md, parse_week_start
from bot.utils.tiers import TierStatus, ensure_feature, hidden_weeks_note, requires_feature

log = logging.getLogger(__name__)

METRIC_CHOICES = [
    app_commands.Choice(name="Versus Points", value="versus"),
    app_commands.Choice(name="Tech Contribution", value="tech"),
    app_commands.Choice(name="HQ Level", value="hq"),
    app_commands.Choice(name="Power", value="power"),
    app_commands.Choice(name="Arena Power", value="arena"),
    app_commands.Choice(name="Kills", value="kills"),
]

SCOPE_CHOICES = [
    app_commands.Choice(name="Select Channels", value="select"),
    app_commands.Choice(name="All Channels", value="all"),
]

# Optional shortcuts — skip the multi-select UI when already filled.
_CHANNEL_DESCRIBE = (
    "Optional shortcut: data channel (skips picker when using Select Channels)"
)

_SCOPE_DESCRIBE = (
    "Select Channels (picker of datasets) or All Channels with data"
)


@dataclass(frozen=True)
class ReportScope:
    guild_id: str
    """None = all channels in the guild that have data."""
    channel_ids: list[str] | None
    show_channel: bool
    channel_names: dict[str, str]


class DataChannelSelectView(discord.ui.View):
    """Ephemeral multi-select of channels that already have metrics."""

    def __init__(
        self,
        *,
        options: list[discord.SelectOption],
        owner_id: int,
        timeout: float = 120.0,
    ) -> None:
        super().__init__(timeout=timeout)
        self.owner_id = owner_id
        self.selected: list[str] | None = None
        self._timed_out = False

        max_values = min(len(options), 25)
        select = discord.ui.Select(
            placeholder="Select one or more data channels…",
            min_values=1,
            max_values=max_values,
            options=options,
        )
        select.callback = self._on_select  # type: ignore[method-assign]
        self.add_item(select)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message(
                "Only the user who ran the report can pick channels.",
                ephemeral=True,
            )
            return False
        return True

    async def _on_select(self, interaction: discord.Interaction) -> None:
        assert isinstance(self.children[0], discord.ui.Select)
        self.selected = list(self.children[0].values)
        await interaction.response.edit_message(
            content=(
                f"Using **{len(self.selected)}** channel(s). Generating report…"
            ),
            view=None,
        )
        self.stop()

    async def on_timeout(self) -> None:
        self._timed_out = True
        self.selected = None


ROADMAP_NEEDS_DETAILED = (
    "Roadmaps need detailed player stats (each member's Structure, Tech, Hero and Mod "
    "Vehicle Power), which aren't available right now."
)
# The longest a roadmap waits for its written summary: queue, loading the
# model and writing. After that it goes out with the standard summary.
ROADMAP_SUMMARY_SECONDS = 60.0
MAX_CACHED_SUMMARIES = 200

FACTION_CHOICES = [app_commands.Choice(name=f, value=f) for f in playbook.factions()]
SPEND_CHOICES = [
    app_commands.Choice(name="Free to play", value="free"),
    app_commands.Choice(name="Low spend", value="low"),
    app_commands.Choice(name="High spend", value="high"),
]


@dataclass(frozen=True)
class Roadmap:
    """One finished roadmap, kept for its Share and Leader notes buttons."""

    analysis: rules.Analysis
    card: discord.Embed
    shared_card: discord.Embed
    chart: bytes | None

    def files(self) -> list[discord.File]:
        return [discord.File(io.BytesIO(self.chart), filename="roadmap.png")] if self.chart else []


class RoadmapView(discord.ui.View):
    """Under a private roadmap: post it in the channel, or read leader notes."""

    def __init__(self, roadmap: Roadmap, *, leader: bool) -> None:
        super().__init__(timeout=840)  # an ephemeral reply can be edited for 15 minutes
        self.roadmap = roadmap
        if not leader:
            self.remove_item(self.leader_notes)

    @discord.ui.button(label="Share in this channel", style=discord.ButtonStyle.primary)
    async def share(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        button.disabled = True
        button.label = "Shared"
        await interaction.response.edit_message(view=self)
        try:
            await interaction.followup.send(
                embed=self.roadmap.shared_card,
                files=self.roadmap.files(),
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except discord.HTTPException:
            log.exception("Couldn't share a roadmap")
            await interaction.followup.send("I couldn't post it in this channel.", ephemeral=True)

    @discord.ui.button(label="Leader notes", style=discord.ButtonStyle.secondary)
    async def leader_notes(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        # Checked again here: permissions can change while the card is open.
        if not interaction.permissions.manage_guild:
            text = "Leader notes need the Manage Server permission."
        else:
            text = roadmap_report.leader_text(self.roadmap.analysis)
        await interaction.response.send_message(
            text, ephemeral=True, allowed_mentions=discord.AllowedMentions.none()
        )


class ShareReportView(discord.ui.View):
    """Under a private report: post the whole report in the channel, once."""

    def __init__(self, chunks: list[str], files: list[tuple[str, bytes]]) -> None:
        # The button is removed on timeout, through the command's token. That
        # lasts 15 minutes, of which picking channels can take 2.
        super().__init__(timeout=720)
        self.chunks = chunks
        self.files = files
        self.message: discord.Message | None = None

    @discord.ui.button(label="Share in this channel", style=discord.ButtonStyle.primary)
    async def share(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if button.disabled:  # a second click before the first one's update arrived
            await interaction.response.defer()
            return
        button.disabled = True
        button.label = "Shared"
        await interaction.response.edit_message(view=self)
        # A shared post doesn't show who ran the command, so say it.
        chunks = list(self.chunks)
        credit = f"Shared by {interaction.user.mention}"
        if len(credit) + 1 + len(chunks[0]) <= 2000:
            chunks[0] = f"{credit}\n{chunks[0]}"
        else:
            chunks.insert(0, credit)
        try:
            for chunk in chunks:
                await interaction.followup.send(
                    content=chunk, allowed_mentions=discord.AllowedMentions.none()
                )
            for filename, data in self.files:
                await interaction.followup.send(file=discord.File(io.BytesIO(data), filename=filename))
        except discord.HTTPException:
            log.exception("Couldn't share a report")
            await interaction.followup.send(
                "I couldn't post the whole report in this channel.", ephemeral=True
            )
        self.stop()

    async def on_timeout(self) -> None:
        if self.message is None:
            return
        try:
            await self.message.edit(view=None)
        except discord.HTTPException:
            pass  # dismissed, or the token ran out


class Reports(commands.Cog):
    """On-demand analytical reports."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        # Model summaries by prompt, so running a roadmap again is instant.
        self._summaries: OrderedDict[str, writer.Summary] = OrderedDict()

    report = app_commands.Group(name="report", description="Generate weekly metric reports")

    def _resolve_scope(
        self,
        interaction: discord.Interaction,
        scope: app_commands.Choice[str] | None,
        *,
        channel: discord.abc.GuildChannel | None = None,
        channel2: discord.abc.GuildChannel | None = None,
        channel3: discord.abc.GuildChannel | None = None,
        selected_ids: list[str] | None = None,
    ) -> ReportScope:
        """
        Resolve which channel dataset(s) to include.

        - select: selected_ids or channel/channel2/channel3 picks
        - all: every channel with data in this guild
        """
        guild_id = guild_id_from_interaction(interaction)
        guild = interaction.guild
        mode = scope.value if scope else "select"

        picks = [c for c in (channel, channel2, channel3) if c is not None]
        for ch in picks:
            if ch.guild is None or str(ch.guild.id) != guild_id:
                raise ValueError(f"Channel {ch.mention} is not in this server.")

        if selected_ids:
            channel_ids = list(dict.fromkeys(str(c) for c in selected_ids))
            names = channel_name_map(guild, channel_ids)
            return ReportScope(
                guild_id, channel_ids, show_channel=len(channel_ids) > 1, channel_names=names
            )

        if picks:
            channel_ids = list(dict.fromkeys(str(c.id) for c in picks))
            names = channel_name_map(guild, channel_ids)
            return ReportScope(
                guild_id,
                channel_ids,
                show_channel=len(channel_ids) > 1 or mode in {"all", "server"},
                channel_names=names,
            )

        if mode in {"all", "server"}:
            return ReportScope(guild_id, None, True, {})

        # select without picks/ids should not reach here — caller shows the picker.
        raise ValueError(
            "Select Channels requires picking at least one data channel."
        )

    async def _data_channel_options(
        self,
        interaction: discord.Interaction,
        guild_id: str,
    ) -> list[discord.SelectOption]:
        breakdown = await self.bot.db.channel_row_counts(guild_id)
        options: list[discord.SelectOption] = []
        for cid, count in breakdown:
            if not cid or count <= 0:
                continue
            label = channel_name_map(interaction.guild, [cid]).get(cid, cid)
            # Select labels max 100 chars; values max 100.
            options.append(
                discord.SelectOption(
                    label=label[:100],
                    value=str(cid)[:100],
                    description=f"{count} metric row(s)"[:100],
                )
            )
            if len(options) >= 25:
                break
        return options

    async def _prompt_pick_data_channels(
        self,
        interaction: discord.Interaction,
        guild_id: str,
    ) -> list[str] | None:
        options = await self._data_channel_options(interaction, guild_id)
        if not options:
            await interaction.followup.send(
                "No channels in this server have ingested metrics yet.", ephemeral=True
            )
            return None

        view = DataChannelSelectView(
            options=options,
            owner_id=interaction.user.id,
        )
        await interaction.followup.send(
            "**Select Channels** — choose which data channels to include "
            f"({len(options)} available):",
            view=view,
            ephemeral=True,
        )
        timed_out = await view.wait()
        if timed_out or not view.selected:
            await interaction.followup.send(
                "Channel selection timed out or was cancelled. Re-run the report.",
                ephemeral=True,
            )
            return None
        return view.selected

    async def _prompt_for_data_scope(
        self,
        interaction: discord.Interaction,
        guild_id: str,
    ) -> None:
        options = await self._data_channel_options(interaction, guild_id)
        lines = [
            f"• {opt.label} (`{opt.value}`) — {opt.description}"
            for opt in options
        ]
        body = (
            "No data source was selected.\n"
            "Re-run and set **scope** to:\n"
            "• **All Channels** — every channel with data, or\n"
            "• **Select Channels** — pick from the list "
            "(or pass channel / channel2 / channel3).\n"
        )
        if lines:
            body += "\nChannels with data:\n" + "\n".join(lines)
        else:
            body += "\n_No channels in this server have ingested data yet._"
        await interaction.followup.send(body, ephemeral=True)

    async def _resolve_scope_or_prompt(
        self,
        interaction: discord.Interaction,
        scope: app_commands.Choice[str] | None,
        *,
        channel: discord.abc.GuildChannel | None = None,
        channel2: discord.abc.GuildChannel | None = None,
        channel3: discord.abc.GuildChannel | None = None,
    ) -> ReportScope | None:
        """Resolve the report's channels; None if cancelled or not allowed.

        Reports over more than one channel need the multi_channel_reports
        feature (Command plan).
        """
        rs = await self._resolve_scope_or_prompt_any(
            interaction, scope, channel=channel, channel2=channel2, channel3=channel3
        )
        if rs is None:
            return None
        if rs.channel_ids is None or len(rs.channel_ids) > 1:
            if not await ensure_feature(interaction, "multi_channel_reports"):
                return None
        return rs

    async def _resolve_scope_or_prompt_any(
        self,
        interaction: discord.Interaction,
        scope: app_commands.Choice[str] | None,
        *,
        channel: discord.abc.GuildChannel | None = None,
        channel2: discord.abc.GuildChannel | None = None,
        channel3: discord.abc.GuildChannel | None = None,
    ) -> ReportScope | None:
        """
        Resolve scope. Select Channels shows an ephemeral multi-select of
        channels that already have data (unless channel shortcuts were passed).
        """
        guild_id = guild_id_from_interaction(interaction)
        picks = [c for c in (channel, channel2, channel3) if c is not None]
        mode = scope.value if scope else "select"

        # Treat legacy "multiple"/"channel" values as select if a stale client sends them.
        if mode in {"multiple", "channel"}:
            mode = "select"

        if mode in {"all", "server"}:
            try:
                return self._resolve_scope(
                    interaction,
                    scope,
                    channel=channel,
                    channel2=channel2,
                    channel3=channel3,
                )
            except ValueError as exc:
                await interaction.followup.send(str(exc), ephemeral=True)
                return None

        # Select Channels
        if picks:
            try:
                return self._resolve_scope(
                    interaction,
                    scope,
                    channel=channel,
                    channel2=channel2,
                    channel3=channel3,
                )
            except ValueError as exc:
                await interaction.followup.send(str(exc), ephemeral=True)
                return None

        selected = await self._prompt_pick_data_channels(interaction, guild_id)
        if selected is None:
            return None
        try:
            return self._resolve_scope(
                interaction,
                scope,
                selected_ids=selected,
            )
        except ValueError as exc:
            await interaction.followup.send(str(exc), ephemeral=True)
            return None
    async def _history_window(self, guild_id: str) -> tuple[str | None, TierStatus | None]:
        """(min_week, status) from the server's plan; (None, None) = show all."""
        tiers = getattr(self.bot, "tiers", None)
        if tiers is None:
            return None, None
        return await tiers.history_window(guild_id)

    async def _hidden_note(
        self,
        rs: ReportScope,
        window: tuple[str | None, TierStatus | None],
        **filters,
    ) -> str:
        """Footer naming the weeks this report left out, or ''."""
        min_week, status = window
        if min_week is None or status is None:
            return ""
        hidden = await self.bot.db.hidden_weeks(
            rs.guild_id,
            min_week,
            channel_ids=rs.channel_ids,
            include_unassigned=False,
            **filters,
        )
        note = hidden_weeks_note(hidden, status)
        return f"\n\n{note}" if note else ""

    async def _chart_watermark(self, guild_id: str) -> bool:
        """Free-plan watermark on PNG charts (only while tiers are enforced)."""
        tiers = getattr(self.bot, "tiers", None)
        return tiers is not None and await tiers.chart_watermark(guild_id)

    def _enrich_channel_names(
        self,
        interaction: discord.Interaction,
        rows: list[dict],
        scope: ReportScope,
    ) -> dict[str, str]:
        ids = {str(r.get("ChannelId") or "") for r in rows}
        ids.discard("")
        merged = dict(scope.channel_names)
        merged.update(channel_name_map(interaction.guild, ids))
        return merged

    async def _defer(self, interaction: discord.Interaction) -> bool:
        """Start a report's reply; returns whether it's private (/setup report_visibility).

        Discord fixes this at the defer for the first message only: each later
        followup needs its own ``ephemeral``.
        """
        settings = await self.bot.db.guild_settings(guild_id_from_interaction(interaction))
        private = settings["report_visibility"] != "public"
        await interaction.response.defer(ephemeral=private)
        return private

    async def _send_text(
        self,
        interaction: discord.Interaction,
        text: str,
        *,
        private: bool,
        file: discord.File | None = None,
        files: list[discord.File] | None = None,
        headline: str = "",
    ) -> None:
        # Discord does not render markdown tables; use a code block for alignment.
        # Each chunk is a complete ```md … ``` fence so mid-report splits stay valid.
        # The headline goes above the first fence: custom emojis don't render
        # inside code blocks. It holds player names, so mentions are off.
        chunks = chunk_fenced_md(text, limit=1900)
        if headline and chunks and len(headline) + 1 + len(chunks[0]) <= 2000:
            chunks[0] = f"{headline}\n{chunks[0]}"
        elif headline:
            chunks.insert(0, headline[:2000])
        chunks = [c if len(c) <= 2000 else c[:1990] + "\n```" for c in chunks]
        attachments = [*(files or []), *([file] if file is not None else [])]
        messages: list[dict] = [
            {"content": c, "allowed_mentions": discord.AllowedMentions.none()} for c in chunks
        ]
        messages += [{"file": f} for f in attachments]
        view = None
        if private and chunks:
            # Sending closes the files, so copy them for the Share button first.
            copies = []
            for f in attachments:
                copies.append((f.filename, f.fp.read()))
                f.reset()
            view = ShareReportView(chunks, copies)
            messages[-1]["view"] = view
        for message in messages:
            sent = await interaction.followup.send(**message, ephemeral=private)
        if view is not None:
            view.message = sent

    @report.command(name="week", description="Weekly summary for all metrics")
    @app_commands.describe(
        week="Week start YYYY-MM-DD / current / last (default: /setup default week)",
        scope=_SCOPE_DESCRIBE,
        channel=_CHANNEL_DESCRIBE,
        channel2="Additional data channel to include",
        channel3="Additional data channel to include",
    )
    @app_commands.choices(scope=SCOPE_CHOICES)
    async def report_week(
        self,
        interaction: discord.Interaction,
        scope: app_commands.Choice[str],
        week: str | None = None,
        channel: discord.TextChannel | None = None,
        channel2: discord.TextChannel | None = None,
        channel3: discord.TextChannel | None = None,
    ) -> None:
        private = await self._defer(interaction)
        rs = await self._resolve_scope_or_prompt(
            interaction, scope, channel=channel, channel2=channel2, channel3=channel3
        )
        if rs is None:
            return
        if not week:
            week = (await self.bot.db.guild_settings(rs.guild_id))["default_week"]
        week_start = parse_week_start(week)
        window = await self._history_window(rs.guild_id)
        rows = await self.bot.db.get_week_metrics(
            rs.guild_id,
            week_start,
            channel_ids=rs.channel_ids,
            include_unassigned=False,
            min_week=window[0],
        )
        names = self._enrich_channel_names(interaction, rows, rs)
        text = formatters.week_summary_text(
            week_start,
            rows,
            show_channel=rs.show_channel,
            channel_names=names,
        )
        text += await self._hidden_note(rs, window, week_start=week_start)
        headline = formatters.week_summary_headline(week_start, rows)
        await self._send_text(interaction, text, private=private, headline=headline)

    @report.command(name="player", description="Trend report for one player")
    @app_commands.describe(
        name="Player name",
        chart="Attach a PNG trend chart",
        scope=_SCOPE_DESCRIBE,
        channel=_CHANNEL_DESCRIBE,
        channel2="Additional data channel to include",
        channel3="Additional data channel to include",
    )
    @app_commands.choices(scope=SCOPE_CHOICES)
    @requires_feature("advanced_reports")
    async def report_player(
        self,
        interaction: discord.Interaction,
        name: str,
        scope: app_commands.Choice[str],
        chart: bool = True,
        channel: discord.TextChannel | None = None,
        channel2: discord.TextChannel | None = None,
        channel3: discord.TextChannel | None = None,
    ) -> None:
        private = await self._defer(interaction)
        rs = await self._resolve_scope_or_prompt(
            interaction, scope, channel=channel, channel2=channel2, channel3=channel3
        )
        if rs is None:
            return
        window = await self._history_window(rs.guild_id)
        rows = await self.bot.db.get_player_metrics(
            rs.guild_id,
            name,
            channel_ids=rs.channel_ids,
            include_unassigned=False,
            min_week=window[0],
        )
        names = self._enrich_channel_names(interaction, rows, rs)
        text = formatters.player_report_text(
            name,
            rows,
            show_channel=rs.show_channel,
            channel_names=names,
        )
        text += await self._hidden_note(rs, window, player_name=name)
        png = (
            charts.player_trend_chart(
                name, rows, watermark=await self._chart_watermark(rs.guild_id)
            )
            if chart and rows and not rs.show_channel
            else None
        )
        file = discord.File(png, filename=f"{name}_trend.png") if png else None
        headline = "" if rs.show_channel else formatters.player_headline(name, rows)
        await self._send_text(interaction, text, private=private, file=file, headline=headline)

    @report_player.autocomplete("name")
    async def _player_choices(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        """Players the report can show: in the channels filled in so far (else
        the whole server), within the plan's history window."""
        guild_id = str(interaction.guild_id)
        tiers = getattr(self.bot, "tiers", None)
        if tiers is not None and not (await tiers.check_feature(guild_id, "advanced_reports"))[0]:
            return []
        filled = interaction.namespace
        picks = [c for c in (filled.channel, filled.channel2, filled.channel3) if c is not None]
        names = await self.bot.db.list_players(
            guild_id,
            channel_ids=[str(c.id) for c in picks] or None,
            min_week=(await self._history_window(guild_id))[0],
        )
        wanted = current.strip().casefold()
        # The report ignores case, so spellings differing only in case are one player.
        found = {n.casefold(): n for n in names if wanted in n.casefold()}
        ordered = sorted(found, key=lambda key: (not key.startswith(wanted), key))
        return [
            app_commands.Choice(name=found[key][:100], value=found[key][:100])
            for key in ordered[:25]
        ]

    @report.command(name="versus", description="Versus Points leaderboard for a week")
    @app_commands.describe(
        week="Week start YYYY-MM-DD / current / last",
        scope=_SCOPE_DESCRIBE,
        channel=_CHANNEL_DESCRIBE,
        channel2="Additional data channel to include",
        channel3="Additional data channel to include",
    )
    @app_commands.choices(scope=SCOPE_CHOICES)
    async def report_versus(
        self,
        interaction: discord.Interaction,
        scope: app_commands.Choice[str],
        week: str | None = None,
        channel: discord.TextChannel | None = None,
        channel2: discord.TextChannel | None = None,
        channel3: discord.TextChannel | None = None,
    ) -> None:
        await self._metric_leaderboard(
            interaction,
            "VersusPoints",
            scope,
            week=week,
            channel=channel,
            channel2=channel2,
            channel3=channel3,
        )

    @report.command(name="tech", description="Tech Contribution leaderboard for a week")
    @app_commands.describe(
        week="Week start YYYY-MM-DD / current / last",
        scope=_SCOPE_DESCRIBE,
        channel=_CHANNEL_DESCRIBE,
        channel2="Additional data channel to include",
        channel3="Additional data channel to include",
    )
    @app_commands.choices(scope=SCOPE_CHOICES)
    async def report_tech(
        self,
        interaction: discord.Interaction,
        scope: app_commands.Choice[str],
        week: str | None = None,
        channel: discord.TextChannel | None = None,
        channel2: discord.TextChannel | None = None,
        channel3: discord.TextChannel | None = None,
    ) -> None:
        await self._metric_leaderboard(
            interaction,
            "TechContribution",
            scope,
            week=week,
            channel=channel,
            channel2=channel2,
            channel3=channel3,
        )

    @report.command(name="trend", description="Multi-week trend for a metric")
    @app_commands.describe(
        metric="Metric to chart",
        weeks="Number of recent weeks",
        scope=_SCOPE_DESCRIBE,
        channel=_CHANNEL_DESCRIBE,
        channel2="Additional data channel to include",
        channel3="Additional data channel to include",
    )
    @app_commands.choices(metric=METRIC_CHOICES, scope=SCOPE_CHOICES)
    @requires_feature("advanced_reports")
    async def report_trend(
        self,
        interaction: discord.Interaction,
        metric: app_commands.Choice[str],
        scope: app_commands.Choice[str],
        weeks: app_commands.Range[int, 2, 26] = 8,
        channel: discord.TextChannel | None = None,
        channel2: discord.TextChannel | None = None,
        channel3: discord.TextChannel | None = None,
    ) -> None:
        private = await self._defer(interaction)
        rs = await self._resolve_scope_or_prompt(
            interaction, scope, channel=channel, channel2=channel2, channel3=channel3
        )
        if rs is None:
            return
        metric_type = resolve_metric(metric.value)
        window = await self._history_window(rs.guild_id)
        rows = await self.bot.db.get_trends(
            rs.guild_id,
            metric_type,
            weeks=weeks,
            channel_ids=rs.channel_ids,
            include_unassigned=False,
            min_week=window[0],
        )
        names = self._enrich_channel_names(interaction, rows, rs)
        text = formatters.trend_summary_text(
            metric_type,
            rows,
            show_channel=rs.show_channel,
            channel_names=names,
        )
        text += await self._hidden_note(rs, window, metric_type=metric_type, recent=weeks)
        png = (
            charts.metric_trend_chart(
                metric_type, rows, watermark=await self._chart_watermark(rs.guild_id)
            )
            if not rs.show_channel
            else None
        )
        file = discord.File(png, filename=f"{metric_type}_trend.png") if png else None
        headline = formatters.trend_headline(metric_type, rows)
        await self._send_text(interaction, text, private=private, file=file, headline=headline)

    @report.command(name="growth", description="Growth rates for a metric")
    @app_commands.describe(
        metric="Metric to analyze",
        weeks="Lookback window in weeks",
        scope=_SCOPE_DESCRIBE,
        channel=_CHANNEL_DESCRIBE,
        channel2="Additional data channel to include",
        channel3="Additional data channel to include",
    )
    @app_commands.choices(metric=METRIC_CHOICES, scope=SCOPE_CHOICES)
    @requires_feature("advanced_reports")
    async def report_growth(
        self,
        interaction: discord.Interaction,
        metric: app_commands.Choice[str],
        scope: app_commands.Choice[str],
        weeks: app_commands.Range[int, 2, 26] = 4,
        channel: discord.TextChannel | None = None,
        channel2: discord.TextChannel | None = None,
        channel3: discord.TextChannel | None = None,
    ) -> None:
        private = await self._defer(interaction)
        rs = await self._resolve_scope_or_prompt(
            interaction, scope, channel=channel, channel2=channel2, channel3=channel3
        )
        if rs is None:
            return
        metric_type = resolve_metric(metric.value)

        try:
            window = await self._history_window(rs.guild_id)
            rows = await self.bot.db.get_growth_rates(
                rs.guild_id,
                metric_type,
                weeks=weeks,
                channel_ids=rs.channel_ids,
                include_unassigned=False,
                min_week=window[0],
            )
            names = self._enrich_channel_names(interaction, rows, rs)
            text = formatters.growth_report_text(
                metric_type,
                weeks,
                rows,
                show_channel=rs.show_channel,
                channel_names=names,
            )
            text += await self._hidden_note(
                rs, window, metric_type=metric_type, recent=weeks
            )

            attachments: list[discord.File] = []
            if rows:
                full_csv = formatters.growth_report_full_csv(
                    metric_type,
                    weeks,
                    rows,
                    show_channel=rs.show_channel,
                    channel_names=names,
                )
                attachments.append(
                    discord.File(
                        io.BytesIO(full_csv.encode("utf-8")),
                        filename=f"{metric_type}_growth_full.csv",
                    )
                )

            png = None
            if not rs.show_channel:
                png = await asyncio.to_thread(
                    charts.growth_bar_chart,
                    metric_type,
                    rows,
                    watermark=await self._chart_watermark(rs.guild_id),
                )
            chart = (
                discord.File(png, filename=f"{metric_type}_growth.png")
                if png
                else None
            )
            await self._send_text(
                interaction,
                text,
                private=private,
                file=chart,
                files=attachments,
                headline=formatters.growth_headline(metric_type, weeks, rows),
            )
        except AttributeError as exc:
            log.exception("Growth report missing helper — reload formatters")
            await interaction.followup.send(
                "Growth report helpers are out of date. Run "
                "`/admin reload reports` (or restart the bot) and try again.\n"
                f"Details: `{exc}`",
                ephemeral=True,
            )
        except Exception as exc:
            log.exception("Growth report failed")
            await interaction.followup.send(f"Growth report failed: `{exc}`", ephemeral=True)

    @report.command(name="leaderboard", description="Leaderboard for any metric")
    @app_commands.describe(
        metric="Metric to rank",
        week="Week start YYYY-MM-DD / current / last",
        limit="Optional max players (default: all for the week)",
        scope=_SCOPE_DESCRIBE,
        channel=_CHANNEL_DESCRIBE,
        channel2="Additional data channel to include",
        channel3="Additional data channel to include",
    )
    @app_commands.choices(metric=METRIC_CHOICES, scope=SCOPE_CHOICES)
    async def report_leaderboard(
        self,
        interaction: discord.Interaction,
        metric: app_commands.Choice[str],
        scope: app_commands.Choice[str],
        week: str | None = None,
        limit: app_commands.Range[int, 5, 500] | None = None,
        channel: discord.TextChannel | None = None,
        channel2: discord.TextChannel | None = None,
        channel3: discord.TextChannel | None = None,
    ) -> None:
        metric_type = resolve_metric(metric.value)
        await self._metric_leaderboard(
            interaction,
            metric_type,
            scope,
            week=week,
            limit=limit,
            channel=channel,
            channel2=channel2,
            channel3=channel3,
        )

    async def _metric_leaderboard(
        self,
        interaction: discord.Interaction,
        metric_type: str,
        scope: app_commands.Choice[str],
        week: str | None = None,
        limit: int | None = None,
        channel: discord.TextChannel | None = None,
        channel2: discord.TextChannel | None = None,
        channel3: discord.TextChannel | None = None,
    ) -> None:
        private = await self._defer(interaction)
        rs = await self._resolve_scope_or_prompt(
            interaction, scope, channel=channel, channel2=channel2, channel3=channel3
        )
        if rs is None:
            return
        week_start = parse_week_start(week) if week else None
        window = await self._history_window(rs.guild_id)
        rows = await self.bot.db.get_leaderboard(
            rs.guild_id,
            metric_type,
            week_start=week_start,
            limit=limit,
            channel_ids=rs.channel_ids,
            include_unassigned=False,
            min_week=window[0],
        )
        names = self._enrich_channel_names(interaction, rows, rs)
        resolved_week = rows[0]["WeekStart"] if rows else (week_start or "n/a")
        text = formatters.leaderboard_text(
            metric_type,
            str(resolved_week),
            rows,
            show_channel=rs.show_channel,
            channel_names=names,
        )
        chart_cap = 40
        png = None
        if not rs.show_channel:
            png = charts.leaderboard_bar_chart(
                metric_type,
                str(resolved_week),
                rows,
                top_n=chart_cap,
                watermark=await self._chart_watermark(rs.guild_id),
            )
            if png and len(rows) > chart_cap:
                text += f"\n\n(Chart shows top {chart_cap} of {len(rows)} players.)"
        # No week given: the latest week with data, which may itself be hidden.
        text += await self._hidden_note(
            rs,
            window,
            metric_type=metric_type,
            **({"week_start": week_start} if week_start else {"recent": 1}),
        )
        file = (
            discord.File(png, filename=f"{metric_type}_leaderboard.png") if png else None
        )
        headline = formatters.leaderboard_headline(metric_type, str(resolved_week), rows)
        await self._send_text(interaction, text, private=private, file=file, headline=headline)

    # ---- roadmap

    def _detailed_refusal(self, interaction: discord.Interaction) -> str | None:
        """Why this person can't see detailed stats here, as /detailed decides it."""
        detailed = self.bot.get_cog("Detailed")
        if detailed is None:
            return ROADMAP_NEEDS_DETAILED
        return detailed.refusal(interaction.guild_id, interaction.user.id)

    @report.command(name="roadmap", description="One player's growth plan (Command plan)")
    @app_commands.describe(
        player="Player name",
        faction="Their main squad's faction, to name the season hero to save for",
        spend="Tailors the advice. Only you see this part; it isn't stored or shared",
    )
    @app_commands.choices(faction=FACTION_CHOICES, spend=SPEND_CHOICES)
    @requires_feature("roadmaps")
    async def report_roadmap(
        self,
        interaction: discord.Interaction,
        player: str,
        faction: app_commands.Choice[str] | None = None,
        spend: app_commands.Choice[str] | None = None,
    ) -> None:
        refusal = self._detailed_refusal(interaction)
        if refusal is not None:
            await interaction.response.send_message(refusal, ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        guild_id = guild_id_from_interaction(interaction)
        try:
            roadmap = await self.build_roadmap(
                guild_id,
                player,
                faction=faction.value if faction else None,
                spend=spend.value if spend else None,
            )
        except LookupError as exc:
            await interaction.followup.send(
                str(exc), ephemeral=True, allowed_mentions=discord.AllowedMentions.none()
            )
            return
        await interaction.followup.send(
            embed=roadmap.card,
            files=roadmap.files(),
            view=RoadmapView(roadmap, leader=interaction.permissions.manage_guild),
            ephemeral=True,
        )

    async def build_roadmap(
        self, guild_id: str, name: str, *, faction: str | None = None, spend: str | None = None
    ) -> Roadmap:
        """Raises LookupError, with a message for the user, if there's no such player."""
        db = self.bot.db
        alliances = await db.detailed_alliances(guild_id)
        week = latest_week(alliances)
        if week is None:
            raise LookupError("No detailed stats yet. Import an alliance with `/detailed import` first.")
        # The latest capture of each player's alliance may be an earlier week.
        row, rows = await find_player(db, guild_id, name, alliances)
        weekly = await weekly_metrics(db, guild_id, row, rows)
        partial = partial_captures(rows, alliances)
        settings = await db.guild_settings(guild_id)
        today = game_today()
        season = await states.guild_season(db, settings, today)
        analysis = rules.analyse(row, rows, weekly, partial=partial)
        advice = playbook.advice_for(analysis.conditions, season, faction=faction, spend=spend)
        lead = next((a for a in advice if a.season and not a.private), None)
        if season is not None and lead is not None:
            # First in the default order: season advice overrides gap advice.
            finding = rules.Finding("season", f"{season.describe()}.", lead.text)
            analysis = replace(analysis, findings=(finding, *analysis.findings))
        summary = await self._roadmap_summary(guild_id, analysis, advice, season)
        png = await asyncio.to_thread(
            roadmap_report.chart, analysis, await self._chart_watermark(guild_id)
        )
        options = {"today": today, "partial": (row["week"], row["tag"]) in partial}
        return Roadmap(
            analysis,
            roadmap_report.card(analysis, advice, summary, season, **options),
            roadmap_report.card(analysis, advice, summary, season, shared=True, **options),
            png.getvalue() if png else None,
        )

    async def _roadmap_summary(
        self,
        guild_id: str,
        analysis: rules.Analysis,
        advice: list[playbook.Advice],
        season: playbook.Season | None,
    ) -> writer.Summary:
        """The model's summary if it's on, answers in time and passes the checks."""
        standard = writer.standard_summary(analysis, advice)
        s = self.bot.settings
        if not s.roadmap_llm_enabled or not s.roadmap_llm_model:
            return standard
        described = season.describe() if season else None
        key = writer.build_prompt(analysis.player_findings(), advice, described)
        if key in self._summaries:
            return self._summaries[key]
        ingest = self.bot.get_cog("Ingest")
        tiers = getattr(self.bot, "tiers", None)
        summary = None
        try:
            async with asyncio.timeout(ROADMAP_SUMMARY_SECONDS):
                # Takes its turn with screenshot uploads: they share one model server.
                priority = await tiers.queue_priority(guild_id) if tiers else 0
                queue = ingest.ocr_queue if ingest else FairQueue()
                async with queue.slot(guild_id, priority=priority):
                    summary = await writer.write_summary(
                        analysis, advice, described,
                        base_url=s.ocr_vision_base_url,
                        model=s.roadmap_llm_model,
                        api_key=s.ocr_vision_api_key,
                        timeout=ROADMAP_SUMMARY_SECONDS,
                    )
        except TimeoutError:
            log.warning("Roadmap summary took over %.0fs; used the standard one", ROADMAP_SUMMARY_SECONDS)
        if summary is None:
            return standard
        self._summaries[key] = summary
        while len(self._summaries) > MAX_CACHED_SUMMARIES:
            self._summaries.popitem(last=False)
        return summary

    @report_roadmap.autocomplete("player")
    async def _roadmap_player_choices(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        tiers = getattr(self.bot, "tiers", None)
        guild_id = str(interaction.guild_id)
        if self._detailed_refusal(interaction) is not None:
            return []
        if tiers is not None and not (await tiers.check_feature(guild_id, "roadmaps"))[0]:
            return []
        alliances = await self.bot.db.detailed_alliances(guild_id)
        return [
            app_commands.Choice(name=label[:100], value=label[:100])
            for label in await player_labels(self.bot.db, guild_id, alliances, current)
        ]


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Reports(bot))
