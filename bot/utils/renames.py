"""Spot in-game renames (docs/name-matching-plan.md Part 4).

A player who changes their name in the game is still the same account, but
the new name is usually nothing like the old one, so string similarity
(bot/utils/names.py) can't link them. What gives a rename away is the data
around it: an unknown name turns up in the same week that one known player
stops turning up, and the two have matching stats.

``detect_renames`` runs on the reads of one batch that the name matcher left
as new players (tier 7), against the channel's *candidates*: players with
rows in the last RENAME_WEEKS weeks but none in the upload's week, and not
in the batch. It only ever **suggests**: a wrong consolidation merges two
real players' history, which can't be undone, so anything ambiguous is left
for ``/admin rename-player`` (and the bulk clean-up, plan Part 5).

Evidence, per read and candidate, over the metrics both have:

* **Member cards** (General: HQ level + Power; Arena: Arena Power): HQ equal
  or one higher, and Power within RENAME_TOLERANCE. The strongest signal.
* **Power / Kills leaderboards**: the value within RENAME_TOLERANCE, and
  Kills never lower than stored (plausibility's Kills rule).
* **VS / Tech** points swing too much week to week: they never start a
  rename, and never stop one either. Within one batch a read always carries
  one dataset's metrics, so a VS or Tech upload suggests nothing.

Every compared metric must fit; one that doesn't rules the pair out (the
near-miss rule below relies on that). A pair is suggested only when it is
unambiguous: the read fits exactly one candidate, and no other new read in
the batch fits that candidate. That is what keeps a leaver and an unrelated
joiner with similar Power apart when a second leaver or joiner is around,
and it is why the tolerance is tight (10%, against 40% for misreads).
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass

from bot.utils.names import lookalike_key, match_key
from bot.utils.plausibility import continuity

# Weeks before the upload's week a candidate must have rows in (and none in
# the upload's week): a rename shows as one name stopping as another starts.
RENAME_WEEKS = 2
# Power, Arena Power and Kills must be within this share of the candidate's
# last value. Tighter than plausibility.CONTINUITY_TOLERANCE (40%): here the
# names give no support at all, so the values carry the whole decision.
RENAME_TOLERANCE = 0.10
# HQ level never drops and rarely rises more than one level between weeks.
RENAME_HQ_STEP = 1
# Metrics that can start a rename suggestion; any other (VS, Tech) can't.
STARTING_METRICS = frozenset({"Power", "ArenaPower", "Kills"})
HQ_METRIC = "HQLevel"


@dataclass(frozen=True)
class RenameCandidate:
    """A player missing from this week: their last week with rows and their
    latest value per metric over the last RENAME_WEEKS weeks."""

    name: str
    last_week: str
    values: Mapping[str, float]


@dataclass(frozen=True)
class RenameSuggestion:
    """``new`` (read this week) may be ``old`` (a stored player) renamed.

    ``score`` is 1 minus the largest relative gap among the compared
    metrics, so 1.0 is identical values and 0.9 the edge of the window.
    ``evidence`` names the metrics that fit."""

    new: str
    old: str
    score: float
    evidence: tuple[str, ...]


def rename_fit(
    read_values: Mapping[str, float], last: Mapping[str, float]
) -> tuple[float, tuple[str, ...]] | None:
    """(score, metrics) when a new read's values fit a candidate's last
    values as the same account; None when they don't, or when no metric
    that can start a rename (STARTING_METRICS) is there to compare."""
    hq, old_hq = read_values.get(HQ_METRIC), last.get(HQ_METRIC)
    if hq is not None and old_hq is not None and not 0 <= hq - old_hq <= RENAME_HQ_STEP:
        return None
    gaps: list[float] = []
    used: list[str] = []
    for metric in sorted(STARTING_METRICS):
        value, reference = read_values.get(metric), last.get(metric)
        if value is None or reference is None:
            continue
        if reference <= 0 or continuity(metric, value, reference) == "conflict":
            return None  # Kills went down, or Power collapsed or jumped 5x+
        gap = abs(value - reference) / reference
        if gap > RENAME_TOLERANCE:
            return None
        gaps.append(gap)
        used.append(metric)
    if not used:
        return None
    if hq is not None and old_hq is not None:
        used.append(HQ_METRIC)
    return 1.0 - max(gaps), tuple(used)


def _keys(name: str) -> set[str]:
    """The keys aliases and rejections may be stored under for a name."""
    return {lookalike_key(name), match_key(name)}


def detect_renames(
    new_reads: Mapping[str, Mapping[str, float]],
    candidates: Iterable[RenameCandidate],
    *,
    aliases: Mapping[str, str | None] | None = None,
    rejected: Mapping[str, Collection[str]] | None = None,
    linked: Mapping[str, str] | None = None,
) -> dict[str, RenameSuggestion]:
    """
    Rename suggestions for one batch, {new read: RenameSuggestion}.

    ``new_reads`` maps each read the matcher left as a new player to its
    values in this batch (metric -> value). ``candidates`` are the channel's
    missing players (the caller leaves out anyone in the batch). ``aliases``
    and ``rejected`` are the channel's PlayerAlias answers: a read with a
    negative alias ("nobody stored") gets nothing, a pair someone answered
    **Different player** is never offered again, and a candidate whose own
    name aliases to another player was already consolidated into it.

    Chains (A renamed to B, then B to C): at C's week both A and B can fit.
    ``linked`` maps an old name to the newer name it is already known to be
    (an open rename suggestion); of a linked pair only the newest, most
    recently seen name stays a candidate. Without such a link the two are
    two leavers fitting one read, which is ambiguous, so nothing is
    suggested and the chain is left to the bulk clean-up.
    """
    aliases = aliases or {}
    rejected = rejected or {}
    linked = linked or {}

    pool: dict[str, RenameCandidate] = {}
    for candidate in candidates:
        moved = {aliases.get(k) for k in _keys(candidate.name)} - {None, candidate.name}
        if not moved:
            pool[candidate.name] = candidate

    fits: dict[str, dict[str, tuple[float, tuple[str, ...]]]] = {}
    for read, values in new_reads.items():
        keys = _keys(read)
        if any(k in aliases and aliases[k] is None for k in keys):
            continue  # "this read is nobody stored"
        ruled_out = {n for k in keys for n in rejected.get(k, ())}
        found = {}
        for name, candidate in pool.items():
            if name == read or name in ruled_out:
                continue
            fit = rename_fit(values, candidate.values)
            if fit is not None:
                found[name] = fit
        if found:
            fits[read] = found

    # How many new reads fit each candidate: two joiners fitting one leaver
    # is ambiguous for both (and for every other candidate they fit).
    claims: dict[str, int] = defaultdict(int)
    for found in fits.values():
        for name in found:
            claims[name] += 1

    def newest(name: str, among: Collection[str]) -> str:
        """Follow known renames from ``name`` to the newest name in ``among``."""
        seen = {name}
        current = name
        while (nxt := linked.get(current)) is not None and nxt not in seen:
            seen.add(nxt)
            current = nxt
            if nxt in among:
                name = nxt
        return name

    out: dict[str, RenameSuggestion] = {}
    for read, found in fits.items():
        if any(claims[name] != 1 for name in found):
            continue
        remaining = {newest(name, found) for name in found}
        if len(remaining) != 1:
            continue
        (old,) = remaining
        score, evidence = found[old]
        out[read] = RenameSuggestion(read, old, round(score, 4), evidence)
    return out
