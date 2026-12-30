"""Detailed player stats: reading, the sum check, storage, import and reports.

The vision server is faked; the numbers are from real captures.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import shutil
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import discord  # noqa: E402
from discord.ext import commands  # noqa: E402
from PIL import Image  # noqa: E402

from bot.cogs import detailed as cog  # noqa: E402
from bot.cogs.ingest import Ingest  # noqa: E402
from bot.cogs.reports import ShareReportView  # noqa: E402
from bot.db import Database  # noqa: E402
from bot.ocr import detailed as ocr  # noqa: E402
from bot.ocr.pipeline import VisionOCR  # noqa: E402
from bot.ocr.vision import VisionOCRError  # noqa: E402
from bot.reporting import detailed as reports  # noqa: E402
from bot.utils.archive import ImageSource, extract_images_from_zip  # noqa: E402
from bot.utils.tiers import FeatureLocked, Tiers  # noqa: E402

GUILD, OWNER, OTHER = 7, 100, 8
WEEK1, WEEK2 = "2026-12-20", "2026-12-27"
SERVER = VisionOCR("http://x/v1", "m")

GOOD = {
    "player": "EnemyHelicopter", "power": "178,548,947", "kills": "3,826,530",
    "structure": "51,136,669", "tech": "17,109,506", "troop": "52,240,580",
    "hero": "49,953,351", "mod_vehicle": "8,108,841",
}
ALLIANCE = {
    "tag": "<BNG>", "name": "BANG", "leader": "EnemyHelicopter",
    "power": "12,360,250,091", "members": "97/100",
}


def _jpg() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (8, 6), "red").save(buf, format="JPEG")
    return buf.getvalue()


def _details(name: str, scale: int = 1, kills: int = 5000) -> ocr.PlayerDetails:
    parts = {"structure": 30, "tech": 10, "troop": 40, "hero": 15, "mod_vehicle": 5}
    parts = {k: v * 1_000_000 * scale for k, v in parts.items()}
    return ocr.PlayerDetails(name, sum(parts.values()), kills, **parts)


def _summary(tag: str = "BNG", members: int | None = 2) -> ocr.AllianceSummary:
    return ocr.AllianceSummary(tag, f"{tag} name", "Boss", 5_000_000_000, members)


class ParseTests(unittest.TestCase):
    def test_player(self) -> None:
        d = ocr.parse_player(GOOD)
        self.assertEqual((d.player, d.power, d.kills), ("EnemyHelicopter", 178_548_947, 3_826_530))
        self.assertEqual(d.mod_vehicle, 8_108_841)
        self.assertTrue(d.adds_up)

    def test_one_wrong_digit_does_not_add_up(self) -> None:
        self.assertFalse(ocr.parse_player({**GOOD, "hero": "49,953,357"}).adds_up)

    def test_full_numbers_only(self) -> None:
        for raw, value in (("8,047", 8047), ("0", 0), (711399, 711399), ("1.234.567", 1234567)):
            self.assertEqual(ocr.parse_full_number(raw, "x"), value)
        for raw in ("65.4M", "65.4", "12,34", "", None, "-5", "1,2345"):
            with self.subTest(raw=raw), self.assertRaises(ocr.DetailedReadError):
                ocr.parse_full_number(raw, "x")

    def test_missing_name_or_part_is_refused(self) -> None:
        for change in ({"player": None}, {"tech": None}):
            with self.assertRaises(ocr.DetailedReadError):
                ocr.parse_player({**GOOD, **change})

    def test_alliance(self) -> None:
        a = ocr.parse_alliance(ALLIANCE)
        self.assertEqual((a.tag, a.power, a.members), ("BNG", 12_360_250_091, 97))
        blank = ocr.parse_alliance({"tag": "X7X", "power": None, "members": None})
        self.assertEqual((blank.power, blank.members, blank.name), (None, None, ""))
        with self.assertRaises(ocr.DetailedReadError):
            ocr.parse_alliance({"tag": "<>"})


class SecondLookTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "p.jpg"
        self.path.write_bytes(_jpg())
        self.sizes: list[tuple[int, int]] = []

    def _read(self, *replies: dict) -> ocr.PlayerDetails:
        queue = list(replies)

        def request(path, prompt, **_kwargs):
            with Image.open(path) as img:
                self.sizes.append(img.size)
            return [queue.pop(0)], ""

        with patch.object(ocr, "request_rows", request):
            return ocr.read_player(self.path, SERVER, source_name="p.jpg")

    def test_good_reading_is_not_repeated(self) -> None:
        self.assertEqual(self._read(GOOD).power, 178_548_947)
        self.assertEqual(len(self.sizes), 1)

    def test_mismatch_gets_a_larger_second_look(self) -> None:
        with self.assertLogs("bot.ocr.detailed", "WARNING"):
            self._read({**GOOD, "tech": "17,109,500"}, GOOD)
        self.assertEqual(self.sizes, [(8, 6), (16, 12)])

    def test_still_wrong_is_refused(self) -> None:
        bad = {**GOOD, "tech": "17,109,500"}
        with self.assertLogs("bot.ocr.detailed", "WARNING"):
            with self.assertRaisesRegex(ocr.DetailedReadError, "add up to 178,548,941"):
                self._read(bad, bad)


class DbCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Database(Path(tmp.name) / "t.db")
        await self.db.connect()
        self.addAsyncCleanup(self.db.close)


class StorageTests(DbCase):
    async def test_round_trip_and_reimport(self) -> None:
        await self.db.save_detailed("g", WEEK1, _summary(), [_details("Ann"), _details("Bob", 2)])
        again = ocr.AllianceSummary("BNG", "", "", None, None)
        await self.db.save_detailed("g", WEEK1, again, [_details("Ann", 3)])
        rows = await self.db.detailed_players("g")
        self.assertEqual({r["player"]: r["power"] for r in rows},
                         {"Ann": 300_000_000, "Bob": 200_000_000})
        # An unreadable summary doesn't wipe the stored one.
        (alliance,) = await self.db.detailed_alliances("g")
        self.assertEqual((alliance["name"], alliance["members"]), ("BNG name", 2))

    async def test_same_name_in_two_alliances(self) -> None:
        await self.db.save_detailed("g", WEEK1, _summary("BNG"), [_details("Ann")])
        await self.db.save_detailed("g", WEEK1, _summary("X7X"), [_details("Ann", 2)])
        self.assertEqual(len(await self.db.detailed_players("g")), 2)

    async def test_never_in_weekly_metrics(self) -> None:
        await self.db.save_detailed("g", WEEK1, _summary(), [_details("Ann")])
        self.assertEqual(await self.db.get_week_metrics("g", WEEK1), [])
        self.assertEqual(await self.db.tracked_channels("g"), [])

    async def test_deleted_with_the_server_not_with_a_channel(self) -> None:
        for wipe in (self.db.delete_guild_data, self.db.purge_guild):
            await self.db.save_detailed("g", WEEK1, _summary(), [_details("Ann")])
            await self.db.save_detailed("other", WEEK1, _summary(), [_details("Ann")])
            await self.db.delete_guild_data("g", channel_id="5")
            self.assertEqual(len(await self.db.detailed_players("g")), 1)
            self.assertIn("g", await self.db.guilds_with_data())
            await wipe("g")
            self.assertEqual(await self.db.detailed_players("g"), [])
            self.assertEqual(await self.db.detailed_alliances("g"), [])
            self.assertEqual(len(await self.db.detailed_players("other")), 1)


class _Ingest:
    """The parts of the Ingest cog the import uses."""

    _ocr = SERVER

    def __init__(self) -> None:
        self.usage: list[dict] = []
        self.ocr_queue = SimpleNamespace(slot=self._slot)

    @contextlib.asynccontextmanager
    async def _slot(self, guild_id, *, priority, on_queued):
        yield

    async def _record_usage(self, guild_id, **kwargs) -> None:
        self.usage.append(kwargs)


class ImportCase(DbCase):
    """From zip bytes to stored rows, with the model's replies keyed by file."""

    per_upload = 1

    async def _import(self, replies: dict[str, dict | Exception], *, week=WEEK1, tag=None) -> str:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            for name in replies:
                zf.writestr(name, _jpg())
        images, notes = extract_images_from_zip(
            buf.getvalue(), archive_name="d.zip", key_prefix="z",
            max_images=cog.MAX_DETAILED_IMAGES,
        )

        def request(path, prompt, *, source_name, **_kwargs):
            reply = replies[Path(source_name).name]
            if isinstance(reply, Exception):
                raise reply
            return [reply], json.dumps(reply)

        self.ingest = _Ingest()
        bot = SimpleNamespace(
            db=self.db, settings=SimpleNamespace(ocr_images_per_upload=self.per_upload)
        )
        with patch.object(ocr, "request_rows", request):
            return await cog.Detailed(bot).import_images(
                self.ingest, images, notes, "g", week, tag=tag
            )


class ParallelImportTests(ImportCase):
    per_upload = 4

    async def test_all_saved_and_the_later_picture_of_a_member_counts(self) -> None:
        others = {f"{i:03}_r1.jpg": {**GOOD, "player": f"Player{i}xyz"} for i in range(4, 40)}
        text = await self._import({
            "001_alliance.jpg": ALLIANCE,
            "002_r5.jpg": {**GOOD, "kills": "111"},
            "003_r5.jpg": {**GOOD, "kills": "222"},
            **others,
            "041_r1.jpg": VisionOCRError("down"),
            "042_r1.jpg": VisionOCRError("down"),
        })
        rows = {r["player"]: r for r in await self.db.detailed_players("g")}
        self.assertEqual(len(rows), 37)
        self.assertEqual(rows["EnemyHelicopter"]["kills"], 222)
        self.assertLess(text.index("041_r1"), text.index("042_r1"))
        self.assertEqual(
            (self.ingest.usage[0]["images"], self.ingest.usage[0]["failed"]), (41, 2)
        )


class ImportTests(ImportCase):
    async def test_imports_an_alliance(self) -> None:
        text = await self._import({"001_alliance.jpg": ALLIANCE, "002_r5.jpg": GOOD})
        self.assertIn("saved **1** of 97 members", text)
        self.assertIn("partly", text)
        (row,) = await self.db.detailed_players("g")
        self.assertEqual((row["tag"], row["player"], row["hero"]),
                         ("BNG", "EnemyHelicopter", 49_953_351))
        self.assertEqual(self.ingest.usage[0]["images"], 2)

    async def test_more_than_fifty_images(self) -> None:
        replies = {f"{i:03}_r1.jpg": {**GOOD, "player": f"Player{i}xyz"} for i in range(2, 114)}
        await self._import({"001_alliance.jpg": ALLIANCE, **replies})
        self.assertEqual(len(await self.db.detailed_players("g")), 112)

    async def test_bad_sum_is_reported_and_not_saved(self) -> None:
        bad = {**GOOD, "player": "Wrong", "hero": "1"}
        with self.assertLogs("bot.ocr.detailed", "WARNING"):
            text = await self._import(
                {"001_alliance.jpg": ALLIANCE, "002_r5.jpg": GOOD, "003_r4.jpg": bad}
            )
        self.assertIn("`003_r4.jpg`: Wrong: the five parts", text)
        self.assertEqual(len(await self.db.detailed_players("g")), 1)
        self.assertEqual(self.ingest.usage[0]["failed"], 1)

    async def test_player_captured_twice(self) -> None:
        text = await self._import(
            {"001_alliance.jpg": ALLIANCE, "002_r5.jpg": GOOD, "003_r4.jpg": GOOD}
        )
        self.assertIn("in the upload twice", text)
        self.assertNotIn("very different", text)

    async def test_no_tag_reads_nothing(self) -> None:
        text = await self._import({"051_r1.jpg": GOOD})
        self.assertIn("`alliance` option", text)
        self.assertEqual(self.ingest.usage, [])
        broken = {"001_alliance.jpg": VisionOCRError("down"), "002_r5.jpg": GOOD}
        self.assertIn("nothing was imported", await self._import(broken))
        self.assertEqual(await self.db.detailed_players("g"), [])

    async def test_tag_option_wins(self) -> None:
        await self._import({"002_r5.jpg": GOOD}, tag="<X7X>")
        self.assertEqual((await self.db.detailed_players("g"))[0]["tag"], "X7X")

    async def test_file_names_do_not_matter(self) -> None:
        text = await self._import({"IMG_0042.png": GOOD}, tag="BNG")
        self.assertIn("**\\[BNG\\]**", text)
        self.assertIn("I assume 100", text)
        self.assertEqual(len(await self.db.detailed_players("g")), 1)

    async def test_alliance_picture_names(self) -> None:
        for name, found in (("alliance.png", True), ("001_alliance.jpg", True),
                            ("My Alliance.PNG", True), ("noalliance.png", False),
                            ("alliance_boss.png", False)):
            image = ImageSource(key=name, filename=f"d.zip/{name}", data=b"")
            with self.subTest(name=name):
                self.assertEqual(cog.split_images([image])[0] is image, found)

    async def test_one_profile_adds_to_a_captured_week(self) -> None:
        full = {**ALLIANCE, "members": "2/100"}
        other = {**GOOD, "player": "SomeoneElse"}
        await self._import({"alliance.jpg": full, "a.jpg": GOOD, "b.jpg": other})
        text = await self._import({"me.jpg": {**GOOD, "kills": "3,900,000"}}, tag="bng")
        self.assertNotIn("partly", text)  # both members are still there
        rows = {r["player"]: r["kills"] for r in await self.db.detailed_players("g")}
        self.assertEqual(rows, {"EnemyHelicopter": 3_900_000, "SomeoneElse": 3_826_530})
        (alliance,) = await self.db.detailed_alliances("g")
        self.assertEqual((alliance["name"], alliance["members"]), ("BANG", 2))

    async def test_next_week_matches_misread_name_and_tag(self) -> None:
        await self._import({"001_alliance.jpg": ALLIANCE, "002_r5.jpg": GOOD})
        text = await self._import(
            {"001_alliance.jpg": {**ALLIANCE, "tag": "bng"},
             "002_r5.jpg": {**GOOD, "player": "EnemyHelicopier"}},
            week=WEEK2,
        )
        self.assertIn("EnemyHelicopier → EnemyHelicopter", text)
        (row,) = await self.db.detailed_players("g", since=WEEK2)
        self.assertEqual((row["tag"], row["player"]), ("BNG", "EnemyHelicopter"))
        # Kills never go down, so this near-match is only offered.
        text = await self._import(
            {"001_alliance.jpg": ALLIANCE,
             "002_r5.jpg": {**GOOD, "player": "EnemyHelicopier", "kills": "100"}},
            week="2027-01-03",
        )
        self.assertIn("EnemyHelicopier may be EnemyHelicopter", text)
        (row,) = await self.db.detailed_players("g", since="2027-01-03")
        self.assertEqual(row["player"], "EnemyHelicopier")

    async def test_falling_kills_are_flagged(self) -> None:
        await self._import({"001_alliance.jpg": ALLIANCE, "002_r5.jpg": GOOD})
        text = await self._import(
            {"001_alliance.jpg": ALLIANCE, "002_r5.jpg": {**GOOD, "kills": "382,653"}}, week=WEEK2
        )
        self.assertIn("EnemyHelicopter: 3,826,530 before, 382,653 now", text)


def _rows(week: str, tag: str, *players: ocr.PlayerDetails) -> list[dict]:
    return [{"week": week, "tag": tag, **vars(p)} for p in players]


def _alliance(week: str, tag: str, members: int | None) -> dict:
    return {"week": week, "tag": tag, "name": tag, "leader": "L", "power": 1, "members": members}


class ReportTests(unittest.TestCase):
    def setUp(self) -> None:
        self.rows = [
            *_rows(WEEK1, "AAA", _details("Ann", 1), _details("Al", 3)),
            *_rows(WEEK1, "BBB", _details("Bob", 4)),
            *_rows(WEEK2, "AAA", _details("Ann", 2), _details("Al", 3)),
            *_rows(WEEK2, "BBB", _details("Bob", 5)),
            *_rows(WEEK2, "CCC", _details("Cy", 9)),
        ]
        self.alliances = [
            _alliance(WEEK1, "AAA", 2), _alliance(WEEK1, "BBB", 1),
            _alliance(WEEK2, "AAA", 2), _alliance(WEEK2, "BBB", 1),
            _alliance(WEEK2, "CCC", 99),
        ]
        self.week2 = [r for r in self.rows if r["week"] == WEEK2]

    def test_partial_capture_is_marked_and_left_out(self) -> None:
        headline, text = reports.alliances_text(WEEK2, self.week2, self.alliances)
        self.assertIn("CCC*", text)
        self.assertIn("alliance **BBB** (avg 500.0M), player **Cy**", headline)
        state = next(line for line in text.splitlines() if line.startswith("State "))
        self.assertIn("333.3M", state)  # (200 + 300 + 500) / 3, without Cy

    def test_unknown_member_count_is_not_a_whole_alliance(self) -> None:
        one = [_alliance(WEEK2, "CCC", None)]
        rows = _rows(WEEK2, "CCC", _details("Cy"))
        self.assertEqual(reports.partial_captures(rows, one), {(WEEK2, "CCC")})
        many = _rows(WEEK2, "CCC", *(_details(f"P{i}") for i in range(80)))
        self.assertEqual(reports.partial_captures(many, one), set())

    def test_no_best_alliance_with_only_one_complete(self) -> None:
        rows = [r for r in self.week2 if r["tag"] != "AAA"]
        headline, _ = reports.alliances_text(WEEK2, rows, self.alliances)
        self.assertNotIn("alliance **", headline)
        self.assertIn("player **Cy**", headline)

    def test_alliance_trend(self) -> None:
        series = reports.alliance_series(self.rows, self.alliances, "power")
        self.assertEqual(series["AAA"], {WEEK1: 200e6, WEEK2: 250e6})
        self.assertNotIn("CCC", series)
        text = reports.trend_text("T", series)
        self.assertIn("+50.0M (+25.0%)", text)

    def test_growth_follows_a_player_between_alliances(self) -> None:
        rows = [*self.rows, *_rows("2027-01-03", "BBB", _details("Ann", 6))]
        lines = reports.growth_text(rows, "hero").splitlines()
        self.assertRegex(lines[3], r"^1\s+Ann\s+BBB\s+15\.0M\s+90\.0M")
        self.assertIn("Nobody has two weeks", reports.growth_text(self.week2, "hero"))

    def test_top_and_player(self) -> None:
        top = reports.top_text(WEEK2, self.week2, "troop", limit=2)
        self.assertIn("360,000,000    40%", top)
        self.assertNotIn("Ann", top)
        mine = [r for r in self.rows if r["player"] == "Ann"]
        text = reports.player_text("Ann", mine, self.rows, self.alliances)
        self.assertIn("+100.0%", text)
        self.assertRegex(text, r"Total Power\s+200,000,000\s+2/2\s+4/4\s+250\.0M\s+333\.3M")

    def test_charts(self) -> None:
        mine = [r for r in self.rows if r["player"] == "Ann"]
        series = reports.alliance_series(self.rows, self.alliances, "power")
        for chart in (
            reports.alliances_chart(WEEK2, self.week2, self.alliances),
            reports.trend_chart("T", series),
            reports.player_chart("Ann", mine),
        ):
            self.assertTrue(chart.getvalue().startswith(b"\x89PNG"))
        self.assertIsNone(reports.player_chart("Ann", mine[:1]))


class AccessTests(DbCase):
    def _interaction(self, tiers, guild: int, user: int = 5):
        sent = []

        async def send_message(text, ephemeral=False):
            sent.append(text)

        inter = SimpleNamespace(
            user=SimpleNamespace(id=user), guild_id=guild, type=None,
            client=SimpleNamespace(tiers=tiers),
            response=SimpleNamespace(send_message=send_message, is_done=lambda: False),
        )
        return inter, sent

    async def test_control_server_is_for_operators(self) -> None:
        bot = SimpleNamespace(settings=SimpleNamespace(
            bot_owner_ids=frozenset({OWNER}), control_guild_id=GUILD,
        ))
        for user, guild, expected in ((OWNER, GUILD, True), (5, GUILD, False), (5, OTHER, True)):
            inter, sent = self._interaction(None, guild, user)
            ctx = contextlib.nullcontext() if expected else self.assertLogs("bot.cogs.detailed")
            with self.subTest(user=user, guild=guild), ctx:
                self.assertIs(await cog.Detailed(bot).interaction_check(inter), expected)
                self.assertEqual(len(sent), 0 if expected else 1)

    async def test_every_command_needs_the_command_plan(self) -> None:
        """Also while tiers aren't enforced; Alliance isn't enough."""
        for guild, tier in ((1, "mid"), (2, "full")):
            await self.db.add_entitlement(
                str(guild), tier, "gift", starts_at="2026-01-01 00:00:00", ends_at=None,
                granted_by=None, reason=None,
            )
        for command in cog.Detailed(SimpleNamespace()).detailed.commands:
            (check,) = [c for c in command.checks if getattr(c, "feature", "") == "detailed_stats"]
            for enforced in (False, True):
                tiers = Tiers(self.db, enforced=enforced)
                with self.subTest(command=command.name, enforced=enforced):
                    for guild in (1, 3):  # Alliance, Free
                        inter, sent = self._interaction(tiers, guild)
                        with self.assertRaises(FeatureLocked):
                            await check(inter)
                        self.assertIn("**Command** plan", sent[0])
                    inter, sent = self._interaction(tiers, 2)
                    self.assertTrue(await check(inter))
                    self.assertEqual(sent, [])

    async def test_command_tree(self) -> None:
        bot = commands.Bot(command_prefix="!", intents=discord.Intents.none())
        await cog.setup(bot)
        (group,) = bot.tree.get_commands()  # global
        payload = group.to_dict(bot.tree)  # what Discord gets; checks nothing is missing
        self.assertIsNone(payload["default_member_permissions"])  # open, like /ingest
        self.assertEqual(
            {o["name"] for o in payload["options"]},
            {"help", "import", "alliances", "top", "leaderboard", "trend", "growth", "player", "rename"},
        )
        for command in payload["options"]:
            for item in [command, *command["options"]]:
                self.assertLessEqual(len(item["description"]), 100, item["name"])


class LeaderboardTests(DbCase):
    async def _save(self, count: int, tag: str = "BNG", week: str = WEEK2) -> None:
        await self.db.save_detailed(
            str(GUILD), week, _summary(tag), [_details(f"{tag}{i:03}", i) for i in range(1, count + 1)]
        )

    @staticmethod
    def _interaction():
        sent: list[dict] = []

        def record(content=None, **kwargs):
            kwargs["files"] = [
                (f.filename, f.fp.read()) for f in kwargs.pop("files", kwargs.pop("attachments", []))
            ]
            sent.append({"content": content, **kwargs})
            return SimpleNamespace(edit=AsyncMock())

        return SimpleNamespace(
            guild_id=GUILD, user=SimpleNamespace(id=OTHER, mention="<@8>"),
            response=SimpleNamespace(defer=AsyncMock(), edit_message=AsyncMock()),
            followup=SimpleNamespace(send=AsyncMock(side_effect=record)),
            edit_original_response=AsyncMock(side_effect=record),
        ), sent

    async def _run(self, *args):
        c = cog.Detailed(SimpleNamespace(db=self.db))
        inter, sent = self._interaction()
        await c.detailed_leaderboard.callback(c, inter, *args)
        inter.response.defer.assert_awaited_once_with(ephemeral=True)
        (reply,) = sent
        self.assertTrue(reply["ephemeral"])
        return reply

    @staticmethod
    def _fake_images():
        return patch.object(
            reports, "_leaderboard_image",
            side_effect=lambda title, week, ranking, start, end, tags: f"{start + 1}-{end}".encode(),
        )

    def test_columns_rank_separately(self) -> None:
        def row(name, structure, tech, troop, hero, vehicle):
            return {"week": WEEK2, "tag": "BNG", "player": name, "structure": structure, "tech": tech,
                    "troop": troop, "hero": hero, "mod_vehicle": vehicle}

        ranking = reports.leaderboard_ranking([
            row("Troops", 1, 1, 999, 1, 1), row("Builder", 9, 2, 0, 2, 2), row("Hero", 3, 3, 0, 8, 2),
        ])
        self.assertEqual(list(ranking), ["permanent", "total", "structure", "tech", "hero", "mod_vehicle", "troop"])
        order = {k: [r["player"] for r in v] for k, v in ranking.items()}
        self.assertEqual(order["permanent"], ["Hero", "Builder", "Troops"])
        self.assertEqual([r["permanent"] for r in ranking["permanent"]], [16, 15, 4])
        self.assertEqual(order["total"], ["Troops", "Hero", "Builder"])  # troops count here
        self.assertEqual([r["total"] for r in ranking["total"]], [1003, 16, 15])
        self.assertEqual(order["troop"], ["Troops", "Builder", "Hero"])
        self.assertEqual(order["structure"], ["Builder", "Hero", "Troops"])
        self.assertEqual(order["mod_vehicle"], ["Builder", "Hero", "Troops"])  # a tie goes by name

    def test_picture_with_awkward_names(self) -> None:
        rows = [
            {"week": WEEK2, "tag": "BNG", "player": name, "structure": 10**8, "tech": 10**7,
             "troop": 0, "hero": 10**7, "mod_vehicle": 10**6}
            for name in ("$a$ \\frac{", "W" * 40, "رکاش", "Ann")
        ]
        for tags in (False, True):
            (png,) = reports.leaderboard_images(
                "Leaderboard: $x$", WEEK2, reports.leaderboard_ranking(rows), 0, 4, tags=tags
            )
            self.assertTrue(png.startswith(b"\x89PNG"))

    def test_ranges(self) -> None:
        for text, one, expected in (
            (None, True, 25), (None, False, 50), ("", False, 50), ("Top 10", True, 10),
            ("top 500", False, 500), ("100", False, 100), ("All", True, None), ("all", True, None),
            ("Top 100", True, 100),  # picked before the alliance
        ):
            with self.subTest(text=text, one=one):
                self.assertEqual(cog.parse_range(text, one_alliance=one), expected)
        with self.assertRaisesRegex(ValueError, "Top 10, Top 50, Top 100, Top 500 for all"):
            cog.parse_range("All", one_alliance=False)
        with self.assertRaisesRegex(ValueError, "Top 10, Top 25, Top 50, All for one"):
            cog.parse_range("7", one_alliance=True)

    async def test_range_suggestions_follow_the_alliance(self) -> None:
        c = cog.Detailed(SimpleNamespace(db=self.db))
        for alliance, typed, expected in (
            ("BNG", "", ["Top 10", "Top 25", "Top 50", "All"]),
            (None, "", ["Top 10", "Top 50", "Top 100", "Top 500"]),
            (None, "50", ["Top 50", "Top 500"]),
        ):
            inter = SimpleNamespace(namespace=SimpleNamespace(alliance=alliance))
            choices = await c._range_choices(inter, typed)
            self.assertEqual([x.value for x in choices], expected)

    async def test_filters_and_defaults(self) -> None:
        await self._save(100)
        await self._save(30, "XYZ")
        await self._save(12, "OLD", WEEK1)
        with self._fake_images():
            for args, images, text in (
                ((), [b"1-50"], "top 50 of 130 players in 2 alliance(s)"),
                ((None, "Top 100"), [b"1-50", b"51-100"], "top 100 of 130 players"),
                (("bng",), [b"1-25"], "top 25 of 100 players"),
                (("BNG", "All"), [b"1-50", b"51-100"], "all 100 players"),
                (("XYZ", "Top 50"), [b"1-30"], "all 30 players"),
                ((None, None, WEEK1), [b"1-12"], f"week {WEEK1}: all 12 players"),
                (("OLD",), [b"1-12"], f"week {WEEK1}: all 12 players"),  # its own latest week
            ):
                with self.subTest(args=args):
                    reply = await self._run(*args)
                    self.assertEqual([d for _, d in reply["files"]], images)
                    self.assertIn(text, reply["content"])
                    self.assertEqual([x.label for x in reply["view"].children], ["Share in this channel"])

    async def test_nothing_stored(self) -> None:
        reply = await self._run()
        self.assertIn("No detailed stats for all captured alliances", reply["content"])
        self.assertNotIn("view", reply)

    async def test_share_posts_everything_once(self) -> None:
        await self._save(60)
        with self._fake_images():
            reply = await self._run("BNG", "All")
        view = reply["view"]
        self.assertIsNotNone(view.message)
        click, posted = self._interaction()
        await view.share.callback(click)
        await view.share.callback(click)
        (post,) = posted
        self.assertEqual(post["content"], f"Shared by <@8>\n{reply['content']}")
        self.assertEqual(post["files"], reply["files"])
        self.assertNotIn("ephemeral", post)
        self.assertEqual((view.share.label, view.share.disabled), ("Shared", True))

    async def test_pages(self) -> None:
        await self._save(130)
        await self._save(120, "XYZ")
        with self._fake_images():
            view = (await self._run(None, "Top 500"))["view"]
            self.assertEqual(
                [(b.label, b.disabled) for b in view.children],
                [("Previous", True), ("Next", False), ("Share this page in this channel", False)],
            )
            click, shown = self._interaction()
            await view.share.callback(click)
            shown.clear()
            await asyncio.gather(*(view.next.callback(click) for _ in range(3)))  # one too many
            self.assertEqual([[d for _, d in m["files"]] for m in shown],
                             [[b"101-150", b"151-200"], [b"201-250"]])
            self.assertEqual((view.previous.disabled, view.next.disabled), (False, True))
            self.assertFalse(view.share.disabled)  # only page 1 was shared
            shown.clear()
            await view.share.callback(click)
            self.assertEqual([d for _, d in shown[0]["files"]], [b"201-250"])
            await view.previous.callback(click)
            await view.previous.callback(click)
            self.assertEqual((view.page, view.share.label), (0, "Shared"))


class RenameTests(ImportCase):
    """/detailed rename, and what later imports make of the names."""

    async def _names(self, week: str) -> list[str]:
        rows = await self.db.detailed_players("g", since=week, until=week)
        return sorted(r["player"] for r in rows)

    async def _zip(self, *names: str, week: str = WEEK1) -> str:
        return await self._import(
            {"001_alliance.jpg": ALLIANCE,
             **{f"{i:03}_r1.jpg": {**GOOD, "player": n} for i, n in enumerate(names, 2)}},
            week=week,
        )

    async def test_correction_sticks(self) -> None:
        # Real misreads: (as read, as shown in the game).
        for read, shown in (
            ("Rmse", "Rmsoe"), ("Thunder88", "Thander88"),
            ("Ne194", "Nel94"), ("SIMOO", "S I M OO"),
        ):
            with self.subTest(read=read):
                await self.db.purge_guild("g")
                await self._zip(read)
                self.assertEqual(await self.db.rename_detailed("g", "BNG", read, shown), 1)
                self.assertEqual(await self._names(WEEK1), [shown])
                # The same misreading, in the same week and the next.
                await self._zip(read)
                text = await self._zip(read, week=WEEK2)
                self.assertIn(f"{read} → {shown}", text)
                self.assertEqual(await self._names(WEEK1), [shown])
                self.assertEqual(await self._names(WEEK2), [shown])
                # Read correctly after all.
                await self._zip(shown, week="2027-01-03")
                self.assertEqual(await self._names("2027-01-03"), [shown])

    async def test_correction_outlives_the_matchers_window(self) -> None:
        await self._zip("Rmse")
        await self.db.rename_detailed("g", "BNG", "Rmse", "Rmsoe")
        await self._zip("Rmse", week="2027-12-26")
        self.assertEqual(await self._names("2027-12-26"), ["Rmsoe"])

    async def test_both_names_in_one_zip_stay_apart(self) -> None:
        await self._zip("Rmse")
        await self.db.rename_detailed("g", "BNG", "Rmse", "Rmsoe")
        text = await self._zip("Rmse", "Rmsoe", week=WEEK2)
        self.assertEqual(await self._names(WEEK2), ["Rmse", "Rmsoe"])
        self.assertIn("Rmse may be Rmsoe", text)

    async def test_refuses_two_players_in_one_week(self) -> None:
        await self.db.save_detailed("g", WEEK1, _summary(), [_details("Ann"), _details("Bob", 2)])
        with self.assertRaisesRegex(ValueError, WEEK1):
            await self.db.rename_detailed("g", "BNG", "Ann", "Bob")
        with self.assertRaisesRegex(ValueError, "No player"):
            await self.db.rename_detailed("g", "BNG", "ann", "Anne")
        self.assertEqual(await self._names(WEEK1), ["Ann", "Bob"])
        self.assertEqual(await self.db.detailed_aliases("g", "BNG"), {})

    async def test_joins_split_weeks_only_in_that_alliance(self) -> None:
        await self.db.save_detailed("g", WEEK1, _summary(), [_details("Rmse")])
        await self.db.save_detailed("g", WEEK2, _summary(), [_details("Rmsoe")])
        await self.db.save_detailed("g", WEEK1, _summary("X7X"), [_details("Rmse")])
        await self.db.save_detailed("other", WEEK1, _summary(), [_details("Rmse")])
        await self.db.rename_detailed("g", "BNG", "Rmse", "Rmsoe")
        rows = {(r["week"], r["tag"], r["player"]) for r in await self.db.detailed_players("g")}
        self.assertEqual(rows, {
            (WEEK1, "BNG", "Rmsoe"), (WEEK2, "BNG", "Rmsoe"), (WEEK1, "X7X", "Rmse"),
        })
        self.assertEqual((await self.db.detailed_players("other"))[0]["player"], "Rmse")
        self.assertEqual(await self.db.detailed_aliases("g", "X7X"), {})

    async def test_second_rename_and_undo(self) -> None:
        await self.db.save_detailed("g", WEEK1, _summary(), [_details("A1")])
        await self.db.rename_detailed("g", "BNG", "A1", "B2")
        await self.db.rename_detailed("g", "BNG", "B2", "C3")
        self.assertEqual(await self.db.detailed_aliases("g", "BNG"), {"A1": "C3", "B2": "C3"})
        await self.db.rename_detailed("g", "BNG", "C3", "A1")
        self.assertEqual(await self.db.detailed_aliases("g", "BNG"), {"B2": "A1", "C3": "A1"})

    async def test_corrections_deleted_with_the_server(self) -> None:
        for wipe in (self.db.delete_guild_data, self.db.purge_guild):
            await self.db.save_detailed("g", WEEK1, _summary(), [_details("Ann")])
            await self.db.rename_detailed("g", "BNG", "Ann", "Anne")
            await wipe("g")
            self.assertEqual(await self.db.detailed_aliases("g", "BNG"), {})

    async def test_command(self) -> None:
        guild = str(GUILD)
        await self.db.save_detailed(guild, WEEK1, _summary(), [_details("Rmse"), _details("Bob", 2)])
        backups = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, backups)
        bot = SimpleNamespace(
            db=self.db, backups_enabled=True,
            settings=SimpleNamespace(backup_dir=backups, backup_keep=3),
        )
        c = cog.Detailed(bot)
        send = AsyncMock()
        inter = SimpleNamespace(
            guild_id=GUILD, channel=None, user=SimpleNamespace(id=OWNER),
            namespace=SimpleNamespace(alliance="bng"),
            response=SimpleNamespace(defer=AsyncMock()), followup=SimpleNamespace(send=send),
        )
        rename = c.detailed_rename.callback
        for old, new, expected in (
            ("nobody", "X", "No player nobody"), ("Rmse", "Bob", "Nothing changed"),
            ("Rmse", " Rmse ", "the same"), ("Rmse", " ", "correct name"),
        ):
            with self.subTest(old=old, new=new), self.assertRaisesRegex(ValueError, expected):
                await rename(c, inter, "bng", old, new)
        self.assertEqual(list(backups.iterdir()), [])  # refused before any backup
        self.assertEqual(
            [ch.value for ch in await c._stored_name_choices(inter, "rm")], ["Rmse"]
        )
        await rename(c, inter, "bng", "Rmse", "Rmsoe")
        text = send.await_args.args[0]
        self.assertIn("Renamed Rmse → Rmsoe", text)
        self.assertIn("Backup saved first", text)
        self.assertEqual(len(list(backups.iterdir())), 1)
        # A failed backup cancels it.
        with patch.object(cog, "create_backup", AsyncMock(side_effect=OSError("full"))), \
                self.assertLogs("bot.cogs.detailed", "ERROR"):
            await rename(c, inter, "BNG", "Rmsoe", "Other")
        self.assertIn("Rename cancelled", send.await_args.args[0])
        names = {r["player"] for r in await self.db.detailed_players(guild)}
        self.assertEqual(names, {"Rmsoe", "Bob"})

    async def test_admins_only(self) -> None:
        (check,) = [c for c in cog.Detailed.detailed_rename.checks if not hasattr(c, "feature")]
        for admin in (True, False):
            inter = SimpleNamespace(permissions=discord.Permissions(administrator=admin))
            with self.subTest(admin=admin):
                if admin:
                    self.assertTrue(check(inter))
                    continue
                with self.assertRaises(discord.app_commands.MissingPermissions) as caught:
                    check(inter)
                reply = AsyncMock()
                inter.response = SimpleNamespace(is_done=lambda: False, send_message=reply)
                await cog.Detailed(None).cog_app_command_error(inter, caught.exception)
                self.assertIn("Only server admins", reply.await_args.args[0])


class CommandTests(DbCase):
    async def test_unusable_file_says_what_to_do(self) -> None:
        c = cog.Detailed(SimpleNamespace(db=self.db))
        for name, size, expected in (
            ("d.zip", 60 * 2**20, "is 60 MB; the limit is 50 MB"),
            ("d.png", 21 * 2**20, "is 21 MB; the limit is 20 MB"),
            ("d.txt", 10, "isn't a .zip file or a picture"),
        ):
            reply = AsyncMock()
            inter = SimpleNamespace(response=SimpleNamespace(send_message=reply))
            archive = SimpleNamespace(filename=name, content_type=None, size=size)
            await c.detailed_import.callback(c, inter, archive)
            self.assertIn(expected, reply.await_args.args[0])

    async def test_help_covers_every_command(self) -> None:
        c = cog.Detailed(SimpleNamespace(db=self.db))
        reply = AsyncMock()
        await c.detailed_help.callback(
            c, SimpleNamespace(response=SimpleNamespace(send_message=reply))
        )
        text = reply.await_args.args[0]
        self.assertLessEqual(len(text), 2000)  # one Discord message
        self.assertTrue(reply.await_args.kwargs["ephemeral"])
        for command in c.detailed.commands:
            if command.name != "help":
                self.assertIn(f"`/detailed {command.name}`", text)

    async def test_every_report_can_be_shared(self) -> None:
        guild = str(GUILD)
        await self.db.save_detailed(guild, WEEK1, _summary(), [_details("Ann"), _details("Bob", 2)])
        await self.db.save_detailed(guild, WEEK2, _summary(), [_details("Ann", 2), _details("Bob", 3)])
        # The chart of /detailed alliances needs two of them.
        await self.db.save_detailed(guild, WEEK2, _summary("XYZ"), [_details("Cat"), _details("Dan")])
        await self.db.set_report_visibility(guild, "public")  # it's for /report only

        def interaction():
            sent: list[dict] = []

            async def send(content=None, **kwargs):
                if "file" in kwargs:
                    kwargs["file"] = (kwargs["file"].filename, kwargs["file"].fp.read())
                sent.append({"content": content, **kwargs})
                return SimpleNamespace(edit=AsyncMock())

            return SimpleNamespace(
                guild_id=GUILD, user=SimpleNamespace(id=OTHER, mention="<@8>"),
                response=SimpleNamespace(defer=AsyncMock(), edit_message=AsyncMock()),
                followup=SimpleNamespace(send=send),
            ), sent

        c = cog.Detailed(SimpleNamespace(db=self.db))
        hero = SimpleNamespace(value="hero")
        runs = {  # command: (arguments, has a chart)
            "alliances": ((), True), "top": ((hero,), False), "trend": ((hero, None, 104), True),
            "growth": ((hero, None, 104), False), "player": (("Ann", 104), True),
        }
        # A new report must be added here. LeaderboardTests covers the leaderboard.
        self.assertEqual(
            set(runs),
            {x.name for x in c.detailed.commands} - {"help", "import", "rename", "leaderboard"},
        )
        for name, (args, chart) in runs.items():
            with self.subTest(name):
                inter, private = interaction()
                await getattr(c, f"detailed_{name}").callback(c, inter, *args)
                inter.response.defer.assert_awaited_once_with(ephemeral=True)
                self.assertTrue(all(m["ephemeral"] for m in private))
                self.assertEqual(["view" in m for m in private], [False] * (len(private) - 1) + [True])
                view = private[-1]["view"]
                self.assertIsNotNone(view.message)
                click, posted = interaction()
                await ShareReportView.share(view, click, view.children[0])
                self.assertFalse(any(m.get("ephemeral") for m in posted))
                self.assertTrue(posted[0]["content"].startswith("Shared by <@8>\n"))
                posted[0]["content"] = posted[0]["content"].removeprefix("Shared by <@8>\n")
                for key in ("content", "file"):
                    self.assertEqual([m.get(key) for m in posted], [m.get(key) for m in private])
                self.assertEqual(any("file" in m for m in posted), chart)

    async def test_import_then_reports(self) -> None:
        """The slash commands themselves, with a stand-in interaction."""
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("001_alliance.jpg", _jpg())
            zf.writestr("002_r5.jpg", _jpg())
        settings = SimpleNamespace(
            ocr_vision_base_url="http://x/v1", ocr_vision_model="m", ocr_vision_api_key="",
            ocr_vision_timeout=5, ocr_max_concurrency=1, ocr_images_per_upload=1, default_week_start=None,
        )
        bot = SimpleNamespace(db=self.db, settings=settings)
        ingest = Ingest(bot)
        bot.get_cog = lambda name: ingest
        sent: list[tuple[tuple, dict]] = []

        async def send(*args, **kwargs):
            # Reports pass their text as content=; the checks below read args[0].
            sent.append((args or (kwargs.get("content"),), kwargs))
            return SimpleNamespace(edit=AsyncMock())

        inter = SimpleNamespace(
            guild_id=GUILD, channel=None, user=SimpleNamespace(id=OWNER),
            is_expired=lambda: False,
            response=SimpleNamespace(defer=AsyncMock()),
            followup=SimpleNamespace(send=send),
        )
        archive = SimpleNamespace(
            filename="d.zip", content_type="application/zip", size=9, id=1,
            read=AsyncMock(return_value=buf.getvalue()),
        )

        def request(path, prompt, *, source_name, **_kwargs):
            return [ALLIANCE if "alliance" in source_name else GOOD], ""

        c = cog.Detailed(bot)
        with patch.object(ocr, "request_rows", request):
            await c.detailed_import.callback(c, inter, archive)
        self.assertIn("saved **1** of 97", sent[-1][0][0])
        # Counted against /detailed's allowance, not /ingest's.
        tiers = Tiers(self.db, enforced=True)
        self.assertEqual(await tiers.ocr_used_this_week(str(GUILD), detailed=True), 2)
        self.assertEqual(await tiers.ocr_used_this_week(str(GUILD)), 0)
        # One player's screenshot, straight from the phone.
        picture = SimpleNamespace(
            filename="IMG_1.jpg", content_type="image/jpeg", size=9, id=2,
            read=AsyncMock(return_value=_jpg()),
        )
        with patch.object(ocr, "request_rows", request):
            await c.detailed_import.callback(c, inter, picture)
            self.assertIn("`alliance` option", sent[-1][0][0])
            await c.detailed_import.callback(c, inter, picture, None, "BNG")
        self.assertIn("saved **1**", sent[-1][0][0])
        picture.read = AsyncMock(return_value=b"not a picture")
        await c.detailed_import.callback(c, inter, picture, None, "BNG")
        self.assertIn("isn't a readable picture", sent[-1][0][0])
        # A quota with too little left refuses the zip whole.
        bot.tiers = SimpleNamespace(
            reserve_ocr=AsyncMock(return_value=(1, 2499, 2500)), release_ocr=MagicMock()
        )
        await c.detailed_import.callback(c, inter, archive)
        self.assertIn("only 1 of this server's 2,500 weekly `/detailed`", sent[-1][0][0])
        bot.tiers.release_ocr.assert_called_once_with(str(GUILD), 1, detailed=True)
        hero = SimpleNamespace(value="hero")
        await c.detailed_alliances.callback(c, inter)
        await c.detailed_top.callback(c, inter, hero, "bng")
        self.assertIn("49,953,351", sent[-1][0][0])
        await c.detailed_trend.callback(c, inter, hero, "BNG", 104)
        await c.detailed_growth.callback(c, inter, hero)
        await c.detailed_player.callback(c, inter, "enemyhelicopter", 104)
        self.assertIn("Standing in week", sent[-1][0][0])
        self.assertTrue(all(kwargs.get("ephemeral") for _, kwargs in sent))
        with self.assertRaisesRegex(ValueError, "Stored: BNG"):
            await c.detailed_top.callback(c, inter, hero, "nope")
        self.assertEqual(
            [ch.value for ch in await c._player_choices(inter, "heli")], ["EnemyHelicopter"]
        )
        self.assertEqual([ch.value for ch in await c._alliance_choices(inter, "bn")], ["BNG"])


if __name__ == "__main__":
    unittest.main()
