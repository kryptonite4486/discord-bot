"""The calculated part of a roadmap: position, gaps, targets and findings.

No Discord or database code, so it can be tested alone. It works on the rows
of Database.detailed_players for one week, plus one player's weekly metrics.

Growth means permanent power: Structure + Tech + Hero + Mod Vehicle. Troops
are lost in events and rebuilt quickly, so they are left out everywhere. Tech
donations, Versus and kills say how active a player is, never how to grow, so
they only appear in findings for leaders.

"Captured players" are the alliances that were imported, not the whole state.
"""

from __future__ import annotations

import math
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass, field
from statistics import median
from typing import Any

from bot.utils.names import match_key
from bot.utils.parsing import format_value

Row = dict[str, Any]

PARTS = {
    "structure": "Structure",
    "tech": "Tech",
    "hero": "Hero",
    "mod_vehicle": "Mod Vehicle",
}
SIMILAR_EACH_SIDE = 10
MIN_SIMILAR = 5
# A part this far below (above) similar accounts is behind (a strength).
GAP = 0.05
# Arena is compared with alliance members whose hero power is this close.
HERO_BAND = 0.12
MIN_ARENA_PEERS = 5
ARENA_LOW, ARENA_HIGH = 0.80, 1.20
# How many accounts above set the stage 2 target, and the same again stage 3's.
STAGE_REACH = 20
MIN_STAGE_STEP = 0.03
# Near the top the next accounts can be 40% ahead: too far for one stage.
MAX_STAGE_STEP = 0.12
STEP = 100_000  # targets are shown to 0.1M
ACTIVITY_DROP = 0.80


def permanent(row: Row) -> int:
    return sum(row[p] for p in PARTS)


def fmt(value: float) -> str:
    return format_value("Power", value)


def rank_of(value: float, others: Iterable[float]) -> int:
    return 1 + sum(o > value for o in others)


@dataclass(frozen=True)
class Weekly:
    """One weekly metric: the player's latest value and the alliance's."""

    value: float
    week: str
    peers: dict[str, float] = field(default_factory=dict)  # alliance members by match key
    history: tuple[tuple[str, float], ...] = ()  # (week, value), oldest first; recent weeks
    first_seen: str | None = None  # the player's first week in any weekly metric


@dataclass(frozen=True)
class Part:
    key: str
    value: int
    similar: float | None
    rank: int  # in the alliance

    @property
    def label(self) -> str:
        return PARTS[self.key]

    @property
    def gap(self) -> float | None:
        """e.g. -0.09: 9% below similar accounts."""
        return self.value / self.similar - 1 if self.similar else None

    @property
    def status(self) -> str:
        if self.gap is None:
            return "unknown"
        if self.gap <= -GAP:
            return "behind"
        return "strength" if self.gap >= GAP else "on par"


@dataclass(frozen=True)
class Stage:
    parts: dict[str, int]
    rank: int  # in the alliance, if everyone else stood still

    @property
    def total(self) -> int:
        return sum(self.parts.values())


@dataclass(frozen=True)
class Finding:
    """One calculated fact with a fixed meaning. Listed in the default order."""

    id: str
    text: str
    meaning: str
    leader: bool = False


@dataclass(frozen=True)
class Analysis:
    player: str
    tag: str
    week: str
    total: int
    alliance_rank: int
    alliance_size: int
    overall_rank: int
    overall_size: int
    parts: tuple[Part, ...]
    biggest_gap: str | None
    stages: tuple[Stage, ...]
    arena: Weekly | None
    arena_median: float | None
    arena_target: float | None
    hq: int | None
    findings: tuple[Finding, ...]
    conditions: frozenset[str]

    def player_findings(self) -> list[Finding]:
        return [f for f in self.findings if not f.leader]

    def leader_findings(self) -> list[Finding]:
        return [f for f in self.findings if f.leader]


def similar_accounts(ranked: Sequence[Row], index: int) -> list[Row]:
    """The accounts just above and below; more from one side near an end."""
    want = 2 * SIMILAR_EACH_SIDE
    start = max(0, min(index - SIMILAR_EACH_SIDE, len(ranked) - want - 1))
    return [r for i, r in enumerate(ranked[start : start + want + 1], start) if i != index]


def _round_up(value: float) -> int:
    return math.ceil(value / STEP) * STEP


def stages(player: Row, similar: Sequence[Row], above: Sequence[Row], biggest: str | None,
           alliance: Sequence[Row]) -> tuple[Stage, ...]:
    """Three targets: close the biggest gap, balance the account, grow evenly.

    ``above`` holds the accounts ahead of the player, nearest first. A target
    never asks for less than the stage before. It always asks for a little
    more, so the best accounts get one too, and never for too big a jump.
    """
    out = []
    current = {p: player[p] for p in PARTS}
    others = [permanent(r) for r in alliance if r is not player]
    for n in range(3):
        goal = dict(current)
        if n == 0:
            if biggest is not None:
                goal[biggest] = max(goal[biggest], _round_up(median(r[biggest] for r in similar)))
        else:
            group = above[(n - 1) * STAGE_REACH : n * STAGE_REACH]
            if len(group) >= MIN_SIMILAR:
                for p in PARTS:
                    goal[p] = max(goal[p], _round_up(median(r[p] for r in group)))
        before = sum(current.values())
        if sum(goal.values()) < before * (1 + MIN_STAGE_STEP):
            goal = {p: max(goal[p], _round_up(current[p] * (1 + MIN_STAGE_STEP))) for p in PARTS}
        elif sum(goal.values()) > before * (1 + MAX_STAGE_STEP):
            share = before * MAX_STAGE_STEP / (sum(goal.values()) - before)
            goal = {p: current[p] + int((goal[p] - current[p]) * share) for p in PARTS}
        out.append(Stage(goal, rank_of(sum(goal.values()), others)))
        current = goal
    return tuple(out)


def _usual(weekly: Weekly | None) -> float | None:
    """The average of up to three weeks before the latest one."""
    earlier = [v for w, v in weekly.history if w < weekly.week][-3:] if weekly else []
    return sum(earlier) / len(earlier) if len(earlier) >= 2 else None


def activity_findings(weekly: dict[str, Weekly]) -> list[Finding]:
    """For leaders only: how active the player has been."""
    out = []
    down: dict[str, bool] = {}
    for metric, name in (("VersusPoints", "Versus points"), ("TechContribution", "Tech donations")):
        w = weekly.get(metric)
        if w is None:
            continue
        text = f"{name}: {fmt(w.value)} (week {w.week})"
        if len(w.peers) >= MIN_SIMILAR:
            text += (f"; alliance median {fmt(median(w.peers.values()))}, "
                     f"rank #{rank_of(w.value, w.peers.values())} of {len(w.peers) + 1}")
        usual = _usual(w)
        meaning = "Too little history to compare."
        if usual:
            text += f"; average of the weeks before: {fmt(usual)}"
            down[metric] = w.value < usual * ACTIVITY_DROP
            meaning = "Down on recent weeks." if down[metric] else "In line with recent weeks, or up."
        out.append(Finding(metric.lower(), text + ".", meaning, leader=True))
    if len(down) == 2 and down["VersusPoints"]:
        drifting = down["TechContribution"]
        out.append(Finding(
            "activity_pattern",
            "Versus and donations are both down." if drifting
            else "Versus is down while donations are steady.",
            "They may be drifting away; worth a friendly message." if drifting
            else "They may be saving for an event.",
            leader=True,
        ))
    kills = weekly.get("Kills")
    if kills and len(kills.peers) >= MIN_SIMILAR:
        rank = rank_of(kills.value, kills.peers.values())
        size = len(kills.peers) + 1
        if rank > size * 0.9:
            out.append(Finding(
                "kills_low", f"Kills: {fmt(kills.value)}, rank #{rank} of {size}.",
                "May simply be a cautious playstyle.", leader=True,
            ))
    starts = [w.first_seen for w in weekly.values() if w.first_seen]
    if starts:
        out.append(Finding(
            "history_start", f"Weekly history under this name starts {min(starts)}.",
            "If they joined earlier, check for an old name.", leader=True,
        ))
    return out


def analyse(
    player: Row,
    rows: Sequence[Row],
    weekly: dict[str, Weekly] | None = None,
    *,
    partial: Collection[tuple[str, str]] = (),
) -> Analysis:
    """Everything calculated for ``player``, one of ``rows`` (all one week).

    ``partial`` are the captures missing too many members: their players are
    left out of comparisons, except in the player's own alliance.
    """
    weekly = weekly or {}
    alliance = sorted((r for r in rows if r["tag"] == player["tag"]), key=permanent, reverse=True)
    ranked = sorted(
        (r for r in rows if (r["week"], r["tag"]) not in partial or r["tag"] == player["tag"]),
        key=permanent, reverse=True,
    )
    index = next(i for i, r in enumerate(ranked) if r is player)
    similar = similar_accounts(ranked, index)
    enough = len(similar) >= MIN_SIMILAR
    total = permanent(player)

    parts = tuple(
        Part(p, player[p], median(r[p] for r in similar) if enough else None,
             rank_of(player[p], (r[p] for r in alliance)))
        for p in PARTS
    )
    # The biggest gap is the one worth most power, not the largest percentage:
    # Mod Vehicle is small, so 10% of it matters less than 10% of heroes.
    behind = sorted((p for p in parts if p.status == "behind"), key=lambda p: p.value - p.similar)
    biggest = behind[0].key if behind else None

    ally = next(i for i, r in enumerate(alliance) if r is player)
    above = alliance[:ally][::-1]
    if len(above) < MIN_SIMILAR:
        above = ranked[:index][::-1]  # near the top of the alliance: look at everyone
    plan = stages(player, similar, above, biggest, alliance) if enough else ()

    found: list[Finding] = []
    conditions = {f"{p.key}_gap" for p in behind}

    def compare(p: Part) -> str:
        return (f"{p.label} power is {fmt(p.value)}; the {len(similar)} closest accounts have a "
                f"median of {fmt(p.similar)} ({p.gap:+.0%}). "
                f"Rank #{p.rank} of {len(alliance)} in the alliance.")

    for p in behind[:1]:
        found.append(Finding(f"{p.key}_gap", compare(p),
                             f"{p.label} is the biggest gap in permanent power."))

    arena = weekly.get("ArenaPower")
    arena_median = arena_target = None
    if arena is not None:
        arena_median, finding = _arena(player, alliance, arena)
        if finding is not None:
            found.append(finding)
            if finding.id == "arena_low":
                conditions.add("arena_low")
                arena_target = _round_up(arena_median)

    for p in behind[1:]:
        found.append(Finding(f"{p.key}_gap", compare(p), f"{p.label} is also behind."))

    hq_weekly = weekly.get("HQLevel")
    hq = int(hq_weekly.value) if hq_weekly else None
    if hq_weekly and len(hq_weekly.peers) >= MIN_SIMILAR:
        higher = sum(v > hq_weekly.value for v in hq_weekly.peers.values())
        if higher > len(hq_weekly.peers) / 2:
            conditions.add("hq_behind")
            found.append(Finding(
                "hq_behind",
                f"HQ is level {hq}; {higher} of {len(hq_weekly.peers)} other alliance members "
                "are at a higher level.",
                "Raising HQ is a sensible later step.",
            ))
    for p in parts:
        if p.status == "strength":
            found.append(Finding(f"{p.key}_strong", compare(p), f"{p.label} is a strength."))
    for p in parts:
        if p.status == "on par":
            found.append(Finding(f"{p.key}_ok", compare(p), f"{p.label} is on par."))
    if arena is not None and arena.history:
        week0, first = arena.history[0]
        if week0 < arena.week and first and arena.value >= first * 1.05:
            found.append(Finding(
                "arena_trend",
                f"Arena power went from {fmt(first)} to {fmt(arena.value)} since week {week0}.",
                "The main squad is improving.",
            ))
    alliance_rank = rank_of(total, map(permanent, alliance))
    overall_rank = rank_of(total, map(permanent, ranked))
    found.append(Finding(
        "position",
        f"Permanent power (without troops) is {fmt(total)}: #{alliance_rank} of {len(alliance)} in "
        f"the alliance and #{overall_rank} of {len(ranked):,} captured players.",
        "Overall position.",
    ))
    if not behind and "arena_low" not in conditions:
        conditions.add("balanced")

    return Analysis(
        player["player"], player["tag"], player["week"], total,
        alliance_rank, len(alliance), overall_rank, len(ranked),
        parts, biggest, plan, arena, arena_median, arena_target, hq,
        (*found, *activity_findings(weekly)), frozenset(conditions),
    )


def _arena(player: Row, alliance: Sequence[Row], arena: Weekly) -> tuple[float | None, Finding | None]:
    """Arena power against alliance members with similar hero power."""
    near = [
        arena.peers[key] for r in alliance
        if r is not player
        and abs(r["hero"] - player["hero"]) <= player["hero"] * HERO_BAND
        and (key := match_key(r["player"])) in arena.peers
    ]
    if len(near) < MIN_ARENA_PEERS:
        return None, None
    middle = median(near)
    ratio = arena.value / middle
    text = (f"Arena power is {fmt(arena.value)}; the {len(near)} alliance members with similar hero "
            f"power have a median of {fmt(middle)} ({ratio - 1:+.0%}).")
    if ratio < ARENA_LOW:
        return middle, Finding(
            "arena_low", text,
            "The main squad looks underfunded: investment may be spread over too many heroes. "
            "The hero roster itself isn't known.",
        )
    if ratio > ARENA_HIGH:
        return middle, Finding("arena_high", text, "The main squad is well funded for this hero power.")
    return middle, None
