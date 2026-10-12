"""The bulk name clean-up's scanner (docs/name-matching-plan.md Part 5).

A server that ran on Free has probably built up splits the narrow Free
matcher missed, and in-game renames that were never merged. When it gains
``auto_names``, ``scan_history`` looks over one channel's stored history
once (nothing is re-OCR'd) and returns pairs for a person to review:

* **Misread pairs**: stored names that tiers 3, 5 and 6 of the premium
  matcher (bot/utils/names.py; tier 4 needs the vision model's pick, which
  history doesn't have) would match to each other. The name with more rows
  is the target. Two names with a value **for the same metric in the same
  week** are two players on one leaderboard, so that pair is left out.
  Rows in the same week under different metrics don't count against a
  pair: a misread name often turns up in one dataset of a week while the
  right spelling is in another.
* **Renames**: a name whose first week follows, within RENAME_WEEKS, the
  last week of a name that then never appears again, with the Part 4 stat
  evidence (``detect_renames``, run week by week over everything stored in
  the new name's first week). Chains (A -> B -> C) collapse to the newest
  name: both A and B are offered as C renamed.

Nothing here merges anything. Every pair becomes a NameSuggestion, and only
misreads the matcher would have applied by itself (tiers 3 and 5) whose
values agree are marked ``high`` confidence, which lets them be merged in
one go. A wrong merge corrupts two players' history and can't be undone
with a rename, while a split is visible and fixed with one, so everything
uncertain stays a one-by-one question, and anything doubtful is dropped.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Literal

from bot.utils.names import (
    AUTO_LEAD,
    AUTO_MIN,
    CONTINUITY_BONUS,
    SHORT_KEY_MAX,
    SUGGEST_MIN,
    _key_similarity,
    _numbers_differ,
    lookalike_key,
    match_key,
)
from bot.utils.plausibility import continuity
from bot.utils.renames import RENAME_WEEKS, RenameCandidate, detect_renames

# week -> player -> metric -> value: one channel's stored history.
History = Mapping[str, Mapping[str, Mapping[str, float]]]

# Most suggestions one pass stores per channel. A long-neglected channel can
# hold hundreds of splits; more than this is a wall nobody reviews, and a
# rescan after answering finds the rest.
MAX_SUGGESTIONS = 50

# Tiers whose matches the matcher applies by itself (Part 2); only these can
# be high confidence.
_AUTO_TIERS = frozenset({3, 5})
_AGAINST = frozenset({"conflict", "doubt"})

Confidence = Literal["high", "normal"]


@dataclass(frozen=True)
class ScanPair:
    """One suggestion, in NameSuggestion's terms: ``read`` is ReadName and
    ``suggested`` SuggestedName. A misread moves ``read``'s rows to
    ``suggested`` (the target); a rename moves ``suggested`` (the old name)
    to ``read`` (the new one), as ``merge_direction`` does on yes."""

    kind: Literal["misread", "rename"]
    read: str
    suggested: str
    score: float
    confidence: Confidence
    week: str  # the read/new name's first week
    tier: int | None = None  # misreads: the matcher tier (3, 5 or 6)
    chain: bool = False  # a rename collapsed over more than one link


@dataclass
class ScanResult:
    misreads: list[ScanPair] = field(default_factory=list)
    renames: list[ScanPair] = field(default_factory=list)
    # Close pairs left out because both names have a value for the same
    # metric in the same week (two players on one leaderboard).
    excluded_same_slot: int = 0
    # Pairs found beyond MAX_SUGGESTIONS (not returned).
    over_cap: int = 0

    @property
    def pairs(self) -> list[ScanPair]:
        return [*self.misreads, *self.renames]

    @property
    def high(self) -> int:
        return sum(1 for p in self.misreads if p.confidence == "high")

    @property
    def chains(self) -> int:
        return sum(1 for p in self.renames if p.chain)


@dataclass
class _Name:
    rows: int = 0
    first: str = ""
    last: str = ""
    slots: dict[tuple[str, str], float] = field(default_factory=dict)  # (week, metric)
    series: dict[str, list[tuple[str, float]]] = field(default_factory=dict)  # metric -> by week


def _profiles(history: History) -> dict[str, _Name]:
    names: dict[str, _Name] = {}
    for week in sorted(history):
        for name, values in history[week].items():
            p = names.setdefault(name, _Name(first=week))
            p.last = week
            for metric, value in values.items():
                p.rows += 1
                p.slots[(week, metric)] = value
                p.series.setdefault(metric, []).append((week, value))
    return names


def _keys(name: str) -> set[str]:
    """The keys aliases and rejections may be stored under for a name."""
    return {lookalike_key(name), match_key(name)}


def _verdict(variant: _Name, target: _Name) -> str | None:
    """'conflict', 'doubt', 'agree' or None (that precedence): each of the
    variant's values against the target's nearest values for the same
    metric, the week before and the week after (plausibility.continuity)."""
    found: set[str | None] = set()
    for (week, metric), value in variant.slots.items():
        series = target.series.get(metric, ())
        before = [v for w, v in series if w < week]
        after = [v for w, v in series if w > week]
        if before:
            found.add(continuity(metric, value, before[-1]))
        if after:
            found.add(continuity(metric, after[0], value))
    return next((v for v in ("conflict", "doubt", "agree") if v in found), None)


def _shares_slot(a: _Name, b: _Name) -> bool:
    small, big = (a, b) if len(a.slots) <= len(b.slots) else (b, a)
    return any(slot in big.slots for slot in small.slots)


def _truncation(a: str, b: str) -> bool:
    """One key is the start or end of the other (``KyoKill``/``KyoKilla``):
    a dropped tail, or a player who added a tag. Ambiguous, so never high."""
    ka, kb = match_key(a), match_key(b)
    if len(ka) == len(kb):
        return False
    short, long_ = sorted((ka, kb), key=len)
    return long_.startswith(short) or long_.endswith(short)


@dataclass(frozen=True)
class _Candidate:
    variant: str
    target: str
    tier: int
    score: float
    verdict: str | None
    confidence: Confidence


def _misread_candidates(
    names: Mapping[str, _Name],
    *,
    aliases: Mapping[str, str | None],
    rejected: Mapping[str, Collection[str]],
    answered: Collection[tuple[str, str]],
    result: ScanResult,
) -> list[_Candidate]:
    """Each name's best target, if the premium matcher would pair them."""

    def rank(name: str) -> tuple[int, str, str]:
        p = names[name]
        return (p.rows, p.last, name)

    def blocked(a: str, b: str) -> bool:
        if (a, b) in answered or (b, a) in answered:
            return True
        for x, y in ((a, b), (b, a)):
            for k in _keys(x):
                if y in rejected.get(k, ()) or aliases.get(k) == y:
                    return True
        return False

    keys = {name: match_key(name) for name in names}
    by_key: dict[str, list[str]] = defaultdict(list)
    for name, key in keys.items():
        by_key[key].append(name)

    def within(variant: str, target: str) -> bool:
        """The variant's weeks lie inside the target's first..last weeks."""
        v, t = names[variant], names[target]
        return t.first <= v.first and v.last <= t.last

    def band(variant: str, target: str, tier: int, verdict: str | None) -> Confidence:
        high = (
            tier in _AUTO_TIERS
            and verdict == "agree"
            and not _numbers_differ(variant, target)
            and not _truncation(variant, target)
            # A fuzzy pair whose names follow one another (one stops, the
            # other starts) may as well be a rename to a similar name.
            and (tier == 3 or within(variant, target))
        )
        return "high" if high else "normal"

    out: list[_Candidate] = []
    for variant, key in keys.items():
        p = names[variant]
        # Tier 3: the same name but for case, look-alikes, accents, symbols.
        group = [n for n in by_key[key] if n != variant and not blocked(variant, n)]
        if group:
            top = max(group, key=rank)
            if rank(top) < rank(variant):
                continue  # the variant is the group's target
            if _shares_slot(p, names[top]):
                result.excluded_same_slot += 1
                continue
            verdicts = {n: _verdict(p, names[n]) for n in group}
            if len(group) == 1:
                tier = 3
            else:
                # Several stored spellings share the key: only the values
                # can single the most-used one out (as in match_names).
                agreeing = [n for n, v in verdicts.items() if v == "agree"]
                tier = 3 if agreeing == [top] and not _numbers_differ(variant, top) else 6
            verdict = verdicts[top]
            if verdict == "conflict":
                tier = 6  # values say two players; a person decides
            out.append(_Candidate(variant, top, tier, 1.0, verdict, band(variant, top, tier, verdict)))
            continue
        if any(aliases.get(k, "") is None for k in _keys(variant)):
            continue  # "this name is nobody stored": no fuzzy matching
        # Tiers 5-6: fuzzy, never for short names.
        if len(key) <= SHORT_KEY_MAX:
            continue
        scored: list[tuple[float, tuple[int, str, str], str, str | None]] = []
        for other, other_key in keys.items():
            if other == variant or len(other_key) <= SHORT_KEY_MAX or blocked(variant, other):
                continue
            longest = max(len(key), len(other_key))
            # Every character of length difference costs at least 0.5.
            if 1 - 0.5 * abs(len(key) - len(other_key)) / longest < SUGGEST_MIN - AUTO_LEAD - CONTINUITY_BONUS:
                continue
            score = _key_similarity(key, other_key)
            if score < SUGGEST_MIN - AUTO_LEAD - CONTINUITY_BONUS:
                continue
            verdict = _verdict(p, names[other])
            if verdict == "agree":
                score = min(1.0, score + CONTINUITY_BONUS)
            scored.append((score, rank(other), other, verdict))
        scored.sort(reverse=True)
        if not scored or scored[0][0] < SUGGEST_MIN:
            continue
        score, _, target, verdict = scored[0]
        if rank(target) < rank(variant):
            continue  # found from the target's side, if at all
        if _shares_slot(p, names[target]):
            result.excluded_same_slot += 1
            continue
        if verdict == "conflict":
            continue  # values say two players, and the names differ too
        lead = score - (scored[1][0] if len(scored) > 1 else 0.0)
        auto = (
            score >= AUTO_MIN
            and lead >= AUTO_LEAD
            and verdict not in _AGAINST
            and not _numbers_differ(variant, target)
        )
        tier = 5 if auto else 6
        out.append(
            _Candidate(variant, target, tier, round(score, 4), verdict, band(variant, target, tier, verdict))
        )
    return out


def _pick_misreads(
    candidates: Iterable[_Candidate],
    names: Mapping[str, _Name],
    busy_source: Collection[str],
    busy: Collection[str],
) -> list[_Candidate]:
    """One-to-one, strongest first: a name is moved by at most one pair, and
    a name being moved is never another pair's target. A target can take
    several variants (one player misread several ways), but if two of them
    have a value in the same slot they are two players, so none of that
    target's pairs stays high confidence."""
    order = sorted(
        candidates,
        key=lambda c: (c.confidence != "high", c.tier, -c.score, c.variant),
    )
    sources: set[str] = set()
    targets: set[str] = set()
    picked: list[_Candidate] = []
    for c in order:
        if c.variant in sources or c.variant in targets or c.variant in busy:
            continue
        if c.target in sources or c.target in busy_source:
            continue
        sources.add(c.variant)
        targets.add(c.target)
        picked.append(c)
    by_target: dict[str, list[_Candidate]] = defaultdict(list)
    for c in picked:
        by_target[c.target].append(c)
    out: list[_Candidate] = []
    for group in by_target.values():
        clash = any(
            _shares_slot(names[a.variant], names[b.variant])
            for i, a in enumerate(group)
            for b in group[i + 1 :]
        )
        for c in group:
            if clash and c.confidence == "high":
                c = _Candidate(c.variant, c.target, c.tier, c.score, c.verdict, "normal")
            out.append(c)
    return out


def _week_minus(week: str, weeks: int) -> str:
    return (date.fromisoformat(week) - timedelta(weeks=weeks)).isoformat()


def _renames(
    history: History,
    merged_into: Mapping[str, str],
    *,
    aliases: Mapping[str, str | None],
    rejected: Mapping[str, Collection[str]],
    answered: Collection[tuple[str, str]],
    linked: Mapping[str, str],
    busy_source: Collection[str],
    busy_new: Collection[str],
) -> list[ScanPair]:
    """Week by week: the names first seen that week against the names last
    seen in the RENAME_WEEKS weeks before it, with ingest's detector (its
    near-miss rule included), over everything stored that week. Misread
    variants count as their target (``merged_into``)."""
    virtual: dict[str, dict[str, dict[str, float]]] = {}
    for week, rows in history.items():
        merged = virtual.setdefault(week, {})
        for name, values in rows.items():
            into = merged.setdefault(merged_into.get(name, name), {})
            for metric, value in values.items():
                into.setdefault(metric, value)
    first: dict[str, str] = {}
    last: dict[str, str] = {}
    for week in sorted(virtual):
        for name in virtual[week]:
            first.setdefault(name, week)
            last[name] = week

    links: dict[str, tuple[str, float, str]] = {}  # old -> (new, score, new's first week)
    consumed: set[str] = set(linked)  # old names already linked by an open suggestion
    weeks = sorted(virtual)
    for week in weeks[1:]:
        new_reads = {
            name: values for name, values in virtual[week].items() if first[name] == week
        }
        if not new_reads:
            continue
        since = _week_minus(week, RENAME_WEEKS)
        candidates = []
        for name, last_week in last.items():
            if not since <= last_week < week or name in consumed:
                continue
            values: dict[str, float] = {}
            for w in weeks:
                if since <= w < week and name in virtual[w]:
                    values.update(virtual[w][name])
            candidates.append(RenameCandidate(name, last_week, values))
        if not candidates:
            continue
        found = detect_renames(
            new_reads, candidates, aliases=aliases, rejected=rejected, linked=linked
        )
        for new, s in sorted(found.items()):
            old = s.old
            if (new, old) in answered or (old, new) in answered:
                continue
            if old in busy_source or new in busy_new:
                continue
            links[old] = (new, s.score, week)
            consumed.add(old)

    # Collapse chains: every old name is offered as the newest name renamed.
    successor = {old: new for old, (new, _, _) in links.items()}
    out: list[ScanPair] = []
    for old, (new, score, week) in sorted(links.items()):
        seen = {old}
        newest = new
        while newest in successor and successor[newest] not in seen:
            seen.add(newest)
            score = min(score, links[newest][1])
            newest = successor[newest]
        out.append(
            ScanPair(
                "rename",
                newest,
                old,
                round(score, 4),
                "normal",
                week,
                chain=newest != new,
            )
        )
    return out


def scan_history(
    history: History,
    *,
    aliases: Mapping[str, str | None] | None = None,
    rejected: Mapping[str, Collection[str]] | None = None,
    answered: Collection[tuple[str, str]] = (),
    open_suggestions: Iterable[Mapping[str, str]] = (),
    cap: int = MAX_SUGGESTIONS,
) -> ScanResult:
    """
    Misread pairs and renames in one channel's ``history`` (week -> player
    -> metric -> value), as suggestions for a person.

    ``aliases`` and ``rejected`` are the channel's PlayerAlias answers and
    ``answered`` its accepted/rejected NameSuggestion pairs (ReadName,
    SuggestedName): a pair answered either way, in either direction, is
    never offered again. ``open_suggestions`` (rows with ReadName,
    SuggestedName, Kind) are still waiting: a name they would move is left
    alone, so a name is never moved by two open suggestions, and an open
    rename still links its two names for chains.

    At most ``cap`` pairs are returned, high-confidence misreads first, then
    renames, then the rest by score; ``over_cap`` counts the others.
    """
    aliases = aliases or {}
    rejected = rejected or {}
    names = _profiles(history)
    result = ScanResult()

    busy_source: set[str] = set()  # names an open suggestion would move
    busy: set[str] = set()  # every name in an open suggestion
    busy_new: set[str] = set()  # names an open rename already gives an old name
    linked: dict[str, str] = {}
    for s in open_suggestions:
        read, suggested = s["ReadName"], s["SuggestedName"]
        busy.update((read, suggested))
        if s["Kind"] == "rename":
            busy_source.add(suggested)
            busy_new.add(read)
            linked[suggested] = read
        else:
            busy_source.add(read)

    candidates = _misread_candidates(
        names, aliases=aliases, rejected=rejected, answered=answered, result=result
    )
    picked = _pick_misreads(candidates, names, busy_source, busy)
    misreads = [
        ScanPair("misread", c.variant, c.target, c.score, c.confidence, names[c.variant].first, c.tier)
        for c in picked
    ]
    merged_into = {c.variant: c.target for c in picked}
    renames = _renames(
        history,
        merged_into,
        aliases=aliases,
        rejected=rejected,
        answered=answered,
        linked=linked,
        busy_source=busy_source | set(merged_into),
        busy_new=busy_new | set(merged_into),
    )

    ranked = sorted(
        [*misreads, *renames],
        key=lambda p: (
            0 if p.confidence == "high" else 1 if p.kind == "rename" else 2,
            -p.score,
            p.read,
        ),
    )
    kept = ranked[:cap]
    result.over_cap = len(ranked) - len(kept)
    result.misreads = sorted((p for p in kept if p.kind == "misread"), key=lambda p: (p.week, p.read))
    result.renames = sorted((p for p in kept if p.kind == "rename"), key=lambda p: (p.week, p.read))
    return result
