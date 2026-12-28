"""Measure how accurately OCR'd names are mapped to stored players (name-matching plan, Part 6).

Each sample screenshot in ``samples/`` has a hand-checked ``<stem>.truth.json``.
``samples/roster.json`` is a fake stored roster for one channel: most true
names, a few left out (new players), and decoys that differ from a true name
by one character, case or a look-alike. The eval feeds each sample's OCR reads
and the roster to a name matcher and scores the result against the truth:

- accuracy: the final name equals the truth;
- false merges: the matcher mapped a read onto a *different* stored player.
  This is the gating metric (target 0): a wrong merge silently mixes two
  players' history, while a split is visible and fixed with one rename;
- new-player recall: a true name missing from the roster stays unmapped;
- splits: the true name is stored, but the read was left as a new player;
- tier shares and suggestion rate, when the matcher reports them.

By default it is offline and deterministic: OCR reads come from
``samples/ocr_cache/<stem>.json``. ``--record`` refreshes that cache from the
configured vision model (OCR_VISION_* from .env, the same entry point as
``scripts/benchmark_ocr.py``); ``--live`` runs OCR fresh without saving.
``samples/ocr_cache/synthetic/`` holds the truth with realistic misreads
injected, which exercises the matcher harder than a clean model read.

``--roster-hints`` (plan step 7) sends the roster's names in the OCR prompt,
as ingest does with OCR_ROSTER_HINTS on, and scores with the ``scored``
matcher unless ``--matcher`` says otherwise. The model's ``player`` claims
reach the matcher's tier 4, and the report adds how often a claim was right,
wrong, or named a roster member who isn't on the screenshot. Its replies
live in their own cache, ``samples/ocr_cache/roster/`` (``--record`` fills
it; ``--live`` runs fresh).

``--decoys-only`` drops from the roster each true name that a decoy shares
a match key with (``KBeezCONC`` beside the decoy ``kbeezconc``), so the
true player reads as new and only the decoy can catch it. Merging onto the
decoy is a false merge; the scored matcher must turn it into a suggestion
when the decoy's stored values disagree.

``--renames`` scores in-game rename detection (plan Part 4,
``bot/utils/renames.py``) on ``tests/fixtures/name_renames.json`` instead:
true renames suggested, near misses suggested (target 0), and chains,
which the upload-time detector leaves to the bulk clean-up. A second
section runs the bulk clean-up's scanner (plan Part 5,
``bot/utils/name_scan.py``) over each case's whole history: every case's
renames, chains collapsed to the newest name, and no misread pairs.

    .venv/bin/python scripts/eval_names.py
    .venv/bin/python scripts/eval_names.py --cache samples/ocr_cache/synthetic
    .venv/bin/python scripts/eval_names.py --matcher mypkg.module:match_names
    .venv/bin/python scripts/eval_names.py --record
    .venv/bin/python scripts/eval_names.py --live --env ../../.env
    .venv/bin/python scripts/eval_names.py --roster-hints --record
    .venv/bin/python scripts/eval_names.py --matcher scored --decoys-only
    .venv/bin/python scripts/eval_names.py --renames

Matchers take a ``MatchRequest`` and return ``{read_name: outcome}``; see
``normalize_outcome`` for the accepted outcome shapes. Add a new one to
``MATCHERS`` with one line, or pass ``--matcher module:function``.
"""

from __future__ import annotations

import argparse
import difflib
import importlib
import json
import os
import sys
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bot.utils.names import lookalike_key, match_key, match_names, reconcile_names  # noqa: E402
from bot.utils.name_scan import scan_history  # noqa: E402
from bot.utils.renames import RENAME_WEEKS, RenameCandidate, detect_renames  # noqa: E402

SAMPLES_DIR = ROOT / "samples"
ROSTER_PATH = SAMPLES_DIR / "roster.json"
CACHE_DIR = SAMPLES_DIR / "ocr_cache"
SYNTHETIC_CACHE_DIR = CACHE_DIR / "synthetic"
ROSTER_CACHE_DIR = CACHE_DIR / "roster"
RENAME_FIXTURES = ROOT / "tests" / "fixtures" / "name_renames.json"

# Truth "kind" -> the metric each truth value is stored as (member cards
# carry two: HQLevel and Power, or just ArenaPower for arena).
_LEADERBOARD_METRIC = {
    "power": "Power",
    "kills": "Kills",
    "versus": "VersusPoints",
    "tech": "TechContribution",
}
_CARD_POWER_METRIC = {"general": "Power", "arena": "ArenaPower"}


# --------------------------------------------------------------------------
# Data
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class ReadRow:
    """One extracted metric row, as the OCR pipeline hands it to ingest."""

    player: str
    metric: str
    value: float
    # Roster prompt only: the known member the model says this row is, and
    # whether the reply had its own "read" (without one, ``player`` is the
    # model's pick and the claim can't be checked).
    model_match: str | None = None
    has_read: bool = True


@dataclass(frozen=True)
class MatchRequest:
    """Everything a matcher may use for one screenshot.

    ``roster`` is what ``Database.player_name_counts`` returns (name -> rows).
    ``last_values`` is each stored player's latest value per metric, for
    matchers that check value continuity; ``reconcile_names`` ignores it.
    """

    kind: str
    reads: tuple[ReadRow, ...]
    roster: Mapping[str, int]
    last_values: Mapping[str, Mapping[str, float]] = field(default_factory=dict)

    @property
    def read_names(self) -> list[str]:
        return list(dict.fromkeys(r.player for r in self.reads))

    @property
    def model_matches(self) -> dict[str, str]:
        return {r.player: r.model_match for r in self.reads if r.model_match}


@dataclass(frozen=True)
class Outcome:
    """A matcher's decision for one read name, normalised."""

    final: str
    tier: str | None = None
    suggestion: str | None = None


@dataclass
class Roster:
    players: dict[str, int]
    left_out: list[str]
    decoys: dict[str, str]  # decoy name -> the true name it imitates
    last_values: dict[str, dict[str, float]]

    @classmethod
    def load(cls, path: Path = ROSTER_PATH) -> Roster:
        data = json.loads(path.read_text(encoding="utf-8"))
        return cls(
            players={str(k): int(v) for k, v in data["players"].items()},
            left_out=list(data.get("left_out", [])),
            decoys={d["name"]: d["looks_like"] for d in data.get("decoys", [])},
            last_values=data.get("last_values", {}),
        )

    def decoys_only(self) -> Roster:
        """This roster without each true name that a decoy shares a match key
        with (case or look-alike decoys): those players read as new, and only
        the decoy is there to be wrongly merged into."""
        dropped = {
            like for decoy, like in self.decoys.items() if match_key(decoy) == match_key(like)
        }
        return Roster(
            players={n: c for n, c in self.players.items() if n not in dropped},
            left_out=[*self.left_out, *sorted(dropped)],
            decoys=self.decoys,
            last_values={n: v for n, v in self.last_values.items() if n not in dropped},
        )


@dataclass(frozen=True)
class TruthRow:
    player: str
    # Metric -> value, in the same units the pipeline stores.
    values: Mapping[str, float]


@dataclass
class Sample:
    stem: str
    image: Path
    kind: str
    truth: list[TruthRow]

    @property
    def cache_name(self) -> str:
        return f"{self.stem}.json"


def load_samples(samples_dir: Path = SAMPLES_DIR) -> list[Sample]:
    """Every ``<stem>.truth.json`` beside its image, in name order."""
    samples: list[Sample] = []
    for path in sorted(samples_dir.glob("*.truth.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        kind = data["kind"]
        rows: list[TruthRow] = []
        for row in data["rows"]:
            if kind in _CARD_POWER_METRIC:
                values = {_CARD_POWER_METRIC[kind]: float(row["power"])}
                if kind == "general":
                    values["HQLevel"] = float(row["hq"])
            else:
                values = {_LEADERBOARD_METRIC[kind]: float(row["value"])}
            rows.append(TruthRow(row["player"], values))
        stem = path.name.removesuffix(".truth.json")
        samples.append(Sample(stem, samples_dir / data["image"], kind, rows))
    return samples


def load_cached_reads(cache_dir: Path, sample: Sample) -> list[ReadRow] | None:
    path = cache_dir / sample.cache_name
    if not path.is_file():
        return None
    data = json.loads(path.read_text(encoding="utf-8"))
    return [_read_row(r) for r in data["rows"]]


def _read_row(r: Mapping[str, Any]) -> ReadRow:
    return ReadRow(
        r["player"],
        r["metric"],
        float(r["value"]),
        r.get("model_match"),
        r.get("read_name", r["player"]) is not None,
    )


# --------------------------------------------------------------------------
# Matchers
# --------------------------------------------------------------------------

Matcher = Callable[[MatchRequest], Mapping[str, Any]]


def _baseline(request: MatchRequest) -> Mapping[str, Any]:
    """Today's ingest path: ``reconcile_names`` per screenshot."""
    return reconcile_names(request.read_names, request.roster)


def _scored(request: MatchRequest) -> Mapping[str, Any]:
    """The auto_names matcher (``match_names``) with value continuity."""
    values: dict[str, dict[str, float]] = {}
    for row in request.reads:
        values.setdefault(row.player, {})[row.metric] = row.value
    matches = match_names(
        request.read_names,
        request.roster,
        model_matches=request.model_matches,
        values=values,
        last_values=request.last_values,
    )
    return {
        read: {
            "final_name": m.final,
            "tier": m.tier,
            "suggestion": m.candidate if m.kind == "suggest" else None,
        }
        for read, m in matches.items()
    }


# Register new matchers here.
MATCHERS: dict[str, Matcher] = {
    "baseline": _baseline,
    "scored": _scored,
}


def resolve_matcher(spec: str) -> Matcher:
    """A registered name, or ``package.module:function`` imported on demand."""
    if spec in MATCHERS:
        return MATCHERS[spec]
    if ":" in spec:
        module_name, _, attr = spec.partition(":")
        return getattr(importlib.import_module(module_name), attr)
    raise ValueError(f"unknown matcher {spec!r}; known: {', '.join(sorted(MATCHERS))}")


def _field(value: Any, *names: str) -> Any:
    for name in names:
        if isinstance(value, Mapping) and name in value:
            return value[name]
        if not isinstance(value, Mapping) and hasattr(value, name):
            return getattr(value, name)
    return None


def normalize_outcome(read: str, value: Any) -> Outcome:
    """
    Accept the shapes a matcher might return for one read name.

    - missing / ``None``: unmapped, kept as read (what ``reconcile_names``
      means by leaving a name out of its dict);
    - a string: the final name;
    - a tuple ``(final_name, tier, ...)``, as the plan's matcher output;
    - a mapping or object with ``final_name``/``name``/``player``, and
      optionally ``tier`` and ``suggestion``/``suggested``. A suggestion is a
      stored name offered for review while the row stays under ``final``.
    """
    if value is None:
        return Outcome(read)
    if isinstance(value, str):
        return Outcome(value)
    if isinstance(value, tuple | list):
        final = value[0] if value else None
        tier = value[1] if len(value) > 1 else None
        return Outcome(final or read, None if tier is None else str(tier))
    final = _field(value, "final_name", "final", "name", "player")
    tier = _field(value, "tier")
    suggestion = _field(value, "suggestion", "suggested")
    return Outcome(
        str(final) if final else read,
        None if tier is None else str(tier),
        str(suggestion) if suggestion else None,
    )


# --------------------------------------------------------------------------
# Alignment and scoring
# --------------------------------------------------------------------------


def align(truth: list[TruthRow], reads: list[ReadRow]) -> list[tuple[TruthRow, str | None]]:
    """
    Pair each truth row with the read name for the same on-screen row.

    Values identify rows far more reliably than names (the thing being
    measured), so pair on an exact value first, then fall back to the most
    similar remaining name. Truth rows the OCR missed pair with ``None``.
    """
    by_player: dict[str, dict[str, float]] = {}
    for r in reads:
        by_player.setdefault(r.player, {})[r.metric] = r.value
    remaining = dict(by_player)
    pairs: dict[int, str] = {}
    for i, row in enumerate(truth):
        for name, values in remaining.items():
            if any(values.get(m) == v for m, v in row.values.items() if m != "HQLevel"):
                pairs[i] = name
                del remaining[name]
                break
    for i, row in enumerate(truth):
        if i in pairs or not remaining:
            continue
        key = lookalike_key(row.player)
        best = max(
            remaining,
            key=lambda n: difflib.SequenceMatcher(None, key, lookalike_key(n)).ratio(),
        )
        if difflib.SequenceMatcher(None, key, lookalike_key(best)).ratio() >= 0.5:
            pairs[i] = best
            del remaining[best]
    return [(row, pairs.get(i)) for i, row in enumerate(truth)]


@dataclass
class RowResult:
    truth: str
    read: str | None
    final: str | None
    tier: str | None
    suggestion: str | None
    in_roster: bool
    verdict: str  # correct | false_merge | ocr_collision | split | new_kept | missed | misread_new
    model_match: str | None = None
    has_read: bool = True


@dataclass
class SampleReport:
    stem: str
    kind: str
    rows: list[RowResult] = field(default_factory=list)
    phantoms: list[str] = field(default_factory=list)
    # The model's claims naming a roster member who isn't on this screenshot.
    offscreen_claims: list[tuple[str, str]] = field(default_factory=list)
    error: str | None = None

    def counts(self) -> Counter[str]:
        return Counter(r.verdict for r in self.rows)


def classify(truth: str, read: str | None, outcome: Outcome | None, roster: Mapping[str, int]) -> str:
    in_roster = truth in roster
    if read is None or outcome is None:
        return "missed"
    final = outcome.final
    if final == truth:
        return "correct"
    if final in roster:
        # Mapped onto someone else. If the read itself already spelled a
        # different stored player exactly, the OCR collided; no name matcher
        # can see that, so keep it apart from matcher-made merges.
        return "ocr_collision" if final == read else "false_merge"
    if in_roster:
        return "split"
    # A new player kept out of the roster but with a misread spelling.
    return "misread_new"


def evaluate_sample(
    sample: Sample,
    reads: list[ReadRow],
    roster: Roster,
    matcher: Matcher,
) -> SampleReport:
    report = SampleReport(sample.stem, sample.kind)
    request = MatchRequest(
        kind=sample.kind,
        reads=tuple(reads),
        roster=roster.players,
        last_values=roster.last_values,
    )
    raw = matcher(request)
    outcomes = {name: normalize_outcome(name, raw.get(name)) for name in request.read_names}
    aligned = align(sample.truth, reads)
    used = {read for _, read in aligned if read is not None}
    report.phantoms = [n for n in request.read_names if n not in used]
    claims = request.model_matches
    no_read = {r.player for r in reads if not r.has_read}
    on_screen = {row.player for row in sample.truth}
    report.offscreen_claims = [
        (read, claim) for read, claim in claims.items() if claim not in on_screen
    ]
    for row, read in aligned:
        outcome = outcomes.get(read) if read is not None else None
        verdict = classify(row.player, read, outcome, roster.players)
        report.rows.append(
            RowResult(
                truth=row.player,
                read=read,
                final=outcome.final if outcome else None,
                tier=outcome.tier if outcome else None,
                suggestion=outcome.suggestion if outcome else None,
                in_roster=row.player in roster.players,
                verdict=verdict,
                model_match=claims.get(read) if read is not None else None,
                has_read=read not in no_read,
            )
        )
    return report


@dataclass
class Summary:
    rows: int = 0
    correct: int = 0
    false_merges: int = 0
    ocr_collisions: int = 0
    splits: int = 0
    missed: int = 0
    phantoms: int = 0
    new_total: int = 0
    new_kept: int = 0
    should_match: int = 0
    suggested: int = 0
    suggested_right: int = 0
    tiers: Counter[str] = field(default_factory=Counter)
    # Roster prompt: the model's "player" claims on rows OCR read.
    claims: int = 0
    claims_right: int = 0
    claims_wrong: int = 0
    claims_offscreen: int = 0  # claimed someone not on the screenshot
    new_forced: int = 0  # a new player (not in the roster) claimed as someone stored
    no_read: int = 0  # reply had no separate "read" for the row

    @property
    def scored(self) -> int:
        """Rows the OCR actually read (missed rows say nothing about names)."""
        return self.rows - self.missed

    @property
    def accuracy(self) -> float:
        return self.correct / self.scored if self.scored else 0.0

    @property
    def false_merge_rate(self) -> float:
        return self.false_merges / self.scored if self.scored else 0.0

    @property
    def new_recall(self) -> float:
        return self.new_kept / self.new_total if self.new_total else 1.0

    @property
    def suggestion_rate(self) -> float:
        return self.suggested / self.scored if self.scored else 0.0

    def as_dict(self) -> dict[str, Any]:
        out = asdict(self)
        out["tiers"] = dict(self.tiers)
        out.update(
            scored=self.scored,
            accuracy=round(self.accuracy, 4),
            false_merge_rate=round(self.false_merge_rate, 4),
            new_recall=round(self.new_recall, 4),
            suggestion_rate=round(self.suggestion_rate, 4),
        )
        return out


def summarize(reports: Iterable[SampleReport]) -> Summary:
    s = Summary()
    for report in reports:
        s.phantoms += len(report.phantoms)
        s.claims_offscreen += len(report.offscreen_claims)
        for r in report.rows:
            s.rows += 1
            if r.verdict == "missed":
                s.missed += 1
                continue
            s.no_read += not r.has_read
            if r.model_match is not None:
                s.claims += 1
                s.claims_right += r.model_match == r.truth
                s.claims_wrong += r.model_match != r.truth
                s.new_forced += not r.in_roster
            s.correct += r.verdict == "correct"
            s.false_merges += r.verdict == "false_merge"
            s.ocr_collisions += r.verdict == "ocr_collision"
            s.splits += r.verdict == "split"
            if r.in_roster:
                s.should_match += 1
            else:
                s.new_total += 1
                # Recall: the new player wasn't folded into anyone stored.
                s.new_kept += r.verdict in {"correct", "misread_new"}
            if r.tier is not None:
                s.tiers[r.tier] += 1
            if r.suggestion is not None:
                s.suggested += 1
                s.suggested_right += r.suggestion == r.truth
    return s


def evaluate(
    reads_by_sample: Mapping[str, list[ReadRow] | None],
    matcher: Matcher,
    *,
    samples: list[Sample] | None = None,
    roster: Roster | None = None,
) -> list[SampleReport]:
    samples = samples if samples is not None else load_samples()
    roster = roster or Roster.load()
    reports: list[SampleReport] = []
    for sample in samples:
        reads = reads_by_sample.get(sample.stem)
        if reads is None:
            reports.append(SampleReport(sample.stem, sample.kind, error="no OCR reads"))
            continue
        reports.append(evaluate_sample(sample, reads, roster, matcher))
    return reports


def evaluate_cache(
    matcher: Matcher | str = "baseline",
    cache_dir: Path = CACHE_DIR,
) -> list[SampleReport]:
    """Offline eval of ``matcher`` on a reply cache (what the tests use)."""
    if isinstance(matcher, str):
        matcher = resolve_matcher(matcher)
    samples = load_samples()
    reads = {s.stem: load_cached_reads(cache_dir, s) for s in samples}
    return evaluate(reads, matcher, samples=samples)


# --------------------------------------------------------------------------
# OCR (--record / --live)
# --------------------------------------------------------------------------


def local_base_url(configured: str) -> str:
    """host.docker.internal only resolves inside Docker; use loopback outside it."""
    from urllib.parse import urlsplit, urlunsplit

    override = os.getenv("OCR_VISION_TEST_BASE_URL", "").strip()
    if override:
        return override
    parts = urlsplit(configured)
    if parts.hostname == "host.docker.internal" and not Path("/.dockerenv").exists():
        netloc = parts.netloc.replace("host.docker.internal", "127.0.0.1")
        return urlunsplit(parts._replace(netloc=netloc))
    return configured


def make_ocr(base_url: str | None = None) -> Any:
    from bot.config import load_vision_env  # also loads .env
    from bot.ocr.pipeline import VisionOCR

    base, model, api_key, timeout = load_vision_env()
    return VisionOCR(
        base_url=base_url or local_base_url(base),
        model=model,
        api_key=api_key,
        timeout=timeout,
    )


def run_ocr(sample: Sample, ocr: Any, roster: list[str] | None = None) -> dict[str, Any]:
    """One live OCR call, through the same entry point the bot's ingest uses.

    ``roster`` is sent in the prompt (``--roster-hints``)."""
    from bot.ocr.pipeline import extract_metrics_from_image

    result = extract_metrics_from_image(
        sample.image, kind=sample.kind, ocr=ocr, roster=roster  # type: ignore[arg-type]
    )
    rows: list[dict[str, Any]] = []
    for m in result.metrics:
        row: dict[str, Any] = {"player": m.player_name, "metric": m.metric_type, "value": m.value}
        if roster:
            row.update(read_name=m.read_name, model_match=m.model_match)
        rows.append(row)
    data: dict[str, Any] = {
        "image": sample.image.name,
        "kind": sample.kind,
        "source": "live",
        "model": ocr.model,
        "recorded_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    if roster:
        data["prompt_roster"] = f"samples/roster.json players ({len(roster)} names)"
    data.update(warnings=result.warnings, raw_text=result.raw_text, rows=rows)
    return data


# --------------------------------------------------------------------------
# Output
# --------------------------------------------------------------------------


def _pct(x: float) -> str:
    return f"{x * 100:5.1f}%"


def print_report(reports: list[SampleReport], *, verbose: bool) -> Summary:
    width = max(len(r.stem) for r in reports)
    header = f"{'sample':<{width}}  rows  acc     false-merge  splits  new-recall  missed  phantom"
    print(header)
    print("-" * len(header))
    for report in reports:
        if report.error:
            print(f"{report.stem:<{width}}  {report.error}")
            continue
        s = summarize([report])
        print(
            f"{report.stem:<{width}}  {s.scored:>4}  {_pct(s.accuracy)}  "
            f"{s.false_merges:>11}  {s.splits:>6}  "
            f"{s.new_kept:>4}/{s.new_total:<5}  {s.missed:>6}  {s.phantoms:>7}"
        )
    total = summarize(r for r in reports if not r.error)
    print("-" * len(header))
    print(
        f"{'overall':<{width}}  {total.scored:>4}  {_pct(total.accuracy)}  "
        f"{total.false_merges:>11}  {total.splits:>6}  "
        f"{total.new_kept:>4}/{total.new_total:<5}  {total.missed:>6}  {total.phantoms:>7}"
    )
    print()
    print(f"False-merge rate: {_pct(total.false_merge_rate)}  (gating metric, target 0)")
    if total.ocr_collisions:
        print(
            f"OCR collisions:   {total.ocr_collisions} (the read spelled another stored "
            "player exactly; outside any name matcher's reach)"
        )
    print(f"New-player recall: {_pct(total.new_recall)} ({total.new_kept}/{total.new_total})")
    print(f"Splits (stored player, left as new): {total.splits} of {total.should_match}")
    if total.tiers:
        shares = ", ".join(
            f"{tier}: {_pct(n / total.scored).strip()}" for tier, n in sorted(total.tiers.items())
        )
        print(f"Tier shares: {shares}")
        print(
            f"Suggestion rate: {_pct(total.suggestion_rate)} "
            f"({total.suggested_right}/{total.suggested} pointed at the right player)"
        )
    else:
        print("Tier shares / suggestions: not reported by this matcher")
    if total.claims or total.claims_offscreen or total.no_read:
        print(
            f"Model claims: {total.claims} on {total.scored} rows; "
            f"{total.claims_right} right, {total.claims_wrong} wrong "
            f"({total.new_forced} put a new player on a stored name); "
            f"{total.claims_offscreen} named someone not on screen"
        )
        if total.no_read:
            print(f"Rows without a separate read: {total.no_read}")

    problems = [
        (report.stem, row)
        for report in reports
        for row in report.rows
        if verbose or row.verdict != "correct"
    ]
    if problems or verbose:
        print()
        # Splits and misread new names are what later steps should fix; they
        # are expected for today's matcher, not failures of the harness.
        labels = {
            "correct": "ok",
            "false_merge": "FALSE MERGE",
            "ocr_collision": "ocr collision",
            "split": "split (expected to improve)",
            "misread_new": "new, misread (expected)",
            "missed": "not read by OCR",
        }
        for stem, row in problems:
            extra = f" tier={row.tier}" if row.tier else ""
            extra += f" suggest={row.suggestion!r}" if row.suggestion else ""
            if row.model_match is not None and row.model_match != row.truth:
                extra += f" model-claim={row.model_match!r}"
            print(
                f"  {stem}: {row.read!r} -> {row.final!r}, truth {row.truth!r}"
                f"  [{labels.get(row.verdict, row.verdict)}]{extra}"
            )
        for report in reports:
            for name in report.phantoms:
                print(f"  {report.stem}: read {name!r} matches no truth row [phantom]")
            for read, claim in report.offscreen_claims:
                print(f"  {report.stem}: read {read!r} claimed {claim!r}, who isn't on screen")
    return total


# --------------------------------------------------------------------------
# Rename detection (--renames)
# --------------------------------------------------------------------------


@dataclass
class RenameCaseResult:
    id: str
    mode: str
    expected: set[tuple[str, str]]  # (old, new)
    suggested: set[tuple[str, str]]

    @property
    def verdict(self) -> str:
        if self.mode == "bulk":
            # Upload-time detection leaves chains to the bulk clean-up (plan
            # step 6); anything it does suggest must still be right.
            if not self.suggested:
                return "left alone"
            return "partial" if self.suggested <= self.expected else "WRONG"
        if self.suggested == self.expected:
            return "ok"
        if self.suggested - self.expected:
            return "WRONG"
        return "missed"


def rename_case(case: Mapping[str, Any]) -> RenameCaseResult:
    """Run one fixture case the way ingest does: the current week is the
    batch, earlier weeks are stored; the matcher runs first and its new
    players (tier 7) go to the rename detector, with the channel's players
    missing from this week as candidates (Database.rename_candidates)."""
    current = case["current_week"]
    weeks: Mapping[str, Mapping[str, Mapping[str, float]]] = case["weeks"]
    batch = weeks[current]
    stored_weeks = sorted(w for w in weeks if w < current)
    counts: Counter[str] = Counter()
    last_values: dict[str, dict[str, float]] = {}
    for week in stored_weeks:
        for name, values in weeks[week].items():
            counts[name] += len(values)
            last_values.setdefault(name, {}).update(values)
    matches = match_names(list(batch), dict(counts), values=batch, last_values=last_values)
    new_reads = {read: batch[read] for read, m in matches.items() if m.kind == "new"}
    claimed = {m.final for m in matches.values()} | {
        m.candidate for m in matches.values() if m.kind == "suggest" and m.candidate
    }
    since = (date.fromisoformat(current) - timedelta(weeks=RENAME_WEEKS)).isoformat()
    window: dict[str, dict[str, float]] = {}
    last_seen: dict[str, str] = {}
    for week in stored_weeks:
        if week < since:
            continue
        for name, values in weeks[week].items():
            window.setdefault(name, {}).update(values)
            last_seen[name] = week
    candidates = [
        RenameCandidate(name, last_seen[name], values)
        for name, values in window.items()
        if name not in claimed
    ]
    found = detect_renames(new_reads, candidates)
    return RenameCaseResult(
        case["id"],
        case.get("mode", "ingest"),
        {(e["old"], e["new"]) for e in case["expected"]},
        {(s.old, s.new) for s in found.values()},
    )


def evaluate_renames(path: Path = RENAME_FIXTURES) -> list[RenameCaseResult]:
    data = json.loads(path.read_text(encoding="utf-8"))
    return [rename_case(case) for case in data["cases"]]


def rename_totals(results: Iterable[RenameCaseResult]) -> dict[str, int]:
    results = list(results)
    ingest = [r for r in results if r.mode != "bulk"]
    renames = [r for r in ingest if r.expected]
    near = [r for r in ingest if not r.expected]
    return {
        "renames": len(renames),
        "renames_found": sum(r.verdict == "ok" for r in renames),
        "near_misses": len(near),
        "near_misses_suggested": sum(bool(r.suggested) for r in near),
        "wrong": sum(r.verdict == "WRONG" for r in results),
        "chains": len(results) - len(ingest),
        "chains_left_alone": sum(r.verdict == "left alone" for r in results),
    }


@dataclass
class BulkCaseResult:
    id: str
    expected: set[tuple[str, str]]  # (old, new)
    suggested: set[tuple[str, str]]
    misreads: int  # misread pairs found (the fixtures have none)

    @property
    def verdict(self) -> str:
        if self.misreads or self.suggested - self.expected:
            return "WRONG"
        return "ok" if self.suggested == self.expected else "missed"


def evaluate_bulk(path: Path = RENAME_FIXTURES) -> list[BulkCaseResult]:
    """Every fixture case through the bulk clean-up's scanner, over the
    whole history (no current week): the same renames, chains collapsed."""
    data = json.loads(path.read_text(encoding="utf-8"))
    out = []
    for case in data["cases"]:
        result = scan_history(case["weeks"])
        out.append(
            BulkCaseResult(
                case["id"],
                {(e["old"], e["new"]) for e in case["expected"]},
                {(p.suggested, p.read) for p in result.renames},
                len(result.misreads),
            )
        )
    return out


def bulk_totals(results: Iterable[BulkCaseResult]) -> dict[str, int]:
    results = list(results)
    return {
        "cases": len(results),
        "ok": sum(r.verdict == "ok" for r in results),
        "missed": sum(r.verdict == "missed" for r in results),
        "wrong": sum(r.verdict == "WRONG" for r in results),
    }


def print_bulk_report(results: list[BulkCaseResult]) -> dict[str, int]:
    width = max(len(r.id) for r in results)
    for r in results:
        shown = ", ".join(f"{old} -> {new}" for old, new in sorted(r.suggested)) or "-"
        extra = f"  misreads: {r.misreads}" if r.misreads else ""
        print(f"{r.id:<{width}}  {r.verdict:<6}  suggested: {shown}{extra}")
    totals = bulk_totals(results)
    print()
    print(f"Bulk clean-up cases right: {totals['ok']}/{totals['cases']} (wrong: {totals['wrong']}, target 0)")
    return totals


def print_rename_report(results: list[RenameCaseResult]) -> dict[str, int]:
    width = max(len(r.id) for r in results)
    for r in results:
        shown = ", ".join(f"{old} -> {new}" for old, new in sorted(r.suggested)) or "-"
        print(f"{r.id:<{width}}  {r.mode:<6}  {r.verdict:<10}  suggested: {shown}")
    totals = rename_totals(results)
    print()
    print(f"True renames suggested: {totals['renames_found']}/{totals['renames']}")
    print(
        f"Near misses suggested:  {totals['near_misses_suggested']}/{totals['near_misses']}"
        " (target 0)"
    )
    print(f"Wrong suggestions:      {totals['wrong']} (target 0)")
    print(
        f"Chains left alone:      {totals['chains_left_alone']}/{totals['chains']}"
        " (the bulk clean-up's job)"
    )
    return totals


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--matcher",
        help=f"registered name ({', '.join(sorted(MATCHERS))}) or module:function "
        "(default baseline; scored with --roster-hints)",
    )
    parser.add_argument(
        "--cache",
        type=Path,
        help="OCR reply cache directory (default samples/ocr_cache, or "
        "samples/ocr_cache/roster with --roster-hints)",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--record", action="store_true", help="run the vision model and refresh the cache")
    mode.add_argument("--live", action="store_true", help="run the vision model now; don't touch the cache")
    parser.add_argument(
        "--roster-hints",
        action="store_true",
        help="send the roster in the OCR prompt (plan step 7), as OCR_ROSTER_HINTS does",
    )
    parser.add_argument(
        "--decoys-only",
        action="store_true",
        help="drop the true names that case/look-alike decoys imitate from the roster",
    )
    parser.add_argument(
        "--renames",
        action="store_true",
        help="score rename detection on tests/fixtures/name_renames.json (no OCR)",
    )
    parser.add_argument("--env", type=Path, help="load OCR_VISION_* from this .env file")
    parser.add_argument("--base-url", help="override OCR_VISION_BASE_URL")
    parser.add_argument("--json", action="store_true", help="print the overall summary as JSON")
    parser.add_argument("-v", "--verbose", action="store_true", help="list every row, not just problems")
    args = parser.parse_args(argv)

    if args.renames:
        totals = print_rename_report(evaluate_renames())
        print()
        print("Bulk clean-up (whole history, bot/utils/name_scan.py):")
        totals["bulk"] = print_bulk_report(evaluate_bulk())  # type: ignore[assignment]
        if args.json:
            print()
            print(json.dumps(totals, indent=2))
        return 0

    matcher_name = args.matcher or ("scored" if args.roster_hints else "baseline")
    try:
        matcher = resolve_matcher(matcher_name)
    except (ValueError, ImportError, AttributeError) as exc:
        parser.error(str(exc))

    samples = load_samples()
    roster = Roster.load()
    if args.decoys_only:
        roster = roster.decoys_only()
    prompt_roster = sorted(roster.players) if args.roster_hints else None
    cache_arg = args.cache or (ROSTER_CACHE_DIR if args.roster_hints else CACHE_DIR)
    cache_dir = cache_arg if cache_arg.is_absolute() else ROOT / cache_arg
    reads: dict[str, list[ReadRow] | None] = {}
    if args.record or args.live:
        from bot.config import DATASET_KINDS

        if args.env:
            from dotenv import load_dotenv

            load_dotenv(args.env, override=True)
        ocr = make_ocr(args.base_url)
        print(f"OCR server {ocr.base_url}, model {ocr.model}")
        if prompt_roster:
            print(f"Roster in the prompt: {len(prompt_roster)} names")
        for sample in samples:
            if sample.kind not in DATASET_KINDS:
                # No longer an upload dataset (power), so it can't be re-read;
                # its recorded names are still worth matching.
                reads[sample.stem] = load_cached_reads(cache_dir, sample)
                continue
            try:
                data = run_ocr(sample, ocr, prompt_roster)
            except Exception as exc:  # noqa: BLE001  (report every failure, keep going)
                print(f"  {sample.stem}: {type(exc).__name__}: {exc}", file=sys.stderr)
                reads[sample.stem] = None
                continue
            reads[sample.stem] = [_read_row(r) for r in data["rows"]]
            if args.record:
                cache_dir.mkdir(parents=True, exist_ok=True)
                path = cache_dir / sample.cache_name
                path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
                print(f"  recorded {path.relative_to(ROOT)} ({len(data['rows'])} rows)")
        print()
    else:
        reads = {s.stem: load_cached_reads(cache_dir, s) for s in samples}
        if not any(reads.values()):
            print(f"No cached OCR reads in {cache_dir}; run with --record first.", file=sys.stderr)
            return 1

    reports = evaluate(reads, matcher, samples=samples, roster=roster)
    source = "live" if args.live or args.record else cache_dir
    hints = "   roster hints: on" if args.roster_hints else ""
    hints += "   decoys only" if args.decoys_only else ""
    print(f"Matcher: {matcher_name}   reads: {source}{hints}\n")
    total = print_report(reports, verbose=args.verbose)
    if args.json:
        print()
        print(json.dumps(total.as_dict(), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
