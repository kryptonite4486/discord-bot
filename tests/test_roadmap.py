"""Tests for /report roadmap: rules, playbooks, the model's checks, access. Made-up players."""

from __future__ import annotations

import asyncio
import copy
import json
import sys
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import httpx  # noqa: E402

from bot.cogs import reports as reports_cog  # noqa: E402
from bot.cogs.detailed import Detailed  # noqa: E402
from bot.cogs.reports import Reports, RoadmapView  # noqa: E402
from bot.cogs.server_setup import _apply_season  # noqa: E402
from bot.db import Database  # noqa: E402
from bot.ocr.detailed import AllianceSummary, PlayerDetails  # noqa: E402
from bot.reporting import roadmap as report  # noqa: E402
from bot.roadmap import data, playbook, rules, writer  # noqa: E402
from bot.utils.fair_queue import FairQueue  # noqa: E402
from bot.utils.tiers import FREE, FULL, MID, FeatureLocked, Tiers, TierStatus  # noqa: E402

M = 1_000_000
WEEK = "2026-12-27"
START = date(2026, 12, 28)
GUILD = 77


def row(name: str, structure=26.0, tech=6.0, hero=23.0, vehicle=4.0, tag="AAA", week=WEEK, troop=50.0):
    r = {"week": week, "tag": tag, "player": name, "kills": 1000, "structure": int(structure * M),
         "tech": int(tech * M), "hero": int(hero * M), "mod_vehicle": int(vehicle * M),
         "troop": int(troop * M)}
    r["power"] = rules.permanent(r) + r["troop"]
    return r


def alliance(n: int = 40, tag: str = "AAA") -> list[dict]:
    """Members from 50M to about 70M of permanent power, heroes about 40% of it."""
    return [row(f"{tag} member {i}", 22 + i * 0.2, 5 + i * 0.05, 20 + i * 0.2, 3 + i * 0.05, tag)
            for i in range(n)]


def weak_heroes() -> dict:
    return row("Weak Heroes", 28.4, 6.6, 21.0, 4.0)


def arena(player_value: float, rows: list[dict], peer: float = 18.0) -> dict[str, rules.Weekly]:
    peers = {data.match_key(r["player"]): peer * M for r in rows}
    return {"ArenaPower": rules.Weekly(player_value * M, WEEK, peers,
                                       (("2026-12-06", 10 * M), (WEEK, player_value * M)))}


class RuleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.others = alliance()
        self.player = weak_heroes()
        self.rows = [*self.others, self.player]

    def test_biggest_gap_and_low_arena_lead(self) -> None:
        a = rules.analyse(self.player, self.rows, arena(12.0, self.others))
        self.assertEqual(a.biggest_gap, "hero")
        self.assertEqual([f.id for f in a.findings[:2]], ["hero_gap", "arena_low"])
        self.assertLessEqual({"hero_gap", "arena_low"}, a.conditions)
        self.assertEqual(a.arena_target, 18 * M)

    def test_troops_change_nothing(self) -> None:
        before = rules.analyse(self.player, self.rows)
        for r in self.rows:
            r["troop"] = 0
        self.assertEqual(rules.analyse(self.player, self.rows), before)

    def test_stages_always_grow_and_start_with_the_gap(self) -> None:
        for player in (self.player, self.others[-1], self.others[0]):  # middle, best, last
            a = rules.analyse(player, self.rows)
            totals = [a.total, *(s.total for s in a.stages)]
            self.assertEqual(totals, sorted(set(totals)), player["player"])
            ranks = [a.alliance_rank, *(s.rank for s in a.stages)]
            self.assertEqual(ranks, sorted(ranks, reverse=True))
        a = rules.analyse(self.player, self.rows)
        self.assertGreater(a.stages[0].parts["hero"], self.player["hero"])

    def test_stage_steps_are_capped_near_the_top(self) -> None:
        giants = [row(f"Giant {i}", 90, 30, 80, 20) for i in range(8)]
        a = rules.analyse(self.others[-1], [*self.others, *giants])
        before = a.total
        for s in a.stages:
            self.assertLessEqual(s.total, before * (1 + rules.MAX_STAGE_STEP) + 1)
            self.assertGreater(s.total, before)
            before = s.total

    def test_partial_captures_are_left_out(self) -> None:
        strong = [row(f"B{i}", 60, 20, 60, 10, "BBB") for i in range(30)]
        rows = [*self.rows, *strong]
        self.assertEqual(rules.analyse(self.player, rows).overall_size, 71)
        a = rules.analyse(self.player, rows, partial={(WEEK, "BBB")})
        self.assertEqual(a.overall_size, 41)

    def test_balanced_account(self) -> None:
        a = rules.analyse(self.others[20], self.others)
        self.assertIn("balanced", a.conditions)
        self.assertIsNone(a.biggest_gap)

    def test_too_few_players_gives_no_targets(self) -> None:
        a = rules.analyse(self.player, [self.player, self.others[0]])
        self.assertEqual(a.stages, ())
        self.assertIsNone(report.chart(a))

    def test_similar_accounts_at_the_ends(self) -> None:
        ranked = sorted(self.others, key=rules.permanent, reverse=True)
        for i in (0, 20, len(ranked) - 1):
            near = rules.similar_accounts(ranked, i)
            self.assertEqual(len(near), 20)
            self.assertNotIn(ranked[i], near)

    def test_activity_is_for_leaders_only(self) -> None:
        def falling(metric_now: float) -> rules.Weekly:
            return rules.Weekly(metric_now, WEEK, {}, (("2026-12-06", 100.0), ("2026-12-13", 100.0), (WEEK, metric_now)))

        for donations, expected in ((100.0, "saving"), (10.0, "drifting")):
            weekly = {"VersusPoints": falling(10.0), "TechContribution": falling(donations)}
            a = rules.analyse(self.player, self.rows, weekly)
            self.assertIn(expected, report.leader_text(a))
            self.assertFalse({f.id for f in a.player_findings()} & {"versuspoints", "activity_pattern"})


class PlaybookTests(unittest.TestCase):
    def test_bundled_playbooks_are_valid(self) -> None:
        self.assertEqual(playbook.problems(playbook.load()), [])

    def test_problems_are_found(self) -> None:
        books = copy.deepcopy(playbook.load())
        books["everfrost"]["advice"][0]["facts"] = ["nope"]
        books["everfrost"]["advice"][1]["when"] = ["mood"]
        books["everfrost"]["facts"][0]["sources"] = []
        text = " ".join(playbook.problems(books))
        for part in ("unknown fact 'nope'", "unknown condition 'mood'", "needs a text and a source"):
            self.assertIn(part, text)

    def test_phases(self) -> None:
        cases = [(-15, None), (-14, "pre-season"), (-1, "pre-season"), (0, "opening"), (13, "opening"),
                 (14, "middle"), (30, "middle"), (31, "closing"), (44, "closing"), (45, None)]
        for offset, phase in cases:
            season = playbook.season_on("everfrost", START.isoformat(), START + timedelta(days=offset))
            self.assertEqual(season.phase, phase, offset)
        self.assertIsNone(playbook.season_on(None, None, START))
        self.assertIsNone(playbook.season_on("everfrost", None, START))

    def _ids(self, conditions, season, **kw) -> list[str]:
        return [a.id for a in playbook.advice_for(conditions, season, **kw)]

    def test_drafts_wait_for_approval(self) -> None:
        for key in ("dinosaur-origin", "moonlit-elegy"):
            season = playbook.season_on(key, START.isoformat(), START)
            drafts = [a.id for a in playbook.advice_for({"hero_gap"}, season, drafts=True) if a.season]
            for a in playbook.load()[key]["advice"]:
                live = {x.id for x in playbook.advice_for({"hero_gap"}, season, spend=a.get("spend"))}
                self.assertEqual(a.get("draft", False) and a["id"] in live, False, a["id"])
            self.assertTrue(drafts)

    def test_approved_seasons_are_live(self) -> None:
        live = {}
        for key in playbook.seasons():
            season = playbook.season_on(key, START.isoformat(), START)
            live[key] = playbook.has_advice(season)
            self.assertEqual(any(a.season for a in playbook.advice_for({"hero_gap"}, season)), live[key], key)
        self.assertEqual(live, {"everfrost": True, "dinosaur-origin": True, "moonlit-elegy": False})
        season = playbook.season_on("dinosaur-origin", START.isoformat(), START)
        advice = playbook.advice_for({"hero_gap"}, season, faction="Blood Rose")
        self.assertEqual((advice[0].id, advice[0].confirmed), ("s3-hold", True))
        self.assertIn("Licia, the new Blood Rose hero", advice[0].text)

    def test_all_advice_fits_the_card_and_the_writer(self) -> None:
        conditions = playbook.CONDITIONS - {"balanced"}
        for key in playbook.seasons():
            length = playbook.load()[key]["length_days"]
            for day in (-5, 0, 30, length - 1, length + 5):
                season = playbook.season_on(key, START.isoformat(), START + timedelta(days=day))
                for spend in playbook.SPENDS:
                    advice = playbook.advice_for(conditions, season, spend=spend, drafts=True)
                    for section in playbook.SECTIONS:
                        chosen = [a for a in advice if a.section == section]
                        self.assertEqual(report._bullets(chosen).count("\n"), len(chosen) - 1, (key, day, spend))
                    for a in advice:
                        self.assertTrue(a.private or not writer._BANNED.search(a.text), a.id)

    def test_saving_between_seasons_replaces_closing_the_hero_gap(self) -> None:
        over = playbook.season_on("everfrost", START.isoformat(), START + timedelta(days=60))
        ids = [a.id for a in playbook.advice_for({"hero_gap"}, over, drafts=True)]
        self.assertIn("break-hold", ids)
        self.assertNotIn("close-hero-gap", ids)
        self.assertNotIn("break-hold", [a.id for a in playbook.advice_for({"hero_gap"}, None, drafts=True)])

    def test_season_advice_replaces_gap_advice(self) -> None:
        gaps = {"hero_gap", "hq_behind"}
        season = playbook.season_on("everfrost", START.isoformat(), START)
        self.assertIn("close-hero-gap", self._ids(gaps, None))
        ids = self._ids(gaps, season)
        self.assertEqual(ids[0], "s2-hold")
        self.assertNotIn("close-hero-gap", ids)
        self.assertNotIn("raise-hq", ids)
        over = playbook.season_on("everfrost", START.isoformat(), START + timedelta(days=60))
        self.assertEqual(self._ids(gaps, over), self._ids(gaps, None))

    def test_faction_and_spend(self) -> None:
        season = playbook.season_on("everfrost", START.isoformat(), START)
        advice = playbook.advice_for(set(), season, faction="Wings of Dawn", spend="low")
        self.assertIn("Alma, the new Wings of Dawn hero", advice[0].text)
        self.assertEqual([a.id for a in advice if a.private], ["s2-low"])
        self.assertFalse([a for a in playbook.advice_for(set(), season) if a.private])


class WriterTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        others = alliance()
        player = weak_heroes()
        self.a = rules.analyse(player, [*others, player], {
            **arena(12.0, others),
            "VersusPoints": rules.Weekly(9_876_543, WEEK),
        })
        season = playbook.season_on("everfrost", START.isoformat(), START)
        self.advice = playbook.advice_for(self.a.conditions, season, spend="low")
        self.prompt = writer.build_prompt(self.a.player_findings(), self.advice, "Everfrost")

    def _check(self, summary: str, picks=("hero_gap", "arena_low")) -> writer.Summary:
        reply = "```json\n" + json.dumps({"picks": list(picks), "summary": summary}) + "\n```"
        return writer.check_reply(reply, self.a.player_findings(), self.prompt)

    def test_nothing_private_is_sent(self) -> None:
        for secret in ("Weak Heroes", "9.9M", "Versus points: ", "If you buy anything"):
            self.assertNotIn(secret, self.prompt)

    def test_good_reply(self) -> None:
        s = self._check("Your heroes are at 21.0M. Pick one main squad, and take the new hero to 4 stars (475 fragments).")
        self.assertTrue(s.by_model)
        self.assertEqual(s.picks, ("hero_gap", "arena_low"))
        self._check("Use saved items on the matching Versus day.")

    def test_bad_replies(self) -> None:
        for text in ("Heroes need 2.7M more.", "Your troops are low.", "Your Versus is low.",
                     "Buy a pack.", "See https://example.com now.", "Hi @everyone.", "", "A b. " * 7, "x" * 901):
            with self.assertRaises(writer.SummaryRejected, msg=text):
                self._check(text)
        for picks in (("made_up",), (), ("hero_gap", "hero_gap"),
                      ("hero_gap", "arena_low", "position", "tech_strong")):
            with self.assertRaises(writer.SummaryRejected, msg=picks):
                self._check("Fine.", picks)
        for reply in ("no json", '{"picks": "hero_gap"}', "[1]", '{"summary": "x"}'):
            with self.assertRaises(writer.SummaryRejected, msg=reply):
                writer.check_reply(reply, self.a.player_findings(), self.prompt)

    async def _write(self, *contents) -> tuple[writer.Summary | None, int]:
        calls = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(json.loads(request.content))
            content = contents[len(calls) - 1]
            if isinstance(content, int):
                return httpx.Response(content)
            return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

        out = await writer.write_summary(
            self.a, self.advice, "Everfrost", base_url="http://x/v1", model="m", api_key="k",
            timeout=5, transport=httpx.MockTransport(handler),
        )
        self.assertFalse(calls[0]["chat_template_kwargs"]["enable_thinking"])
        return out, len(calls)

    async def test_retries_once_then_gives_up(self) -> None:
        good = json.dumps({"picks": ["hero_gap"], "summary": "Focus on heroes."})
        bad = json.dumps({"picks": ["hero_gap"], "summary": "You need 99M."})
        self.assertEqual((await self._write(bad, good))[0].text, "Focus on heroes.")
        self.assertEqual(await self._write(bad, bad), (None, 2))
        self.assertEqual(await self._write(500), (None, 1))

    def test_standard_summary(self) -> None:
        s = writer.standard_summary(self.a, self.advice)
        self.assertIn("Hero is the biggest gap", s.text)
        self.assertIn("Hold hero fragments", s.text)


class CardTests(unittest.TestCase):
    def test_card_fits_and_sharing_drops_spend_advice(self) -> None:
        others = alliance()
        player = weak_heroes()
        player["player"] = "*Weak* __Heroes__"
        a = rules.analyse(player, [*others, player], arena(12.0, others))
        season = playbook.season_on("everfrost", START.isoformat(), START)
        for spend in playbook.SPENDS:
            advice = playbook.advice_for(a.conditions, season, spend=spend)
            private = next(x.text for x in advice if x.private)
            summary = writer.standard_summary(a, advice)
            mine = report.card(a, advice, summary, season, today=START)
            shared = report.card(a, advice, summary, season, today=START, shared=True)
            text = [str(e.to_dict()) for e in (mine, shared)]
            self.assertIn(private, text[0])
            self.assertNotIn(private, text[1])
            self.assertLessEqual(len(mine), 6000)
            for f in mine.fields:
                self.assertLessEqual(len(f.value), 1024, f.name)
            self.assertNotIn("*Weak*", mine.title.replace("\\*", ""))
        self.assertGreater(len(report.chart(a).getvalue()), 1000)


class SetupTests(unittest.TestCase):
    def test_season_options(self) -> None:
        def apply(season, start, stored=(None, None), state=None):
            new = dict(zip(("season", "season_start"), stored, strict=True), state=state)
            return _apply_season(new, season, start), new["season"], new["season_start"]

        self.assertEqual(apply("everfrost", "2026-12-28"), (None, "everfrost", "2026-12-28"))
        self.assertEqual(apply(None, "2026-12-29", ("everfrost", None))[2], "2026-12-29")
        self.assertEqual(apply("none", None, ("everfrost", "2026-12-28")), (None, None, None))
        self.assertEqual(apply(None, None), (None, None, None))
        # With a state, the start can be estimated.
        self.assertEqual(apply("everfrost", None, state="800"), (None, "everfrost", None))
        for season, start in (("everfrost", None), (None, "2026-12-28"), ("everfrost", "soon"), ("none", "2026-12-28")):
            self.assertIsNotNone(apply(season, start)[0], (season, start))


def details(r: dict) -> PlayerDetails:
    return PlayerDetails(player=r["player"], power=r["power"], kills=r["kills"], structure=r["structure"],
                         tech=r["tech"], troop=r["troop"], hero=r["hero"], mod_vehicle=r["mod_vehicle"])


class DbCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self._tmp.name) / "t.db")
        await self.db.connect()
        await self._save([*alliance(), weak_heroes()])
        self.bot = SimpleNamespace(
            db=self.db,
            tiers=Tiers(self.db, enforced=False),
            settings=SimpleNamespace(
                control_guild_id=99, bot_owner_ids=frozenset({5}),
                roadmap_llm_enabled=False, roadmap_llm_model="", ocr_vision_base_url="http://x/v1",
                ocr_vision_api_key="",
            ),
        )
        cogs = {"Detailed": Detailed(self.bot), "Ingest": SimpleNamespace(ocr_queue=FairQueue())}
        self.bot.get_cog = cogs.get
        self.cog = Reports(self.bot)  # type: ignore[arg-type]

    async def asyncTearDown(self) -> None:
        await self.db.close()
        self._tmp.cleanup()

    async def _save(self, rows: list[dict], week: str = WEEK, tag: str = "AAA") -> None:
        summary = AllianceSummary(tag=tag, name=tag, leader="", power=None, members=len(rows))
        await self.db.save_detailed(str(GUILD), week, summary, [details(r) for r in rows])

    async def _metric(self, channel: str, week: str, name: str, metric: str, value: float) -> None:
        await self.db.upsert_metric(str(GUILD), week, name, metric, value, channel_id=channel)


class DataTests(DbCase):
    async def test_find_player(self) -> None:
        alliances = await self.db.detailed_alliances(str(GUILD))
        for text in ("Weak Heroes", "weak heroes [aaa]", "Weak Heroes [AAA]", "Wéak Heroes"):
            found, rows = await data.find_player(self.db, str(GUILD), text, alliances)
            self.assertEqual(found["player"], "Weak Heroes")
            self.assertEqual(len(rows), 41)
        with self.assertRaisesRegex(LookupError, "No detailed stats"):
            await data.find_player(self.db, str(GUILD), "Nobody", alliances)
        await self._save([row("Weak Heroes", tag="BBB")], tag="BBB")
        alliances = await self.db.detailed_alliances(str(GUILD))
        with self.assertRaisesRegex(LookupError, "More than one"):
            await data.find_player(self.db, str(GUILD), "Weak Heroes", alliances)
        found, _ = await data.find_player(self.db, str(GUILD), "Weak Heroes [BBB]", alliances)
        self.assertEqual(found["tag"], "BBB")

    async def test_a_week_with_one_screenshot_is_not_compared_against(self) -> None:
        await self._save([weak_heroes(), row("Newcomer")], week="2027-01-03")
        alliances = await self.db.detailed_alliances(str(GUILD))
        found, rows = await data.find_player(self.db, str(GUILD), "Weak Heroes", alliances)
        self.assertEqual((found["week"], len(rows)), (WEEK, 41))
        found, rows = await data.find_player(self.db, str(GUILD), "Newcomer", alliances)
        self.assertEqual((found["week"], len(rows)), ("2027-01-03", 2))

    async def test_lookalike_members_are_never_mixed_up(self) -> None:
        await self._save([*alliance(), weak_heroes(), row("KryOGeN"), row("Kry0GEN")])
        for name in ("KryOGeN", "AAA member 1", "Weak Heroes"):
            await self._metric("arena", WEEK, name, "ArenaPower", 44 * M)
        alliances = await self.db.detailed_alliances(str(GUILD))
        found, rows = await data.find_player(self.db, str(GUILD), "Weak Heroes", alliances)
        weekly = await data.weekly_metrics(self.db, str(GUILD), found, rows)
        self.assertEqual(set(weekly["ArenaPower"].peers), {data.match_key("AAA member 1")})
        found, rows = await data.find_player(self.db, str(GUILD), "Kry0GEN", alliances)
        self.assertEqual(await data.weekly_metrics(self.db, str(GUILD), found, rows), {})

    async def test_metrics_come_from_the_alliances_channel_and_a_misspelt_name(self) -> None:
        for i in range(10):
            await self._metric("arena", WEEK, f"AAA member {i}", "ArenaPower", 18 * M)
        await self._metric("arena", WEEK, "Wéak Heroes", "ArenaPower", 12 * M)
        await self._metric("other", WEEK, "Wéak Heroes", "ArenaPower", 1 * M)
        await self._metric("other", "2026-12-20", "Wéak Heroes", "ArenaPower", 11 * M)
        await self._metric("other", "2026-10-25", "Wéak Heroes", "HQLevel", 22)  # too old
        found, rows = await data.find_player(self.db, str(GUILD), "Weak Heroes", await self.db.detailed_alliances(str(GUILD)))
        weekly = await data.weekly_metrics(self.db, str(GUILD), found, rows)
        self.assertEqual(set(weekly), {"ArenaPower"})
        self.assertEqual(weekly["ArenaPower"].value, 12 * M)
        self.assertEqual(len(weekly["ArenaPower"].peers), 10)
        self.assertEqual(weekly["ArenaPower"].first_seen, "2026-10-25")
        self.assertEqual(weekly["ArenaPower"].history, (("2026-12-20", 11 * M), (WEEK, 12 * M)))


class CommandTests(DbCase):
    def _interaction(self, guild_id: int = GUILD, user_id: int = 1, manage: bool = False):
        return SimpleNamespace(
            client=self.bot, guild_id=guild_id, guild=SimpleNamespace(id=guild_id),
            user=SimpleNamespace(id=user_id), permissions=SimpleNamespace(manage_guild=manage),
            response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock(), is_done=lambda: False,
                                     edit_message=AsyncMock()),
            followup=SimpleNamespace(send=AsyncMock()),
        )

    async def test_only_command_even_while_tiers_are_not_enforced(self) -> None:
        check = next(c for c in Reports.report_roadmap.checks if getattr(c, "feature", "") == "roadmaps")
        for policy, allowed in ((FREE, False), (MID, False), (FULL, True)):
            inter = self._interaction()
            with patch.object(self.bot.tiers, "status", AsyncMock(return_value=TierStatus(policy))):
                if allowed:
                    self.assertTrue(await check(inter))
                    continue
                with self.assertRaises(FeatureLocked):
                    await check(inter)
                self.assertIn("**Command** plan", inter.response.send_message.call_args.args[0])
                self.assertEqual(await self.cog._roadmap_player_choices(inter, ""), [])

    async def _run(self, inter, player: str = "Weak Heroes") -> None:
        await Reports.report_roadmap.callback(self.cog, inter, player)

    async def test_refused_without_detailed_stats(self) -> None:
        for loaded, guild_id, words in ((False, GUILD, "aren't available"), (True, 99, "operator")):
            if not loaded:
                cogs, self.bot.get_cog = self.bot.get_cog, lambda name: None
            inter = self._interaction(guild_id)
            await self._run(inter)
            if not loaded:
                self.bot.get_cog = cogs
            self.assertIn(words, inter.response.send_message.call_args.args[0])
            inter.followup.send.assert_not_called()

    async def test_private_card_with_leader_notes_for_managers_only(self) -> None:
        for manage in (False, True):
            inter = self._interaction(manage=manage)
            await self._run(inter)
            sent = inter.followup.send.call_args.kwargs
            self.assertTrue(sent["ephemeral"])
            self.assertIn("Weak Heroes", sent["embed"].title)
            self.assertEqual("Leader notes" in [b.label for b in sent["view"].children], manage)
        # Permission is checked again on the click.
        view = sent["view"]
        click = self._interaction(manage=False)
        await RoadmapView.leader_notes(view, click, None)
        self.assertIn("need the Manage Server", click.response.send_message.call_args.args[0])

    async def test_share_posts_the_shared_card(self) -> None:
        roadmap = await self.cog.build_roadmap(str(GUILD), "Weak Heroes", spend="free")
        view = RoadmapView(roadmap, leader=False)
        click = self._interaction()
        await RoadmapView.share(view, click, view.children[0])
        sent = click.followup.send.call_args.kwargs
        self.assertIs(sent["embed"], roadmap.shared_card)
        self.assertFalse(sent.get("ephemeral", False))

    async def test_season_leads_and_unknown_player(self) -> None:
        await self.db.set_season(str(GUILD), "everfrost")
        await self.db.set_season_start(str(GUILD), START.isoformat())
        with patch.object(reports_cog, "game_today", lambda: START):
            roadmap = await self.cog.build_roadmap(str(GUILD), "Weak Heroes")
        self.assertEqual(roadmap.analysis.findings[0].id, "season")
        inter = self._interaction()
        await self._run(inter, "Nobody")
        self.assertIn("No detailed stats", inter.followup.send.call_args.args[0])

    async def test_model_summary_is_cached_and_a_slow_model_falls_back(self) -> None:
        self.bot.settings.roadmap_llm_enabled = True
        self.bot.settings.roadmap_llm_model = "m"

        async def slow(*_a, **_k):
            await asyncio.sleep(5)

        with patch.object(writer, "write_summary", slow), patch.object(reports_cog, "ROADMAP_SUMMARY_SECONDS", 0.05):
            roadmap = await self.cog.build_roadmap(str(GUILD), "Weak Heroes")
        self.assertIn("biggest gap", roadmap.card.description)
        self.assertEqual(self.bot.get_cog("Ingest").ocr_queue.running, 0)

        fake = AsyncMock(return_value=writer.Summary("From the model.", ("hero_gap",), by_model=True))
        with patch.object(writer, "write_summary", fake):
            for _ in range(2):
                roadmap = await self.cog.build_roadmap(str(GUILD), "Weak Heroes")
        self.assertEqual(roadmap.card.description, "From the model.")
        self.assertEqual(fake.await_count, 1)

    async def test_autocomplete(self) -> None:
        with patch.object(self.bot.tiers, "status", AsyncMock(return_value=TierStatus(FULL))):
            choices = await self.cog._roadmap_player_choices(self._interaction(), "weak")
        self.assertEqual([c.value for c in choices], ["Weak Heroes [AAA]"])


if __name__ == "__main__":
    unittest.main()
