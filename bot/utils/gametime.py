"""The game's clock ("Apocalypse time").

Last Z's day and week roll over at 02:00 UTC all year: 9 PM Eastern in
winter, 10 PM in summer. That is a fixed UTC-2, with no daylight saving.
Anything that decides which game day or week "now" is in goes through here;
stored timestamps stay in UTC.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

GAME_TZ = timezone(timedelta(hours=-2), "Apocalypse")


def game_today(now: datetime | None = None) -> date:
    """The game's calendar date at ``now`` (an aware datetime; default: now)."""
    return (now or datetime.now(timezone.utc)).astimezone(GAME_TZ).date()
