"""Tests for the operator's business notifications: installs, removals and
subscription changes, live and caught up after downtime, and where they go."""

from __future__ import annotations

import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import discord  # noqa: E402

from bot.cogs import installs  # noqa: E402
from bot.cogs.billing import BillingEvents  # noqa: E402
from bot.cogs.installs import Installs  # noqa: E402
from bot.db import Database  # noqa: E402
from bot.utils.ops_channel import server_label, split_lines  # noqa: E402
from bot.utils.skus import sku_id_for  # noqa: E402
from bot.utils.tiers import Tiers  # noqa: E402

NOW = datetime.now(timezone.utc).replace(microsecond=0)
CONTROL = 100
OPS = 900
APP = 1587522132349554690
MID_SKU = int(sku_id_for("mid", APP))
FULL_SKU = int(sku_id_for("full", APP))


def guild(gid: int, name: str = "", members: int | None = 25):
    return SimpleNamespace(id=gid, name=name, member_count=members)


def http_error():
    return discord.HTTPException(SimpleNamespace(status=403, reason="no"), "denied")


class _Case(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self._tmp.name) / "t.db")
        await self.db.connect()
        self.channel = SimpleNamespace(guild=SimpleNamespace(id=CONTROL), send=AsyncMock())
        self.dm = AsyncMock()
        self.bot = SimpleNamespace(
            db=self.db, tiers=Tiers(self.db, enforced=True),
            guilds=[guild(CONTROL, "Support")],
            settings=SimpleNamespace(ops_channel_id=OPS, control_guild_id=CONTROL),
            health=SimpleNamespace(alerts=SimpleNamespace(prefix="", send=self.dm)),
            get_channel=lambda cid: self.channel if cid == OPS else None,
        )
        self.bot.get_guild = lambda gid: next((g for g in self.bot.guilds if g.id == gid), None)
        self.cog = Installs(self.bot)  # type: ignore[arg-type]
        self.billing = BillingEvents(self.bot)  # type: ignore[arg-type]
        for p in (
            patch.object(installs, "JOIN_SETTLE_SECONDS", 0),
            patch("bot.cogs.billing.send_notice", new=AsyncMock()),
        ):
            p.start()
            self.addCleanup(p.stop)

    async def asyncTearDown(self) -> None:
        await self.db.close()
        self._tmp.cleanup()

    def posts(self) -> list[str]:
        return [c.args[0] for c in self.channel.send.await_args_list]

    async def join(self, g) -> None:
        self.bot.guilds.append(g)
        await self.cog.on_guild_join(g)

    async def leave(self, g) -> None:
        self.bot.guilds.remove(g)
        await self.cog.on_guild_remove(g)


class InstallTests(_Case):
    async def test_first_start_reports_nothing(self) -> None:
        self.bot.guilds.append(guild(1, "Old"))
        await self.cog.on_ready()
        await self.cog.on_ready()
        self.assertEqual(self.posts(), [])
        self.assertEqual(await self.db.known_guilds(), {"100": "Support", "1": "Old"})

    async def test_install_says_name_size_plan_and_total(self) -> None:
        await self.cog.on_ready()
        await self.db.start_trial("1", None, tier="full", days=14, now=NOW, owner_id=None)
        g = guild(1, "Wolves", 1234)
        await self.join(g)
        await self.cog.on_guild_join(g)  # duplicate event
        [text] = self.posts()
        self.assertIn("New install: **Wolves** (`1`), 1,234 members", text)
        self.assertIn("Command — ", text)
        self.assertIn("Now in 2 servers.", text)

    async def test_join_before_first_ready_reports_only_that_server(self) -> None:
        self.bot.guilds.append(guild(1, "Old"))
        await self.join(guild(2, "New"))
        await self.cog.on_ready()
        [text] = self.posts()
        self.assertIn("**New**", text)

    async def test_remove_then_return(self) -> None:
        await self.cog.on_ready()
        g = guild(1, "Wolves")
        await self.join(g)
        await self.leave(g)
        await self.join(g)
        _, left, back = self.posts()
        self.assertIn("Bot removed: **Wolves** (`1`). Plan: Free. Now in 1 server.", left)
        self.assertIn("Bot added back: **Wolves**", back)

    async def test_changes_while_offline(self) -> None:
        self.bot.guilds.append(guild(1, "Gone"))
        await self.cog.on_ready()
        self.bot.guilds[:] = [guild(CONTROL, "Support"), guild(2, "Fresh")]
        await self.cog.on_ready()
        await self.cog.on_ready()
        [text] = self.posts()
        self.assertIn("While the bot was offline (now in 2 servers):", text)
        self.assertIn("New install: **Fresh**", text)
        self.assertIn("Bot removed: **Gone**", text)

    async def test_empty_server_list_is_ignored(self) -> None:
        await self.cog.on_ready()
        self.bot.guilds.clear()
        await self.cog.on_ready()
        self.assertEqual(self.posts(), [])
        self.assertEqual(await self.db.known_guilds(), {"100": "Support"})

    async def test_unavailable_server_keeps_its_name(self) -> None:
        await self.cog.on_ready()
        self.bot.guilds[:] = [guild(CONTROL, "")]
        await self.cog.on_ready()
        self.assertEqual(await self.db.known_guild_name("100"), "Support")

    async def test_name_is_deleted_with_the_servers_data(self) -> None:
        await self.cog.on_ready()
        self.assertIn("100", await self.db.guilds_with_data())
        await self.db.purge_guild("100")
        self.assertIsNone(await self.db.known_guild_name("100"))


class BillingTests(_Case):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.bot.guilds.append(guild(1, "Wolves"))

    def ent(self, **kw):
        base = dict(id=9, sku_id=FULL_SKU, guild_id=1, starts_at=NOW, ends_at=None,
                    deleted=False, user_id=9, application_id=APP)
        return SimpleNamespace(**{**base, **kw})

    async def test_purchase_posts_once(self) -> None:
        await self.billing.on_entitlement_create(self.ent())
        await self.billing.on_entitlement_create(self.ent())
        self.assertEqual(self.posts(), ["💰 New subscription: **Wolves** (`1`) is on **Command**."])

    async def test_test_entitlement_is_labelled_and_quiet_when_resent(self) -> None:
        # No start date: every catch-up updates the row's, which isn't news.
        test = self.ent(user_id=APP, starts_at=None)
        with patch("bot.utils.billing.datetime", wraps=datetime) as clock:
            clock.now.return_value = NOW
            await self.billing.on_entitlement_create(test)
            clock.now.return_value = NOW + timedelta(hours=1)
            await self.billing.on_entitlement_update(test)
        await self.billing.on_entitlement_delete(test)
        new, gone = self.posts()
        self.assertIn("New test subscription", new)
        self.assertIn("Test subscription refunded or removed", gone)

    async def test_end_change_resume_and_refund(self) -> None:
        await self.billing.on_entitlement_create(self.ent(sku_id=MID_SKU))
        await self.billing.on_entitlement_update(self.ent())
        await self.billing.on_entitlement_update(self.ent(ends_at=NOW))
        await self.billing.on_entitlement_update(self.ent(ends_at=NOW))
        await self.billing.on_entitlement_update(self.ent())
        await self.billing.on_entitlement_delete(self.ent())
        await self.billing.on_entitlement_update(self.ent(ends_at=NOW))  # after the refund
        stops = int((NOW + timedelta(days=7)).timestamp())
        _, changed, ended, resumed, refunded = self.posts()
        self.assertIn("changed", changed)
        self.assertIn(f"Access stops <t:{stops}:D>", ended)
        self.assertIn("active again", resumed)
        self.assertIn("refunded or removed", refunded)

    async def test_catch_up_reports_missed_purchase_not_history(self) -> None:
        listing = [self.ent(), self.ent(id=10, ends_at=NOW - timedelta(days=60))]

        async def entitlements(**_):
            for e in listing:
                yield e

        self.bot.entitlements = entitlements
        await self.billing.reconcile()
        await self.billing.reconcile()
        self.assertEqual(len(self.posts()), 1)
        listing.pop()  # Discord stops listing the long-ended one
        await self.billing.reconcile()
        self.assertEqual(len(self.posts()), 1)

    async def test_server_already_left_uses_last_known_name(self) -> None:
        await self.cog.on_ready()
        self.bot.guilds.pop()
        await self.billing.on_entitlement_create(self.ent())
        self.assertIn("**Wolves**", self.posts()[0])


class DeliveryTests(_Case):
    async def post(self) -> None:
        from bot.utils.ops_channel import post_ops_event
        await post_ops_event(self.bot, "hello")

    async def test_channel_gets_it_without_pings_and_labelled(self) -> None:
        self.bot.health.alerts.prefix = "[testing] "
        await self.post()
        self.assertEqual(self.posts(), ["[testing] hello"])
        kwargs = self.channel.send.await_args.kwargs
        self.assertFalse(kwargs["allowed_mentions"].everyone)
        self.assertTrue(kwargs["suppress_embeds"])
        self.dm.assert_not_awaited()

    async def test_dm_when_channel_unset_missing_or_refused(self) -> None:
        self.channel.send.side_effect = http_error()
        await self.post()
        self.bot.settings.ops_channel_id = 5
        await self.post()
        self.bot.settings.ops_channel_id = None
        await self.post()
        self.assertEqual(self.dm.await_count, 3)

    async def test_channel_in_another_server_is_never_used(self) -> None:
        self.channel.guild.id = 555
        await self.post()
        self.channel.send.assert_not_awaited()
        self.dm.assert_awaited_once()

    async def test_failure_never_reaches_the_caller(self) -> None:
        self.channel.send.side_effect = RuntimeError("boom")
        with self.assertLogs("bot.utils.ops_channel", "ERROR"):
            await self.post()


class TextTests(unittest.TestCase):
    def test_names_are_escaped_and_shortened(self) -> None:
        self.assertIn(r"\*\*x\*\*", server_label("1", "**x**"))
        self.assertLess(len(server_label("1", "a" * 100)), 80)
        self.assertIn("isn't known", server_label("1", None))

    def test_long_catch_up_is_split(self) -> None:
        parts = split_lines(["x" * 90] * 50, 1900)
        self.assertTrue(all(len(p) <= 1900 for p in parts))
        self.assertEqual(sum(p.count("x") for p in parts), 4500)


if __name__ == "__main__":
    unittest.main()
