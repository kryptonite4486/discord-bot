"""Stored name suggestions (NameSuggestion), their answer buttons and /admin name-review."""

from __future__ import annotations

import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import discord

# Allow `python tests/test_name_suggestions.py` from repo root
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bot.cogs.admin import Admin  # noqa: E402
from bot.cogs.ingest import Ingest, IngestReport  # noqa: E402
from bot.db import Database  # noqa: E402
from bot.ocr.pipeline import ExtractedMetric, OCRResult  # noqa: E402
from bot.utils import name_review as nr  # noqa: E402
from bot.utils.archive import ImageSource  # noqa: E402
from bot.utils.names import lookalike_key, match_names  # noqa: E402
from bot.utils.tiers import FeatureLocked, Tiers  # noqa: E402

G, C = "10", "100"  # numeric: the review page buttons carry the channel id
W1, W2, W3 = "2026-09-27", "2026-10-04", "2026-10-11"
UPLOADER, ADMIN, OTHER = 7, 8, 9


class _DbCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self._tmp.name) / "t.db")
        await self.db.connect()

    async def asyncTearDown(self) -> None:
        await self.db.close()
        self._tmp.cleanup()

    async def _suggest(self, read="Guogila", stored="GuoGilla", *, kind="misread", channel=C):
        row, _ = await self.db.create_name_suggestion(
            G, channel, read, stored, kind=kind, score=0.8, week_start=W2, uploader_id=UPLOADER
        )
        return row


class SuggestionDbTests(_DbCase):
    async def test_create_dedup_and_list(self) -> None:
        row, created = await self.db.create_name_suggestion(
            G, C, "Guogila", "GuoGilla", kind="misread", score=0.81, week_start=W2,
            uploader_id=UPLOADER,
        )
        self.assertTrue(created)
        self.assertEqual(
            (row["Status"], row["UploaderId"], row["Score"], row["WeekStart"], row["Kind"]),
            ("open", str(UPLOADER), 0.81, W2, "misread"),
        )
        # The same open pair is reused, not added again.
        again, created = await self.db.create_name_suggestion(
            G, C, "Guogila", "GuoGilla", kind="misread", uploader_id=OTHER
        )
        self.assertFalse(created)
        self.assertEqual(again["SuggestionId"], row["SuggestionId"])
        self.assertEqual(again["UploaderId"], str(UPLOADER))
        other = await self._suggest("Barnie", "Barney")
        await self._suggest("Barnie", "Barney", channel="200")
        self.assertEqual(
            [s["SuggestionId"] for s in await self.db.open_name_suggestions(G, C)],
            [row["SuggestionId"], other["SuggestionId"]],
        )
        self.assertEqual(await self.db.count_open_name_suggestions(G, C), 2)
        page = await self.db.open_name_suggestions(G, C, limit=1, offset=1)
        self.assertEqual([s["ReadName"] for s in page], ["Barnie"])

    async def test_resolve_once_then_a_new_one_can_open(self) -> None:
        row = await self._suggest()
        sid = row["SuggestionId"]
        self.assertTrue(await self.db.resolve_name_suggestion(sid, "rejected", ADMIN))
        self.assertFalse(await self.db.resolve_name_suggestion(sid, "accepted", ADMIN))
        got = await self.db.get_name_suggestion(sid)
        self.assertEqual((got["Status"], got["ResolvedBy"]), ("rejected", str(ADMIN)))
        self.assertIsNotNone(got["ResolvedAt"])
        self.assertEqual(await self.db.open_name_suggestions(G, C), [])
        fresh, created = await self.db.create_name_suggestion(
            G, C, "Guogila", "GuoGilla", kind="misread"
        )
        self.assertTrue(created)
        self.assertGreater(fresh["SuggestionId"], sid)
        self.assertTrue(await self.db.mark_name_suggestion_stale(fresh["SuggestionId"]))
        self.assertEqual((await self.db.get_name_suggestion(fresh["SuggestionId"]))["Status"], "stale")
        self.assertIsNone(await self.db.get_name_suggestion(9999))

    async def test_invalid_values(self) -> None:
        with self.assertRaises(ValueError):
            await self.db.create_name_suggestion(G, C, "a", "b", kind="guess")
        with self.assertRaises(ValueError):
            await self.db.create_name_suggestion(G, C, "a", "a", kind="misread")
        row = await self._suggest()
        with self.assertRaises(ValueError):
            await self.db.resolve_name_suggestion(row["SuggestionId"], "open")

    async def test_message_is_recorded(self) -> None:
        row = await self._suggest()
        await self.db.set_name_suggestion_message([row["SuggestionId"]], 555, 100)
        got = await self.db.get_name_suggestion(row["SuggestionId"])
        self.assertEqual((got["MessageId"], got["MessageChannelId"]), ("555", "100"))

    async def test_ids_are_never_reused(self) -> None:
        row = await self._suggest()
        await self.db.delete_guild_data(G)
        newer = await self._suggest()
        self.assertGreater(newer["SuggestionId"], row["SuggestionId"])

    async def test_deleted_with_the_data_and_purged(self) -> None:
        await self.db.upsert_metric(G, W1, "P", "Power", 1, channel_id=C)
        await self._suggest()
        await self._suggest(channel="200")
        await self.db.record_alias(G, "200", "x", "P", source="admin_rename")
        self.assertEqual(await self.db.name_record_count(G), 3)
        self.assertEqual(await self.db.name_record_count(G, channel_id="200"), 2)
        await self.db.delete_guild_data(G, channel_id=C)
        self.assertEqual(await self.db.open_name_suggestions(G, C), [])
        self.assertEqual(len(await self.db.open_name_suggestions(G, "200")), 1)
        # Suggestions alone keep a server on the retention list...
        await self.db.conn.execute("DELETE FROM PlayerAlias")
        await self.db.conn.commit()
        self.assertIn(G, await self.db.guilds_with_data())
        # ...and go with the purge and with a whole-server delete.
        await self.db.purge_guild(G)
        self.assertEqual(await self.db.name_record_count(G), 0)
        self.assertEqual(await self.db.guilds_with_data(), set())
        await self._suggest()
        await self.db.delete_guild_data(G)
        self.assertEqual(await self.db.name_record_count(G), 0)


class RejectedAliasTests(_DbCase):
    async def test_pairs_are_kept_apart_from_the_keys_answer(self) -> None:
        await self.db.record_alias(G, C, "barnie", "Barnio", source="admin_rename")
        await self.db.record_alias(
            G, C, "barnie", None, source="suggestion_reject", rejected="Barney"
        )
        await self.db.record_alias(
            G, C, "barnie", None, source="suggestion_reject", rejected="Bernie"
        )
        self.assertEqual(await self.db.player_aliases(G, C), {"barnie": "Barnio"})
        self.assertEqual(await self.db.rejected_aliases(G, C), {"barnie": {"Barney", "Bernie"}})
        # The newest answer about a pair wins.
        await self.db.record_alias(G, C, "barnie", "Barney", source="admin_rename")
        self.assertEqual(await self.db.rejected_aliases(G, C), {"barnie": {"Bernie"}})
        await self.db.record_alias(
            G, C, "barnie", None, source="suggestion_reject", rejected="Barney"
        )
        self.assertEqual(await self.db.player_aliases(G, C), {})
        with self.assertRaises(ValueError):
            await self.db.record_alias(G, C, "k", "P", source="suggestion_reject", rejected="Q")

    async def test_rejections_follow_a_rename(self) -> None:
        for name in ("Old", "New"):
            await self.db.record_alias(G, C, "k", None, source="suggestion_reject", rejected=name)
        await self.db.record_alias(G, C, "j", None, source="suggestion_reject", rejected="Old")
        await self.db.repoint_aliases(G, C, "Old", "New")
        self.assertEqual(await self.db.rejected_aliases(G, C), {"k": {"New"}, "j": {"New"}})

    async def test_old_table_is_migrated(self) -> None:
        path = Path(self._tmp.name) / "old.db"
        con = sqlite3.connect(path)
        con.executescript(
            """
            CREATE TABLE PlayerAlias (
                GuildId TEXT NOT NULL, ChannelId TEXT NOT NULL, AliasKey TEXT NOT NULL,
                PlayerName TEXT, Source TEXT NOT NULL, CreatedAt TEXT NOT NULL,
                PRIMARY KEY (GuildId, ChannelId, AliasKey)
            );
            INSERT INTO PlayerAlias VALUES ('g', 'c', 'guogiia', 'GuoGilla', 'admin_rename', 'x');
            INSERT INTO PlayerAlias VALUES ('g', 'c', 'vex', NULL, 'suggestion_reject', 'x');
            """
        )
        con.commit()
        con.close()
        db = Database(path)
        await db.connect()
        try:
            self.assertEqual(await db.player_aliases("g", "c"), {"guogiia": "GuoGilla", "vex": None})
            await db.record_alias("g", "c", "guogiia", None, source="suggestion_reject", rejected="X")
            self.assertEqual(await db.rejected_aliases("g", "c"), {"guogiia": {"X"}})
        finally:
            await db.close()


class RejectedMatchingTests(unittest.TestCase):
    KNOWN = {"Barney": 5, "Barnio": 5}

    def test_rejected_pair_is_not_suggested_but_others_still_match(self) -> None:
        before = match_names(["Barnie"], self.KNOWN)["Barnie"]
        self.assertEqual((before.kind, before.candidate), ("suggest", "Barnio"))
        key = lookalike_key("Barnie")
        # The answered pair is gone (Barney is too far to suggest instead)...
        after = match_names(["Barnie"], self.KNOWN, rejected={key: {"Barnio"}})["Barnie"]
        self.assertEqual((after.kind, after.candidate), ("new", None))
        # ...while rejecting some other player changes nothing.
        unrelated = match_names(["Barnie"], self.KNOWN, rejected={key: {"Barney"}})["Barnie"]
        self.assertEqual((unrelated.kind, unrelated.candidate), ("suggest", "Barnio"))

    def test_rejection_blocks_lookalikes_and_the_models_pick(self) -> None:
        known = {"GuoGilla": 3}
        self.assertEqual(match_names(["Guogilla"], known)["Guogilla"].kind, "lookalike")
        rejected = {lookalike_key("Guogilla"): {"GuoGilla"}}
        self.assertEqual(match_names(["Guogilla"], known, rejected=rejected)["Guogilla"].kind, "new")
        picked = match_names(
            ["Guogila"], known, rejected={"guogiia": {"GuoGilla"}},
            model_matches={"Guogila": "GuoGilla"},
        )
        self.assertEqual(picked["Guogila"].kind, "new")

    def test_a_rejection_does_not_block_a_legitimate_match(self) -> None:
        # The old semantics (a negative alias keyed only by the read) would
        # leave this read unmatched against everyone; a rejected pair
        # only rules out its own player.
        known = {"Thunderstrike": 4, "GuoGilla": 3}
        rejected = {lookalike_key("Thunderstrik"): {"GuoGilla"}}
        m = match_names(["Thunderstrik"], known, rejected=rejected)["Thunderstrik"]
        self.assertEqual((m.kind, m.final), ("fuzzy_auto", "Thunderstrike"))
        blanket = match_names(["Thunderstrik"], known, aliases={lookalike_key("Thunderstrik"): None})
        self.assertEqual(blanket["Thunderstrik"].kind, "new")


# --- Ingest -----------------------------------------------------------------


def _cog(db: Database) -> Ingest:
    settings = SimpleNamespace(
        ocr_vision_base_url="http://x/v1",
        ocr_vision_model="m",
        ocr_vision_api_key="",
        ocr_vision_timeout=5.0,
        ocr_max_concurrency=1, ocr_images_per_upload=1,
    )
    return Ingest(SimpleNamespace(settings=settings, db=db))  # type: ignore[arg-type]


def _result(*rows: tuple[str, str, float]) -> OCRResult:
    return OCRResult(
        kind="general",
        metrics=[ExtractedMetric(name, metric, value) for name, metric, value in rows],
        raw_text="",
        warnings=[],
    )


class _IngestCase(_DbCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        await self.db.upsert_metrics(
            G,
            [(W1, "GuoGilla", "Power", 30e6), (W1, "Thunderstrike", "Power", 20e6)],
            channel_id=C,
        )
        self.cog = _cog(self.db)

    async def _upload(self, *rows, week=W2, uploader=UPLOADER) -> str:
        image = ImageSource(key="k", filename="s.png", data=b"")
        with patch("bot.cogs.ingest.extract_metrics_from_image", return_value=_result(*rows)):
            return await self.cog._process_attachments(
                [image], "general", week, G, C, uploader_id=uploader
            )


class IngestPersistTests(_IngestCase):
    async def test_ocr_batch_stores_suggestions(self) -> None:
        summary = await self._upload(("Guogila", "Power", 90e6))
        self.assertIsInstance(summary, IngestReport)
        self.assertIn("❓ `Guogila` may be `GuoGilla`", summary)
        (s,) = summary.suggestions
        self.assertEqual(
            (s["ReadName"], s["SuggestedName"], s["Kind"], s["UploaderId"], s["WeekStart"]),
            ("Guogila", "GuoGilla", "misread", str(UPLOADER), W2),
        )
        self.assertGreater(s["Score"], 0.7)
        # Saved under the read name, as before.
        self.assertEqual((await self.db.player_name_counts(G, C))["Guogila"], 1)
        # Guogila is a stored name now, so a later upload matches it exactly
        # and the suggestion isn't repeated (an open pair is never stored twice).
        again = await self._upload(("Guogila", "Power", 91e6), week=W3, uploader=OTHER)
        self.assertEqual(again.suggestions, ())
        self.assertEqual(await self.db.count_open_name_suggestions(G, C), 1)

    async def test_pasted_rows_store_suggestions(self) -> None:
        count, notes, suggestions = await self.cog._ingest_pasted(
            G, C, "power", "Guogila, 90000000", W2, uploader_id=UPLOADER
        )
        self.assertEqual(count, 1)
        self.assertIn("❓ `Guogila` may be `GuoGilla`", notes)
        self.assertEqual([s["UploaderId"] for s in suggestions], [str(UPLOADER)])

    async def test_storage_failure_keeps_the_reply(self) -> None:
        with patch.object(
            self.db, "create_name_suggestion", side_effect=RuntimeError("x")
        ), self.assertLogs("bot.cogs.ingest", "ERROR"):
            summary = await self._upload(("Guogila", "Power", 90e6))
        self.assertIn("❓ `Guogila` may be `GuoGilla`", summary)
        self.assertEqual(summary.suggestions, ())


def _reply_interaction(*, expired: bool = False):
    sent: list[dict] = []
    message = SimpleNamespace(id=555, channel=SimpleNamespace(id=int(C)))

    async def send(content, **kwargs):
        sent.append({"content": content, **kwargs})
        return message

    channel = SimpleNamespace(send=send)
    return SimpleNamespace(
        user=SimpleNamespace(id=UPLOADER, mention="<@7>"),
        channel=channel,
        channel_id=int(C),
        is_expired=lambda: expired,
        followup=SimpleNamespace(send=send),
        sent=sent,
    )


def _labels(view: discord.ui.View) -> list[list[str]]:
    rows: dict[int, list[str]] = {}
    for item in view.children:
        rows.setdefault(item._rendered_row if item._rendered_row is not None else item.row, []).append(item.label)
    return [rows[r] for r in sorted(rows)]


class ReplyTests(_IngestCase):
    async def _reply(self, n: int, *, expired: bool = False):
        rows = [await self._suggest(f"Reader{i}x", "GuoGilla") for i in range(n)]
        inter = _reply_interaction(expired=expired)
        await self.cog._reply_with_suggestions(inter, IngestReport("Batch complete.", rows))  # type: ignore[arg-type]
        return rows, inter.sent

    async def test_buttons_on_the_reply_and_message_recorded(self) -> None:
        rows, sent = await self._reply(2)
        (msg,) = sent
        view = msg["view"]
        self.assertTrue(view.is_finished())  # never tracked by discord.py (see detached)
        self.assertEqual(
            [[c["custom_id"] for c in row["components"]] for row in view.to_components()],
            [
                [f"names:sug:{rows[0]['SuggestionId']}:yes", f"names:sug:{rows[0]['SuggestionId']}:no"],
                [f"names:sug:{rows[1]['SuggestionId']}:yes", f"names:sug:{rows[1]['SuggestionId']}:no"],
            ],
        )
        self.assertIn("Same player: Reader0x → GuoGilla", str(view.to_components()))
        self.assertIn("2** possible name match(es) to confirm below", msg["content"])
        got = await self.db.get_name_suggestion(rows[1]["SuggestionId"])
        self.assertEqual((got["MessageId"], got["MessageChannelId"]), ("555", C))

    async def test_more_than_five_point_to_name_review(self) -> None:
        rows, sent = await self._reply(7)
        msg = sent[-1]
        self.assertEqual(len(msg["view"].to_components()), 5)
        self.assertIn("…and **2** more: answer them with `/admin name-review`", msg["content"])
        self.assertIsNone((await self.db.get_name_suggestion(rows[6]["SuggestionId"]))["MessageId"])

    async def test_buttons_survive_the_channel_fallback(self) -> None:
        _, sent = await self._reply(1, expired=True)
        (msg,) = sent
        self.assertIn("view", msg)
        self.assertIn("your OCR results", msg["content"])
        self.assertNotIn("ephemeral", msg)

    async def test_long_reply_keeps_buttons_on_the_last_message(self) -> None:
        row = await self._suggest()
        inter = _reply_interaction()
        text = "\n".join(f"line {i} " + "x" * 80 for i in range(100))
        await self.cog._reply_with_suggestions(inter, IngestReport(text, [row]))  # type: ignore[arg-type]
        self.assertGreater(len(inter.sent), 1)
        self.assertTrue(all("view" not in m for m in inter.sent[:-1]))
        self.assertIn("view", inter.sent[-1])

    async def test_no_suggestions_no_buttons(self) -> None:
        inter = _reply_interaction()
        await self.cog._reply_with_suggestions(inter, "No images to process.")  # type: ignore[arg-type]
        self.assertNotIn("view", inter.sent[0])


# --- Answering --------------------------------------------------------------


class _Response:
    def __init__(self) -> None:
        self.messages: list[str] = []
        self.edited_view: discord.ui.View | None = None
        self.deferred = False

    def is_done(self) -> bool:
        return bool(self.messages) or self.edited_view is not None or self.deferred

    async def send_message(self, content, **kwargs):
        self.messages.append(content)

    async def edit_message(self, *, view=None, content=None):
        self.edited_view = view

    async def defer(self, **kwargs):
        self.deferred = True


def _click(db: Database, user: int, *, admin: bool = False, message=None, backups=False):
    response = _Response()
    followups: list[str] = []
    edits: list[discord.ui.View] = []

    async def followup_send(content, **kwargs):
        followups.append(content)

    async def edit_original_response(*, view=None, content=None):
        edits.append(view)

    bot = SimpleNamespace(db=db, backups_enabled=backups)
    return SimpleNamespace(
        client=bot,
        guild_id=int(G),
        user=SimpleNamespace(id=user, display_name=f"user{user}"),
        permissions=SimpleNamespace(administrator=admin),
        message=message,
        response=response,
        followup=SimpleNamespace(send=followup_send),
        edit_original_response=edit_original_response,
        followups=followups,
        edits=edits,
    )


def _message(view: discord.ui.View):
    return SimpleNamespace(
        components=[discord.ActionRow(row) for row in view.to_components()]  # type: ignore[arg-type]
    )


def _rows(view: discord.ui.View) -> list[list[dict]]:
    return [row["components"] for row in view.to_components()]


class AnswerTests(_IngestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        await self.db.upsert_metrics(G, [(W2, "Guogila", "Power", 90e6)], channel_id=C)
        await self.db.upsert_metrics(G, [(W2, "Barnie", "Power", 5e6)], channel_id=C)
        await self.db.upsert_metrics(G, [(W1, "Barney", "Power", 1e6)], channel_id=C)
        # An older alias that pointed at the misread spelling.
        await self.db.record_alias(G, C, "guogiiia", "Guogila", source="admin_rename")
        self.s = await self._suggest()
        self.other = await self._suggest("Barnie", "Barney")
        self.view = nr.suggestion_view([self.s, self.other])

    async def _answer(self, user=UPLOADER, action="yes", *, admin=False, sid=None, **kw):
        inter = _click(self.db, user, admin=admin, message=_message(self.view), **kw)
        await nr.answer_suggestion(inter, sid or self.s["SuggestionId"], action)  # type: ignore[arg-type]
        return inter

    async def _status(self, sid=None) -> str:
        return (await self.db.get_name_suggestion(sid or self.s["SuggestionId"]))["Status"]

    async def test_only_uploader_or_admin(self) -> None:
        inter = await self._answer(OTHER, "no")
        self.assertEqual(inter.response.messages, [nr.DENIED_MESSAGE])
        self.assertEqual(await self._status(), "open")
        inter = await self._answer(ADMIN, "no", admin=True)
        self.assertEqual(await self._status(), "rejected")
        self.assertEqual(inter.response.messages, [])
        inter = await self._answer(UPLOADER, "no", sid=self.other["SuggestionId"])
        self.assertEqual(await self._status(self.other["SuggestionId"]), "rejected")

    async def test_accept_misread(self) -> None:
        inter = await self._answer()
        self.assertEqual(await self._status(), "accepted")
        got = await self.db.get_name_suggestion(self.s["SuggestionId"])
        self.assertEqual(got["ResolvedBy"], str(UPLOADER))
        names = await self.db.player_name_counts(G, C)
        self.assertNotIn("Guogila", names)
        self.assertEqual(names["GuoGilla"], 2)
        self.assertEqual(
            await self.db.player_aliases(G, C),
            {lookalike_key("Guogila"): "GuoGilla", "guogiiia": "GuoGilla"},
        )
        async with self.db.conn.execute(
            "SELECT Source FROM PlayerAlias WHERE AliasKey = ?", (lookalike_key("Guogila"),)
        ) as cur:
            self.assertEqual((await cur.fetchone())["Source"], "suggestion_accept")
        # The answered row shows its outcome, disabled; the other row is untouched.
        (view,) = inter.edits
        first, second = _rows(view)
        self.assertEqual(len(first), 1)
        self.assertTrue(first[0]["disabled"])
        self.assertIn("✅ Guogila merged into GuoGilla by user7", first[0]["label"])
        self.assertEqual(
            [b["custom_id"] for b in second],
            [f"names:sug:{self.other['SuggestionId']}:yes", f"names:sug:{self.other['SuggestionId']}:no"],
        )
        self.assertTrue(inter.response.deferred)

    async def test_accept_rename_moves_old_to_new(self) -> None:
        # Barney (old, stored) renamed to Barnie (new, read): new becomes canonical.
        await self.db.record_alias(G, C, "bamey", "Barney", source="admin_rename")
        rename = await self._suggest("Barnie", "Barney", kind="rename")
        self.assertEqual(rename["SuggestionId"], self.other["SuggestionId"])  # same open pair
        await self.db.conn.execute(
            "UPDATE NameSuggestion SET Kind = 'rename' WHERE SuggestionId = ?",
            (rename["SuggestionId"],),
        )
        await self.db.conn.commit()
        inter = await self._answer(sid=rename["SuggestionId"])
        names = await self.db.player_name_counts(G, C)
        self.assertNotIn("Barney", names)
        self.assertEqual(names["Barnie"], 2)
        aliases = await self.db.player_aliases(G, C)
        self.assertEqual(aliases[lookalike_key("Barney")], "Barnie")
        self.assertEqual(aliases["bamey"], "Barnie")
        async with self.db.conn.execute(
            "SELECT Source FROM PlayerAlias WHERE AliasKey = ?", (lookalike_key("Barney"),)
        ) as cur:
            self.assertEqual((await cur.fetchone())["Source"], "rename")
        self.assertIn("✅ Barney renamed to Barnie", _rows(inter.edits[0])[1][0]["label"])

    async def test_reject_records_pair_and_stops_repeats(self) -> None:
        inter = await self._answer(action="no")
        self.assertEqual(await self._status(), "rejected")
        self.assertEqual(
            await self.db.rejected_aliases(G, C), {lookalike_key("Guogila"): {"GuoGilla"}}
        )
        self.assertEqual(await self.db.player_aliases(G, C), {"guogiiia": "Guogila"})
        self.assertIn("❌ Guogila kept separate from GuoGilla by user7", _rows(inter.response.edited_view)[0][0]["label"])
        # Guogila is stored now, so drop it to make the matcher consider the pair again.
        await self.db.conn.execute("DELETE FROM WeeklyMetrics WHERE PlayerName = 'Guogila'")
        await self.db.conn.commit()
        summary = await self._upload(("Guogila", "Power", 95e6), week=W3)
        self.assertNotIn("may be `GuoGilla`", summary)
        self.assertEqual(summary.suggestions, ())

    async def test_conflict_leaves_it_open(self) -> None:
        await self.db.upsert_metrics(G, [(W2, "GuoGilla", "Power", 31e6)], channel_id=C)
        inter = await self._answer()
        self.assertEqual(await self._status(), "open")
        (text,) = inter.response.messages
        self.assertIn("Nothing changed", text)
        self.assertIn("/admin rename-player", text)
        self.assertIn("on_conflict", text)
        self.assertEqual((await self.db.player_name_counts(G, C))["Guogila"], 1)
        self.assertIsNone(inter.response.edited_view)

    async def test_backup_failure_changes_nothing(self) -> None:
        async def broken(*args, **kwargs):
            raise OSError("disk full")

        settings = SimpleNamespace(backup_dir=Path(self._tmp.name), backup_keep=3)
        inter = _click(self.db, UPLOADER, message=_message(self.view), backups=True)
        inter.client.settings = settings
        with patch.object(nr, "create_backup", broken), self.assertLogs("bot.utils.name_review", "ERROR"):
            await nr.answer_suggestion(inter, self.s["SuggestionId"], "yes")  # type: ignore[arg-type]
        self.assertEqual(await self._status(), "open")
        self.assertIn("safety backup failed", inter.followups[0])
        self.assertIn("Guogila", await self.db.player_name_counts(G, C))

    async def test_stale_on_click(self) -> None:
        await self.db.rename_player(G, "Guogila", "Someone", channel_id=C)
        inter = await self._answer()
        self.assertEqual(await self._status(), "stale")
        self.assertIn("no longer applies", _rows(inter.response.edited_view)[0][0]["label"])

    async def test_already_answered_and_gone(self) -> None:
        await self._answer(action="no")
        inter = await self._answer()
        self.assertEqual(await self._status(), "rejected")
        self.assertIn("kept separate", _rows(inter.response.edited_view)[0][0]["label"])
        inter = await self._answer(sid=999)
        self.assertEqual(inter.response.messages, [nr.GONE_MESSAGE])

    async def test_other_guild_cannot_answer(self) -> None:
        inter = _click(self.db, UPLOADER, message=_message(self.view))
        inter.guild_id = 99
        await nr.answer_suggestion(inter, self.s["SuggestionId"], "no")  # type: ignore[arg-type]
        self.assertEqual(inter.response.messages, [nr.GONE_MESSAGE])
        self.assertEqual(await self._status(), "open")


class CustomIdTests(unittest.IsolatedAsyncioTestCase):
    async def test_round_trip(self) -> None:
        custom_id = nr.suggestion_custom_id(42, "yes")
        self.assertEqual(custom_id, "names:sug:42:yes")
        self.assertEqual(nr.parse_suggestion_custom_id(custom_id), (42, "yes"))
        self.assertIsNone(nr.parse_suggestion_custom_id("names:sug:42:maybe"))
        self.assertIsNone(nr.parse_suggestion_custom_id("names:done:42"))
        self.assertIsNone(nr.parse_suggestion_custom_id(None))
        # discord.py rebuilds the item from the clicked button's custom_id.
        button = nr.SuggestionButton(42, "no", label="New player")
        match = nr.SuggestionButton.__discord_ui_compiled_template__.fullmatch(button.custom_id)
        rebuilt = await nr.SuggestionButton.from_custom_id(None, button.item, match)  # type: ignore[arg-type]
        self.assertEqual((rebuilt.suggestion_id, rebuilt.action), (42, "no"))
        self.assertEqual(rebuilt.custom_id, "names:sug:42:no")
        page = nr.ReviewPageButton("123", 2)
        match = nr.ReviewPageButton.__discord_ui_compiled_template__.fullmatch(page.custom_id)
        rebuilt_page = await nr.ReviewPageButton.from_custom_id(None, page.item, match)  # type: ignore[arg-type]
        self.assertEqual((rebuilt_page.channel_id, rebuilt_page.page), ("123", 2))

    def test_registered_on_the_bot(self) -> None:
        source = (ROOT / "bot" / "main.py").read_text()
        self.assertIn("add_dynamic_items(*name_review.DYNAMIC_ITEMS)", source)
        self.assertEqual(
            set(nr.DYNAMIC_ITEMS),
            {
                nr.SuggestionButton,
                nr.ReviewCursorButton,
                nr.ReviewPageButton,
                nr.ReviewButton,
                nr.MergeAllButton,
            },
        )


# --- /admin name-review -------------------------------------------------------


class NameReviewTests(_DbCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        names = [f"Player{chr(65 + i)}x" for i in range(6)]
        await self.db.upsert_metrics(
            G, [(W1, n, "Power", 1e6) for n in names] + [(W1, "Target", "Power", 1)], channel_id=C
        )
        self.rows = [await self._suggest(n, "Target") for n in names]

    async def _review(self, channel=None, *, tiers=None):
        sent: list[dict] = []

        async def send(content, **kwargs):
            sent.append({"content": content, **kwargs})

        bot = SimpleNamespace(db=self.db)
        if tiers is not None:
            bot.tiers = tiers
        inter = SimpleNamespace(
            client=bot,
            guild_id=int(G),
            channel_id=int(C),
            response=SimpleNamespace(defer=AsyncMock(), is_done=lambda: True),
            followup=SimpleNamespace(send=send),
        )
        cog = Admin(bot)  # type: ignore[arg-type]
        await Admin.name_review.callback(cog, inter, channel)
        return sent

    async def test_pages_and_stale(self) -> None:
        # One suggestion lost a name's rows: it closes as stale when listed.
        await self.db.conn.execute("DELETE FROM WeeklyMetrics WHERE PlayerName = 'PlayerAx'")
        await self.db.conn.commit()
        (msg,) = await self._review()
        self.assertTrue(msg["ephemeral"])
        self.assertIn("**5 open name suggestion(s)", msg["content"])
        self.assertIn("(showing 1–4)", msg["content"])
        self.assertIn("uploaded by <@7>", msg["content"])
        rows = _rows(msg["view"])
        self.assertEqual(len(rows), nr.REVIEW_PAGE_SIZE + 1)
        sid = self.rows[1]["SuggestionId"]
        # Yes, no and (in a review) skip.
        self.assertEqual(
            [b["custom_id"] for b in rows[0]],
            [f"names:sug:{sid}:yes", f"names:sug:{sid}:no", f"names:sug:{sid}:skip"],
        )
        last_shown = self.rows[4]["SuggestionId"]
        # The next page starts after the last suggestion shown (a cursor).
        self.assertEqual([b["custom_id"] for b in rows[-1]], [f"names:from:{C}:{last_shown}"])
        self.assertEqual((await self.db.get_name_suggestion(self.rows[0]["SuggestionId"]))["Status"], "stale")
        content, view = await nr.review_page(self.db, G, C, last_shown)
        self.assertIn("(showing 5–5)", content)
        self.assertIn("PlayerFx", content)
        self.assertEqual(
            [b["custom_id"] for b in _rows(view)[-1]], [f"names:from:{C}:0"]
        )
        # Answering everything on the first page doesn't push the rest off it.
        for row in self.rows[1:5]:
            await self.db.resolve_name_suggestion(row["SuggestionId"], "rejected")
        content, _ = await nr.review_page(self.db, G, C, last_shown)
        self.assertIn("PlayerFx", content)
        # A cursor past the end starts over.
        content, _ = await nr.review_page(self.db, G, C, 10_000)
        self.assertIn("**1.**", content)

    async def test_other_channel_and_empty(self) -> None:
        (msg,) = await self._review(SimpleNamespace(id=200))
        self.assertIn("No open name suggestions in <#200>", msg["content"])
        self.assertNotIn("view", msg)

    async def test_page_button_needs_admin_or_uploader(self) -> None:
        response = _Response()
        inter = SimpleNamespace(
            client=SimpleNamespace(db=self.db), guild_id=int(G),
            permissions=SimpleNamespace(administrator=False), response=response,
            user=SimpleNamespace(id=OTHER),
        )
        await nr.ReviewCursorButton(C, 0).callback(inter)  # type: ignore[arg-type]
        self.assertEqual(response.messages, [nr.REVIEW_DENIED_MESSAGE])
        inter.permissions.administrator = True
        await nr.ReviewCursorButton(C, 0).callback(inter)  # type: ignore[arg-type]
        self.assertIsNotNone(response.edited_view)
        # The uploader of open suggestions there may page through them too.
        uploader = _Response()
        inter.permissions.administrator, inter.user.id, inter.response = False, UPLOADER, uploader
        await nr.ReviewCursorButton(C, 0).callback(inter)  # type: ignore[arg-type]
        self.assertIsNotNone(uploader.edited_view)
        # The first build's page buttons open the review from the start.
        legacy = _Response()
        inter.response = legacy
        await nr.ReviewPageButton(C, 1).callback(inter)  # type: ignore[arg-type]
        self.assertIsNotNone(legacy.edited_view)

    async def test_gated_by_auto_names(self) -> None:
        (check,) = [c for c in Admin.name_review.checks if getattr(c, "feature", None)]
        self.assertEqual(check.feature, "auto_names")

        def interaction(enforced: bool):
            return SimpleNamespace(
                client=SimpleNamespace(tiers=Tiers(self.db, enforced=enforced)),
                guild_id=int(G),
                response=SimpleNamespace(is_done=lambda: False, send_message=AsyncMock()),
            )

        # Not enforced: a no-op, as for every feature.
        self.assertTrue(await check(interaction(False)))
        # Enforced, on Free: refused with the upgrade message.
        locked = interaction(True)
        with self.assertRaises(FeatureLocked):
            await check(locked)
        locked.response.send_message.assert_awaited()


class DataDeleteTests(_DbCase):
    """/data delete in a channel whose metrics are gone but name records aren't."""

    async def _delete(self) -> tuple[list[str], list[str]]:
        from bot.cogs import data as data_cog

        cog = data_cog.Data(SimpleNamespace(  # type: ignore[arg-type]
            db=self.db, settings=SimpleNamespace(data_retention_days=30), backups_enabled=False
        ))
        prompts: list[str] = []
        edits: list[str] = []

        async def send_message(content, view=None, ephemeral=False):
            prompts.append(content)

        async def edit_original_response(content=None, view=None):
            edits.append(content)

        async def confirm(view):
            view.confirmed = True
            return False

        inter = SimpleNamespace(
            guild_id=int(G), channel_id=int(C), guild=None, user=SimpleNamespace(id=5),
            response=SimpleNamespace(send_message=send_message),
            edit_original_response=edit_original_response,
        )
        with patch.object(data_cog.ConfirmDeleteView, "wait", confirm), self.assertLogs(
            "bot.cogs.data", "WARNING"
        ):
            await cog.delete.callback(cog, inter, None)
        return prompts, edits

    async def test_name_records_alone_are_deleted(self) -> None:
        await self._suggest()
        await self.db.record_alias(G, C, "x", "P", source="admin_rename")
        prompts, edits = await self._delete()
        self.assertIn("**2** saved player-name fix(es) and suggestion(s)", prompts[0])
        self.assertIn("Deleted the saved player-name fixes and suggestions", edits[-1])
        self.assertEqual(await self.db.name_record_count(G), 0)


if __name__ == "__main__":
    unittest.main()
