"""Tells the operator when a server adds or removes the bot.

KnownGuild lists the servers the bot is in, so a restart can tell which
joined or left while it was offline: Discord sends no event for those.
"""

from __future__ import annotations

import asyncio
import logging

import discord
from discord.ext import commands

from bot.utils.ops_channel import post_ops_event, server_label, split_lines
from bot.utils.retention import fmt_time, utc_now
from bot.utils.tiers import status_from_entitlements

log = logging.getLogger(__name__)

# The premium cog handles the same join event and starts the free trial. Wait
# for it, so the message can say whether the server got one.
JOIN_SETTLE_SECONDS = 5.0


class Installs(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        # A reconnect's catch-up and a live event mustn't report the same server.
        self._lock = asyncio.Lock()

    async def _plan(self, guild_id: str) -> str:
        rows = await self.bot.db.active_entitlements(guild_id, fmt_time(utc_now()))
        return status_from_entitlements(rows).describe()

    def _total(self) -> str:
        count = len(self.bot.guilds)
        return f"Now in {count} server{'' if count == 1 else 's'}."

    async def _joined_line(self, guild: discord.Guild, outcome: str) -> str:
        guild_id = str(guild.id)
        what = "🔄 Bot added back" if outcome == "returned" else "🎉 New install"
        members = getattr(guild, "member_count", None)
        size = f", {members:,} member{'' if members == 1 else 's'}" if members else ""
        return (
            f"{what}: {server_label(guild_id, guild.name)}{size}. "
            f"Plan: {await self._plan(guild_id)}."
        )

    async def _left_line(self, guild_id: str, name: str | None) -> str:
        return f"👋 Bot removed: {server_label(guild_id, name)}. Plan: {await self._plan(guild_id)}."

    async def _seed(self, guilds) -> bool:
        """Before anything is recorded (first run), note the servers the bot is
        already in without reporting them. True if this was the first run."""
        if await self.bot.db.known_guilds():
            return False
        now = fmt_time(utc_now())
        for guild in guilds:
            await self.bot.db.record_guild_join(str(guild.id), guild.name or "", now)
        return True

    @commands.Cog.listener()
    async def on_guild_join(self, guild: discord.Guild) -> None:
        await asyncio.sleep(JOIN_SETTLE_SECONDS)
        async with self._lock:
            if self.bot.get_guild(guild.id) is None:
                return  # already removed again
            await self._seed([g for g in self.bot.guilds if g.id != guild.id])
            outcome = await self.bot.db.record_guild_join(
                str(guild.id), guild.name or "", fmt_time(utc_now())
            )
            if outcome == "known":
                return
            log.info("Bot added to guild %s (%s)", guild.id, outcome)
            line = await self._joined_line(guild, outcome)
        await post_ops_event(self.bot, f"{line} {self._total()}")

    @commands.Cog.listener()
    async def on_guild_remove(self, guild: discord.Guild) -> None:
        async with self._lock:
            if not await self.bot.db.record_guild_leave(str(guild.id), fmt_time(utc_now())):
                return
            line = await self._left_line(str(guild.id), guild.name)
        await post_ops_event(self.bot, f"{line} {self._total()}")

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        """Report servers that joined or left while the bot was offline."""
        guilds = list(self.bot.guilds)
        if not guilds:
            # More likely a glitch than every server removing the bot.
            return
        lines: list[str] = []
        async with self._lock:
            if await self._seed(guilds):
                log.info("Recorded %d current server(s); reporting changes from now on", len(guilds))
                return
            now = fmt_time(utc_now())
            for guild in guilds:
                outcome = await self.bot.db.record_guild_join(str(guild.id), guild.name or "", now)
                if outcome != "known":
                    lines.append(await self._joined_line(guild, outcome))
            member = {str(g.id) for g in guilds}
            for guild_id, name in (await self.bot.db.known_guilds()).items():
                if guild_id not in member and await self.bot.db.record_guild_leave(guild_id, now):
                    lines.append(await self._left_line(guild_id, name))
        if lines:
            header = f"While the bot was offline ({self._total()[:-1].lower()}):"
            for message in split_lines([header, *lines], 1900):
                await post_ops_event(self.bot, message)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Installs(bot))
