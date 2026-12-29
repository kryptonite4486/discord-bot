"""Roster in the OCR prompt (docs/name-matching-plan.md, Part 1; rollout step 7).

Prompt construction, parsing the two name fields, the dedup, the
roster_for_prompt selection, the ingest wiring behind OCR_ROSTER_HINTS +
auto_names, and a fake vision reply reaching the matcher's tier 4. Offline.
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from datetime import date
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bot.cogs.ingest import ImageSource, Ingest  # noqa: E402
from bot.db.database import Database  # noqa: E402
from bot.ocr import vision  # noqa: E402
from bot.ocr.pipeline import OCRResult, VisionOCR, extract_metrics_from_image  # noqa: E402
from bot.ocr.vision import _prompt_for_kind, _rows_to_metrics  # noqa: E402
from bot.utils import names as names_mod  # noqa: E402

ODD_NAMES = ["Wild Bèard", 'Quote"Man', "Back\\Slash", "名前", "[TAG] Tagged", "Zoë 🐉"]


def _roster_line(prompt: str) -> list[str]:
    prefix = "Known members of this alliance (JSON): "
    line = next(line for line in prompt.splitlines() if line.startswith(prefix))
    return json.loads(line.removeprefix(prefix))


class PromptTests(unittest.TestCase):
    def test_roster_embedded_as_json_with_odd_characters(self) -> None:
        for kind in ("versus", "tech", "kills", "general", "arena"):
            with self.subTest(kind=kind):
                prompt = _prompt_for_kind(kind, ODD_NAMES)
                self.assertEqual(_roster_line(prompt), ODD_NAMES)
                # Non-ASCII arrives as itself, not as \\u escapes.
                self.assertIn("Wild Bèard", prompt)
                self.assertIn('"read"', prompt)
                self.assertIn('"player"', prompt)
                self.assertIn("Never output a known member who is not visible", prompt)

    def test_member_card_variant_keeps_power_as_string(self) -> None:
        prompt = _prompt_for_kind("general", ["Alice"])
        self.assertIn("power figure copied exactly as displayed, as a string", prompt)
        self.assertIn('"hq"', prompt)
        self.assertNotIn('"value"', prompt)

    def test_no_roster_keeps_plain_prompt(self) -> None:
        for kind in ("kills", "general"):
            with self.subTest(kind=kind):
                plain = _prompt_for_kind(kind)
                self.assertEqual(_prompt_for_kind(kind, None), plain)
                self.assertEqual(_prompt_for_kind(kind, []), plain)
                self.assertNotIn("Known members", plain)
                self.assertNotIn('"read"', plain)


ROSTER = ["Alice", "GuoGilla", "Bob"]


class ParseTests(unittest.TestCase):
    def test_read_is_the_name_and_player_the_claim(self) -> None:
        rows = [{"read": "Guogila", "player": "GuoGilla", "value": 5}]
        (m,), _ = _rows_to_metrics(rows, kind="kills", roster=ROSTER)
        self.assertEqual((m.player_name, m.read_name, m.model_match), ("Guogila", "Guogila", "GuoGilla"))
        self.assertEqual((m.metric_type, m.value), ("Kills", 5.0))

    def test_claims_outside_the_roster_or_null_are_no_claim(self) -> None:
        rows = [
            {"read": "Guogila", "player": "Guogilla", "value": 1},  # not in the roster
            {"read": "NewGuy", "player": None, "value": 2},
            {"read": "Other", "player": "null", "value": 3},
            {"read": "Alyce", "value": 4},  # no player key at all
        ]
        metrics, _ = _rows_to_metrics(rows, kind="kills", roster=ROSTER)
        self.assertEqual([m.player_name for m in metrics], ["Guogila", "NewGuy", "Other", "Alyce"])
        self.assertEqual([m.model_match for m in metrics], [None] * 4)

    def test_missing_read_falls_back_without_a_claim(self) -> None:
        rows = [{"player": "Alice", "value": 7}, {"name": "Stranger", "value": 8}]
        with self.assertLogs("bot.ocr.vision", "WARNING") as logs:
            metrics, _ = _rows_to_metrics(rows, kind="kills", roster=ROSTER)
        self.assertIn('2 row(s) without a "read" name', logs.output[0])
        self.assertEqual([m.player_name for m in metrics], ["Alice", "Stranger"])
        # No independent read: nothing for tier 4 to validate.
        self.assertEqual([(m.read_name, m.model_match) for m in metrics], [(None, None)] * 2)

    def test_member_cards_carry_both_fields(self) -> None:
        rows = [{"read": "AIice", "player": "Alice", "hq": 30, "power": "65.4M"}]
        general, _ = _rows_to_metrics(rows, kind="general", roster=ROSTER)
        self.assertEqual({m.metric_type for m in general}, {"HQLevel", "Power"})
        for m in general:
            self.assertEqual((m.player_name, m.read_name, m.model_match), ("AIice", "AIice", "Alice"))
        (arena,), _ = _rows_to_metrics(rows, kind="arena", roster=ROSTER)
        self.assertEqual((arena.metric_type, arena.value), ("ArenaPower", 65_400_000.0))
        self.assertEqual((arena.read_name, arena.model_match), ("AIice", "Alice"))

    def test_without_roster_player_is_the_read(self) -> None:
        (m,), _ = _rows_to_metrics([{"player": "Bob", "value": 1}], kind="tech")
        self.assertEqual((m.player_name, m.read_name, m.model_match), ("Bob", "Bob", None))
        # A stray "read" key means nothing to the plain prompt.
        (m,), _ = _rows_to_metrics([{"player": "Bob", "read": "B0b", "value": 1}], kind="tech")
        self.assertEqual(m.player_name, "Bob")


class VisionCallTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.NamedTemporaryFile(suffix=".png", delete=False)
        tmp.write(b"\x89PNG fake")
        tmp.close()
        self.image = Path(tmp.name)
        self.addCleanup(self.image.unlink)

    def _extract(self, reply: str, roster):
        with patch.object(vision, "_chat_completions", return_value=reply) as chat:
            result = vision.extract_metrics_via_vision(
                self.image, kind="kills", base_url="http://x/v1", model="m", roster=roster
            )
        return result, chat.call_args.kwargs

    def test_dedup_keys_on_the_read(self) -> None:
        reply = json.dumps(
            [
                {"read": "Guogila", "player": "GuoGilla", "value": 1},
                {"read": "GuoGiIla", "player": "GuoGilla", "value": 2},
                {"read": "Guogila", "player": "GuoGilla", "value": 1},  # repeated row
            ]
        )
        result, _ = self._extract(reply, ROSTER)
        self.assertEqual(sorted(m.player_name for m in result.metrics), ["GuoGiIla", "Guogila"])
        self.assertEqual({m.model_match for m in result.metrics}, {"GuoGilla"})

    def test_roster_sent_sorted_with_more_tokens(self) -> None:
        _, kwargs = self._extract("[]", ["bob", "Alice", "Bob", "Alice"])
        self.assertEqual(_roster_line(kwargs["prompt"]), ["Alice", "Bob", "bob"])
        self.assertEqual(kwargs["max_tokens"], vision.ROSTER_MAX_TOKENS)
        _, kwargs = self._extract("[]", None)
        self.assertNotIn("Known members", kwargs["prompt"])
        self.assertEqual(kwargs["max_tokens"], vision.MAX_TOKENS)

    def test_pipeline_passes_the_roster(self) -> None:
        ocr = VisionOCR(base_url="http://x/v1", model="m")
        with patch.object(vision, "_chat_completions", return_value="[]") as chat:
            extract_metrics_from_image(self.image, kind="kills", ocr=ocr, roster=["Alice"])
        self.assertEqual(_roster_line(chat.call_args.kwargs["prompt"]), ["Alice"])


AS_OF = date(2026, 10, 12)


class RosterForPromptTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self._tmp.name) / "t.db")
        await self.db.connect()

    async def asyncTearDown(self) -> None:
        await self.db.close()
        self._tmp.cleanup()

    async def _add(self, rows, channel: str = "c") -> None:
        await self.db.upsert_metrics("g", rows, channel_id=channel)

    async def test_cold_start_is_empty(self) -> None:
        self.assertEqual(await self.db.roster_for_prompt("g", "c", as_of=AS_OF), [])

    async def test_window_channel_and_alphabetical_order(self) -> None:
        await self._add(
            [
                ("2026-07-05", "Ancient", "Power", 1),  # more than 8 weeks back
                ("2026-08-23", "edge", "Power", 1),  # exactly 7 weeks back
                ("2026-10-11", "Bravo", "Power", 1),
                ("2026-10-04", "alpha", "Kills", 1),
            ]
        )
        await self._add([("2026-10-11", "Elsewhere", "Power", 1)], channel="other")
        self.assertEqual(
            await self.db.roster_for_prompt("g", "c", as_of=AS_OF), ["alpha", "Bravo", "edge"]
        )

    async def test_cap_keeps_the_most_recent(self) -> None:
        await self._add([("2026-09-20", f"Old{i:03d}", "Power", 1) for i in range(100)])
        await self._add([("2026-10-11", f"New{i:03d}", "Power", 1) for i in range(100)])
        roster = await self.db.roster_for_prompt("g", "c", as_of=AS_OF)
        self.assertEqual(len(roster), 150)
        self.assertEqual(sum(n.startswith("New") for n in roster), 100)

    async def test_latest_member_cards_always_included(self) -> None:
        # Member cards (HQLevel) from last week, then a busier leaderboard.
        await self._add([("2026-10-04", f"Card{i}", "HQLevel", 20) for i in range(3)])
        await self._add([("2026-09-27", "OldCard", "HQLevel", 20)])
        await self._add([("2026-10-11", f"Lead{i}", "Power", 1) for i in range(5)])
        roster = await self.db.roster_for_prompt("g", "c", as_of=AS_OF, cap=4)
        self.assertEqual(roster, ["Card0", "Card1", "Card2", "Lead0"])
        # The cap never cuts the member-card names.
        roster = await self.db.roster_for_prompt("g", "c", as_of=AS_OF, cap=2)
        self.assertEqual(roster, ["Card0", "Card1", "Card2"])

    async def test_stale_member_cards_are_not_forced_in(self) -> None:
        await self._add([("2026-09-20", "StaleCard", "HQLevel", 20)])  # 3 weeks back
        await self._add([("2026-10-11", f"Lead{i}", "Power", 1) for i in range(3)])
        roster = await self.db.roster_for_prompt("g", "c", as_of=AS_OF, cap=3)
        self.assertEqual(roster, ["Lead0", "Lead1", "Lead2"])


def _settings(hints: bool) -> SimpleNamespace:
    return SimpleNamespace(
        ocr_vision_base_url="http://x/v1",
        ocr_vision_model="m",
        ocr_vision_api_key="",
        ocr_vision_timeout=5.0,
        ocr_max_concurrency=1, ocr_images_per_upload=1,
        ocr_roster_hints=hints,
    )


def _tiers(auto_names: bool) -> SimpleNamespace:
    return SimpleNamespace(
        check_feature=AsyncMock(return_value=(auto_names, None)),
        queue_priority=AsyncMock(return_value=0),
        reserve_ocr=AsyncMock(side_effect=lambda guild_id, n: (n, 0, 100)),
        release_ocr=lambda guild_id, n: None,
    )


def _images(n: int) -> list[ImageSource]:
    return [ImageSource(key=f"k{i}", filename=f"s{i}.png", data=b"x") for i in range(n)]


class IngestWiringTests(unittest.IsolatedAsyncioTestCase):
    async def _run(self, *, hints: bool, auto_names: bool, roster=("Alice", "Bob")):
        db = SimpleNamespace(
            roster_for_prompt=AsyncMock(return_value=list(roster)),
            add_usage=AsyncMock(),
        )
        cog = Ingest(SimpleNamespace(settings=_settings(hints), db=db, tiers=_tiers(auto_names)))  # type: ignore[arg-type]
        seen: list = []

        async def ocr(image, kind, roster=None):
            seen.append(roster)
            return OCRResult(kind=kind, metrics=[], raw_text="", warnings=[])

        with patch.object(cog, "_ocr_attachment", side_effect=ocr), patch.object(
            cog, "_save_result", AsyncMock(return_value=("", 0, set(), []))
        ):
            await cog._process_attachments(_images(3), "general", "2026-10-11", "g", "c")
        return db.roster_for_prompt, seen

    async def test_fetched_once_per_batch_when_flag_and_feature_on(self) -> None:
        fetch, seen = await self._run(hints=True, auto_names=True)
        fetch.assert_awaited_once_with("g", "c")
        self.assertEqual(seen, [["Alice", "Bob"]] * 3)

    async def test_not_fetched_without_flag_or_feature(self) -> None:
        for hints, auto_names in ((False, True), (True, False), (False, False)):
            with self.subTest(hints=hints, auto_names=auto_names):
                fetch, seen = await self._run(hints=hints, auto_names=auto_names)
                fetch.assert_not_awaited()
                self.assertEqual(seen, [None] * 3)

    async def test_empty_roster_sends_plain_prompt(self) -> None:
        _, seen = await self._run(hints=True, auto_names=True, roster=())
        self.assertEqual(seen, [None] * 3)


W1, W2 = "2026-10-04", "2026-10-11"


class EndToEndTests(unittest.IsolatedAsyncioTestCase):
    """A fake roster-prompt reply goes through the real pipeline and ingest
    into match_names, where the model's claim takes tier 4."""

    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self._tmp.name) / "t.db")
        await self.db.connect()
        await self.db.upsert_metrics(
            "g",
            [(W1, "GuoGilla", "Power", 30e6), (W1, "Thunderstrike", "Power", 20e6)],
            channel_id="c",
        )

    async def asyncTearDown(self) -> None:
        await self.db.close()
        self._tmp.cleanup()

    async def test_model_claim_reaches_tier_4(self) -> None:
        reply = json.dumps(
            [
                {"read": "Guogila", "player": "GuoGilla", "power": "31.0M"},
                # A claim the model can't back up with its own read: ignored.
                {"read": "Newcomer", "player": "Thunderstrike", "power": "5.0M"},
                # A hallucinated name that isn't in the roster: no claim.
                {"read": "Stranger", "player": "Ghost", "power": "4.0M"},
            ]
        )
        cog = Ingest(SimpleNamespace(settings=_settings(True), db=self.db))  # type: ignore[arg-type]
        real_match = names_mod.match_names
        calls: list = []

        def spy(*args, **kwargs):
            out = real_match(*args, **kwargs)
            calls.append((kwargs["model_matches"], out))
            return out

        # The roster window counts back from today; pin it to the test's weeks.
        roster_then = partial(self.db.roster_for_prompt, as_of=AS_OF)
        with patch.object(vision, "_chat_completions", return_value=reply) as chat, patch(
            "bot.cogs.ingest.match_names", side_effect=spy
        ), patch.object(self.db, "roster_for_prompt", roster_then):
            summary = await cog._process_attachments(_images(1), "general", W2, "g", "c")

        self.assertEqual(
            _roster_line(chat.call_args.kwargs["prompt"]), ["GuoGilla", "Thunderstrike"]
        )
        (model_matches, matches), = calls
        self.assertEqual(model_matches, {"Guogila": "GuoGilla", "Newcomer": "Thunderstrike"})
        self.assertEqual((matches["Guogila"].tier, matches["Guogila"].final), (4, "GuoGilla"))
        self.assertEqual(matches["Newcomer"].final, "Newcomer")
        self.assertEqual(matches["Stranger"].final, "Stranger")
        self.assertIn("🔤 matched `Guogila` → `GuoGilla`", summary)
        names = await self.db.player_name_counts("g", "c")
        self.assertEqual(
            (names["GuoGilla"], names["Newcomer"], names["Stranger"]), (2, 1, 1)
        )


if __name__ == "__main__":
    unittest.main()
