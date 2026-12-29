"""Tests for state ages, estimated season starts and the shared reference."""

from __future__ import annotations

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

from bot.cogs import server_setup  # noqa: E402
from bot.cogs.ops import Ops  # noqa: E402
from bot.cogs.server_setup import ServerSetup  # noqa: E402
from bot.db import Database  # noqa: E402
from bot.roadmap import playbook, states  # noqa: E402
from bot.roadmap.states import OPENED, OPERATOR, Reference  # noqa: E402

TODAY = date(2026, 12, 29)
S = "everfrost"


def row(state: int, day: str, guild: str = "1", kind: str = S) -> dict:
    return {"State": state, "Kind": kind, "GuildId": guild, "Day": day}


class EstimateTests(unittest.TestCase):
    def test_the_operators_dates_are_used_as_given(self) -> None:
        r = Reference()
        given = {
            648: ("2026-01-16", "2026-05-13", "2026-06-17", "2026-09-02", "2026-09-30", "2026-12-09", "2027-01-27"),
            700: ("2026-03-14", "2026-07-08", "2026-08-12", "2026-10-28", "2026-11-25"),
            800: ("2026-08-15", "2026-12-09", "2026-12-30"),
        }
        for state, days in given.items():
            for kind, day in zip(states.ORDER, days, strict=False):
                self.assertEqual(r.date_for(kind, state), (date.fromisoformat(day), None), (state, kind))

    def test_season_lengths_match_the_real_dates(self) -> None:
        for (start, end), key in {(S, "everfrost-end"): S, ("dinosaur-origin", "season-3-end"): "dinosaur-origin"}.items():
            for state, day in states.seeds()[end].items():
                length = (day - states.seeds()[start][state]).days
                self.assertEqual(length, playbook.load()[key]["length_days"], (state, key))

    def test_states_between_are_estimated(self) -> None:
        r = Reference()
        self.assertEqual(r.estimate(OPENED, 750).day, date(2026, 5, 30))
        self.assertEqual(r.estimate(S, 750).day, date(2026, 10, 21))
        self.assertEqual(r.date_for(S, 750)[1], r.estimate(S, 750).margin)
        # Next to a known state, the estimate is close to that state's date.
        for state in (799, 801):
            self.assertLessEqual(abs((r.estimate(S, state).day - date(2026, 12, 30)).days), 2)

    def test_later_dates_build_on_the_states_own(self) -> None:
        r = Reference()
        self.assertEqual(r.estimate("everfrost-end", 800).day, date(2026, 12, 30) + timedelta(days=77))
        self.assertEqual(r.estimate("dinosaur-origin", 800).day, date(2026, 12, 30) + timedelta(days=105))
        for state in range(600, 900, 7):
            days = [r.date_for(kind, state)[0] for kind in states.ORDER if r.date_for(kind, state)]
            self.assertEqual(days, sorted(days), state)

    def test_every_date_has_a_place_in_the_order(self) -> None:
        self.assertEqual(set(states.ORDER), set(states.kinds()))

    def test_no_guess_far_from_known_states(self) -> None:
        r = Reference()
        for state in (1, 403, 1200):
            self.assertIsNone(r.season(state, TODAY), state)
            self.assertIn("Too far", states.state_text(r, state, TODAY))

    def test_season_phase_from_the_state(self) -> None:
        r = Reference()
        self.assertEqual(r.season(800, date(2026, 12, 30)).phase, "opening")
        self.assertEqual(r.season(800, TODAY).phase, "pre-season")
        season = r.season(700, TODAY)
        self.assertEqual((season.key, season.phase, season.origin), ("dinosaur-origin", "middle", "reported"))
        self.assertIn("week 5", season.describe())
        self.assertIn("Everfrost: over", r.season(700, TODAY, S).describe())
        # Season 3 is over in state 648, and Season 4 is still four weeks away.
        self.assertEqual(r.season(648, TODAY).describe(), "Dinosaur Origin: over")
        self.assertEqual(r.season(648, date(2027, 1, 27)).key, "moonlit-elegy")
        self.assertIn("about week 10", r.season(750, TODAY).describe())

    def test_state_700_fits_the_estimates(self) -> None:
        # Season 3 started there on 2026-11-25, so Season 2 was over by then.
        season = Reference().season(700, date(2026, 11, 25), S)
        self.assertEqual((season.phase, season.week > 0), (None, True))
        self.assertEqual(Reference().estimate("season-3-end", 700).day, date(2027, 2, 3))

    def test_a_reported_date_replaces_the_estimate(self) -> None:
        before = Reference().estimate(S, 812).day
        r = Reference([row(812, (before + timedelta(days=5)).isoformat())])
        known = r.known[(S, 812)]
        self.assertEqual((known.status, known.off), ("reported", 5))
        self.assertEqual(r.season(812, TODAY).origin, "reported")
        self.assertGreater(r.estimate(S, 814).day, Reference().estimate(S, 814).day)

    def test_a_far_off_date_waits_for_a_second_server(self) -> None:
        wrong = row(810, "2027-06-01")
        r = Reference([wrong])
        self.assertEqual(r.known[(S, 810)].status, "check")
        self.assertEqual(r.estimate(S, 812), Reference().estimate(S, 812))
        self.assertEqual(r.season(810, TODAY).origin, "estimated")
        self.assertIn("⚠️", states.table(r, TODAY))
        r = Reference([wrong, row(810, "2027-06-02", "2")])
        self.assertEqual(r.known[(S, 810)].status, "confirmed")

    def test_operator_and_majority_win(self) -> None:
        r = Reference([row(812, "2027-01-10"), row(812, "2027-01-20", "2"), row(812, "2027-01-20", "3")])
        self.assertEqual(r.known[(S, 812)].day, date(2027, 1, 20))
        servers = [row(800, "2026-12-20"), row(800, "2026-12-20", "2")]
        self.assertEqual(Reference(servers).known[(S, 800)].day, date(2026, 12, 30))
        # A date entered with /ops state-date wins over states.json.
        r = Reference([*servers, row(800, "2026-12-31", OPERATOR)])
        self.assertEqual(r.known[(S, 800)].day, date(2026, 12, 31))

    def test_more_dates_narrow_the_margin(self) -> None:
        r = Reference([row(s, (date(2026, 12, 30) + timedelta(days=round((s - 800) * 1.55))).isoformat())
                       for s in (796, 800, 804, 808)])
        self.assertEqual(r.estimate(S, 802).margin, states.MIN_MARGIN)
        self.assertLessEqual(abs((r.estimate(S, 802).day - date(2027, 1, 2)).days), 1)

    def test_opening_dates_change_the_pace(self) -> None:
        r = Reference([row(900, "2026-10-05", OPERATOR, OPENED)])
        self.assertEqual(r.estimate(OPENED, 850).day, date(2026, 9, 9))
        self.assertLess(r.estimate(S, 850).day, Reference().estimate(S, 850).day)
        # States opened close together don't set the pace for those beyond.
        r = Reference([row(801, "2026-08-16", OPERATOR, OPENED)])
        self.assertGreater(r.estimate(OPENED, 850).day, date(2026, 9, 20))


class CommandTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Database(Path(tmp.name) / "t.db")
        await self.db.connect()
        self.addAsyncCleanup(self.db.close)
        self.bot = SimpleNamespace(db=self.db, settings=SimpleNamespace(default_week_start=None))
        for module in (server_setup, sys.modules["bot.cogs.ops"]):
            p = patch.object(module, "game_today", lambda: TODAY)
            p.start()
            self.addCleanup(p.stop)

    async def _setup(self, guild: int = 1, season: str | None = None, **options) -> str:
        inter = SimpleNamespace(
            guild_id=guild, guild=SimpleNamespace(id=guild, me=None), user=SimpleNamespace(id=9),
            response=SimpleNamespace(send_message=AsyncMock()),
        )
        if season:
            options["season"] = SimpleNamespace(value=season)
        await ServerSetup.setup_command.callback(ServerSetup(self.bot), inter, **options)
        text = inter.response.send_message.call_args.args[0]
        self.assertLessEqual(len(text), 2000)
        return text

    async def _ops(self, command, *args) -> str:
        inter = SimpleNamespace(response=SimpleNamespace(send_message=AsyncMock()))
        await command.callback(Ops(self.bot), inter, *args)
        return inter.response.send_message.call_args.args[0]

    async def test_state_alone_gives_an_estimated_season(self) -> None:
        self.assertIn("Set `state`", await self._setup())
        text = await self._setup(state=800)
        self.assertIn("pre-season, starts 2026-12-30", text)
        text = await self._setup(state=801)
        self.assertIn("estimated from your state's number", text)
        self.assertEqual(await self.db.state_dates(), [])
        self.assertIn("no estimate", await self._setup(state=100))
        self.assertIn("State: not set", await self._setup(state=0))

    async def test_a_season_without_advice_says_so(self) -> None:
        text = await self._setup(state=700)
        self.assertIn("Dinosaur Origin: week 5", text)
        self.assertIn("gives advice for it", text)
        text = await self._setup(season="moonlit-elegy", season_start="2026-12-20")
        self.assertIn("Moonlit Elegy", text)
        self.assertIn("no advice for it yet", text)

    async def test_a_real_date_is_compared_and_shared(self) -> None:
        await self._setup(state=812)
        day = Reference().estimate(S, 812).day + timedelta(days=2)
        text = await self._setup(season=S, season_start=day.isoformat())
        self.assertIn("2 days later than estimated", text)
        self.assertIn("was reported for your state", await self._setup(guild=2, state=812))

    async def test_a_date_for_a_recorded_state_is_checked_against_it(self) -> None:
        await self._setup(state=800)
        self.assertIn("matches the date recorded", await self._setup(season=S, season_start="2026-12-30"))
        self.assertIn("Others gave 2026-12-30", await self._setup(season=S, season_start="2027-01-09"))

    async def test_a_corrected_state_moves_the_date(self) -> None:
        await self._setup(state=80, season=S, season_start="2026-12-28")
        await self._setup(state=800)
        self.assertEqual([r["State"] for r in await self.db.state_dates()], [800])
        # Clearing the season keeps the history; removing the bot deletes it.
        await self._setup(season="none")
        self.assertEqual(len(await self.db.state_dates()), 1)
        await self.db.set_state_date(700, OPENED, OPERATOR, "2026-05-20")
        await self.db.purge_guild("1")
        self.assertEqual([r["GuildId"] for r in await self.db.state_dates()], [OPERATOR])

    async def test_operator_commands(self) -> None:
        what = SimpleNamespace(value=OPENED, name="State opened")
        self.assertIn("1 day later", await self._ops(Ops.state_date, 750, what, "2026-05-31"))
        self.assertIn("750: 2026-05-31, confirmed", await self._ops(Ops.states_list))
        self.assertIn("State 812", await self._ops(Ops.states_list, 812))
        self.assertIn("must be a date", await self._ops(Ops.state_date, 750, what, "soon"))
        self.assertIn("Removed", await self._ops(Ops.state_date, 750, what))
        self.assertIn("hadn't", await self._ops(Ops.state_date, 750, what))


if __name__ == "__main__":
    unittest.main()
