"""The bulk name clean-up (docs/name-matching-plan.md Part 5): the scanner,
its trigger, the summary, Skip, Merge all and the chain re-pointing fix."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import discord

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bot.cogs.admin import Admin  # noqa: E402
from bot.cogs.ingest import Ingest  # noqa: E402
from bot.db import Database  # noqa: E402
from bot.utils import name_backfill as nb  # noqa: E402
from bot.utils import name_review as nr  # noqa: E402
from bot.utils import name_scan  # noqa: E402
from bot.utils.name_scan import scan_history  # noqa: E402
from bot.utils.names import lookalike_key  # noqa: E402
from bot.utils.tiers import Tiers  # noqa: E402

FIXTURES = ROOT / "tests" / "fixtures"
G, C = "10", "100"
W1, W2, W3, W4 = "2026-09-13", "2026-09-20", "2026-09-27", "2026-10-04"
UPLOADER, ADMIN, OTHER = 7, 8, 9


def _rename_cases() -> dict[str, dict]:
    data = json.loads((FIXTURES / "name_renames.json").read_text(encoding="utf-8"))
    return {case["id"]: case for case in data["cases"]}


def _pairs(result) -> set[tuple[str, str, str, str]]:
    return {(p.kind, p.read, p.suggested, p.confidence) for p in result.pairs}


# --- Scanner -------------------------------------------------------------------


class MisreadScanTests(unittest.TestCase):
    def test_case_variant_in_another_dataset_of_the_same_week_is_high(self) -> None:
        # The misread came from the member cards while the right spelling is
        # on the VS board that week: a shared week, but no shared metric.
        history = {
            W1: {"GuoGilla": {"Power": 50e6, "VersusPoints": 1e6}},
            W2: {"GuoGilla": {"VersusPoints": 2e6}, "guogilla": {"Power": 51e6, "HQLevel": 24}},
            W3: {"GuoGilla": {"Power": 52e6, "VersusPoints": 3e6}},
        }
        result = scan_history(history)
        self.assertEqual(_pairs(result), {("misread", "guogilla", "GuoGilla", "high")})
        (pair,) = result.misreads
        self.assertEqual((pair.tier, pair.week, pair.score), (3, W2, 1.0))
        self.assertEqual(result.excluded_same_slot, 0)

    def test_same_metric_same_week_is_two_players(self) -> None:
        history = {
            W1: {"GuoGilla": {"Power": 50e6}, "guogilla": {"Power": 20e6}},
            W2: {"GuoGilla": {"Power": 51e6}},
        }
        result = scan_history(history)
        self.assertEqual(result.pairs, [])
        self.assertEqual(result.excluded_same_slot, 1)

    def test_target_is_the_name_with_more_rows(self) -> None:
        history = {
            W1: {"Thunderstrik": {"Power": 20e6}},
            W2: {"Thunderstrike": {"Power": 20.5e6}},
            W3: {"Thunderstrike": {"Power": 21e6}},
        }
        (pair,) = scan_history(history).misreads
        self.assertEqual((pair.read, pair.suggested), ("Thunderstrik", "Thunderstrike"))

    def test_fuzzy_bands(self) -> None:
        # Tier 5, values agree, inside the target's weeks: high.
        inside = {
            W1: {"Thunderstrike": {"Power": 20e6}},
            W2: {"Thunderstrike": {"VersusPoints": 1e6}, "Thunderstrkie": {"Power": 20.4e6}},
            W3: {"Thunderstrike": {"Power": 21e6}},
        }
        (pair,) = scan_history(inside).misreads
        self.assertEqual((pair.tier, pair.confidence), (5, "high"))
        # The same pair one after the other (one stops, the other starts)
        # could be a rename to a similar name: never high.
        after = {
            W1: {"Thunderstrike": {"Power": 20e6}},
            W2: {"Thunderstrike": {"Power": 20.2e6}},
            W3: {"Thunderstrkie": {"Power": 20.4e6}},
        }
        (pair,) = scan_history(after).misreads
        self.assertEqual((pair.tier, pair.confidence), (5, "normal"))
        # No comparable values (VS only): a suggestion, never high.
        no_values = {
            W1: {"Thunderstrike": {"VersusPoints": 1e6}},
            W2: {"Thunderstrike": {"VersusPoints": 2e6}, "Thunderstrkie": {"TechContribution": 5}},
            W3: {"Thunderstrike": {"VersusPoints": 3e6}},
        }
        (pair,) = scan_history(no_values).misreads
        self.assertEqual(pair.confidence, "normal")

    def test_numbers_and_truncations_are_never_high(self) -> None:
        for variant, target in (("Louis153", "Louis154"), ("GuoGillaz", "GuoGillazz")):
            with self.subTest(variant=variant):
                history = {
                    W1: {target: {"Power": 30e6}},
                    W2: {target: {"VersusPoints": 1e6}, variant: {"Power": 30.5e6}},
                    W3: {target: {"Power": 31e6}},
                }
                (pair,) = scan_history(history).misreads
                self.assertEqual((pair.read, pair.suggested, pair.confidence), (variant, target, "normal"))

    def test_conflicting_values(self) -> None:
        # Fuzzy names whose values conflict (Power 5x) are two players: dropped.
        fuzzy = {
            W1: {"Thunderstrike": {"Power": 20e6}},
            W2: {"Thunderstrike": {"VersusPoints": 1e6}, "Thunderstrkie": {"Power": 120e6}},
            W3: {"Thunderstrike": {"Power": 21e6}},
        }
        self.assertEqual(scan_history(fuzzy).pairs, [])
        # Same name but for case: asked, never high.
        case = {
            W1: {"KBeezCONC": {"Power": 20e6}},
            W2: {"KBeezCONC": {"VersusPoints": 1e6}, "kbeezconc": {"Power": 120e6}},
            W3: {"KBeezCONC": {"Power": 21e6}},
        }
        (pair,) = scan_history(case).misreads
        self.assertEqual((pair.tier, pair.confidence), (6, "normal"))

    def test_short_names_never_fuzzy(self) -> None:
        history = {W1: {"Abby": {"Power": 1e6}, "Abbe": {"VersusPoints": 1}}, W2: {"Abby": {"Power": 1e6}}}
        self.assertEqual(scan_history(history).pairs, [])

    def test_answered_pairs_are_skipped(self) -> None:
        history = {
            W1: {"GuoGilla": {"Power": 50e6}},
            W2: {"GuoGilla": {"VersusPoints": 1}, "guogilla": {"Power": 51e6}},
            W3: {"GuoGilla": {"Power": 52e6}},
        }
        key = lookalike_key("guogilla")
        self.assertEqual(len(scan_history(history).pairs), 1)
        for kwargs in (
            {"rejected": {key: {"GuoGilla"}}},
            {"aliases": {key: "GuoGilla"}},
            {"answered": {("guogilla", "GuoGilla")}},
            {"answered": {("GuoGilla", "guogilla")}},  # either direction
        ):
            with self.subTest(kwargs=kwargs):
                self.assertEqual(scan_history(history, **kwargs).pairs, [])

    def test_names_in_open_suggestions_are_left_alone(self) -> None:
        history = {
            W1: {"GuoGilla": {"Power": 50e6}},
            W2: {"GuoGilla": {"VersusPoints": 1}, "guogilla": {"Power": 51e6}},
            W3: {"GuoGilla": {"Power": 52e6}},
        }
        busy = [{"ReadName": "guogilla", "SuggestedName": "Someone", "Kind": "misread"}]
        self.assertEqual(scan_history(history, open_suggestions=busy).pairs, [])

    def test_one_to_one(self) -> None:
        # Thunderstrik is moved into Thunderstrike, so it can't also be the
        # target of Thunderstri.
        history = {
            W1: {"Thunderstrike": {"Power": 20e6}, "Thunderstri": {"VersusPoints": 1}},
            W2: {"Thunderstrike": {"Power": 20.5e6}, "Thunderstrik": {"VersusPoints": 2}},
            W3: {"Thunderstrike": {"Power": 21e6}, "Thunderstrik": {"VersusPoints": 3}},
        }
        result = scan_history(history)
        sources = [p.read for p in result.pairs]
        self.assertEqual(len(sources), len(set(sources)))
        self.assertIn(("Thunderstrik", "Thunderstrike"), {(p.read, p.suggested) for p in result.pairs})
        self.assertFalse(any(p.suggested == "Thunderstrik" for p in result.pairs))

    def test_two_variants_of_one_target_in_one_slot_lose_high(self) -> None:
        # Each variant alone would be high (see the first test), but both are
        # on one leaderboard (the same slot): at least one of them is someone
        # else, so neither stays high. Both target GuoGilla (a target can
        # take several variants; a name is moved by one pair at most).
        clash = scan_history(
            {
                W1: {"GuoGilla": {"Power": 50e6}},
                W2: {
                    "GuoGilla": {"VersusPoints": 1e6},
                    "guogilla": {"Power": 51e6},
                    "GUOGILLA": {"Power": 51.5e6},
                },
                W3: {"GuoGilla": {"Power": 52e6}},
            }
        )
        self.assertEqual(
            {(p.read, p.suggested, p.tier, p.confidence) for p in clash.misreads},
            {("guogilla", "GuoGilla", 3, "normal"), ("GUOGILLA", "GuoGilla", 3, "normal")},
        )

    def test_cap_keeps_the_strongest(self) -> None:
        week1: dict = {}
        week2: dict = {}
        week3: dict = {}
        for i in range(6):
            name = f"Thunderstrike{chr(65 + i)}x"
            week1[name] = {"Power": (20 + i * 3) * 1e6}
            week2[name] = {"VersusPoints": 1}
            week3[name] = {"Power": (20.5 + i * 3) * 1e6}
            # Variants: case-only (tier 3, high) for half, VS-only for the rest.
            week2[name.lower()] = {"Power": (20.2 + i * 3) * 1e6} if i < 3 else {"TechContribution": 1}
        result = scan_history({W1: week1, W2: week2, W3: week3}, cap=4)
        self.assertEqual(len(result.pairs), 4)
        self.assertEqual(result.over_cap, 2)
        self.assertEqual(result.high, 3)


class RenameScanTests(unittest.TestCase):
    def test_fixture_chain_collapses_to_the_newest_name(self) -> None:
        case = _rename_cases()["bulk-rename-chain"]
        result = scan_history(case["weeks"])
        self.assertEqual(result.misreads, [])
        found = {(p.suggested, p.read) for p in result.renames}
        self.assertEqual(found, {(e["old"], e["new"]) for e in case["expected"]})
        self.assertTrue(all(p.confidence == "normal" for p in result.renames))
        self.assertEqual(result.chains, 1)  # Tango -> Victor skips Uniform

    def test_fixture_cases_over_the_whole_history(self) -> None:
        # The upload-time cases hold up as history too: every true rename
        # found, no near miss suggested (VS-only, two leavers, ...).
        for case_id, case in _rename_cases().items():
            with self.subTest(case=case_id):
                result = scan_history(case["weeks"])
                found = {(p.suggested, p.read) for p in result.renames}
                self.assertEqual(found, {(e["old"], e["new"]) for e in case["expected"]})

    def test_answered_and_rejected_renames_are_skipped(self) -> None:
        weeks = _rename_cases()["card-rename-same-hq"]["weeks"]
        self.assertTrue(scan_history(weeks).renames)
        self.assertEqual(scan_history(weeks, answered={("IceQueen", "GuoGilla")}).renames, [])
        rejected = {lookalike_key("IceQueen"): {"GuoGilla"}}
        self.assertEqual(scan_history(weeks, rejected=rejected).renames, [])

    def test_an_open_rename_links_a_chain(self) -> None:
        weeks = _rename_cases()["bulk-rename-chain"]["weeks"]
        open_rename = [{"ReadName": "Uniform", "SuggestedName": "Tango", "Kind": "rename"}]
        result = scan_history(weeks, open_suggestions=open_rename)
        # Tango is already linked to Uniform; only Uniform -> Victor is new.
        self.assertEqual({(p.suggested, p.read) for p in result.renames}, {("Uniform", "Victor")})


# --- Database ----------------------------------------------------------------


class _DbCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self._tmp.name) / "t.db")
        await self.db.connect()
        nb._queued.clear()
        nr._session_backups.clear()

    async def asyncTearDown(self) -> None:
        for task in list(nb._tasks):
            await task
        await self.db.close()
        self._tmp.cleanup()

    async def _store(self, history: dict, channel: str = C) -> None:
        rows = [
            (week, name, metric, value)
            for week, players in history.items()
            for name, metrics in players.items()
            for metric, value in metrics.items()
        ]
        await self.db.upsert_metrics(G, rows, channel_id=channel)


class BackfillStateTests(_DbCase):
    async def test_state_is_deleted_and_purged_with_the_data(self) -> None:
        self.assertIsNone(await self.db.name_backfill_at(G, C))
        await self.db.set_name_backfill(G, C)
        await self.db.set_name_backfill(G, "200")
        self.assertIsNotNone(await self.db.name_backfill_at(G, C))
        # The state alone keeps a server on the retention list.
        self.assertIn(G, await self.db.guilds_with_data())
        await self.db.delete_guild_data(G, channel_id=C)
        self.assertIsNone(await self.db.name_backfill_at(G, C))
        self.assertIsNotNone(await self.db.name_backfill_at(G, "200"))
        await self.db.purge_guild(G)
        self.assertIsNone(await self.db.name_backfill_at(G, "200"))
        self.assertEqual(await self.db.guilds_with_data(), set())
        await self.db.set_name_backfill(G, C)
        await self.db.delete_guild_data(G)
        self.assertIsNone(await self.db.name_backfill_at(G, C))

    async def test_confidence_column_and_migration(self) -> None:
        row, _ = await self.db.create_name_suggestion(G, C, "a1", "b1", kind="misread", confidence="high")
        self.assertEqual(row["Confidence"], "high")
        plain, _ = await self.db.create_name_suggestion(G, C, "a2", "b2", kind="misread")
        self.assertEqual(plain["Confidence"], "normal")
        with self.assertRaises(ValueError):
            await self.db.create_name_suggestion(G, C, "a3", "b3", kind="misread", confidence="sure")
        self.assertEqual(await self.db.count_open_name_suggestions(G, C, confidence="high"), 1)
        path = Path(self._tmp.name) / "old.db"
        con = sqlite3.connect(path)
        con.executescript(
            """
            CREATE TABLE NameSuggestion (
                SuggestionId INTEGER PRIMARY KEY AUTOINCREMENT, GuildId TEXT NOT NULL,
                ChannelId TEXT NOT NULL, ReadName TEXT NOT NULL, SuggestedName TEXT NOT NULL,
                Kind TEXT NOT NULL, Score REAL, WeekStart TEXT, UploaderId TEXT,
                MessageId TEXT, MessageChannelId TEXT, Status TEXT NOT NULL DEFAULT 'open',
                CreatedAt TEXT NOT NULL, ResolvedAt TEXT, ResolvedBy TEXT
            );
            INSERT INTO NameSuggestion (GuildId, ChannelId, ReadName, SuggestedName, Kind, CreatedAt)
            VALUES ('g', 'c', 'x', 'y', 'misread', 'now');
            """
        )
        con.commit()
        con.close()
        old = Database(path)
        await old.connect()
        try:
            (s,) = await old.open_name_suggestions("g", "c")
            self.assertEqual(s["Confidence"], "normal")
        finally:
            await old.close()


# --- Re-pointing instead of stale (the accept path) -------------------------------


def _click(db: Database, user: int, *, admin: bool = False, backups: bool = False, settings=None):
    sent: list[str] = []
    edits: list[dict] = []
    response = SimpleNamespace(
        messages=sent,
        edited=[],
        deferred=False,
    )

    async def send_message(content, **kwargs):
        sent.append(content)

    async def edit_message(**kwargs):
        response.edited.append(kwargs)

    async def defer(**kwargs):
        response.deferred = True

    response.send_message = send_message
    response.edit_message = edit_message
    response.defer = defer
    response.is_done = lambda: bool(sent) or bool(response.edited) or response.deferred
    followups: list[str] = []

    async def followup_send(content, **kwargs):
        followups.append(content)

    async def edit_original_response(**kwargs):
        edits.append(kwargs)

    bot = SimpleNamespace(db=db, backups_enabled=backups, settings=settings)
    return SimpleNamespace(
        client=bot,
        guild_id=int(G),
        channel_id=int(C),
        user=SimpleNamespace(id=user, display_name=f"user{user}"),
        permissions=SimpleNamespace(administrator=admin),
        message=None,
        response=response,
        followup=SimpleNamespace(send=followup_send),
        edit_original_response=edit_original_response,
        followups=followups,
        edits=edits,
    )


class ChainOrderTests(_DbCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.case = _rename_cases()["bulk-rename-chain"]
        await self._store(self.case["weeks"])
        self.outcome = await nb.run_pass(
            SimpleNamespace(db=self.db), G, C, uploader_id=UPLOADER, force=True
        )

    async def _suggestion(self, read: str, suggested: str) -> dict:
        (row,) = [
            s for s in await self.db.open_name_suggestions(G, C)
            if (s["ReadName"], s["SuggestedName"]) == (read, suggested)
        ]
        return row

    async def test_scan_stores_the_collapsed_chain(self) -> None:
        stored = {(s["ReadName"], s["SuggestedName"], s["Kind"]) for s in await self.db.open_name_suggestions(G, C)}
        self.assertEqual(stored, {("Victor", "Tango", "rename"), ("Victor", "Uniform", "rename")})
        self.assertTrue(all(s["UploaderId"] == str(UPLOADER) for s in self.outcome.created))

    async def test_either_order_ends_on_the_newest_name(self) -> None:
        for first, second in ((("Victor", "Uniform"), ("Victor", "Tango")), (("Victor", "Tango"), ("Victor", "Uniform"))):
            with self.subTest(first=first):
                await self.db.delete_guild_data(G)
                await self._store(self.case["weeks"])
                await nb.run_pass(SimpleNamespace(db=self.db), G, C, uploader_id=UPLOADER, force=True)
                for pair in (first, second):
                    s = await self._suggestion(*pair)
                    await nr.answer_suggestion(_click(self.db, UPLOADER), s["SuggestionId"], "yes")  # type: ignore[arg-type]
                names = await self.db.player_name_counts(G, C)
                self.assertEqual(set(names) - {"SteadyA"}, {"Victor"})

    async def test_accepting_the_middle_link_first_repoints_the_old_one(self) -> None:
        # Chain stored link by link (as upload-time detection would have):
        # Tango -> Uniform still open when Uniform -> Victor is accepted.
        await self.db.delete_guild_data(G)
        await self._store(self.case["weeks"])
        tango, _ = await self.db.create_name_suggestion(G, C, "Uniform", "Tango", kind="rename", uploader_id=UPLOADER)
        uniform, _ = await self.db.create_name_suggestion(G, C, "Victor", "Uniform", kind="rename", uploader_id=UPLOADER)
        await nr.answer_suggestion(_click(self.db, UPLOADER), uniform["SuggestionId"], "yes")  # type: ignore[arg-type]
        self.assertEqual((await self.db.get_name_suggestion(uniform["SuggestionId"]))["Status"], "accepted")
        moved = await self.db.get_name_suggestion(tango["SuggestionId"])
        # Not stale: it now asks whether Tango is Victor renamed.
        self.assertEqual((moved["Status"], moved["ReadName"], moved["SuggestedName"]), ("open", "Victor", "Tango"))
        await nr.answer_suggestion(_click(self.db, UPLOADER), tango["SuggestionId"], "yes")  # type: ignore[arg-type]
        self.assertEqual(set(await self.db.player_name_counts(G, C)) - {"SteadyA"}, {"Victor"})

    async def test_repoint_closes_self_pairs_and_duplicates(self) -> None:
        a, _ = await self.db.create_name_suggestion(G, C, "Old", "New", kind="misread")
        b, _ = await self.db.create_name_suggestion(G, C, "Other", "Old", kind="misread")
        c, _ = await self.db.create_name_suggestion(G, C, "Other", "New", kind="misread")
        repointed, closed = await self.db.repoint_name_suggestions(G, C, "Old", "New")
        self.assertEqual((repointed, closed), (0, 2))
        self.assertEqual((await self.db.get_name_suggestion(a["SuggestionId"]))["Status"], "stale")
        self.assertEqual((await self.db.get_name_suggestion(b["SuggestionId"]))["Status"], "stale")
        self.assertEqual((await self.db.get_name_suggestion(c["SuggestionId"]))["Status"], "open")


# --- Trigger --------------------------------------------------------------------


MISREAD_HISTORY = {
    W1: {"GuoGilla": {"Power": 50e6}, "Thunderstrike": {"Power": 20e6}},
    W2: {
        "GuoGilla": {"VersusPoints": 1e6},
        "guogilla": {"Power": 51e6},
        "Thunderstrike": {"VersusPoints": 2e6},
        "Thunderstrkie": {"Power": 20.3e6},
    },
    W3: {"GuoGilla": {"Power": 52e6}, "Thunderstrike": {"Power": 21e6}, "Thunderstrik": {"VersusPoints": 1}},
}


def _channel():
    sent: list[dict] = []

    async def send(content, **kwargs):
        sent.append({"content": content, **kwargs})

    return SimpleNamespace(send=send, sent=sent)


def _bot(db: Database, *, enabled: bool = True, tiers=None, backups: bool = False, settings=None):
    s = settings or SimpleNamespace()
    s.name_backfill_enabled = enabled
    bot = SimpleNamespace(db=db, settings=s, backups_enabled=backups)
    if tiers is not None:
        bot.tiers = tiers
    return bot


class TriggerTests(_DbCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        await self._store(MISREAD_HISTORY)

    async def _queue(self, bot, channel=None) -> asyncio.Task | None:
        task = nb.queue_after_ingest(bot, G, C, uploader_id=UPLOADER, channel=channel or _channel())
        if task is not None:
            await task
        return task

    async def test_kill_switch_is_off_by_default(self) -> None:
        from bot.config import Settings

        self.assertFalse(Settings.__dataclass_fields__["name_backfill_enabled"].default)
        self.assertIsNone(await self._queue(_bot(self.db, enabled=False)))
        self.assertIsNone(await self.db.name_backfill_at(G, C))
        self.assertEqual(await self.db.count_open_name_suggestions(G, C), 0)

    async def test_runs_once_posts_a_summary_and_records_the_pass(self) -> None:
        channel = _channel()
        self.assertIsNotNone(await self._queue(_bot(self.db), channel))
        self.assertIsNotNone(await self.db.name_backfill_at(G, C))
        (msg,) = channel.sent
        self.assertIn("found **3** possible duplicate names and **0** possible renames", msg["content"])
        self.assertIn("from before you upgraded", msg["content"])
        self.assertIn("⭐ **2**", msg["content"])
        self.assertIn("<@7> or a server admin", msg["content"])
        self.assertEqual(
            [b["custom_id"] for row in msg["view"].to_components() for b in row["components"]],
            [f"names:review:{C}"],
        )
        self.assertTrue(msg["view"].is_finished())  # detached
        stored = await self.db.open_name_suggestions(G, C)
        self.assertEqual({s["UploaderId"] for s in stored}, {str(UPLOADER)})
        self.assertEqual(sorted(s["Confidence"] for s in stored), ["high", "high", "normal"])
        # Once: the next ingest doesn't run it again, even after answers.
        for s in stored:
            await self.db.resolve_name_suggestion(s["SuggestionId"], "rejected")
        again = _channel()
        await self._queue(_bot(self.db), again)
        self.assertEqual(again.sent, [])

    async def test_nothing_found_posts_nothing_but_records_the_pass(self) -> None:
        await self.db.delete_guild_data(G)
        await self._store({W1: {"Alpha": {"Power": 1e6}}, W2: {"Alpha": {"Power": 1.1e6}}})
        channel = _channel()
        await self._queue(_bot(self.db), channel)
        self.assertEqual(channel.sent, [])
        self.assertIsNotNone(await self.db.name_backfill_at(G, C))

    async def test_only_premium_servers_and_never_again_after_a_lapse(self) -> None:
        free = Tiers(self.db, enforced=True)
        await self._queue(_bot(self.db, tiers=free))
        self.assertIsNone(await self.db.name_backfill_at(G, C))
        self.assertEqual(await self.db.count_open_name_suggestions(G, C), 0)
        # Not enforced: everyone counts as premium, so it runs...
        await self._queue(_bot(self.db, tiers=Tiers(self.db, enforced=False)))
        self.assertIsNotNone(await self.db.name_backfill_at(G, C))
        # ...and the state stays, so a later (re-)upgrade doesn't repeat it.
        channel = _channel()
        await self._queue(_bot(self.db, tiers=Tiers(self.db, enforced=False)), channel)
        self.assertEqual(channel.sent, [])

    async def test_a_failure_is_logged_and_retried_next_time(self) -> None:
        with patch.object(nb, "scan_history", side_effect=RuntimeError("boom")), self.assertLogs(
            "bot.utils.name_backfill", "ERROR"
        ):
            await self._queue(_bot(self.db))
        self.assertIsNone(await self.db.name_backfill_at(G, C))
        await self._queue(_bot(self.db))
        self.assertIsNotNone(await self.db.name_backfill_at(G, C))

    async def test_a_failed_post_still_records_the_pass(self) -> None:
        async def broken(*args, **kwargs):
            raise discord.HTTPException(SimpleNamespace(status=403, reason="x"), "no access")

        with self.assertLogs("bot.utils.name_backfill", "ERROR"):
            await self._queue(_bot(self.db), SimpleNamespace(send=broken))
        self.assertIsNotNone(await self.db.name_backfill_at(G, C))
        self.assertEqual(await self.db.count_open_name_suggestions(G, C), 3)

    async def test_one_pass_at_a_time_bot_wide(self) -> None:
        await self._store(MISREAD_HISTORY, channel="200")
        running = 0
        peak = 0
        guard = threading.Lock()
        real = name_scan.scan_history

        def slow(*args, **kwargs):
            nonlocal running, peak
            with guard:
                running += 1
                peak = max(peak, running)
            time.sleep(0.05)
            with guard:
                running -= 1
            return real(*args, **kwargs)

        bot = _bot(self.db)
        with patch.object(nb, "scan_history", slow):
            tasks = [
                nb.queue_after_ingest(bot, G, C, uploader_id=UPLOADER, channel=_channel()),
                nb.queue_after_ingest(bot, G, "200", uploader_id=UPLOADER, channel=_channel()),
                # A second ingest into a channel already queued adds nothing.
                nb.queue_after_ingest(bot, G, C, uploader_id=UPLOADER, channel=_channel()),
            ]
            self.assertIsNone(tasks[2])
            await asyncio.gather(*[t for t in tasks if t is not None])
        self.assertEqual(peak, 1)
        self.assertIsNotNone(await self.db.name_backfill_at(G, "200"))

    async def test_cap_is_mentioned(self) -> None:
        channel = _channel()
        with patch.object(nb, "MAX_SUGGESTIONS", 2):
            await self._queue(_bot(self.db), channel)
        self.assertEqual(await self.db.count_open_name_suggestions(G, C), 2)
        self.assertIn("Only the strongest 2 are listed", channel.sent[0]["content"])
        self.assertIn("rescan:true", channel.sent[0]["content"])


class IngestTriggerTests(_DbCase):
    async def test_queued_after_the_reply(self) -> None:
        settings = SimpleNamespace(
            ocr_vision_base_url="http://x/v1",
            ocr_vision_model="m",
            ocr_vision_api_key="",
            ocr_vision_timeout=5.0,
            ocr_max_concurrency=1, ocr_images_per_upload=1,
            default_week_start=None,
            name_backfill_enabled=True,
        )
        cog = Ingest(SimpleNamespace(settings=settings, db=self.db))  # type: ignore[arg-type]
        order: list[str] = []

        async def reply(*args, **kwargs):
            order.append("reply")

        def queued(*args, **kwargs):
            order.append("queued")

        inter = SimpleNamespace(
            guild_id=int(G),
            channel_id=int(C),
            client=SimpleNamespace(),
            user=SimpleNamespace(id=UPLOADER),
            channel=_channel(),
            response=SimpleNamespace(defer=AsyncMock()),
        )
        with patch.object(cog, "_reply_with_suggestions", reply), patch.object(
            nb, "queue_after_ingest", side_effect=queued
        ) as queue:
            await Ingest.ingest_text.callback(
                cog, inter, SimpleNamespace(value="power"), "Alpha, 1000000", W1
            )
        self.assertEqual(order, ["reply", "queued"])
        self.assertEqual(queue.call_args.kwargs["uploader_id"], UPLOADER)
        self.assertEqual(queue.call_args.args[1:], (G, C))

    async def test_a_queueing_error_never_reaches_the_ingest(self) -> None:
        bot = SimpleNamespace(db=self.db, settings=SimpleNamespace(name_backfill_enabled=True))
        with patch.object(asyncio, "get_running_loop", side_effect=RuntimeError("x")), self.assertLogs(
            "bot.utils.name_backfill", "ERROR"
        ):
            self.assertIsNone(nb.queue_after_ingest(bot, G, C, uploader_id=1, channel=None))
        self.assertEqual(nb._queued, set())


# --- Review: rescan, Review button, Skip, Merge all --------------------------------


class RescanTests(_DbCase):
    async def test_rescan_runs_on_demand_even_after_the_pass(self) -> None:
        await self._store(MISREAD_HISTORY)
        await self.db.set_name_backfill(G, C)
        sent: list[dict] = []

        async def send(content, **kwargs):
            sent.append({"content": content, **kwargs})

        bot = _bot(self.db, enabled=False)  # the switch is only for the automatic pass
        inter = SimpleNamespace(
            client=bot,
            guild_id=int(G),
            channel_id=int(C),
            user=SimpleNamespace(id=ADMIN),
            response=SimpleNamespace(defer=AsyncMock(), is_done=lambda: True),
            followup=SimpleNamespace(send=send),
        )
        cog = Admin(bot)  # type: ignore[arg-type]
        await Admin.name_review.callback(cog, inter, None, True)
        note, page = sent
        self.assertIn("Rescan: **3** new possible duplicate name(s) (⭐ 2 high confidence)", note["content"])
        self.assertIn("**3 open name suggestion(s)", page["content"])
        self.assertIn("Merge all high-confidence (2)", str(page["view"].to_components()))
        stored = await self.db.open_name_suggestions(G, C)
        self.assertEqual({s["UploaderId"] for s in stored}, {str(ADMIN)})
        # A second rescan finds nothing new: the pairs are already open.
        sent.clear()
        await Admin.name_review.callback(cog, inter, None, True)
        self.assertIn("no new possible duplicates", sent[0]["content"])

    def test_rescan_option_is_gated_with_the_command(self) -> None:
        (check,) = [c for c in Admin.name_review.checks if getattr(c, "feature", None)]
        self.assertEqual(check.feature, "auto_names")
        self.assertIn("rescan", Admin.name_review._params)


class ReviewButtonTests(_DbCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        await self._store(MISREAD_HISTORY)
        await nb.run_pass(_bot(self.db), G, C, uploader_id=UPLOADER, force=True)

    async def test_review_opens_privately_for_the_uploader_or_an_admin(self) -> None:
        other = _click(self.db, OTHER)
        await nr.ReviewButton(C).callback(other)  # type: ignore[arg-type]
        self.assertEqual(other.response.messages, [nr.REVIEW_DENIED_MESSAGE])
        for inter in (_click(self.db, UPLOADER), _click(self.db, ADMIN, admin=True)):
            await nr.ReviewButton(C).callback(inter)  # type: ignore[arg-type]
            (content,) = inter.response.messages
            self.assertIn("**3 open name suggestion(s)", content)
            self.assertIn("⭐ high confidence", content)

    async def test_custom_ids_round_trip(self) -> None:
        for item, attrs in (
            (nr.ReviewButton("123"), ("channel_id",)),
            (nr.MergeAllButton("123"), ("channel_id",)),
            (nr.ReviewCursorButton("123", 45), ("channel_id", "after_id")),
            (nr.SuggestionButton(42, "skip"), ("suggestion_id", "action")),
        ):
            match = type(item).__discord_ui_compiled_template__.fullmatch(item.custom_id)
            self.assertIsNotNone(match, item.custom_id)
            rebuilt = await type(item).from_custom_id(None, item.item, match)  # type: ignore[arg-type]
            for attr in attrs:
                self.assertEqual(getattr(rebuilt, attr), getattr(item, attr))
        self.assertEqual(nr.parse_suggestion_custom_id("names:sug:42:skip"), (42, "skip"))


class SkipTests(_DbCase):
    async def test_skip_leaves_it_open_and_marks_the_row(self) -> None:
        await self._store(MISREAD_HISTORY)
        row, _ = await self.db.create_name_suggestion(G, C, "guogilla", "GuoGilla", kind="misread", uploader_id=UPLOADER)
        content, view = await nr.review_page(self.db, G, C)
        message = SimpleNamespace(components=[discord.ActionRow(r) for r in view.to_components()])  # type: ignore[arg-type]
        denied = _click(self.db, OTHER)
        await nr.answer_suggestion(denied, row["SuggestionId"], "skip")  # type: ignore[arg-type]
        self.assertEqual(denied.response.messages, [nr.DENIED_MESSAGE])
        inter = _click(self.db, UPLOADER)
        inter.message = message
        await nr.answer_suggestion(inter, row["SuggestionId"], "skip")  # type: ignore[arg-type]
        self.assertEqual((await self.db.get_name_suggestion(row["SuggestionId"]))["Status"], "open")
        (edit,) = inter.response.edited
        (first,) = edit["view"].to_components()[0]["components"]
        self.assertTrue(first["disabled"])
        self.assertIn("skipped, still open", first["label"])
        self.assertEqual(await self.db.player_aliases(G, C), {})


class MergeAllTests(_DbCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        await self._store(MISREAD_HISTORY)
        await nb.run_pass(_bot(self.db), G, C, uploader_id=UPLOADER, force=True)
        self.backups: list[str] = []

        async def fake_backup(db, backup_dir, kind, *, keep):
            name = f"backup{len(self.backups)}.db"
            self.backups.append(name)
            return Path(backup_dir) / name

        self._patch = patch.object(nr, "create_backup", fake_backup)
        self._patch.start()
        self.settings = SimpleNamespace(backup_dir=Path(self._tmp.name), backup_keep=3)

    async def asyncTearDown(self) -> None:
        self._patch.stop()
        await super().asyncTearDown()

    def _inter(self, user=UPLOADER, admin=False):
        return _click(self.db, user, admin=admin, backups=True, settings=self.settings)

    async def test_merges_high_confidence_with_one_backup(self) -> None:
        inter = self._inter()
        await nr.MergeAllButton(C).callback(inter)  # type: ignore[arg-type]
        self.assertEqual(self.backups, ["backup0.db"])
        (report,) = inter.followups
        self.assertIn("Merged **2** of **2**", report)
        self.assertIn("backup0.db", report)
        names = await self.db.player_name_counts(G, C)
        self.assertNotIn("guogilla", names)
        self.assertNotIn("Thunderstrkie", names)
        # The normal-band suggestion is untouched and the page is refreshed.
        (left,) = await self.db.open_name_suggestions(G, C)
        self.assertEqual(left["Confidence"], "normal")
        self.assertIn("**1 open name suggestion(s)", inter.edits[-1]["content"])
        self.assertEqual(
            await self.db.player_aliases(G, C),
            {lookalike_key("guogilla"): "GuoGilla", lookalike_key("Thunderstrkie"): "Thunderstrike"},
        )
        # A later answer in the same review session takes no new backup.
        answer = self._inter()
        await nr.answer_suggestion(answer, left["SuggestionId"], "yes")  # type: ignore[arg-type]
        self.assertEqual(self.backups, ["backup0.db"])
        # Once the session is over, the next merge takes one again.
        nr._session_backups[G] = (time.monotonic() - nr.BACKUP_SESSION_SECONDS - 1, "backup0.db")
        await self.db.upsert_metrics(G, [(W4, "Zed1", "Power", 1)], channel_id=C)
        row, _ = await self.db.create_name_suggestion(G, C, "Zed1", "GuoGilla", kind="misread", uploader_id=UPLOADER)
        await nr.answer_suggestion(self._inter(), row["SuggestionId"], "yes")  # type: ignore[arg-type]
        self.assertEqual(self.backups, ["backup0.db", "backup1.db"])

    async def test_stops_at_the_first_conflict(self) -> None:
        # The first one gets a value in a slot its target already has: a conflict.
        high = await self.db.open_name_suggestions(G, C, confidence="high")
        self.assertEqual(high[0]["ReadName"], "Thunderstrkie")
        await self.db.upsert_metrics(G, [(W3, "Thunderstrkie", "Power", 21e6)], channel_id=C)
        inter = self._inter()
        await nr.MergeAllButton(C).callback(inter)  # type: ignore[arg-type]
        (report,) = inter.followups
        self.assertIn("Merged **0** of **2**", report)
        self.assertIn("Stopped at `Thunderstrkie` → `Thunderstrike`", report)
        self.assertIn("**2** high-confidence suggestion(s) stay open", report)
        self.assertEqual(await self.db.count_open_name_suggestions(G, C, confidence="high"), 2)
        self.assertIn("guogilla", await self.db.player_name_counts(G, C))
        self.assertEqual(self.backups, [])  # a conflict is found before the backup

    async def test_only_suggestions_the_clicker_may_answer(self) -> None:
        other = self._inter(OTHER)
        await nr.MergeAllButton(C).callback(other)  # type: ignore[arg-type]
        self.assertEqual(other.response.messages, [nr.DENIED_MESSAGE])
        self.assertEqual(self.backups, [])
        admin = self._inter(ADMIN, admin=True)
        await nr.MergeAllButton(C).callback(admin)  # type: ignore[arg-type]
        self.assertIn("Merged **2** of **2**", admin.followups[0])
        again = self._inter(ADMIN, admin=True)
        await nr.MergeAllButton(C).callback(again)  # type: ignore[arg-type]
        self.assertEqual(again.response.messages, ["No high-confidence suggestions are open here."])

    async def test_backup_failure_merges_nothing(self) -> None:
        async def broken(*args, **kwargs):
            raise OSError("disk full")

        inter = self._inter()
        with patch.object(nr, "create_backup", broken), self.assertLogs("bot.utils.name_review", "ERROR"):
            await nr.MergeAllButton(C).callback(inter)  # type: ignore[arg-type]
        self.assertIn("Merged **0**", inter.followups[0])
        self.assertIn("safety backup failed", inter.followups[0])
        self.assertEqual(await self.db.count_open_name_suggestions(G, C), 3)


if __name__ == "__main__":
    unittest.main()
