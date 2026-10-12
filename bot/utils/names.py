"""Match OCR-read player names to players already stored in a channel.

The vision model sometimes misreads a name's capitalisation (``Kyokilla`` for
``KyoKilla``), swaps look-alike characters (``S0FIA``/``SOFIA``) or invents a
stray symbol (``KryOGE\\N`` for ``KryOGeN``). Saving those as-is splits one
player's history across several names.

Two matchers live here:

* ``reconcile_names`` (every plan): deliberately narrow. Only capitalisation,
  look-alike characters and stray symbols are ignored, so genuinely different
  players such as ``Player1`` and ``Player2`` never merge.
* ``match_names`` (the ``auto_names`` feature): the tiered matcher from
  docs/name-matching-plan.md Part 2. It adds learned aliases, the vision
  model's own pick, and fuzzy matching on an OCR-aware edit distance, checked
  against each candidate's stored values. Anything uncertain is returned as a
  suggestion for a person, because a wrong merge silently corrupts two
  players' history while a split is visible and fixed with one rename.
"""

from __future__ import annotations

import re
import unicodedata
from collections import defaultdict
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from typing import Literal

from bot.utils.plausibility import continuity

# Characters the vision model confuses, mapped to one representative.
_LOOKALIKES = str.maketrans({"0": "o", "1": "i", "l": "i", "5": "s"})
_SYMBOLS = re.compile(r"[^\w ]+")
_SPACES = re.compile(r"\s+")


def lookalike_key(name: str) -> str:
    """Comparison key ignoring case, look-alike characters and stray symbols."""
    key = unicodedata.normalize("NFKC", name).casefold().translate(_LOOKALIKES)
    key = _SYMBOLS.sub("", key.replace("_", ""))
    return _SPACES.sub(" ", key).strip()


def group_variants(
    summary: Iterable[Mapping[str, object]],
) -> list[list[Mapping[str, object]]]:
    """
    Group per-channel name rows (``ChannelId``, ``PlayerName``, ``Rows``...) whose
    names share a look-alike key within the same channel. Only groups with more
    than one spelling are returned, each sorted by row count (most first).
    """
    groups: dict[tuple[object, str], list[Mapping[str, object]]] = defaultdict(list)
    for row in summary:
        groups[(row["ChannelId"], lookalike_key(str(row["PlayerName"])))].append(row)
    variants = [
        sorted(rows, key=lambda r: (-int(r["Rows"]), str(r["PlayerName"])))  # type: ignore[call-overload]
        for rows in groups.values()
        if len(rows) > 1
    ]
    return sorted(variants, key=lambda g: (str(g[0]["ChannelId"]), str(g[0]["PlayerName"]).casefold()))


def reconcile_names(
    read_names: Iterable[str],
    known: Mapping[str, int],
) -> dict[str, str]:
    """
    Map OCR-read names to stored spellings; names left unmapped are kept as read.

    ``known`` maps each stored name to its row count. A read name maps when it
    matches a stored name ignoring case (the most-used spelling wins if several
    variants are stored), or failing that, when exactly one stored name shares
    its look-alike key. A stored name claimed by two different read names (or
    already read exactly on the same screenshot) is ambiguous, so it isn't used.
    """
    by_case: dict[str, list[str]] = defaultdict(list)
    by_key: dict[str, list[str]] = defaultdict(list)
    for name in known:
        by_case[name.casefold()].append(name)
        by_key[lookalike_key(name)].append(name)

    reads = list(dict.fromkeys(read_names))
    proposed: dict[str, str] = {}
    targets: dict[str, int] = defaultdict(int)
    for read in reads:
        if read in known:
            targets[read] += 1
            continue
        candidates = by_case.get(read.casefold())
        if not candidates:
            candidates = by_key.get(lookalike_key(read), [])
            if len(candidates) != 1:
                continue
        proposed[read] = max(candidates, key=lambda n: (known[n], n))

    for target in proposed.values():
        targets[target] += 1
    return {read: target for read, target in proposed.items() if targets[target] == 1}


# --- Tiered matcher (the auto_names feature) ---------------------------------
#
# Scores are similarities from 0 to 1 (see similarity()). The thresholds are
# the plan's starting points; tune them from the names_auto/names_suggested
# usage counters and answered suggestions (plan step 8), not by feel.

# Tier 5: a fuzzy match is applied automatically at this score or above...
AUTO_MIN = 0.88
# ...and only with this lead over the next-best stored name, so two similar
# players are never decided by a hair.
AUTO_LEAD = 0.08
# Tier 6: from this score up (or with a narrow lead) a person is asked; the
# data is saved under the read name meanwhile. Below it the read is new.
SUGGEST_MIN = 0.70
# Tier 4: the vision model's pick must be this close to its own raw read.
MODEL_MIN = 0.80
# Added to a candidate's score when its stored Power/Arena Power agrees with
# the read's value (bot/utils/plausibility.py continuity()).
CONTINUITY_BONUS = 0.05
# Keys this short never take fuzzy tiers 5-6: one edit is a quarter of the name.
SHORT_KEY_MAX = 4
# Edit cost of a known OCR confusion, against 1 for any other edit. Halving it
# (rather than folding the characters together, as lookalike_key does) keeps
# "Barney"/"Bamey" a near match (0.92) without making them identical, and
# leaves lookalike_key, which reconcile_names and /admin duplicates rely on,
# unchanged.
CONFUSION_COST = 0.5
# Lowest score worth comparing: a runner-up below this can't come within
# AUTO_LEAD of a best match that clears SUGGEST_MIN, even with the bonus.
_RUNNER_UP_FLOOR = SUGGEST_MIN - AUTO_LEAD - CONTINUITY_BONUS

# Symbols the game font draws like a letter, folded by match_key: "KryØGeN"
# is "KryOGeN" and "ATH£NA" is "ATHENA" (the pound sign's loop and bar read
# as an E's spine and arms).
_SYMBOL_LETTERS = str.maketrans({"ø": "o", "Ø": "o", "£": "e"})

# OCR confusions, written in match_key space (so "cl" is "ci": the key
# already folds l to i). Multi-character: the model reads two narrow letters
# as one wide one, or the reverse. Single: shapes the model swaps.
_MULTI_CONFUSIONS = (("rn", "m"), ("vv", "w"), ("ci", "d"))
_CHAR_CONFUSIONS = frozenset({("8", "b"), ("b", "8"), ("2", "z"), ("z", "2")})

MatchKind = Literal["exact", "alias", "lookalike", "model", "fuzzy_auto", "suggest", "new"]
# Kinds that save the read under a different, stored name.
APPLIED_KINDS = frozenset({"alias", "lookalike", "model", "fuzzy_auto"})


@dataclass(frozen=True)
class NameMatch:
    """How one read name was resolved (tiers as in the plan's Part 2 table).

    ``final`` is the name to save under: the stored name for an applied
    match, otherwise the read itself. ``candidate`` is the stored name that
    was matched or suggested (for a new player, the closest one found if it
    was ruled out, e.g. because it is in the batch under its own spelling).
    ``score`` includes the continuity bonus; tiers 1-3 score 1.0.
    """

    read: str
    final: str
    tier: int
    score: float
    runner_up: str | None
    kind: MatchKind
    candidate: str | None = None

    @property
    def applied(self) -> bool:
        return self.kind in APPLIED_KINDS


def _ocr_distance(a: str, b: str) -> float:
    """Optimal string alignment distance (Damerau-Levenshtein where no
    substring is edited twice), with known OCR confusions at CONFUSION_COST."""
    n, m = len(a), len(b)
    d = [[0.0] * (m + 1) for _ in range(n + 1)]
    for i in range(n + 1):
        d[i][0] = float(i)
    for j in range(m + 1):
        d[0][j] = float(j)
    for i in range(1, n + 1):
        ca = a[i - 1]
        for j in range(1, m + 1):
            cb = b[j - 1]
            if ca == cb:
                sub = 0.0
            elif (ca, cb) in _CHAR_CONFUSIONS:
                sub = CONFUSION_COST
            else:
                sub = 1.0
            best = min(d[i - 1][j] + 1, d[i][j - 1] + 1, d[i - 1][j - 1] + sub)
            if i > 1 and j > 1 and ca == b[j - 2] and a[i - 2] == cb:
                best = min(best, d[i - 2][j - 2] + 1)
            for pair, single in _MULTI_CONFUSIONS:
                if i > 1 and cb == single and a[i - 2 : i] == pair:
                    best = min(best, d[i - 2][j - 1] + CONFUSION_COST)
                if j > 1 and ca == single and b[j - 2 : j] == pair:
                    best = min(best, d[i - 1][j - 2] + CONFUSION_COST)
            d[i][j] = best
    return d[n][m]


def match_key(name: str) -> str:
    """The auto_names matcher's comparison key: lookalike_key with accents
    dropped and letter-like symbols folded, so ``Pedritö``, ``Pedritó`` and
    ``Pedrito`` (or ``Wild Béard`` and ``Wild Bèard``) compare equal; the
    model reads accents unreliably. Kept apart from lookalike_key, whose
    groups reconcile_names and /admin duplicates already rely on."""
    decomposed = unicodedata.normalize("NFKD", name.translate(_SYMBOL_LETTERS))
    stripped = "".join(c for c in decomposed if unicodedata.category(c) != "Mn")
    return lookalike_key(stripped)


def _key_similarity(a: str, b: str) -> float:
    longest = max(len(a), len(b))
    if longest == 0:
        return 1.0
    return max(0.0, 1.0 - _ocr_distance(a, b) / longest)


def similarity(a: str, b: str) -> float:
    """OCR-aware similarity of two names, 0 to 1, compared on their match keys."""
    return _key_similarity(match_key(a), match_key(b))


def _digits(name: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKC", name) if c.isdigit())


def _numbers_differ(a: str, b: str) -> bool:
    """The names' numbers differ (``Louis153``/``Louis154``, ``Player1``/
    ``Player2``, ``zippyfinny``/``zippyfinny2``). Numbers often tell players
    (and alts) apart, so such pairs are only ever suggested, never applied."""
    return _digits(a) != _digits(b)


# Verdicts that rule out applying a match automatically (it is suggested).
_AGAINST = frozenset({"conflict", "doubt"})


def _continuity_verdict(
    read_values: Mapping[str, float],
    last: Mapping[str, float],
    this_week: Mapping[str, float],
) -> str | None:
    """'conflict', 'doubt', 'agree' or None (in that order of precedence):
    a read's values against one stored player (plausibility.continuity).

    A value the stored player already has this week must be the same value
    (a re-upload); a different one means two players on one leaderboard.
    """
    found: set[str | None] = set()
    for metric, value in read_values.items():
        stored = this_week.get(metric)
        if stored is not None:
            found.add("agree" if stored == value else "conflict")
        else:
            found.add(continuity(metric, value, last.get(metric)))
    return next((v for v in ("conflict", "doubt", "agree") if v in found), None)


@dataclass(frozen=True)
class _Proposal:
    target: str | None
    tier: int
    score: float
    runner_up: str | None
    kind: MatchKind
    auto: bool  # False: a suggestion (or a new player, without a target)


_NO_VALUES: Mapping[str, float] = {}


def match_names(
    reads: Iterable[str],
    known: Mapping[str, int],
    *,
    aliases: Mapping[str, str | None] | None = None,
    rejected: Mapping[str, Collection[str]] | None = None,
    model_matches: Mapping[str, str | None] | None = None,
    values: Mapping[str, Mapping[str, float]] | None = None,
    last_values: Mapping[str, Mapping[str, float]] | None = None,
    week_values: Mapping[str, Mapping[str, float]] | None = None,
) -> dict[str, NameMatch]:
    """
    Resolve every distinct read name of one batch against one channel's players.

    ``known`` maps stored names to row counts. Tier 3 compares match_key
    (case, look-alikes, accents, symbols); when several stored names share
    a read's key, only agreeing stored values can pick one, otherwise the
    read is suggested. A single stored name sharing the key is applied
    unless its stored values conflict with or cast doubt on the read's
    (plausibility.continuity), which makes it a suggestion too. ``aliases`` maps a misread's
    lookalike_key to the stored name it means, or to None for "not an alias"
    (which blocks tiers 4-6 for that read). ``rejected`` maps a misread's
    lookalike_key to stored names a person said it is not (an answered
    suggestion): those are never matched or suggested for it, at any tier
    after 2. ``model_matches`` maps a read to
    the roster member the vision model picked for it (plan Part 1). For
    value continuity and the absence pool, ``values`` holds each read's
    values in this batch (read -> metric -> value), ``last_values`` each
    stored player's latest value before this week, and ``week_values`` what
    they already have this week (stored name -> metric -> value).

    Assignment is one-to-one over the whole batch: a stored name read exactly
    anywhere in the batch is taken, and two reads confidently claiming one
    stored name both fall to suggestions. Returns {read: NameMatch} for each
    distinct read.
    """
    aliases = aliases or {}
    rejected = rejected or {}
    model_matches = model_matches or {}
    values = values or {}
    last_values = last_values or {}
    week_values = week_values or {}

    by_key: dict[str, list[str]] = defaultdict(list)
    keys: dict[str, str] = {}
    for name in known:
        key = match_key(name)
        keys[name] = key
        by_key[key].append(name)

    unique = list(dict.fromkeys(r for r in reads if r))
    taken = {r for r in unique if r in known}
    # Roster members with recent values who haven't turned up in this batch
    # (or earlier this week): the likeliest owners of an unmatched read.
    absent = {
        name
        for name in last_values
        if name in known and name not in taken and name not in week_values
    }

    def verdict(read: str, name: str) -> str | None:
        return _continuity_verdict(
            values.get(read, _NO_VALUES),
            last_values.get(name, _NO_VALUES),
            week_values.get(name, _NO_VALUES),
        )

    def propose(read: str) -> _Proposal:
        key = match_key(read)
        # Tier 2: a correction someone made before. Aliases are keyed by
        # lookalike_key; the accent-free key also catches accent misreads.
        alias_key = next((k for k in (lookalike_key(read), key) if k in aliases), None)
        alias = aliases[alias_key] if alias_key is not None else None
        if alias is not None and alias != read:
            return _Proposal(alias, 2, 1.0, None, "alias", True)
        # Stored players a person said this read is not.
        ruled_out = {n for k in {lookalike_key(read), key} for n in rejected.get(k, ())}
        # Tier 3: the same name but for case, look-alikes, accents, symbols.
        same = [n for n in by_key.get(key, []) if n not in ruled_out]
        if len(same) == 1:
            # One stored name shares the key, but it may still be someone
            # else (a new ``kbeezconc`` beside a stored ``KBeezCONC``): when
            # its stored values speak against the read, a person decides.
            # Without history, or when they agree, it is applied as before.
            if verdict(read, same[0]) in _AGAINST:
                return _Proposal(same[0], 6, 1.0, None, "suggest", False)
            return _Proposal(same[0], 3, 1.0, None, "lookalike", True)
        if same:
            # Several stored players share the key (``kbeezconc`` and
            # ``KBeezCONC`` may be two people). The most-used spelling could
            # be the wrong player, so only stored values may pick one;
            # otherwise a person decides.
            verdicts = {name: verdict(read, name) for name in same}
            agreeing = [n for n, v in verdicts.items() if v == "agree"]
            if len(agreeing) == 1 and not _numbers_differ(read, agreeing[0]):
                return _Proposal(agreeing[0], 3, 1.0, None, "lookalike", True)
            ranked = sorted(
                (n for n, v in verdicts.items() if v != "conflict"),
                key=lambda n: (n.casefold() == read.casefold(), known[n], n),
                reverse=True,
            )
            if not ranked:
                return _Proposal(None, 7, 0.0, None, "new", False)
            runner_up = ranked[1] if len(ranked) > 1 else None
            return _Proposal(ranked[0], 6, 1.0, runner_up, "suggest", False)
        if alias_key is not None:  # a negative alias: "this read is nobody stored"
            return _Proposal(None, 7, 0.0, None, "new", False)
        # Tier 4: the model's pick, if it is close to what the model read.
        picked = model_matches.get(read)
        if picked and picked in known and picked != read and picked not in ruled_out:
            score = similarity(read, picked)
            if keys[picked] == key or score >= MODEL_MIN:
                safe = verdict(read, picked) not in _AGAINST and not _numbers_differ(read, picked)
                if safe:
                    return _Proposal(picked, 4, score, None, "model", True)
                return _Proposal(picked, 6, score, None, "suggest", False)
        # Tiers 5-6: fuzzy, never for short names.
        if len(key) <= SHORT_KEY_MAX:
            return _Proposal(None, 7, 0.0, None, "new", False)
        scored: list[tuple[float, int, str, str | None]] = []
        for name, other in keys.items():
            if len(other) <= SHORT_KEY_MAX or name in ruled_out:
                continue
            # Every character of length difference costs at least CONFUSION_COST.
            longest = max(len(key), len(other))
            if 1 - CONFUSION_COST * abs(len(key) - len(other)) / longest < _RUNNER_UP_FLOOR:
                continue
            score = _key_similarity(key, other)
            if score < _RUNNER_UP_FLOOR:
                continue
            found = verdict(read, name)
            if found == "agree":
                score = min(1.0, score + CONTINUITY_BONUS)
            scored.append((score, known[name], name, found))
        scored.sort(reverse=True, key=lambda s: (s[0], s[1], s[2]))
        if not scored or scored[0][0] < SUGGEST_MIN:
            return _Proposal(None, 7, scored[0][0] if scored else 0.0, None, "new", False)
        score, _, best, found = scored[0]
        runner_up = scored[1] if len(scored) > 1 else None
        lead = score - (runner_up[0] if runner_up else 0.0)
        safe = found not in _AGAINST and not _numbers_differ(read, best)
        auto = safe and score >= AUTO_MIN and lead >= AUTO_LEAD
        if not auto and safe and found == "agree" and best in absent:
            # The absence pool: the only candidate in range, missing from the
            # batch, whose values agree, moves up from suggest to apply.
            auto = sum(1 for s in scored if s[0] >= SUGGEST_MIN) == 1
        return _Proposal(
            best,
            5 if auto else 6,
            score,
            runner_up[2] if runner_up else None,
            "fuzzy_auto" if auto else "suggest",
            auto,
        )

    proposals = {read: propose(read) for read in unique if read not in taken}
    claims: dict[str, int] = defaultdict(int)
    for p in proposals.values():
        if p.auto and p.target is not None:
            claims[p.target] += 1

    out: dict[str, NameMatch] = {}
    for read in unique:
        if read in taken:
            out[read] = NameMatch(read, read, 1, 1.0, None, "exact", read)
            continue
        p = proposals[read]
        if p.target is None or p.target in taken or (not p.auto and claims[p.target] == 1):
            # Nothing close; or the stored name is in this batch under its
            # own spelling, or confidently matched by another read, so this
            # read is someone else.
            out[read] = NameMatch(read, read, 7, p.score, p.runner_up, "new", p.target)
        elif p.auto and claims[p.target] == 1:
            out[read] = NameMatch(read, p.target, p.tier, p.score, p.runner_up, p.kind, p.target)
        else:
            # Two reads competing for one stored name: ask, don't guess.
            out[read] = NameMatch(read, read, 6, p.score, p.runner_up, "suggest", p.target)
    return out


def applied_renames(matches: Mapping[str, NameMatch]) -> dict[str, str]:
    """{read: stored name} for the matches saved under a stored name."""
    return {read: m.final for read, m in matches.items() if m.applied}


def suggested_names(matches: Mapping[str, NameMatch]) -> dict[str, str]:
    """{read: stored name} for the matches a person should confirm."""
    return {
        read: m.candidate
        for read, m in matches.items()
        if m.kind == "suggest" and m.candidate is not None
    }
