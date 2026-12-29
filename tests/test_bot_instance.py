"""Tests for running a second (testing) bot instance: BOT_INSTANCE parsing, the
DEV_GUILD_ID guard, and the instance label on operator alerts and /ops health."""

from __future__ import annotations

import os
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bot.config import Settings  # noqa: E402
from bot.utils.health import HealthState, format_health_report, instance_prefix  # noqa: E402

T0 = datetime(2026, 10, 6, 12, 0, tzinfo=timezone.utc)


def _settings(**env: str) -> Settings:
    with patch.dict(os.environ, {"DISCORD_TOKEN": "test-token", **env}, clear=True):
        return Settings.from_env()


class BotInstanceSettingTests(unittest.TestCase):
    def test_defaults_to_production(self) -> None:
        s = _settings()
        self.assertEqual(s.bot_instance, "production")
        self.assertTrue(s.is_production)

    def test_empty_means_production(self) -> None:
        self.assertEqual(_settings(BOT_INSTANCE="  ").bot_instance, "production")

    def test_value_is_lowercased_and_stripped(self) -> None:
        s = _settings(BOT_INSTANCE=" Testing ", DEV_GUILD_ID="123")
        self.assertEqual(s.bot_instance, "testing")
        self.assertFalse(s.is_production)

    def test_production_needs_no_dev_guild(self) -> None:
        self.assertIsNone(_settings(BOT_INSTANCE="PRODUCTION").dev_guild_id)

    def test_non_production_without_dev_guild_refuses_to_start(self) -> None:
        with self.assertRaises(RuntimeError) as ctx:
            _settings(BOT_INSTANCE="testing")
        self.assertIn("DEV_GUILD_ID", str(ctx.exception))

    def test_dev_guild_zero_counts_as_unset(self) -> None:
        # Command sync treats 0 as "no dev server" and would register globally.
        with self.assertRaises(RuntimeError):
            _settings(BOT_INSTANCE="testing", DEV_GUILD_ID="0")


class InstanceLabelTests(unittest.IsolatedAsyncioTestCase):
    def report(self, state: HealthState) -> str:
        return format_health_report(
            state,
            now=T0,
            latency=0.05,
            backups_enabled=False,
            last_backup=None,
            offsite_enabled=False,
            last_offsite=None,
        )

    def test_prefix(self) -> None:
        self.assertEqual(instance_prefix("production"), "")
        self.assertEqual(instance_prefix(None), "")
        self.assertEqual(instance_prefix("testing"), "[testing] ")

    async def test_production_alerts_unchanged(self) -> None:
        state = HealthState(clock=lambda: T0)
        state.alerts.send = AsyncMock()
        await state.alerts.problem("ocr", "OCR server is failing")
        state.alerts.send.assert_awaited_once_with("⚠️ OCR server is failing")
        self.assertTrue(self.report(state).startswith("**Bot health**\n"))

    async def test_testing_alerts_and_report_are_labelled(self) -> None:
        state = HealthState(clock=lambda: T0, instance="testing")
        state.alerts.send = AsyncMock()
        await state.alerts.problem("ocr", "OCR server is failing")
        await state.alerts.resolved("ocr", "OCR server is working again.")
        texts = [call.args[0] for call in state.alerts.send.await_args_list]
        self.assertEqual(texts[0], "[testing] ⚠️ OCR server is failing")
        self.assertTrue(texts[1].startswith("[testing] ✅ OCR server is working again."))
        self.assertTrue(self.report(state).startswith("[testing] **Bot health**\n"))


if __name__ == "__main__":
    unittest.main()
