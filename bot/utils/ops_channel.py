"""Business events for the operator: installs, removals and subscriptions.

They go to OPS_CHANNEL_ID, a private channel in the control server. If it's
unset or can't be posted in, the operators get the message as a DM instead.
Outages and failed backups are separate: those stay DMs (bot/utils/health.py).

Server names are chosen by strangers, so they're escaped and shortened, and
messages never ping anyone or show link previews.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone

import discord

from bot.utils.billing import TS, BillingChange
from bot.utils.tiers import TIERS

log = logging.getLogger(__name__)

NAME_LIMIT = 60
MESSAGE_LIMIT = 2000


def server_label(guild_id: str, name: str | None) -> str:
    """**Name** (`id`), safe to post whatever the server is called."""
    name = " ".join((name or "").split())
    if not name:
        return f"a server whose name isn't known (`{guild_id}`)"
    if len(name) > NAME_LIMIT:
        name = name[: NAME_LIMIT - 1] + "…"
    return f"**{discord.utils.escape_markdown(name, ignore_links=False)}** (`{guild_id}`)"


async def server_name(bot, guild_id: str) -> str | None:
    """The server's name from Discord, or the last one seen if the bot has left."""
    guild = bot.get_guild(int(guild_id)) if guild_id.isdigit() else None
    if guild is not None and guild.name:
        return guild.name
    return await bot.db.known_guild_name(guild_id)


def split_lines(lines: list[str], limit: int = MESSAGE_LIMIT) -> list[str]:
    """Join lines into as few messages as fit Discord's limit."""
    messages: list[str] = []
    for line in lines:
        if messages and len(messages[-1]) + 1 + len(line) <= limit:
            messages[-1] += "\n" + line
        else:
            messages.append(line[:limit])
    return messages


async def _ops_channel(bot):
    """The configured channel, or None if it's unset or not a safe place to post."""
    channel_id = bot.settings.ops_channel_id
    if channel_id is None:
        return None
    channel = bot.get_channel(channel_id)
    if channel is None:
        log.warning("OPS_CHANNEL_ID %s isn't a channel the bot can see", channel_id)
        return None
    # These messages name other customers' servers: a mistyped ID mustn't
    # send them to one of those servers.
    if channel.guild.id != bot.settings.control_guild_id:
        log.warning("OPS_CHANNEL_ID %s isn't in the control server; not posting there", channel_id)
        return None
    return channel


async def post_ops_event(bot, text: str) -> None:
    """Post in the ops channel, else DM the operators. Never raises: a failed
    notification mustn't break the install or purchase it's about."""
    try:
        alerts = bot.health.alerts
        text = alerts.prefix + text
        channel = await _ops_channel(bot)
        if channel is not None:
            try:
                await channel.send(
                    text, allowed_mentions=discord.AllowedMentions.none(), suppress_embeds=True
                )
                return
            except discord.HTTPException:
                log.warning("Couldn't post in the ops channel; sending a DM", exc_info=True)
        if alerts.send is None:
            log.warning("Ops event not delivered to anyone: %s", text)
            return
        await alerts.send(text)
    except Exception:
        log.exception("Couldn't deliver ops event: %s", text)


# --- Subscriptions -------------------------------------------------------------


def _day(when: str) -> str:
    moment = datetime.strptime(when, TS).replace(tzinfo=timezone.utc)
    return f"<t:{int(moment.timestamp())}:D>"


def format_billing_change(change: BillingChange, label: str, now: datetime) -> str | None:
    """The message for a change to a subscription, or None if it isn't news."""
    now_text = now.astimezone(timezone.utc).strftime(TS)
    plan = TIERS[change.tier].name if change.tier in TIERS else change.tier
    what = "test subscription" if change.test else "subscription"
    over = change.ends_at is not None and change.ends_at <= now_text

    if change.outcome == "revoked":
        if over:  # ended long ago; Discord just stopped listing it
            return None
        return (
            f"↩️ {what.capitalize()} refunded or removed: {label}, **{plan}**. "
            "Its access from this subscription stopped now."
        )
    if change.outcome == "added":
        if over:
            return None
        ends = f" It already has an end date: {_day(change.ends_at)}." if change.ends_at else ""
        return f"💰 New {what}: {label} is on **{plan}**.{ends}"
    # Updated. Only the end date and the plan matter; Discord also resends
    # entitlements with nothing but a different start date.
    if change.ends_at != change.previous_ends_at:
        if change.ends_at is None:
            return f"💰 {what.capitalize()} active again: {label}, **{plan}**."
        if change.previous_ends_at is not None and over:
            return None
        verb = "stopped" if over else "stops"
        return (
            f"📉 {what.capitalize()} ended: {label}, **{plan}**. "
            f"Access {verb} {_day(change.ends_at)}, including the grace period."
        )
    if change.tier != change.previous_tier:
        return f"🔁 {what.capitalize()} changed: {label} is now on **{plan}**."
    return None


async def announce_billing_change(bot, change: BillingChange) -> None:
    try:
        label = server_label(change.guild_id, await server_name(bot, change.guild_id))
        text = format_billing_change(change, label, datetime.now(timezone.utc))
    except Exception:
        log.exception("Couldn't describe subscription change %s", change)
        return
    if text is not None:
        await post_ops_event(bot, text)
