"""/setup: per-server options for server admins (Manage Server).

- Trivia channel: trivia runs only there, it's where invitations to other
  servers' cross-server matches are posted, and /add and /ingest are refused
  there (see bot/utils/channel_rules.py).
- Report channel: where the bot posts to the server on its own, such as gift
  notices (see bot/utils/report_channel.py).
- Report visibility: whether /report replies are private to the person who ran
  them (the default, with a button to share) or posted for everyone.
- Default week: the week /add, /ingest and /report week use when none is
  given, either the current week or last week.
- State, season and the season's start date: which season advice /report
  roadmap gives. States start seasons on different days and the game publishes
  no dates, so without a start date the bot estimates it from the state number.
  Dates given here join the shared reference (see bot/roadmap/states.py).

With no options, /setup shows the current settings.
"""

from __future__ import annotations

import logging
from datetime import date

import discord
from discord import app_commands
from discord.ext import commands

from bot.roadmap import playbook, states
from bot.utils.gametime import game_today
from bot.utils.guild import guild_id_from_interaction
from bot.utils.report_channel import missing_permissions, permission_names

log = logging.getLogger(__name__)

HIDE_COMMANDS_TIP = (
    "To also hide commands from the `/` menu in particular channels: "
    "**Server Settings → Integrations → LastZ Assistant**, pick a command, and "
    "add channel overrides. (Discord only lets server admins change that, so "
    "the bot can't do it for you.)"
)

DEFAULT_WEEK_CHOICES = [
    app_commands.Choice(name="Current week", value="current"),
    app_commands.Choice(name="Last week", value="last"),
    app_commands.Choice(name="Bot default", value="default"),
]
REPORT_VISIBILITY_CHOICES = [
    app_commands.Choice(name="Private, with a Share button (default)", value="private"),
    app_commands.Choice(name="Public", value="public"),
]
SEASON_CHOICES = [
    *(app_commands.Choice(name=name, value=key) for key, name in playbook.seasons().items()),
    app_commands.Choice(name="Clear", value="none"),
]
_WEEK_LABELS = {"current": "the current week", "last": "last week"}


def describe_settings(
    settings: dict, bot_default_week: str | None = None, season: playbook.Season | None = None
) -> str:
    """The /setup summary for ``Database.guild_settings`` output. ``season``
    is from states.guild_season."""
    trivia_channel_id = settings.get("trivia_channel_id")
    if trivia_channel_id:
        trivia = (
            f"• Trivia channel: <#{trivia_channel_id}>. Trivia matches run only "
            "there, invitations to other servers' cross-server matches are "
            "posted there, and `/add` and `/ingest` are refused there."
        )
    else:
        trivia = (
            "• Trivia channel: not set, so trivia can run in any channel. "
            "Tip: create a `#trivia` channel and run "
            "`/setup trivia_channel:#trivia` to keep matches out of your data "
            "channels."
        )
    report_channel_id = settings.get("report_channel_id")
    if report_channel_id:
        report = (
            f"• Report channel: <#{report_channel_id}>. The bot posts notices "
            "for this server there, such as gifted plans."
        )
    elif settings.get("notices_off"):
        report = (
            "• Report channel: not set, so the bot never posts on its own. "
            "Set one with `/setup report_channel:#channel` to get notices "
            "such as gifted plans."
        )
    else:
        report = (
            "• Report channel: not set, so the bot posts only a trial's reminder "
            "and a new subscription's thank-you, in the channel it said hello in. "
            "Choose where notices go with `/setup report_channel:#channel`, or turn "
            "them off with `/setup clear_report_channel:True`."
        )
    if settings.get("report_visibility") == "public":
        visibility = (
            "• Report visibility: public. `/report` replies are posted for everyone in the "
            "channel. `/report roadmap` is always private until shared."
        )
    else:
        visibility = (
            "• Report visibility: private. Only the person who runs a `/report` sees it, until "
            "they press **Share in this channel**."
        )
    default_week = settings.get("default_week")
    if default_week:
        week = f"• Default week: {_WEEK_LABELS[default_week]}"
    elif bot_default_week:
        week = f"• Default week: not set, so the bot's default (`{bot_default_week}`)"
    else:
        week = "• Default week: not set, so the current week"
    week += (
        ". `/add`, `/ingest` and `/report week` use it when you don't give "
        "a `week`. Choose last week if your members post stats after the "
        "weekly reset."
    )
    state = settings.get("state")
    season_line = f"• State: {state}\n" if state else "• State: not set\n"
    if season is not None:
        season_line += f"• Season: {season.describe()}. " + (
            "`/report roadmap` gives advice for it." if playbook.has_advice(season)
            else "`/report roadmap` has no advice for it yet."
        )
        if season.origin == "estimated":
            season_line += (
                f" The start ({season.starts.isoformat()}) is estimated from your state's number, "
                f"within about {season.margin} days. If you know the real day, set `season` and "
                "`season_start`."
            )
        elif season.origin == "reported":
            season_line += f" The start ({season.starts.isoformat()}) was reported for your state."
    elif state:
        season_line += (
            "• Season: there's no estimate for your state yet, so `/report roadmap` gives no "
            "season advice. Set `season` and `season_start` (the day it starts)."
        )
    else:
        season_line += (
            "• Season: not set, so `/report roadmap` gives no season advice. Set `state` to your "
            "state's number and the bot estimates it."
        )
    return f"**Server setup**\n{trivia}\n{report}\n{visibility}\n{week}\n{season_line}\n\n{HIDE_COMMANDS_TIP}"


def _apply_season(new: dict, season: str | None, start: str | None) -> str | None:
    """Put the season options into ``new``; returns what's wrong with them, if anything."""
    if season == "none":
        new["season"] = new["season_start"] = None
        return "Pick a season to set `season_start`." if start else None
    if start is not None:
        try:
            new["season_start"] = date.fromisoformat(start.strip()).isoformat()
        except ValueError:
            return "`season_start` must be a date like `2027-01-04`."
    if season is not None:
        if season != new["season"] and start is None:
            if not new.get("state"):
                return (
                    "Give `state` too (your state's number), so the bot can estimate when that "
                    "season starts, or `season_start` (YYYY-MM-DD) if you know the day."
                )
            new["season_start"] = None
        new["season"] = season
    if start is not None and not new["season"]:
        return "Give `season` too, so the bot knows which season starts then."
    return None


class ServerSetup(commands.Cog):
    """`/setup`: server options for admins."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @app_commands.command(
        name="setup",
        description="Server options: channels, report visibility, default week, state, season (Manage Server)",
    )
    @app_commands.describe(
        trivia_channel="The only channel trivia runs in; data can't be added there",
        clear_trivia_channel="Remove the trivia channel, so trivia can run anywhere",
        report_channel="Where the bot posts notices for this server, such as gifted plans",
        clear_report_channel="Remove the report channel, so the bot never posts on its own",
        report_visibility="Who sees /report replies: only the person who ran it, or everyone",
        default_week="Week used by /add, /ingest and /report week when none is given",
        state="Your game state's number, to estimate its season dates; 0 removes it",
        season="Your state's current or next season, if the estimate is wrong",
        season_start="The day that season starts in your state, YYYY-MM-DD, if you know it",
    )
    @app_commands.choices(
        report_visibility=REPORT_VISIBILITY_CHOICES,
        default_week=DEFAULT_WEEK_CHOICES,
        season=SEASON_CHOICES,
    )
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.checks.has_permissions(manage_guild=True)
    async def setup_command(
        self,
        interaction: discord.Interaction,
        trivia_channel: discord.TextChannel | None = None,
        clear_trivia_channel: bool = False,
        report_channel: discord.TextChannel | None = None,
        clear_report_channel: bool = False,
        default_week: app_commands.Choice[str] | None = None,
        state: app_commands.Range[int, 0, states.MAX_STATE] | None = None,
        season: app_commands.Choice[str] | None = None,
        season_start: str | None = None,
        report_visibility: app_commands.Choice[str] | None = None,
    ) -> None:
        guild_id = guild_id_from_interaction(interaction)
        for name, chosen, clear in (
            ("trivia_channel", trivia_channel, clear_trivia_channel),
            ("report_channel", report_channel, clear_report_channel),
        ):
            if chosen is not None and clear:
                await interaction.response.send_message(
                    f"Pick either `{name}` or `clear_{name}`, not both.", ephemeral=True
                )
                return
        for chosen in (trivia_channel, report_channel):
            if chosen is None:
                continue
            missing = missing_permissions(chosen, interaction.guild.me)
            if missing:
                await interaction.response.send_message(
                    f"I can't post in {chosen.mention}. Give me "
                    f"{permission_names(missing)} there first.",
                    ephemeral=True,
                )
                return

        db = self.bot.db
        current = await db.guild_settings(guild_id)
        new = dict(current)
        if trivia_channel is not None:
            new["trivia_channel_id"] = str(trivia_channel.id)
        elif clear_trivia_channel:
            new["trivia_channel_id"] = None
        if report_channel is not None:
            new["report_channel_id"] = str(report_channel.id)
            new["notices_off"] = False
        elif clear_report_channel:
            new["report_channel_id"] = None
            new["notices_off"] = True
        if report_visibility is not None:
            new["report_visibility"] = "public" if report_visibility.value == "public" else None
        if default_week is not None:
            new["default_week"] = None if default_week.value == "default" else default_week.value

        if state is not None:
            new["state"] = str(state) if state else None
        if problem := _apply_season(new, season.value if season else None, season_start):
            await interaction.response.send_message(problem, ephemeral=True)
            return

        setters = {
            "trivia_channel_id": db.set_trivia_channel,
            "report_channel_id": db.set_report_channel,
            "report_visibility": db.set_report_visibility,
            "default_week": db.set_default_week,
            "season": db.set_season,
            "season_start": db.set_season_start,
            "state": db.set_state,
        }
        for key, setter in setters.items():
            if new[key] != current[key]:
                await setter(guild_id, new[key])
                log.info(
                    "/setup by %s in guild %s: %s %s -> %s",
                    interaction.user.id, guild_id, key, current[key] or "none", new[key] or "none",
                )
        if clear_report_channel:
            # Even if none was set: it's also how an admin turns notices off.
            await db.clear_report_channel(guild_id)
        note = await self._share_season_date(guild_id, current, new)
        settings = getattr(self.bot, "settings", None)
        season_now = await states.guild_season(db, new, game_today())
        text = describe_settings(new, getattr(settings, "default_week_start", None), season_now)
        await interaction.response.send_message(f"{note}\n\n{text}" if note else text, ephemeral=True)

    async def _share_season_date(self, guild_id: str, old: dict, new: dict) -> str | None:
        """Put a changed season date in the shared reference; returns how it compares."""
        keys = ("state", "season", "season_start")
        before, after = ([s[k] for k in keys] for s in (old, new))
        if before == after:
            return None
        db = self.bot.db
        if all(before) and before[:2] != after[:2] and before[2] == after[2]:
            # The same date, now for another state or season: it was entered wrong.
            await db.set_state_date(int(before[0]), before[1], guild_id, None)
        if not all(after):
            return None
        state, season, day = int(after[0]), after[1], after[2]
        await db.set_state_date(state, season, guild_id, day)
        reference = states.Reference(await db.state_dates())
        known = reference.known[(season, state)]
        log.info("State %s %s start %s: %s (%s)", state, season, day, states.compared(known), known.status)
        return states.report_note(reference, season, state, date.fromisoformat(day))

    async def cog_app_command_error(
        self, interaction: discord.Interaction, error: app_commands.AppCommandError
    ) -> None:
        if isinstance(error, app_commands.MissingPermissions):
            text = "You need the Manage Server permission for this command."
        else:
            log.exception("/setup error: %s", error)
            text = f"Error: `{error}`"
        if interaction.response.is_done():
            await interaction.followup.send(text, ephemeral=True)
        else:
            await interaction.response.send_message(text, ephemeral=True)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(ServerSetup(bot))
