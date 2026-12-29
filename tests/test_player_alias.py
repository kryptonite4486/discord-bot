"""Learned name aliases (PlayerAlias): storage, deletion, the rename hook and matching."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

# Allow `python tests/test_player_alias.py` from repo root
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bot.cogs.admin import Admin  # noqa: E402
from bot.cogs.ingest import Ingest  # noqa: E402
from bot.db import Database  # noqa: E402
from bot.ocr.pipeline import ExtractedMetric, OCRResult  # noqa: E402
from bot.utils.archive import ImageSource  # noqa: E402
from bot.utils.names import lookalike_key  # noqa: E402

W1, W2, W3 = "2026-09-20", "2026-09-27", "2026-10-04"


class _DbCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self._tmp.name) / "t.db")
        await self.db.connect()

    async def asyncTearDown(self) -> None:
        await self.db.close()
        self._tmp.cleanup()


class AliasDbTests(_DbCase):
    async def test_record_upsert_and_negative(self) -> None:
        await self.db.record_alias("g", "c", "guogiia", "GuoGilla", source="admin_rename")
        await self.db.record_alias("g", "c", "vex", None, source="suggestion_reject")
        await self.db.record_alias("g", "c2", "guogiia", "Other", source="admin_rename")
        self.assertEqual(
            await self.db.player_aliases("g", "c"), {"guogiia": "GuoGilla", "vex": None}
        )
        # A later answer for the same key replaces the earlier one.
        await self.db.record_alias("g", "c", "guogiia", None, source="suggestion_reject")
        self.assertIsNone((await self.db.player_aliases("g", "c"))["guogiia"])
        self.assertEqual(await self.db.player_aliases("g", "c2"), {"guogiia": "Other"})
        self.assertEqual(await self.db.player_aliases("other", "c"), {})

    async def test_invalid_source_and_key(self) -> None:
        with self.assertRaises(ValueError):
            await self.db.record_alias("g", "c", "k", "P", source="guess")
        with self.assertRaises(ValueError):
            await self.db.record_alias("g", "c", "", "P", source="rename")

    async def test_repoint(self) -> None:
        for channel in ("c1", "c2"):
            await self.db.record_alias("g", channel, "a", "Old", source="admin_rename")
        await self.db.record_alias("g", "c1", "b", "Keep", source="admin_rename")
        self.assertEqual(await self.db.repoint_aliases("g", "c1", "Old", "New"), 1)
        self.assertEqual(await self.db.player_aliases("g", "c1"), {"a": "New", "b": "Keep"})
        self.assertEqual(await self.db.player_aliases("g", "c2"), {"a": "Old"})
        self.assertEqual(await self.db.repoint_aliases("g", None, "Old", "New"), 1)
        self.assertEqual(await self.db.player_aliases("g", "c2"), {"a": "New"})

    async def test_deleted_with_the_data(self) -> None:
        for guild, channel in (("g", "c1"), ("g", "c2"), ("h", "c1")):
            await self.db.upsert_metric(guild, W1, "P", "Power", 1, channel_id=channel)
            await self.db.record_alias(guild, channel, "x", "P", source="admin_rename")
        await self.db.delete_guild_data("g", channel_id="c1")
        self.assertEqual(await self.db.player_aliases("g", "c1"), {})
        self.assertEqual(await self.db.player_aliases("g", "c2"), {"x": "P"})
        await self.db.delete_guild_data("g")
        self.assertEqual(await self.db.player_aliases("g", "c2"), {})
        # Aliases alone keep a server on the retention list, and purge removes them.
        await self.db.delete_guild_data("h", channel_id="c1")
        await self.db.record_alias("h", "c9", "y", "Q", source="rename")
        self.assertIn("h", await self.db.guilds_with_data())
        await self.db.purge_guild("h")
        self.assertEqual(await self.db.player_aliases("h", "c9"), {})
        self.assertEqual(await self.db.guilds_with_data(), set())


def _interaction(channel_id: int = 1) -> SimpleNamespace:
    sent: list[str] = []

    async def send(text, **kwargs):
        sent.append(text)

    return SimpleNamespace(
        guild_id=10,
        channel_id=channel_id,
        user="admin",
        response=SimpleNamespace(defer=AsyncMock()),
        followup=SimpleNamespace(send=send),
        sent=sent,
    )


class RenameHookTests(_DbCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        await self.db.upsert_metrics(
            "10",
            [(W1, "GuoGilla", "Power", 30e6), (W2, "Guogila", "Power", 31e6)],
            channel_id="1",
        )
        await self.db.upsert_metrics("10", [(W2, "Guogila", "Power", 5e6)], channel_id="2")
        # An older alias that pointed at the misread spelling.
        await self.db.record_alias("10", "1", "guogiiia", "Guogila", source="suggestion_accept")
        self.cog = Admin(SimpleNamespace(db=self.db, backups_enabled=False))  # type: ignore[arg-type]

    async def _rename(self, old: str, new: str, *, server: bool = False) -> list[str]:
        inter = _interaction()
        scope = SimpleNamespace(value="server") if server else None
        await Admin.rename_player.callback(self.cog, inter, old, new, scope, None)
        return inter.sent

    async def test_records_alias_and_repoints_in_this_channel(self) -> None:
        sent = await self._rename("Guogila", "GuoGilla")
        self.assertIn("Later uploads that read `Guogila` will be saved as `GuoGilla`", sent[0])
        self.assertEqual(
            await self.db.player_aliases("10", "1"),
            {lookalike_key("Guogila"): "GuoGilla", "guogiiia": "GuoGilla"},
        )
        self.assertEqual(await self.db.player_aliases("10", "2"), {})

    async def test_server_scope_covers_each_channel_with_rows(self) -> None:
        await self._rename("Guogila", "GuoGilla", server=True)
        self.assertEqual(
            (await self.db.player_aliases("10", "2")), {lookalike_key("Guogila"): "GuoGilla"}
        )

    async def test_stopped_rename_records_nothing(self) -> None:
        await self.db.upsert_metrics("10", [(W2, "GuoGilla", "Power", 1)], channel_id="1")
        sent = await self._rename("Guogila", "GuoGilla")
        self.assertIn("Nothing changed", sent[0])
        self.assertEqual(await self.db.player_aliases("10", "1"), {"guogiiia": "Guogila"})

    async def test_alias_failure_does_not_fail_the_rename(self) -> None:
        with patch.object(self.db, "record_alias", side_effect=RuntimeError("x")), self.assertLogs(
            "bot.utils.name_review", "ERROR"
        ):
            sent = await self._rename("Guogila", "GuoGilla")
        self.assertIn("Renamed `Guogila` → `GuoGilla`", sent[0])
        self.assertNotIn("Later uploads", sent[0])


class AliasMatchingTests(_DbCase):
    async def test_rename_then_the_same_misread_matches(self) -> None:
        await self.db.upsert_metrics(
            "10",
            [(W1, "GuoGilla", "Power", 30e6), (W2, "Guogila", "Power", 90e6)],
            channel_id="1",
        )
        settings = SimpleNamespace(
            ocr_vision_base_url="http://x/v1",
            ocr_vision_model="m",
            ocr_vision_api_key="",
            ocr_vision_timeout=5.0,
            ocr_max_concurrency=1, ocr_images_per_upload=1,
        )
        ingest = Ingest(SimpleNamespace(settings=settings, db=self.db))  # type: ignore[arg-type]

        async def upload(value: float) -> str:
            result = OCRResult(
                kind="general",
                metrics=[ExtractedMetric("Guogila", "Power", value)],
                raw_text="",
                warnings=[],
            )
            image = ImageSource(key="k", filename="s.png", data=b"")
            with patch("bot.cogs.ingest.extract_metrics_from_image", return_value=result):
                return await ingest._process_attachments([image], "general", W3, "10", "1")

        # Before: the misread is a stored (split) player of its own.
        self.assertNotIn("🔤", await upload(95e6))
        # An admin merges it.
        admin = Admin(SimpleNamespace(db=self.db, backups_enabled=False))  # type: ignore[arg-type]
        await Admin.rename_player.callback(admin, _interaction(), "Guogila", "GuoGilla", None, None)
        # The same misread now lands on GuoGilla through the alias (tier 2).
        # Without it, the value differing from the one GuoGilla already has
        # this week would make the fuzzy match only a suggestion.
        summary = await upload(97e6)
        self.assertIn("🔤 matched `Guogila` → `GuoGilla`", summary)
        self.assertEqual(await self.db.player_name_counts("10", "1"), {"GuoGilla": 3})
        await self.db.conn.execute("DELETE FROM PlayerAlias")
        await self.db.conn.commit()
        self.assertIn("❓ `Guogila` may be `GuoGilla`", await upload(99e6))

if __name__ == "__main__":
    unittest.main()
