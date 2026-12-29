"""In-game rename detection (docs/name-matching-plan.md Part 4, rollout step 5)."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import discord

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bot.cogs.ingest import Ingest, IngestReport, NameResolution  # noqa: E402
from bot.db import Database  # noqa: E402
from bot.ocr.pipeline import ExtractedMetric, OCRResult  # noqa: E402
from bot.utils import name_review as nr  # noqa: E402
from bot.utils.archive import ImageSource  # noqa: E402
from bot.utils.names import lookalike_key  # noqa: E402
from bot.utils.renames import (  # noqa: E402
    RENAME_TOLERANCE,
    RenameCandidate,
    detect_renames,
    rename_fit,
)
from bot.utils.tiers import Tiers  # noqa: E402

W0, W1, W2 = "2026-09-20", "2026-09-27", "2026-10-04"


def _cand(name: str, week: str = W1, **values: float) -> RenameCandidate:
    return RenameCandidate(name, week, values)


class RenameFitTests(unittest.TestCase):
    def test_member_card_hq_equal_or_plus_one(self) -> None:
        old = {"HQLevel": 24, "Power": 50e6}
        fit = rename_fit({"HQLevel": 24, "Power": 51e6}, old)
        self.assertIsNotNone(fit)
        assert fit is not None
        self.assertEqual(fit[1], ("Power", "HQLevel"))
        self.assertAlmostEqual(fit[0], 0.98)
        self.assertIsNotNone(rename_fit({"HQLevel": 25, "Power": 51e6}, old))
        self.assertIsNone(rename_fit({"HQLevel": 26, "Power": 51e6}, old))  # +2
        self.assertIsNone(rename_fit({"HQLevel": 23, "Power": 51e6}, old))  # HQ never drops

    def test_power_boundaries(self) -> None:
        old = {"Power": 100e6}
        edge = 100e6 * RENAME_TOLERANCE
        self.assertIsNotNone(rename_fit({"Power": 100e6 + edge}, old))
        self.assertIsNotNone(rename_fit({"Power": 100e6 - edge}, old))
        self.assertIsNone(rename_fit({"Power": 100e6 + edge + 1}, old))
        self.assertIsNone(rename_fit({"Power": 100e6 - edge - 1}, old))
        # A card's Power out of range rules it out even with the same HQ.
        self.assertIsNone(rename_fit({"HQLevel": 24, "Power": 58e6}, {"HQLevel": 24, "Power": 50e6}))

    def test_arena_power(self) -> None:
        self.assertIsNotNone(rename_fit({"ArenaPower": 10.5e6}, {"ArenaPower": 10e6}))
        self.assertIsNone(rename_fit({"ArenaPower": 12e6}, {"ArenaPower": 10e6}))

    def test_kills_never_lower(self) -> None:
        old = {"Kills": 400_000}
        self.assertIsNotNone(rename_fit({"Kills": 400_000}, old))
        self.assertIsNotNone(rename_fit({"Kills": 440_000}, old))
        self.assertIsNone(rename_fit({"Kills": 399_999}, old))
        self.assertIsNone(rename_fit({"Kills": 440_001}, old))

    def test_versus_and_tech_never_start_one(self) -> None:
        self.assertIsNone(rename_fit({"VersusPoints": 120_000}, {"VersusPoints": 120_000}))
        self.assertIsNone(rename_fit({"TechContribution": 5_000}, {"TechContribution": 5_000}))
        # HQ alone isn't evidence either.
        self.assertIsNone(rename_fit({"HQLevel": 24}, {"HQLevel": 24}))
        # Nothing in common.
        self.assertIsNone(rename_fit({"Power": 50e6}, {"Kills": 50e6}))

    def test_versus_neither_helps_nor_hurts_another_signal(self) -> None:
        old = {"Power": 50e6, "VersusPoints": 10_000}
        fit = rename_fit({"Power": 50.5e6, "VersusPoints": 400_000}, old)
        self.assertIsNotNone(fit)
        assert fit is not None
        self.assertEqual(fit[1], ("Power",))

    def test_every_compared_metric_must_fit(self) -> None:
        old = {"Power": 50e6, "Kills": 400_000}
        self.assertIsNotNone(rename_fit({"Power": 51e6, "Kills": 401_000}, old))
        self.assertIsNone(rename_fit({"Power": 51e6, "Kills": 300_000}, old))


class DetectRenamesTests(unittest.TestCase):
    def test_single_fit_is_suggested(self) -> None:
        found = detect_renames(
            {"IceQueen": {"HQLevel": 24, "Power": 57.2e6}},
            [_cand("GuoGilla", HQLevel=24, Power=56.1e6), _cand("Small", HQLevel=15, Power=6e6)],
        )
        (s,) = found.values()
        self.assertEqual((s.new, s.old), ("IceQueen", "GuoGilla"))
        self.assertGreater(s.score, 0.9)

    def test_two_candidates_for_one_read_is_ambiguous(self) -> None:
        found = detect_renames(
            {"Charlie": {"Power": 50.8e6}},
            [_cand("Alpha", Power=50e6), _cand("Bravo", Power=51e6)],
        )
        self.assertEqual(found, {})

    def test_two_reads_for_one_candidate_is_ambiguous(self) -> None:
        found = detect_renames(
            {"Echo": {"Power": 45.5e6}, "Foxtrot": {"Power": 44.6e6}},
            [_cand("Delta", Power=45e6)],
        )
        self.assertEqual(found, {})

    def test_a_read_competing_elsewhere_blocks_the_shared_candidate(self) -> None:
        # Echo fits Delta and Golf; Foxtrot only Golf. Neither is clear-cut.
        found = detect_renames(
            {"Echo": {"Power": 45e6}, "Foxtrot": {"Power": 48e6}},
            [_cand("Delta", Power=43e6), _cand("Golf", Power=46.5e6)],
        )
        self.assertEqual(found, {})

    def test_unrelated_joiner_does_not_spoil_a_rename(self) -> None:
        found = detect_renames(
            {"Romeo": {"HQLevel": 25, "Power": 67e6}, "Sierra": {"HQLevel": 15, "Power": 6.2e6}},
            [_cand("Quebec", HQLevel=25, Power=66e6)],
        )
        self.assertEqual({r: s.old for r, s in found.items()}, {"Romeo": "Quebec"})

    def test_versus_only_batch_suggests_nothing(self) -> None:
        found = detect_renames(
            {"November": {"VersusPoints": 121_000}}, [_cand("Mike", VersusPoints=120_000)]
        )
        self.assertEqual(found, {})

    def test_rejected_pair_and_negative_alias_are_skipped(self) -> None:
        reads = {"Charlie": {"Power": 50.8e6}}
        cands = [_cand("Alpha", Power=50e6), _cand("Bravo", Power=51e6)]
        # "Different player" for Charlie/Alpha leaves Bravo as the only fit.
        found = detect_renames(reads, cands, rejected={lookalike_key("Charlie"): {"Alpha"}})
        self.assertEqual({r: s.old for r, s in found.items()}, {"Charlie": "Bravo"})
        both = {lookalike_key("Charlie"): {"Alpha", "Bravo"}}
        self.assertEqual(detect_renames(reads, cands, rejected=both), {})
        # A negative alias: this read is nobody stored.
        self.assertEqual(
            detect_renames(reads, cands[:1], aliases={lookalike_key("Charlie"): None}), {}
        )

    def test_consolidated_candidate_is_excluded(self) -> None:
        # Alpha's key already aliases to Bravo (an accepted rename): not a candidate.
        reads = {"Charlie": {"Power": 50.8e6}}
        cands = [_cand("Alpha", Power=50e6), _cand("Bravo", Power=51e6)]
        found = detect_renames(reads, cands, aliases={lookalike_key("Alpha"): "Bravo"})
        self.assertEqual({r: s.old for r, s in found.items()}, {"Charlie": "Bravo"})

    def test_chain_without_a_link_is_left_alone(self) -> None:
        reads = {"Victor": {"HQLevel": 24, "Power": 43.8e6}}
        cands = [
            _cand("Tango", W0, HQLevel=23, Power=41e6),
            _cand("Uniform", W1, HQLevel=24, Power=42.5e6),
        ]
        self.assertEqual(detect_renames(reads, cands), {})
        # An open Tango -> Uniform rename links them: only the newest is offered.
        found = detect_renames(reads, cands, linked={"Tango": "Uniform"})
        self.assertEqual({r: s.old for r, s in found.items()}, {"Victor": "Uniform"})
        # A link to someone else doesn't settle it.
        self.assertEqual(detect_renames(reads, cands, linked={"Tango": "Zulu"}), {})

    def test_read_never_matches_itself(self) -> None:
        self.assertEqual(
            detect_renames({"Alpha": {"Power": 50e6}}, [_cand("Alpha", Power=50e6)]), {}
        )


# --- Database ------------------------------------------------------------------

G, C = "10", "100"
UPLOADER, OTHER = 7, 9


class _DbCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self._tmp.name) / "t.db")
        await self.db.connect()

    async def asyncTearDown(self) -> None:
        await self.db.close()
        self._tmp.cleanup()


class RenameCandidatesDbTests(_DbCase):
    async def test_missing_this_week_within_the_window(self) -> None:
        await self.db.upsert_metrics(
            G,
            [
                ("2026-09-06", "Ancient", "Power", 1e6),
                (W0, "Leaver", "Power", 40e6),
                (W0, "Leaver", "HQLevel", 22),
                (W1, "Leaver", "Power", 41e6),
                (W1, "Stayer", "Power", 10e6),
                (W2, "Stayer", "Power", 11e6),
            ],
            channel_id=C,
        )
        await self.db.upsert_metrics(G, [(W1, "OtherChannel", "Power", 1)], channel_id="200")
        got = await self.db.rename_candidates(G, C, W2, since_week=W0)
        self.assertEqual(
            got, {"Leaver": {"last_week": W1, "values": {"Power": 41e6, "HQLevel": 22}}}
        )


# --- Ingest ----------------------------------------------------------------------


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


class IngestRenameTests(_DbCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        await self.db.upsert_metrics(
            G,
            [
                (W0, "GuoGilla", "HQLevel", 24),
                (W0, "GuoGilla", "Power", 55e6),
                (W1, "GuoGilla", "HQLevel", 24),
                (W1, "GuoGilla", "Power", 56.1e6),
                (W1, "SteadyA", "HQLevel", 26),
                (W1, "SteadyA", "Power", 81.5e6),
            ],
            channel_id=C,
        )
        # An older alias for the old name, to be repointed on the merge.
        await self.db.record_alias(G, C, "guogiiia", "GuoGilla", source="admin_rename")

    async def _upload(self, cog: Ingest, *rows, kind="general", uploader=UPLOADER) -> str:
        image = ImageSource(key="k", filename="s.png", data=b"")
        with patch("bot.cogs.ingest.extract_metrics_from_image", return_value=_result(kind, *rows)):
            return await cog._process_attachments([image], kind, W2, G, C, uploader_id=uploader)

    async def _card_upload(self, cog: Ingest | None = None) -> str:
        return await self._upload(
            cog or _cog(self.db),
            ("IceQueen", "HQLevel", 24),
            ("IceQueen", "Power", 57.2e6),
            ("SteadyA", "HQLevel", 26),
            ("SteadyA", "Power", 82.9e6),
        )

    async def test_rename_is_suggested_and_stored(self) -> None:
        summary = await self._card_upload()
        self.assertIsInstance(summary, IngestReport)
        self.assertIn("🔁 `IceQueen` may be `GuoGilla` renamed", summary)
        (s,) = summary.suggestions
        self.assertEqual(
            (s["ReadName"], s["SuggestedName"], s["Kind"], s["UploaderId"], s["WeekStart"]),
            ("IceQueen", "GuoGilla", "rename", str(UPLOADER), W2),
        )
        self.assertGreater(s["Score"], 0.9)
        # Never applied: the rows stay under the new name, history untouched.
        names = await self.db.player_name_counts(G, C)
        self.assertEqual((names["IceQueen"], names["GuoGilla"]), (2, 4))
        self.assertEqual(nr.answer_labels(s)[0], "Renamed — merge history: GuoGilla → IceQueen")

    async def test_accepting_merges_old_into_new_end_to_end(self) -> None:
        summary = await self._card_upload()
        (s,) = summary.suggestions
        view = nr.suggestion_view(list(summary.suggestions))
        assert view is not None
        (yes,) = [
            i.item for i in view.children if getattr(i, "custom_id", "").endswith(":yes")
        ]
        # Route the click through the DynamicItem, as discord.py does.
        match = nr._SUGGESTION_RE.fullmatch(yes.custom_id)  # type: ignore[union-attr]
        inter = _click(self.db, UPLOADER, message=_message(view))
        item = await nr.SuggestionButton.from_custom_id(inter, yes, match)  # type: ignore[arg-type]
        await item.callback(inter)  # type: ignore[arg-type]
        self.assertEqual((await self.db.get_name_suggestion(s["SuggestionId"]))["Status"], "accepted")
        names = await self.db.player_name_counts(G, C)
        self.assertNotIn("GuoGilla", names)
        self.assertEqual(names["IceQueen"], 6)
        aliases = await self.db.player_aliases(G, C)
        self.assertEqual(aliases[lookalike_key("GuoGilla")], "IceQueen")
        self.assertEqual(aliases["guogiiia"], "IceQueen")  # repointed
        async with self.db.conn.execute(
            "SELECT Source FROM PlayerAlias WHERE AliasKey = ?", (lookalike_key("GuoGilla"),)
        ) as cur:
            self.assertEqual((await cur.fetchone())["Source"], "rename")
        # A late upload of an old screenshot lands on the new name (tier 2).
        late = await self._upload(_cog(self.db), ("GuoGilla", "Power", 56e6), kind="general")
        self.assertIn("🔤 matched `GuoGilla` → `IceQueen`", late)

    async def test_different_player_is_not_offered_again(self) -> None:
        summary = await self._card_upload()
        (s,) = summary.suggestions
        inter = _click(self.db, UPLOADER, message=None)
        await nr.answer_suggestion(inter, s["SuggestionId"], "no")  # type: ignore[arg-type]
        self.assertEqual((await self.db.get_name_suggestion(s["SuggestionId"]))["Status"], "rejected")
        self.assertEqual(
            await self.db.rejected_aliases(G, C), {lookalike_key("IceQueen"): {"GuoGilla"}}
        )
        # IceQueen is stored now, so delete it to replay the same upload as new.
        await self.db.conn.execute("DELETE FROM WeeklyMetrics WHERE PlayerName = 'IceQueen'")
        await self.db.conn.commit()
        again = await self._card_upload()
        self.assertNotIn("🔁", again)
        self.assertEqual(again.suggestions, ())

    async def test_pasted_rows_are_checked_too(self) -> None:
        count, notes, suggestions = await _cog(self.db)._ingest_pasted(
            G, C, "general", "IceQueen, 24, 57200000", W2, uploader_id=UPLOADER
        )
        self.assertEqual(count, 2)
        self.assertIn("🔁 `IceQueen` may be `GuoGilla` renamed", notes)
        self.assertEqual([(s["Kind"], s["SuggestedName"]) for s in suggestions], [("rename", "GuoGilla")])

    async def test_candidate_present_this_week_is_not_offered(self) -> None:
        await self.db.upsert_metrics(G, [(W2, "GuoGilla", "Power", 57e6)], channel_id=C)
        summary = await self._card_upload()
        self.assertNotIn("🔁", summary)

    async def test_free_plan_counts_it_for_the_upsell_only(self) -> None:
        summary = await self._card_upload(_cog(self.db, Tiers(self.db, enforced=True)))
        self.assertNotIn("🔁", summary)
        self.assertEqual(summary.suggestions, ())
        self.assertIn("🔒 1 possible in-game rename could have been flagged for review", summary)
        self.assertEqual(await self.db.count_open_name_suggestions(G, C), 0)

    async def test_unenforced_tiers_get_it(self) -> None:
        summary = await self._card_upload(_cog(self.db, Tiers(self.db, enforced=False)))
        self.assertIn("🔁 `IceQueen` may be `GuoGilla` renamed", summary)

    async def test_detection_failure_saves_as_read(self) -> None:
        with patch.object(
            self.db, "rename_candidates", side_effect=RuntimeError("x")
        ), self.assertLogs("bot.cogs.ingest", "ERROR"):
            summary = await self._card_upload()
        self.assertNotIn("🔁", summary)
        self.assertIn("IceQueen", await self.db.player_name_counts(G, C))


class UpsellLineTests(unittest.TestCase):
    def test_wording(self) -> None:
        self.assertIsNone(NameResolution().upsell_line())
        one = NameResolution(missed=1).upsell_line()
        assert one is not None
        self.assertTrue(one.startswith("🔒 1 more name could have been matched to stored players"))
        both = NameResolution(missed=2, missed_renames=3).upsell_line()
        assert both is not None
        self.assertIn("2 more names could have been matched", both)
        self.assertIn("and 3 possible in-game renames could have been flagged", both)


# --- Button-click plumbing (as in test_name_suggestions) ---------------------------


class _Response:
    def __init__(self) -> None:
        self.messages: list[str] = []
        self.deferred = False
        self.edited = False

    def is_done(self) -> bool:
        return bool(self.messages) or self.deferred or self.edited

    async def send_message(self, content, **kwargs):
        self.messages.append(content)

    async def edit_message(self, *, view=None, content=None):
        self.edited = True

    async def defer(self, **kwargs):
        self.deferred = True


def _click(db: Database, user: int, *, message=None):
    async def followup_send(content, **kwargs):
        pass

    async def edit_original_response(*, view=None, content=None):
        pass

    return SimpleNamespace(
        client=SimpleNamespace(db=db, backups_enabled=False),
        guild_id=int(G),
        user=SimpleNamespace(id=user, display_name=f"user{user}"),
        permissions=SimpleNamespace(administrator=False),
        message=message,
        response=_Response(),
        followup=SimpleNamespace(send=followup_send),
        edit_original_response=edit_original_response,
    )


def _message(view: discord.ui.View):
    return SimpleNamespace(
        components=[discord.ActionRow(row) for row in view.to_components()]  # type: ignore[arg-type]
    )


if __name__ == "__main__":
    unittest.main()
