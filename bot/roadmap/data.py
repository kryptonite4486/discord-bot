"""Reads a roadmap's data: the player's captured week and their weekly metrics.

The two come from different screenshots with separate name matching, so the
same player can be spelled differently in each. They are joined on match_key.
Two members whose names only look alike (KryOGeN, Kry0GEN) share a key, so
they are left out of comparisons, and a player found under nobody's name, or
two people's, goes without weekly stats: never guess.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Sequence
from datetime import date, timedelta
from typing import Any

from bot.roadmap.rules import Row, Weekly
from bot.utils.names import match_key

METRICS = ("ArenaPower", "HQLevel", "VersusPoints", "TechContribution", "Kills")
HISTORY_WEEKS = 8
# Weekly stats this much older than the capture say nothing about it.
MAX_AGE_WEEKS = 2
# A week with fewer players than this (single screenshots, say) is used only
# for someone with no fuller week: there would be nobody to compare with.
MIN_WEEK_PLAYERS = 20


def latest_week(alliances: Sequence[Row]) -> str | None:
    return max((a["week"] for a in alliances), default=None)


def label(row: Row) -> str:
    return f"{row['player']} [{row['tag']}]"


async def _latest_players(db: Any, guild_id: str, alliances: Sequence[Row]) -> list[Row]:
    """Each player's row in the latest week with enough players, or else in
    the latest week they were captured."""
    newest = latest_week(alliances)
    if newest is None:
        return []
    since = (date.fromisoformat(newest) - timedelta(weeks=HISTORY_WEEKS)).isoformat()
    rows = await db.detailed_players(guild_id, since=since)  # oldest week first
    size = Counter(r["week"] for r in rows)
    rows.sort(key=lambda r: size[r["week"]] >= MIN_WEEK_PLAYERS)  # stable: full weeks last
    return list({(r["player"], r["tag"]): r for r in rows}.values())


async def player_labels(
    db: Any, guild_id: str, alliances: Sequence[Row], current: str
) -> list[str]:
    """Up to 25 "Name [TAG]" suggestions for what's typed so far."""
    wanted = current.strip().casefold()
    found = [label(r) for r in await _latest_players(db, guild_id, alliances)]
    found = [n for n in found if wanted in n.casefold()]
    return sorted(found, key=lambda n: (not n.casefold().startswith(wanted), n.casefold()))[:25]


async def find_player(
    db: Any, guild_id: str, text: str, alliances: Sequence[Row]
) -> tuple[Row, list[Row]]:
    """(the player's row, every row of that week); LookupError if not one player."""
    players = await _latest_players(db, guild_id, alliances)
    wanted = text.strip()
    tests = (
        lambda r: label(r)[:100] == wanted,
        lambda r: r["player"] == wanted,
        lambda r: wanted.casefold() in (r["player"].casefold(), label(r).casefold()),
        lambda r: bool(match_key(wanted)) and match_key(r["player"]) == match_key(wanted),
    )
    for test in tests:
        found = [r for r in players if test(r)]
        if len(found) > 1:
            # Someone who changed alliance has a row in each: the newest counts.
            newest = max(r["week"] for r in found)
            found = [r for r in found if r["week"] == newest]
        if len(found) == 1:
            week = found[0]["week"]
            rows = await db.detailed_players(guild_id, since=week, until=week)
            row = next(r for r in rows if (r["player"], r["tag"]) == (found[0]["player"], found[0]["tag"]))
            return row, rows
        if found:
            names = ", ".join(f"`{label(r)}`" for r in found[:10])
            raise LookupError(f"More than one player matches: {names}. Pick one from the list.")
    raise LookupError(
        f"No detailed stats for `{wanted[:80].replace('`', '')}`. Pick a name from the list; the "
        "player's alliance has to be imported with `/detailed import` first."
    )


async def weekly_metrics(db: Any, guild_id: str, row: Row, rows: Sequence[Row]) -> dict[str, Weekly]:
    """The player's latest weekly metrics, with their alliance's in the same channel."""
    keys = Counter(match_key(r["player"]) for r in rows if r["tag"] == row["tag"])
    members = {key for key, n in keys.items() if key and n == 1}
    history = await db.get_player_metrics(guild_id, row["player"])
    if not history:
        key = match_key(row["player"])
        same = [n for n in await db.list_players(guild_id) if match_key(n) == key]
        if key not in members:
            return {}
        if len(same) != 1:
            return {}
        history = await db.get_player_metrics(guild_id, same[0])
    week = date.fromisoformat(row["week"])
    since = (week - timedelta(weeks=HISTORY_WEEKS)).isoformat()
    newest_allowed = (week + timedelta(weeks=MAX_AGE_WEEKS)).isoformat()
    oldest_latest = (week - timedelta(weeks=MAX_AGE_WEEKS)).isoformat()
    own = match_key(row["player"])
    first_seen = min(h["WeekStart"] for h in history)

    out: dict[str, Weekly] = {}
    for metric in METRICS:
        mine = [h for h in history if h["MetricType"] == metric and since <= h["WeekStart"] <= newest_allowed]
        if not mine:
            continue
        latest = max(h["WeekStart"] for h in mine)
        if latest < oldest_latest:
            continue
        # A server can keep several alliances, or the same metric, in different
        # channels: use the one holding most of this player's alliance.
        best: tuple[int, dict[str, Any], dict[str, float]] | None = None
        for h in (h for h in mine if h["WeekStart"] == latest):
            week_rows = await db.get_week_metrics(
                guild_id, latest, metric, channel_ids=[h["ChannelId"]]
            )
            read = Counter(match_key(r["PlayerName"]) for r in week_rows)
            peers = {
                key: r["Value"] for r in week_rows
                if (key := match_key(r["PlayerName"])) in members and key != own and read[key] == 1
            }
            if best is None or len(peers) > best[0]:
                best = (len(peers), h, peers)
        assert best is not None
        _, chosen, peers = best
        by_week: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for h in mine:
            by_week[h["WeekStart"]].append(h)
        series = []
        for w, hs in sorted(by_week.items()):
            same_channel = [h for h in hs if h["ChannelId"] == chosen["ChannelId"]]
            series.append((w, (same_channel or hs)[0]["Value"]))
        out[metric] = Weekly(chosen["Value"], latest, peers, tuple(series), first_seen)
    return out
