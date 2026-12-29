"""When states opened and when their seasons start: estimates and a master reference.

The game publishes no dates, but each new state opens once the one before is
full, so opening dates can be read off a line through the known ones. The
lengths of seasons, and of the breaks between them, are taken from the known
states on either side and added to the latest known date in the state itself.
Breaks vary (21 to 49 days so far), so they aren't assumed to be equal.

``states.json`` holds the operator's dates. Dates entered in Discord (StateDate:
one per server with /setup, or the operator's with /ops) are compared with the
estimate and improve it. A date far from the estimate is not used for other
servers until a second server or the operator agrees, so one typing mistake
can't move everyone's season.
"""

from __future__ import annotations

import json
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import date
from functools import lru_cache
from pathlib import Path
from typing import Any

from bot.roadmap import playbook

SEED_FILE = Path(__file__).with_name("states.json")
OPENED = "opened"
# Dates worth collecting besides openings and season starts.
EXTRA_KINDS = {
    "season-1-end": "Season 1 end",
    "everfrost-end": "Season 2 end",
    "season-3-end": "Season 3 end",
}
OPERATOR = ""  # StateDate.GuildId of dates the operator entered
# Events in the order a state goes through them. Each is estimated from the one before.
ORDER = (
    OPENED, "season-1-end", "everfrost", "everfrost-end", "dinosaur-origin", "season-3-end", "moonlit-elegy",
)
MAX_STATE = 9999
# Reports this close are the same date (time zones, "the day before").
AGREE_DAYS = 3
# A lone report further than this from the estimate waits for a second one.
SUSPECT_DAYS = 28
# How far from a known state an estimate may reach. Older states had other
# seasons in another order, so there's no guessing far from the known ones.
MAX_DISTANCE = 150
# Two openings closer than this say too little about the pace beyond them.
MIN_PACE_SPAN = 30
FEW = 3  # below this many known starts, the margin is a cautious default
DEFAULT_MARGIN = 14
MIN_MARGIN = 3


@dataclass(frozen=True)
class Known:
    """What the reports say about one state's date."""

    day: date
    status: str  # confirmed (operator, or servers agree), reported, check
    reports: int
    estimate: Estimate | None = None  # made without this state's own reports

    @property
    def off(self) -> int | None:
        """Days after the estimate (negative: before it)."""
        return (self.day - self.estimate.day).days if self.estimate else None


@dataclass(frozen=True)
class Estimate:
    day: date
    margin: int  # days either way


def _date(ordinal: float) -> date:
    return date.fromordinal(round(ordinal))


@lru_cache(maxsize=1)
def seeds() -> dict[str, dict[int, date]]:
    data = json.loads(SEED_FILE.read_text(encoding="utf-8"))
    return {
        kind: {p["state"]: date.fromisoformat(p["day"]) for p in points}
        for kind, points in data.items() if kind != "note"
    }


def _gap_line(gaps: Mapping[int, float], state: int) -> tuple[float, float]:
    """(days between two events, how far the states it's based on differ).

    Between two known states it's on the line through them; beyond them it's
    the nearest one's."""
    below = max((s for s in gaps if s < state), default=None)
    above = min((s for s in gaps if s > state), default=None)
    if state in gaps:
        gap, used = gaps[state], [state]
    elif below is not None and above is not None:
        gap = gaps[below] + (gaps[above] - gaps[below]) * (state - below) / (above - below)
        used = [below, above]
    else:
        used = sorted(gaps, key=lambda s: abs(s - state))[:2]
        gap = gaps[used[0]]
    return gap, max(abs(gaps[s] - gap) for s in used)


def _open_line(points: Mapping[int, date], state: int) -> float | None:
    """The opening day (ordinal) on the line through the known openings."""
    if state in points:
        return points[state].toordinal()
    if not points or min(abs(state - s) for s in points) > MAX_DISTANCE:
        return None
    below = max((s for s in points if s < state), default=None)
    above = min((s for s in points if s > state), default=None)
    if below is None or above is None:
        near = above if below is None else below
        far = [s for s in points if abs(s - near) >= MIN_PACE_SPAN]
        if not far:
            return None
        below, above = near, min(far, key=lambda s: abs(s - near))
    low, high = points[below].toordinal(), points[above].toordinal()
    return low + (high - low) * (state - below) / (above - below)


class Reference:
    """Every reported date, with the operator's own (states.json) among them."""

    def __init__(self, rows: Iterable[Mapping[str, Any]] = ()) -> None:
        self._reports: dict[tuple[str, int], dict[str, date]] = defaultdict(dict)
        for r in rows:
            self._reports[(r["Kind"], int(r["State"]))][r["GuildId"]] = date.fromisoformat(r["Day"])
        for kind, days in seeds().items():
            for state, day in days.items():
                self._reports[(kind, state)].setdefault(OPERATOR, day)
        # Trusted dates first, so that a doubtful one is judged against them.
        self._used: dict[str, dict[int, date]] = {}
        self._guesses: dict[tuple[str, int], tuple[float, float, int] | None] = {}
        self.known: dict[tuple[str, int], Known] = {}
        for key, reports in self._reports.items():
            if known := self._agreed(reports):
                self._accept(key, known)
        # In order, because each estimate is built on the event before.
        lone = [k for k in self._reports if k not in self.known]
        for kind in dict.fromkeys([*ORDER, *sorted(k for k, _ in lone)]):
            batch = {}
            for key in sorted(k for k in lone if k[0] == kind):
                days = sorted(self._reports[key].values())
                day = days[len(days) // 2]
                estimate = self.estimate(*key, own=False)
                close = estimate is None or abs((day - estimate.day).days) <= SUSPECT_DAYS
                agree = max(days) - min(days) if len(days) > 1 else None
                ok = close and (agree is None or agree.days <= SUSPECT_DAYS)
                batch[key] = Known(day, "reported" if ok else "check", len(days))
            for key, known in batch.items():  # together, so their order doesn't matter
                self._accept(key, known)
        for key, known in self.known.items():
            self.known[key] = replace(known, estimate=self.estimate(*key, own=False))

    def _accept(self, key: tuple[str, int], known: Known) -> None:
        self.known[key] = known
        if known.status != "check":
            self._used.setdefault(key[0], {})[key[1]] = known.day
            self._guesses.clear()

    @staticmethod
    def _agreed(reports: Mapping[str, date]) -> Known | None:
        """The operator's date, else the one most servers (at least two) agree on."""
        if OPERATOR in reports:
            return Known(reports[OPERATOR], "confirmed", len(reports))
        groups = [
            sorted(d for d in reports.values() if abs((d - day).days) <= AGREE_DAYS)
            for day in reports.values()
        ]
        best = max(groups, key=len, default=[])
        if len(best) < 2 or 2 * len(best) <= len(reports):
            return None
        return Known(best[len(best) // 2], "confirmed", len(reports))

    def _points(self, kind: str, without: int | None = None) -> dict[int, date]:
        """The dates in use, optionally leaving one state out."""
        points = dict(self._used.get(kind, {}))
        if without is not None:
            points.pop(without, None)
        return points

    def _guess(self, kind: str, state: int, without: int | None = None) -> tuple[float, float, int] | None:
        """(day, how far the known states differ, distance to the nearest one).

        A known date is itself. Any other is the event before it in this state
        plus the time between the two in the nearest known states."""
        points = self._points(kind, without)
        if state in points:
            return points[state].toordinal(), 0, 0
        if kind == OPENED:
            day = _open_line(points, state)
            return None if day is None else (day, 0, min(abs(state - s) for s in points))
        if without is None and (kind, state) in self._guesses:
            return self._guesses[(kind, state)]
        before = ORDER[ORDER.index(kind) - 1] if kind in ORDER else OPENED
        found = None
        base = self._guess(before, state)
        gaps = {
            s: day.toordinal() - at[0]
            for s, day in points.items()
            if abs(state - s) <= MAX_DISTANCE and (at := self._guess(before, s)) is not None
        }
        if base is not None and gaps:
            gap, spread = _gap_line(gaps, state)
            found = base[0] + gap, base[1] + spread, max(base[2], min(abs(state - s) for s in gaps))
        if without is None:
            self._guesses[(kind, state)] = found
        return found

    def estimate(self, kind: str, state: int, *, own: bool = True) -> Estimate | None:
        """``own=False`` ignores what was reported for this very state."""
        without = None if own else state
        found = self._guess(kind, state, without)
        if found is None:
            return None
        day, spread, distance = found
        few = kind != OPENED and len(self._points(kind, without)) < FEW
        floor = DEFAULT_MARGIN if few else MIN_MARGIN
        if kind == OPENED:
            return Estimate(_date(day), max(floor, round(distance / 10)))
        return Estimate(_date(day), max(floor, round(spread)) + distance // 10)

    def date_for(self, kind: str, state: int) -> tuple[date, int | None] | None:
        """(the best date, its margin or None if someone reported it)."""
        known = self.known.get((kind, state))
        if known is not None and known.status != "check":
            return known.day, None
        found = self.estimate(kind, state)
        return (found.day, found.margin) if found else None

    def season(self, state: int, today: date, key: str | None = None) -> playbook.Season | None:
        """The state's season today: the latest that has begun (or is about to),
        else the next one. ``key`` asks for one season."""
        found = []
        for name in [key] if key else playbook.seasons():
            if best := self.date_for(name, state):
                season = playbook.season_on(name, best[0].isoformat(), today)
                if season is not None:
                    origin = "reported" if best[1] is None else "estimated"
                    found.append(replace(season, origin=origin, margin=best[1]))
        begun = [s for s in found if (s.starts - today).days <= playbook.PRE_SEASON_DAYS]
        if begun:
            return max(begun, key=lambda s: s.starts)
        return min(found, key=lambda s: s.starts, default=None)


async def guild_season(db: Any, settings: Mapping[str, Any], today: date) -> playbook.Season | None:
    """The server's own date if it set one, else the best date for its state."""
    own = playbook.season_on(settings.get("season"), settings.get("season_start"), today)
    if own is not None or not settings.get("state"):
        return own
    reference = Reference(await db.state_dates())
    return reference.season(int(settings["state"]), today, settings.get("season"))


def kinds() -> dict[str, str]:
    """{kind: label} of every date the reference collects."""
    return {
        OPENED: "State opening (Season 1 start)",
        **{key: f"{name} start" for key, name in playbook.seasons().items()},
        **EXTRA_KINDS,
    }


def _plural(days: int) -> str:
    return f"{days} day{'' if days == 1 else 's'}"


def compared(known: Known) -> str:
    if known.off is None:
        return "nothing to compare with yet"
    if known.off == 0:
        return "exactly as estimated"
    return f"{_plural(abs(known.off))} {'later' if known.off > 0 else 'earlier'} than estimated"


def report_note(reference: Reference, kind: str, state: int, day: date) -> str:
    """What /setup says about a date a server just entered."""
    known = reference.known[(kind, state)]
    if known.status == "confirmed" and abs((known.day - day).days) <= AGREE_DAYS:
        return f"That matches the date recorded for state {state} ({known.day.isoformat()}). Thanks."
    own = replace(known, day=day)
    text = f"For state {state}, that's {compared(own)}"
    if own.estimate is not None and own.off:
        text += f" (around {own.estimate.day.isoformat()})"
    if known.status == "check":
        return text + (
            ". Please check the date. Your server uses it, but it won't help estimate other "
            "states until someone else confirms it."
        )
    if known.day != day and abs((known.day - day).days) > AGREE_DAYS:
        return text + f". Others gave {known.day.isoformat()} for this state, so please check it."
    return text + ". Thanks, it helps estimate other states' dates."


def table(reference: Reference, today: date) -> str:
    """The master reference, for /ops states."""
    lines = []
    for kind, name in kinds().items():
        rows = [(s, k) for (what, s), k in sorted(reference.known.items()) if what == kind]
        if not rows:
            continue
        lines.append(f"**{name}**")
        for s, k in rows:
            mark = " ⚠️ not used until confirmed" if k.status == "check" else ""
            lines.append(f"• {s}: {k.day.isoformat()}, {k.status} ({k.reports} report"
                         f"{'' if k.reports == 1 else 's'}), {compared(k)}{mark}")
    return "\n".join(lines)


def state_text(reference: Reference, state: int, today: date) -> str:
    """One state's dates, for /ops states."""
    lines = [f"**State {state}**"]
    opened = reference.date_for(OPENED, state)
    if opened:
        about = "" if opened[1] is None else f" (estimated, within about {_plural(opened[1])})"
        lines.append(f"• Opened {opened[0].isoformat()}{about}: {_plural((today - opened[0]).days)} ago"
                     if opened[0] <= today else f"• Opens {opened[0].isoformat()}{about}")
    for key, name in kinds().items():
        if key != OPENED and (best := reference.date_for(key, state)):
            about = "reported" if best[1] is None else f"estimated, within about {_plural(best[1])}"
            lines.append(f"• {name}: {best[0].isoformat()} ({about})")
    if len(lines) == 1:
        lines.append(f"Too far from the known states to estimate (over {MAX_DISTANCE} away).")
    return "\n".join(lines)
