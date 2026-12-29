"""Tests for matching OCR-read player names to stored players."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

# Allow `python tests/test_names.py` from repo root
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bot.cogs.ingest import Ingest  # noqa: E402
from bot.db import Database  # noqa: E402
from bot.ocr.pipeline import ExtractedMetric, OCRResult  # noqa: E402
from bot.utils.archive import ImageSource  # noqa: E402
from bot.utils.names import (  # noqa: E402
    AUTO_MIN,
    SUGGEST_MIN,
    applied_renames,
    lookalike_key,
    match_key,
    match_names,
    reconcile_names,
    similarity,
    suggested_names,
)
from bot.utils.tiers import Tiers  # noqa: E402


class ReconcileTests(unittest.TestCase):
    def test_case_and_symbol_misreads_map_to_stored_spelling(self) -> None:
        known = {"HaxOTeK": 12, "GuoGilla": 9, "S0FIA": 20}
        self.assertEqual(
            reconcile_names(["HaxOTEK", "Guogilla", "SOFIA"], known),
            {"HaxOTEK": "HaxOTeK", "Guogilla": "GuoGilla", "SOFIA": "S0FIA"},
        )

    def test_stray_backslash_variant(self) -> None:
        self.assertEqual(reconcile_names(["HaxOTE\\K"], {"HaxOTeK": 3}), {"HaxOTE\\K": "HaxOTeK"})

    def test_different_players_never_merge(self) -> None:
        known = {"Player1": 5, "Louis153": 4, "Vexx23": 4}
        self.assertEqual(reconcile_names(["Player2", "Louis154", "Vexx"], known), {})

    def test_new_player_kept(self) -> None:
        self.assertEqual(reconcile_names(["Brand New"], {"HaxOTeK": 3}), {})

    def test_most_used_spelling_wins_for_existing_duplicates(self) -> None:
        known = {"MeOW": 30, "MeOw": 2}
        self.assertEqual(reconcile_names(["meow"], known), {"meow": "MeOW"})

    def test_ambiguous_lookalike_is_left_alone(self) -> None:
        # "Ali" could be "A1i" or "Al1"; with two candidates, don't guess.
        self.assertEqual(reconcile_names(["Ail"], {"A1i": 3, "Al1": 3}), {})

    def test_target_already_on_screenshot_is_not_reused(self) -> None:
        # Both spellings on one screenshot are two players; don't fold one into the other.
        self.assertEqual(reconcile_names(["GuoGilla", "Guogilla"], {"GuoGilla": 9}), {})

    def test_two_reads_competing_for_one_target(self) -> None:
        self.assertEqual(reconcile_names(["guogilla", "GUOGILLA"], {"GuoGilla": 9}), {})

    def test_lookalike_key(self) -> None:
        self.assertEqual(lookalike_key("S0F1A"), lookalike_key("sofla"))
        self.assertEqual(lookalike_key("HaxOTE\\K"), lookalike_key("HaxOTeK"))
        self.assertNotEqual(lookalike_key("Player1"), lookalike_key("Player2"))


def _match(reads, known, **kwargs):
    return match_names(reads, known, **kwargs)


class SimilarityTests(unittest.TestCase):
    def test_ocr_confusions_cost_less_than_other_edits(self) -> None:
        for confused, plain, stored in (
            ("Bamey", "Barnes", "Barney"),  # rn -> m
            ("Vvarlord", "Varlord", "Warlord"),  # w -> vv
            ("Doudy", "Coudy", "Cloudy"),  # cl -> d
            ("Rob8ie", "Robxie", "Robbie"),  # b -> 8
            ("2igzag", "Xigzag", "Zigzag"),  # z -> 2
        ):
            with self.subTest(stored=stored):
                self.assertGreater(similarity(confused, stored), similarity(plain, stored))
                self.assertGreaterEqual(similarity(confused, stored), AUTO_MIN)

    def test_transposition_is_one_edit(self) -> None:
        self.assertAlmostEqual(similarity("Thunedr", "Thunder"), 1 - 1 / 7)

    def test_lookalike_key_is_unchanged(self) -> None:
        # reconcile_names and /admin duplicates depend on it; the new
        # confusions live in the edit cost, not the key.
        self.assertNotEqual(lookalike_key("Barney"), lookalike_key("Bamey"))
        self.assertNotEqual(lookalike_key("Robbie"), lookalike_key("Rob8ie"))


class MatchNamesTests(unittest.TestCase):
    KNOWN = {"GuoGilla": 9, "Thunderstrike": 6, "S0FIA": 20, "Player1": 8, "Vexx": 4}

    def test_tier1_exact(self) -> None:
        m = _match(["GuoGilla"], self.KNOWN)["GuoGilla"]
        self.assertEqual((m.final, m.tier, m.kind), ("GuoGilla", 1, "exact"))

    def test_tier2_alias(self) -> None:
        # The stored name is nothing like the read; only the alias links them.
        m = _match(["Gu0-G"], self.KNOWN, aliases={lookalike_key("Gu0-G"): "GuoGilla"})["Gu0-G"]
        self.assertEqual((m.final, m.tier, m.kind), ("GuoGilla", 2, "alias"))
        self.assertTrue(m.applied)

    def test_tier3_lookalike_matches_reconcile(self) -> None:
        reads = ["SOFIA", "guogilla"]
        matches = _match(reads, self.KNOWN)
        self.assertEqual({r: m.tier for r, m in matches.items()}, {"SOFIA": 3, "guogilla": 3})
        self.assertEqual(applied_renames(matches), reconcile_names(reads, self.KNOWN))

    def test_tier3_accents_and_letter_symbols(self) -> None:
        self.assertEqual(match_key("Wild Béard"), match_key("Wild Bèard"))
        self.assertEqual(match_key("HaxØTeK"), match_key("haxotek"))
        self.assertEqual(match_key("SEL£NE"), match_key("Selene"))
        self.assertNotEqual(lookalike_key("Juanitö"), lookalike_key("Juanito"))  # unchanged
        known = {"Wild Bèard": 7, "HaxØTeK": 5, "SEL£NE": 4}
        matches = _match(["Wild Béard", "HAXOTEK", "SELENE"], known)
        self.assertEqual(
            applied_renames(matches),
            {"Wild Béard": "Wild Bèard", "HAXOTEK": "HaxØTeK", "SELENE": "SEL£NE"},
        )
        self.assertEqual({m.tier for m in matches.values()}, {3})

    def test_tier3_shared_key_is_only_suggested(self) -> None:
        # Two stored players share a key: the most-used one may be the wrong one.
        known = {"KBeezCONC": 20, "kbeezconc": 2}
        m = _match(["KBeezConc"], known)["KBeezConc"]
        self.assertEqual((m.final, m.kind, m.candidate), ("KBeezConc", "suggest", "KBeezCONC"))
        accents = {"Juanito": 9, "Juanitö": 2, "Juanitó": 1}
        self.assertEqual(_match(["Juanitô"], accents)["Juanitô"].kind, "suggest")
        # An exact read is still exact.
        self.assertEqual(_match(["kbeezconc"], known)["kbeezconc"].kind, "exact")

    def test_tier3_shared_key_decided_by_values(self) -> None:
        known = {"KBeezCONC": 20, "kbeezconc": 2}
        last = {"KBeezCONC": {"Power": 65e6}, "kbeezconc": {"Power": 9e6}}
        values = {"KBeezConc": {"Power": 66e6}}
        m = _match(["KBeezConc"], known, values=values, last_values=last)["KBeezConc"]
        self.assertEqual((m.final, m.tier), ("KBeezCONC", 3))
        values = {"KBeezConc": {"Power": 9.2e6}}
        m = _match(["KBeezConc"], known, values=values, last_values=last)["KBeezConc"]
        self.assertEqual(m.final, "kbeezconc")

    def test_tier3_single_name_with_disagreeing_values_is_suggested(self) -> None:
        # A new "kbeezconc" beside a stored "KBeezCONC": one stored name shares
        # the key, but its values say it is someone else.
        known = {"KBeezCONC": 20}
        last = {"KBeezCONC": {"Power": 65e6, "Kills": 900_000}}
        for values, why in (
            ({"Power": 9e6}, "Power collapsed (conflict)"),
            ({"Power": 20e6}, "Power 70% off (doubt)"),
            ({"Kills": 41_000}, "Kills went down (conflict)"),
        ):
            with self.subTest(why):
                m = _match(["kbeezconc"], known, values={"kbeezconc": values}, last_values=last)[
                    "kbeezconc"
                ]
                self.assertEqual(
                    (m.final, m.tier, m.kind, m.candidate),
                    ("kbeezconc", 6, "suggest", "KBeezCONC"),
                )
        # A different value already stored for this week: two players.
        m = _match(
            ["kbeezconc"],
            known,
            values={"kbeezconc": {"Power": 64e6}},
            week_values={"KBeezCONC": {"Power": 66e6}},
        )["kbeezconc"]
        self.assertEqual(m.kind, "suggest")

    def test_tier3_single_name_agreeing_or_without_history_still_applies(self) -> None:
        known = {"KBeezCONC": 20}
        last = {"KBeezCONC": {"Power": 65e6}}
        agree = _match(
            ["kbeezconc"], known, values={"kbeezconc": {"Power": 66e6}}, last_values=last
        )["kbeezconc"]
        self.assertEqual((agree.final, agree.tier, agree.kind), ("KBeezCONC", 3, "lookalike"))
        for values in ({}, {"kbeezconc": {"VersusPoints": 5}}):
            with self.subTest(values=values):
                m = _match(["kbeezconc"], known, values=values, last_values=last)["kbeezconc"]
                self.assertEqual((m.final, m.kind), ("KBeezCONC", "lookalike"))
        # The Free matcher is unchanged: it merges whatever the values say.
        self.assertEqual(reconcile_names(["kbeezconc"], known), {"kbeezconc": "KBeezCONC"})

    def test_tier4_model_pick_close_to_its_read(self) -> None:
        m = _match(["Thundrstrke"], self.KNOWN, model_matches={"Thundrstrke": "Thunderstrike"})
        self.assertEqual((m["Thundrstrke"].final, m["Thundrstrke"].kind), ("Thunderstrike", "model"))

    def test_tier4_ignores_a_pick_far_from_the_read(self) -> None:
        # Small models force a roster name onto anything; the raw read decides.
        m = _match(["Brand New"], self.KNOWN, model_matches={"Brand New": "Thunderstrike"})
        self.assertEqual(m["Brand New"].kind, "new")
        m = _match(["Thundrstrke"], self.KNOWN, model_matches={"Thundrstrke": "Unknown"})
        self.assertNotEqual(m["Thundrstrke"].kind, "model")

    def test_tier4_numbered_names_only_suggested(self) -> None:
        m = _match(["Player2"], self.KNOWN, model_matches={"Player2": "Player1"})["Player2"]
        self.assertEqual((m.final, m.kind, m.candidate), ("Player2", "suggest", "Player1"))

    def test_tier5_fuzzy_auto(self) -> None:
        m = _match(["Thunderstrik"], self.KNOWN)["Thunderstrik"]
        self.assertEqual((m.final, m.tier, m.kind), ("Thunderstrike", 5, "fuzzy_auto"))
        self.assertGreaterEqual(m.score, AUTO_MIN)

    def test_tier6_suggest_saves_under_read(self) -> None:
        m = _match(["Guogila"], self.KNOWN)["Guogila"]
        self.assertEqual((m.final, m.tier, m.kind, m.candidate), ("Guogila", 6, "suggest", "GuoGilla"))
        self.assertTrue(SUGGEST_MIN <= m.score < AUTO_MIN)
        self.assertEqual(suggested_names({"Guogila": m}), {"Guogila": "GuoGilla"})

    def test_tier6_narrow_lead(self) -> None:
        known = {"Thunderstrike": 5, "Thunderstrika": 5}
        m = _match(["Thunderstrik"], known)["Thunderstrik"]
        self.assertEqual(m.kind, "suggest")
        self.assertIsNotNone(m.runner_up)

    def test_tier7_new_player(self) -> None:
        m = _match(["Brand New"], self.KNOWN)["Brand New"]
        self.assertEqual((m.final, m.tier, m.kind), ("Brand New", 7, "new"))

    def test_numbered_players_never_merge(self) -> None:
        known = {"Player1": 5, "Louis153": 4, "Vexx23": 4}
        last = {"Player1": {"Power": 40e6}, "Louis153": {"Power": 30e6}}
        values = {"Player2": {"Power": 41e6}, "Louis154": {"Power": 30e6}}
        matches = _match(
            ["Player2", "Louis154", "Vexx"], known, values=values, last_values=last
        )
        self.assertEqual(applied_renames(matches), {})
        self.assertEqual(matches["Vexx"].kind, "new")

    def test_added_or_dropped_number_never_merges(self) -> None:
        # A new player one digit away from a stored one (an alt, say).
        m = _match(["zippyfinny"], {"zippyfinny2": 3})["zippyfinny"]
        self.assertEqual((m.final, m.kind), ("zippyfinny", "suggest"))

    def test_power_far_from_the_candidate_only_suggests(self) -> None:
        # A one-letter-different new player: GRACEofBUFFALO's Power is 18.2M,
        # the read's 33.6M. Not impossible growth, but no basis for a merge.
        last = {"GRACEofBUFFALO": {"Power": 18.2e6}}
        values = {"TRACEofBUFFALO": {"Power": 33.6e6}}
        m = _match(["TRACEofBUFFALO"], {"GRACEofBUFFALO": 1}, values=values, last_values=last)
        self.assertEqual(m["TRACEofBUFFALO"].kind, "suggest")
        m = _match(["TRACEofBUFFALO"], {"GRACEofBUFFALO": 1})  # no values: a clear lead
        self.assertEqual(m["TRACEofBUFFALO"].kind, "fuzzy_auto")

    def test_short_names_never_fuzzy(self) -> None:
        matches = _match(["Vex", "Vexy", "Abce"], {"Vexx": 4, "Abcd": 4})
        self.assertEqual({m.kind for m in matches.values()}, {"new"})

    def test_target_read_exactly_elsewhere_in_batch_is_taken(self) -> None:
        matches = _match(["Thunderstrike", "Thunderstrik"], self.KNOWN)
        self.assertEqual(matches["Thunderstrik"].kind, "new")
        self.assertEqual(matches["Thunderstrik"].candidate, "Thunderstrike")

    def test_two_reads_competing_both_suggested(self) -> None:
        matches = _match(["Thunderstrik", "Thunderstrke"], self.KNOWN)
        self.assertEqual({m.kind for m in matches.values()}, {"suggest"})
        self.assertEqual({m.final for m in matches.values()}, {"Thunderstrik", "Thunderstrke"})

    def test_suggestion_for_a_name_another_read_took_is_dropped(self) -> None:
        known = {"DragonSlayer": 5}
        matches = _match(["DragonSlayr", "Dragonsla"], known)
        self.assertEqual(matches["DragonSlayr"].final, "DragonSlayer")
        self.assertEqual(matches["Dragonsla"].kind, "new")

    def test_negative_alias_blocks_fuzzy_tiers(self) -> None:
        aliases = {lookalike_key("Thunderstrik"): None}
        matches = _match(
            ["Thunderstrik"],
            self.KNOWN,
            aliases=aliases,
            model_matches={"Thunderstrik": "Thunderstrike"},
        )
        self.assertEqual(matches["Thunderstrik"].kind, "new")
        # Case and look-alike matching (tier 3) still apply.
        aliases = {lookalike_key("guogilla"): None}
        self.assertEqual(_match(["guogilla"], self.KNOWN, aliases=aliases)["guogilla"].tier, 3)

    def test_continuity_promotes_a_close_suggestion(self) -> None:
        values = {"Guogila": {"Power": 48e6}}
        last = {"GuoGilla": {"Power": 47e6}, "Thunderstrike": {"Power": 10e6}}
        m = _match(["Guogila"], self.KNOWN, values=values, last_values=last)["Guogila"]
        self.assertEqual((m.final, m.kind), ("GuoGilla", "fuzzy_auto"))

    def test_continuity_demotes_power_jump_and_falling_kills(self) -> None:
        last = {"Thunderstrike": {"Power": 50e6, "Kills": 1_000}}
        for values in ({"Power": 500e6}, {"Kills": 900}):
            with self.subTest(values=values):
                m = _match(
                    ["Thunderstrik"], self.KNOWN, values={"Thunderstrik": values}, last_values=last
                )["Thunderstrik"]
                self.assertEqual((m.final, m.kind), ("Thunderstrik", "suggest"))

    def test_value_already_stored_this_week(self) -> None:
        week = {"Thunderstrike": {"Power": 50e6}}
        same = _match(
            ["Thunderstrik"], self.KNOWN, values={"Thunderstrik": {"Power": 50e6}}, week_values=week
        )
        self.assertEqual(same["Thunderstrik"].kind, "fuzzy_auto")  # a re-upload
        other = _match(
            ["Thunderstrik"], self.KNOWN, values={"Thunderstrik": {"Power": 61e6}}, week_values=week
        )
        self.assertEqual(other["Thunderstrik"].kind, "suggest")  # two players this week

    def test_absence_pool_promotes_sole_absent_candidate(self) -> None:
        known = {"DragonSlayer": 5, "GuoGilla": 9}
        values = {"Dragonsla": {"Power": 40e6}}
        last = {"DragonSlayer": {"Power": 41e6}, "GuoGilla": {"Power": 47e6}}
        m = _match(["Dragonsla", "GuoGilla"], known, values=values, last_values=last)
        self.assertEqual((m["Dragonsla"].final, m["Dragonsla"].kind), ("DragonSlayer", "fuzzy_auto"))
        self.assertLess(m["Dragonsla"].score, AUTO_MIN)

    def test_absence_pool_needs_agreement_and_a_sole_candidate(self) -> None:
        values = {"Dragonsla": {"Power": 40e6}}
        # No stored value to agree with: stays a suggestion.
        m = _match(["Dragonsla"], {"DragonSlayer": 5}, values=values)
        self.assertEqual(m["Dragonsla"].kind, "suggest")
        # Already uploaded this week: not missing from the batch.
        m = _match(
            ["Dragonsla"],
            {"DragonSlayer": 5},
            values=values,
            last_values={"DragonSlayer": {"Power": 41e6}},
            week_values={"DragonSlayer": {"HQLevel": 20}},
        )
        self.assertEqual(m["Dragonsla"].kind, "suggest")
        # Two candidates in range.
        known = {"DragonSlayer": 5, "DragonSlayez": 5}
        last = {"DragonSlayer": {"Power": 41e6}, "DragonSlayez": {"Power": 90e6}}
        m = _match(["Dragonsla"], known, values=values, last_values=last)
        self.assertEqual(m["Dragonsla"].kind, "suggest")


def _tiers(db: Database, *, enforced: bool) -> Tiers:
    return Tiers(db, enforced=enforced)


def _cog(db: Database, tiers: Tiers | None = None) -> Ingest:
    settings = SimpleNamespace(
        ocr_vision_base_url="http://x/v1",
        ocr_vision_model="m",
        ocr_vision_api_key="",
        ocr_vision_timeout=5.0,
        ocr_max_concurrency=1, ocr_images_per_upload=1,
    )
    bot = SimpleNamespace(settings=settings, db=db)
    if tiers is not None:
        bot.tiers = tiers
    return Ingest(bot)  # type: ignore[arg-type]


def _result(kind: str, *rows: tuple[str, str, float]) -> OCRResult:
    return OCRResult(
        kind=kind,
        metrics=[ExtractedMetric(name, metric, value) for name, metric, value in rows],
        raw_text="",
        warnings=[],
    )


def _images(n: int) -> list[ImageSource]:
    return [ImageSource(key=f"k{i}", filename=f"s{i}.png", data=b"") for i in range(n)]


W1, W2 = "2026-09-27", "2026-10-04"


class IngestMatchingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self._tmp.name) / "t.db")
        await self.db.connect()
        await self.db.upsert_metrics(
            "g",
            [
                (W1, "HaxOTeK", "Power", 47_000_000),
                (W1, "GuoGilla", "Power", 30_000_000),
                (W1, "Thunderstrike", "Power", 20_000_000),
            ],
            channel_id="c",
        )

    async def asyncTearDown(self) -> None:
        await self.db.close()
        self._tmp.cleanup()

    async def _ingest(self, cog: Ingest, *results: OCRResult, kind: str = "general") -> str:
        with patch("bot.cogs.ingest.extract_metrics_from_image", side_effect=list(results)):
            return await cog._process_attachments(_images(len(results)), kind, W2, "g", "c")

    async def _names(self) -> dict[str, int]:
        return await self.db.player_name_counts("g", "c")

    async def test_misread_name_saved_under_existing_player(self) -> None:
        summary = await self._ingest(
            _cog(self.db),
            _result("general", ("HaxOTEK", "HQLevel", 21), ("HaxOTEK", "Power", 48_800_000)),
            kind="general",
        )
        self.assertIn("🔤 matched `HaxOTEK` → `HaxOTeK`", summary)
        self.assertEqual((await self._names())["HaxOTeK"], 3)

    async def test_fuzzy_match_and_suggestion(self) -> None:
        summary = await self._ingest(
            _cog(self.db),
            _result("general", ("Thunderstrik", "Power", 21e6), ("Guogila", "Power", 90e6)),
        )
        self.assertIn("🔤 matched `Thunderstrik` → `Thunderstrike`", summary)
        self.assertIn("❓ `Guogila` may be `GuoGilla`", summary)
        names = await self._names()
        self.assertEqual((names["Thunderstrike"], names["Guogila"]), (2, 1))

    async def test_refused_values_are_listed_not_saved(self) -> None:
        bad = [f"Not saved: Power for P{n}: too low" for n in range(7)]
        summary = await self._ingest(_cog(self.db), OCRResult("general", [], "", bad))
        self.assertIn("⚠️ nothing saved", summary)
        self.assertIn("⚠️ Not saved: Power for P0", summary)
        self.assertIn("…and 2 more not saved", summary)

        count, notes, _ = await _cog(self.db)._ingest_pasted(
            "g", "c", "general", "GuoGilla,24,31.0\nHaxOTeK,24,48.8M", W2
        )
        self.assertEqual(count, 3)
        self.assertIn("Not saved: Power for GuoGilla", notes[0])

    async def test_one_to_one_across_the_whole_batch(self) -> None:
        # Per screenshot, the second image alone would fold "Guogilla" into
        # "GuoGilla". Across the batch, "GuoGilla" was read exactly on the
        # first image, so "Guogilla" is another player.
        summary = await self._ingest(
            _cog(self.db),
            _result("general", ("GuoGilla", "Power", 31e6)),
            _result("general", ("Guogilla", "Power", 5e6)),
        )
        self.assertNotIn("🔤", summary)
        names = await self._names()
        self.assertEqual((names["GuoGilla"], names["Guogilla"]), (2, 1))

    async def test_matches_listed_once_per_batch(self) -> None:
        summary = await self._ingest(
            _cog(self.db),
            _result("general", ("Thunderstrik", "Power", 21e6)),
            _result("general", ("Thunderstrik", "Power", 21e6)),
        )
        self.assertEqual(summary.count("🔤 matched `Thunderstrik`"), 2)  # per-file rollup + detail
        self.assertIn("✅ 2 saved", summary)

    async def test_free_plan_keeps_todays_matching_with_upsell(self) -> None:
        cog = _cog(self.db, _tiers(self.db, enforced=True))
        summary = await self._ingest(
            cog,
            _result("general", ("HaxOTEK", "Power", 48e6), ("Thunderstrik", "Power", 21e6)),
        )
        self.assertIn("🔤 matched `HaxOTEK` → `HaxOTeK`", summary)  # reconcile_names
        self.assertNotIn("`Thunderstrik` →", summary)
        self.assertIn("🔒 1 more name could have been matched", summary)
        self.assertIn("**Alliance** plan", summary.split("**Per file:**")[0])
        self.assertIn("Thunderstrik", await self._names())

    async def test_free_plan_without_misses_has_no_upsell(self) -> None:
        cog = _cog(self.db, _tiers(self.db, enforced=True))
        summary = await self._ingest(cog, _result("general", ("HaxOTEK", "Power", 48e6)))
        self.assertNotIn("🔒", summary)

    async def test_paid_plan_and_unenforced_tiers_get_matching(self) -> None:
        tiers = _tiers(self.db, enforced=True)
        await self.db.add_entitlement(
            "g", "mid", "gift", starts_at="2020-01-01 00:00:00", ends_at=None,
            granted_by="op", reason="test",
        )
        for cog in (_cog(self.db, tiers), _cog(self.db, _tiers(self.db, enforced=False))):
            with self.subTest(enforced=cog.bot.tiers.enforced):
                summary = await self._ingest(cog, _result("general", ("Thunderstrik", "Power", 21e6)))
                self.assertIn("🔤 matched `Thunderstrik` → `Thunderstrike`", summary)
                self.assertNotIn("🔒", summary)

    async def test_usage_counters(self) -> None:
        await self._ingest(
            _cog(self.db),
            _result("general", ("Thunderstrik", "Power", 21e6), ("Guogila", "Power", 90e6)),
        )
        usage = await self.db.usage_by_guild("2000-01-01")
        self.assertEqual((usage["g"]["names_auto"], usage["g"]["names_suggested"]), (1, 1))

    async def test_last_metric_values(self) -> None:
        await self.db.upsert_metrics(
            "g",
            [
                ("2026-07-05", "Old", "Power", 1),
                ("2026-09-20", "GuoGilla", "Power", 29e6),
                (W2, "GuoGilla", "Power", 99e6),  # this week: excluded
                (W1, "GuoGilla", "Kills", 5),
            ],
            channel_id="c",
        )
        await self.db.upsert_metrics("g", [(W1, "Elsewhere", "Power", 1)], channel_id="c2")
        last = await self.db.last_metric_values("g", "c", "Power", before_week=W2)
        self.assertEqual(
            last, {"Old": 1, "GuoGilla": 30e6, "HaxOTeK": 47e6, "Thunderstrike": 20e6}
        )
        recent = await self.db.last_metric_values(
            "g", "c", "Power", before_week=W2, since_week="2026-08-09"
        )
        self.assertNotIn("Old", recent)

    async def test_save_failure_is_reported_per_file(self) -> None:
        cog = _cog(self.db)
        with patch.object(
            self.db, "upsert_metrics", side_effect=RuntimeError("disk full")
        ), self.assertLogs("bot.cogs.ingest", "ERROR"):
            summary = await self._ingest(cog, _result("general", ("GuoGilla", "Power", 31e6)))
        self.assertIn("❌ 1 failed", summary)
        self.assertIn("**Saving failed**: `disk full`", summary)

    async def test_pasted_rows_are_matched(self) -> None:
        cog = _cog(self.db)
        count, notes, _ = await cog._ingest_pasted(
            "g", "c", "power", "Thunderstrik, 21000000\nGuogila, 90000000", W2
        )
        self.assertEqual(count, 2)
        self.assertEqual(
            notes,
            ["🔤 matched `Thunderstrik` → `Thunderstrike`", "❓ `Guogila` may be `GuoGilla`"],
        )
        self.assertEqual((await self._names())["Thunderstrike"], 2)

    async def test_pasted_rows_on_free_plan(self) -> None:
        cog = _cog(self.db, _tiers(self.db, enforced=True))
        count, notes, _ = await cog._ingest_pasted("g", "c", "power", "Thunderstrik, 21000000", W2)
        self.assertEqual(count, 1)
        self.assertEqual(len(notes), 1)
        self.assertTrue(notes[0].startswith("🔒 1 more name"))


if __name__ == "__main__":
    unittest.main()
