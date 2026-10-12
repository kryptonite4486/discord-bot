"""Offline name-matching eval (docs/name-matching-plan.md, Part 6).

Runs scripts/eval_names.py on the committed OCR reply caches with today's
matcher (``reconcile_names``) and checks the fixtures it relies on. Only what
the baseline can already do is asserted; splits and the other cases the scored
matcher should fix are reported by the script, not failed here.
"""

from __future__ import annotations

import importlib.util
import io
import json
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bot.utils.names import match_names, reconcile_names  # noqa: E402

FIXTURES = ROOT / "tests" / "fixtures"

_spec = importlib.util.spec_from_file_location("eval_names", ROOT / "scripts" / "eval_names.py")
assert _spec and _spec.loader
eval_names = importlib.util.module_from_spec(_spec)
sys.modules["eval_names"] = eval_names  # dataclasses resolve annotations via sys.modules
_spec.loader.exec_module(eval_names)

# Categories today's reconcile_names is built for.
BASELINE_CATEGORIES = {"case", "lookalike", "symbol"}


class GroundTruthTests(unittest.TestCase):
    def test_every_sample_image_has_truth_and_both_caches(self) -> None:
        samples = eval_names.load_samples()
        images = {
            p.name
            for p in eval_names.SAMPLES_DIR.iterdir()
            if p.suffix in {".png", ".webp", ".jpg"}
        }
        self.assertEqual({s.image.name for s in samples}, images)
        for sample in samples:
            with self.subTest(sample=sample.stem):
                self.assertTrue(sample.image.is_file())
                self.assertTrue(sample.truth)
                for cache in (eval_names.CACHE_DIR, eval_names.SYNTHETIC_CACHE_DIR):
                    self.assertIsNotNone(eval_names.load_cached_reads(cache, sample))

    def test_roster_shape(self) -> None:
        roster = eval_names.Roster.load()
        truth_names = {r.player for s in eval_names.load_samples() for r in s.truth}
        self.assertGreaterEqual(len(roster.players), 60)
        self.assertLessEqual(len(roster.players), 100)
        for name in roster.left_out:
            self.assertIn(name, truth_names)
            self.assertNotIn(name, roster.players)
        for decoy, like in roster.decoys.items():
            self.assertIn(decoy, roster.players)
            self.assertNotIn(decoy, truth_names)
            self.assertIn(like, truth_names)
        # Everything true and not deliberately left out is stored.
        self.assertEqual(truth_names - set(roster.left_out), truth_names & set(roster.players))


class BaselineEvalTests(unittest.TestCase):
    def _summary(self, cache: Path):
        reports = eval_names.evaluate_cache("baseline", cache)
        self.assertFalse([r.stem for r in reports if r.error])
        return eval_names.summarize(reports)

    def test_live_cache_has_no_false_merges(self) -> None:
        # Only the gating metric and recall: a re-recorded cache may read
        # names differently, but the baseline must still never merge wrongly.
        s = self._summary(eval_names.CACHE_DIR)
        self.assertEqual(s.false_merges, 0)
        self.assertEqual(s.new_recall, 1.0)

    def test_synthetic_cache_baseline_numbers(self) -> None:
        s = self._summary(eval_names.SYNTHETIC_CACHE_DIR)
        self.assertEqual(s.false_merges, 0)
        self.assertEqual(s.new_recall, 1.0)
        # Today's baseline: case/look-alike misreads fixed, the rest split.
        # These should only get better (fewer splits) with the scored matcher.
        self.assertEqual((s.scored, s.correct, s.splits), (36, 26, 7))

    def test_synthetic_lookalike_misreads_are_fixed(self) -> None:
        reports = eval_names.evaluate_cache("baseline", eval_names.SYNTHETIC_CACHE_DIR)
        by_read = {row.read: row for r in reports for row in r.rows}
        for read in ("SOFIA", "Space Cowboy", "EnemyHeIicopter", "KBeezConc", "lParzival1"):
            with self.subTest(read=read):
                self.assertEqual(by_read[read].verdict, "correct")

    def test_cli_runs_offline(self) -> None:
        out = io.StringIO()
        with redirect_stdout(out):
            code = eval_names.main(["--cache", str(eval_names.SYNTHETIC_CACHE_DIR)])
        self.assertEqual(code, 0)
        self.assertIn("False-merge rate:   0.0%", out.getvalue())
        self.assertIn("expected to improve", out.getvalue())

    def test_roster_hints_cache_offline(self) -> None:
        # Replies recorded with the roster in the prompt; scored by default.
        out = io.StringIO()
        with redirect_stdout(out):
            code = eval_names.main(["--roster-hints"])
        self.assertEqual(code, 0)
        text = out.getvalue()
        self.assertIn("Matcher: scored", text)
        self.assertIn("roster hints: on", text)
        self.assertIn("False-merge rate:   0.0%", text)
        self.assertIn("Model claims:", text)

    def test_roster_hints_claims_reach_the_matcher(self) -> None:
        reports = eval_names.evaluate_cache("scored", eval_names.ROSTER_CACHE_DIR)
        s = eval_names.summarize(reports)
        self.assertEqual(s.false_merges, 0)
        self.assertEqual(s.new_recall, 1.0)
        self.assertGreater(s.claims, 0)
        # The claim on a new player's row would be a forced match.
        self.assertEqual(s.new_forced, 0)

    def test_claim_scoring(self) -> None:
        sample = eval_names.Sample(
            "s", Path("s.png"), "power",
            [eval_names.TruthRow("Alice", {"Power": 1.0}), eval_names.TruthRow("Newbie", {"Power": 2.0})],
        )
        roster = eval_names.Roster({"Alice": 3, "Bob": 3}, ["Newbie"], {}, {})
        reads = [
            eval_names.ReadRow("Alice", "Power", 1.0, "Alice"),
            eval_names.ReadRow("Newbie", "Power", 2.0, "Bob"),
        ]
        report = eval_names.evaluate_sample(sample, reads, roster, eval_names.resolve_matcher("scored"))
        s = eval_names.summarize([report])
        self.assertEqual((s.claims, s.claims_right, s.claims_wrong, s.new_forced), (2, 1, 1, 1))
        self.assertEqual(report.offscreen_claims, [("Newbie", "Bob")])
        self.assertEqual(s.false_merges, 0)  # tier 4 rejected the far-off claim


class MatcherHookTests(unittest.TestCase):
    def test_tiered_matcher_outcomes_are_reported(self) -> None:
        # A stand-in for the scored matcher: tuples, mappings and suggestions.
        def tiered(request):
            out = {}
            for name in request.read_names:
                if name in request.roster:
                    out[name] = (name, "1", 1.0, None)
                else:
                    out[name] = {"final_name": name, "tier": "7"}
            out["Babylon4"] = {"final_name": "Babylon4", "tier": "6", "suggestion": "Babylon 4"}
            return out

        reports = eval_names.evaluate_cache(tiered, eval_names.SYNTHETIC_CACHE_DIR)
        s = eval_names.summarize(reports)
        self.assertEqual(s.false_merges, 0)
        self.assertEqual(s.suggested, 1)
        self.assertEqual(s.suggested_right, 1)
        self.assertEqual(sum(s.tiers.values()), s.scored)

    def test_false_merge_is_detected(self) -> None:
        def greedy(request):
            return {name: "Vexx22" for name in request.read_names if name == "Vexx23"}

        s = eval_names.summarize(eval_names.evaluate_cache(greedy, eval_names.CACHE_DIR))
        self.assertGreaterEqual(s.false_merges, 1)

    def test_import_hook(self) -> None:
        matcher = eval_names.resolve_matcher("bot.utils.names:reconcile_names")
        self.assertIs(matcher, reconcile_names)
        with self.assertRaises(ValueError):
            eval_names.resolve_matcher("nope")


class MisreadCorpusTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        data = json.loads((FIXTURES / "name_misreads.json").read_text(encoding="utf-8"))
        cls.cases = [c for c in data["cases"] if not c.get("uncertain")]

    def test_corpus_shape(self) -> None:
        self.assertGreater(len(self.cases), 50)
        categories = {c["category"] for c in self.cases}
        for needed in (
            "case", "lookalike", "symbol", "rn-m", "vv-w", "cl-d", "dropped",
            "added", "truncation", "must-not-merge",
        ):
            self.assertIn(needed, categories)
        self.assertTrue(any(c["source"] == "log" for c in self.cases))
        for c in self.cases:
            with self.subTest(read=c["read"]):
                self.assertIsInstance(c["stored_candidates"], dict)
                if c["expected"] is not None:
                    self.assertIn(c["expected"], c["stored_candidates"])

    def test_baseline_handles_case_lookalike_and_symbols(self) -> None:
        for c in self.cases:
            if c["category"] not in BASELINE_CATEGORIES:
                continue
            with self.subTest(read=c["read"]):
                got = reconcile_names([c["read"]], c["stored_candidates"]).get(c["read"])
                self.assertEqual(got, c["expected"])

    def test_baseline_never_maps_to_the_wrong_player(self) -> None:
        for c in self.cases:
            with self.subTest(read=c["read"]):
                got = reconcile_names([c["read"]], c["stored_candidates"]).get(c["read"])
                self.assertIn(got, {None, c["expected"]})


class ScoredMatcherTests(unittest.TestCase):
    """The auto_names matcher against the gating metric (plan Part 6): no
    false merges on the misread corpus or either OCR cache, and better than
    today's matcher."""

    def test_misread_corpus(self) -> None:
        data = json.loads((FIXTURES / "name_misreads.json").read_text(encoding="utf-8"))
        right = baseline = 0
        for case in data["cases"]:
            read, stored, expected = case["read"], case["stored_candidates"], case["expected"]
            m = match_names([read], stored)[read]
            got = m.final if m.applied else None
            with self.subTest(read=read):
                self.assertIn(got, {None, expected})
            if not case.get("uncertain"):
                right += got == expected
                baseline += reconcile_names([read], stored).get(read) == expected
        self.assertGreater(right, baseline)

    def test_ocr_caches(self) -> None:
        for cache in (eval_names.CACHE_DIR, eval_names.SYNTHETIC_CACHE_DIR):
            with self.subTest(cache=cache.name):
                scored = eval_names.summarize(eval_names.evaluate_cache("scored", cache))
                baseline = eval_names.summarize(eval_names.evaluate_cache("baseline", cache))
                self.assertEqual(scored.false_merges, 0)
                self.assertGreaterEqual(scored.accuracy, baseline.accuracy)

    def test_decoy_only_roster(self) -> None:
        # The true KBeezCONC / MiniAB are gone; only their case / look-alike
        # decoys are stored, with values far from theirs. The scored matcher
        # must not merge into them (tier 3 falls to a suggestion); the Free
        # matcher still does, by design.
        roster = eval_names.Roster.load().decoys_only()
        self.assertNotIn("KBeezCONC", roster.players)
        self.assertIn("kbeezconc", roster.players)
        self.assertIn("KBeezCONC", roster.left_out)
        samples = eval_names.load_samples()
        for cache in (eval_names.CACHE_DIR, eval_names.SYNTHETIC_CACHE_DIR):
            reads = {s.stem: eval_names.load_cached_reads(cache, s) for s in samples}
            with self.subTest(cache=cache.name):
                scored = eval_names.summarize(
                    eval_names.evaluate(
                        reads, eval_names.resolve_matcher("scored"), samples=samples, roster=roster
                    )
                )
                baseline = eval_names.summarize(
                    eval_names.evaluate(
                        reads, eval_names.resolve_matcher("baseline"), samples=samples, roster=roster
                    )
                )
                self.assertEqual(scored.false_merges, 0)
                self.assertEqual(scored.new_recall, 1.0)
                self.assertGreater(baseline.false_merges, 0)


class RenameFixtureTests(unittest.TestCase):
    def test_fixtures_are_consistent(self) -> None:
        data = json.loads((FIXTURES / "name_renames.json").read_text(encoding="utf-8"))
        cases = data["cases"]
        self.assertTrue(any(c["expected"] for c in cases))
        self.assertTrue(any(not c["expected"] for c in cases))
        for case in cases:
            with self.subTest(case=case["id"]):
                weeks = case["weeks"]
                current = weeks[case["current_week"]]
                self.assertEqual(max(weeks), case["current_week"])
                for s in case["expected"]:
                    # A rename's new name is in the latest week; the old name isn't.
                    self.assertIn(s["new"], current)
                    self.assertNotIn(s["old"], current)
                    self.assertTrue(any(s["old"] in w for w in weeks.values()))

    def test_rename_detection(self) -> None:
        results = eval_names.evaluate_renames()
        totals = eval_names.rename_totals(results)
        self.assertEqual(totals["renames_found"], totals["renames"])
        self.assertEqual(totals["near_misses_suggested"], 0)
        self.assertEqual(totals["wrong"], 0)
        # Upload-time detection leaves the chain to the bulk clean-up.
        self.assertEqual(totals["chains_left_alone"], totals["chains"])
        self.assertEqual((totals["renames"], totals["near_misses"], totals["chains"]), (5, 8, 1))

    def test_bulk_scan_of_the_rename_fixtures(self) -> None:
        # The bulk clean-up over each case's whole history: the same renames,
        # the chain collapsed to its newest name, nothing else.
        results = eval_names.evaluate_bulk()
        self.assertEqual(eval_names.bulk_totals(results), {"cases": 14, "ok": 14, "missed": 0, "wrong": 0})
        (chain,) = [r for r in results if r.id == "bulk-rename-chain"]
        self.assertEqual(chain.suggested, {("Tango", "Victor"), ("Uniform", "Victor")})

    def test_rename_cli(self) -> None:
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(eval_names.main(["--renames"]), 0)
        self.assertIn("True renames suggested: 5/5", out.getvalue())
        self.assertIn("Bulk clean-up cases right: 14/14", out.getvalue())


if __name__ == "__main__":
    unittest.main()
