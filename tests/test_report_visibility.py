"""Tests for private /report replies, the Share button and /setup report_visibility."""

from __future__ import annotations

import io
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import discord  # noqa: E402

from bot.cogs.reports import ReportScope, Reports, ShareReportView  # noqa: E402
from bot.db import Database  # noqa: E402

GUILD = 1


def _choice(value: str) -> discord.app_commands.Choice[str]:
    return discord.app_commands.Choice(name=value, value=value)


def _interaction():
    """Records each followup, reading (and closing) files as a real send does."""
    sent: list[dict] = []

    async def send(content=None, **kwargs):
        if content is not None:
            kwargs["content"] = content
        if "file" in kwargs:
            f = kwargs["file"]
            kwargs["file"] = (f.filename, f.fp.read())
            f.close()
        sent.append(kwargs)
        return SimpleNamespace(edit=AsyncMock())

    inter = SimpleNamespace(
        guild=None, guild_id=GUILD, user=SimpleNamespace(id=9, mention="<@9>"),
        response=SimpleNamespace(defer=AsyncMock(), edit_message=AsyncMock()),
        followup=SimpleNamespace(send=send),
    )
    return inter, sent


class ReportVisibilityTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self._tmp.name) / "test.db")
        await self.db.connect()
        self.cog = Reports(SimpleNamespace(db=self.db))  # type: ignore[arg-type]

    async def asyncTearDown(self) -> None:
        await self.db.close()
        self._tmp.cleanup()

    async def _run(self, command: str, **kwargs):
        inter, sent = _interaction()
        scope = ReportScope(str(GUILD), ["5"], False, {})
        with patch.object(self.cog, "_resolve_scope_or_prompt", AsyncMock(return_value=scope)):
            await getattr(Reports, f"report_{command}").callback(
                self.cog, inter, scope=_choice("select"), **kwargs
            )
        return inter, sent

    async def test_every_report_follows_the_setting(self) -> None:
        reports = {
            "week": {}, "versus": {}, "tech": {},
            "player": {"name": "Ann"},
            "trend": {"metric": _choice("power")},
            "growth": {"metric": _choice("power")},
            "leaderboard": {"metric": _choice("power")},
        }
        # A new /report command must be added here (roadmap has its own card).
        self.assertEqual(set(reports), {c.name for c in Reports.report.commands} - {"roadmap"})
        for visibility, private in ((None, True), ("public", False)):
            await self.db.set_report_visibility(str(GUILD), visibility)
            for command, kwargs in reports.items():
                with self.subTest(command, visibility=visibility):
                    inter, sent = await self._run(command, **kwargs)
                    inter.response.defer.assert_awaited_once_with(ephemeral=private)
                    self.assertTrue(sent)
                    self.assertTrue(all(m["ephemeral"] is private for m in sent))
                    # Only the last message of a private report has the button.
                    self.assertEqual(["view" in m for m in sent], [False] * (len(sent) - 1) + [private])

    async def _send(self, text: str = "a report"):
        inter, sent = _interaction()
        await self.cog._send_text(
            inter, text, private=True, headline="Top: Ann",
            files=[discord.File(io.BytesIO(b"csv"), filename="full.csv")],
            file=discord.File(io.BytesIO(b"png"), filename="chart.png"),
        )
        return sent

    async def test_share_posts_the_whole_report_once(self) -> None:
        sent = await self._send("\n".join(f"line {i} " + "x" * 60 for i in range(80)))
        self.assertEqual([m["file"] for m in sent[-2:]], [("full.csv", b"csv"), ("chart.png", b"png")])
        view = sent[-1]["view"]
        click, posted = _interaction()
        await ShareReportView.share(view, click, view.children[0])
        self.assertEqual(len(posted), len(sent))
        self.assertGreater(len(posted), 3)
        self.assertFalse(any(m.get("ephemeral") for m in posted))
        self.assertTrue(posted[0]["content"].startswith("Shared by <@9>\nTop: Ann\n"))
        self.assertFalse(posted[0]["allowed_mentions"].users)
        self.assertTrue(all(len(m.get("content", "")) <= 2000 for m in posted))
        self.assertEqual([m.get("file") for m in posted], [m.get("file") for m in sent])
        # A second click, before Discord shows the button disabled, posts nothing.
        again, posted = _interaction()
        await ShareReportView.share(view, again, view.children[0])
        self.assertEqual(posted, [])
        again.response.defer.assert_awaited_once_with()

    async def test_credit_gets_its_own_message_when_the_first_is_full(self) -> None:
        view = ShareReportView(["x" * 2000], [])
        click, posted = _interaction()
        await ShareReportView.share(view, click, view.children[0])
        self.assertEqual([m["content"] for m in posted], ["Shared by <@9>", "x" * 2000])

    async def test_failed_share_is_reported_privately(self) -> None:
        view = ShareReportView(["x"], [])
        click, _ = _interaction()
        error = discord.HTTPException(SimpleNamespace(status=403, reason="no"), "no")  # type: ignore[arg-type]
        click.followup.send = AsyncMock(side_effect=[error, None])
        with self.assertLogs("bot.cogs.reports", "ERROR"):
            await ShareReportView.share(view, click, view.children[0])
        self.assertTrue(click.followup.send.await_args.kwargs["ephemeral"])

    async def test_button_goes_away_on_timeout(self) -> None:
        view = (await self._send())[-1]["view"]
        await view.on_timeout()
        view.message.edit.assert_awaited_once_with(view=None)


if __name__ == "__main__":
    unittest.main()
