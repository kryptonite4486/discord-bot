"""Playbooks: reviewed season facts and advice, bundled as JSON.

One file per season plus permanent.json for topics that outlast a season. A
new season is a new file. Playbooks can't contain logic: ``when`` names
conditions that rules.py works out (CONDITIONS), and everything is checked
when the files are loaded. Facts are approved by a person; nothing here is
fetched when a command runs.
"""

from __future__ import annotations

import json
from collections.abc import Collection
from dataclasses import dataclass
from datetime import date, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Any

PLAYBOOK_DIR = Path(__file__).with_name("playbooks")
PERMANENT = "permanent"
PRE_SEASON_DAYS = 14
OPENING_DAYS = 14
CLOSING_DAYS = 14
PHASES = ("pre-season", "opening", "middle", "closing")
BETWEEN = "between"  # a season is over and the next isn't near; permanent.json only
SECTIONS = ("now", "next")
SPENDS = ("free", "low", "high")
STATUSES = ("confirmed", "unconfirmed", "disputed")
CONDITIONS = frozenset({
    "structure_gap", "tech_gap", "hero_gap", "mod_vehicle_gap",
    "balanced", "arena_low", "hq_behind",
})


@dataclass(frozen=True)
class Season:
    """A server's season on one day."""

    key: str
    name: str
    phase: str | None  # None: too far before it, or after it
    week: int  # 1-based; 0 before the start
    starts: date
    # set (by the server), reported (by others in the state) or estimated
    # (bot/roadmap/states.py), then within ``margin`` days.
    origin: str = "set"
    margin: int | None = None

    def describe(self) -> str:
        around = "around " if self.origin == "estimated" else ""
        if self.phase is None:
            return f"{self.name}: " + (
                f"starts {around}{self.starts.isoformat()}" if self.week == 0
                else "probably over" if around else "over"
            )
        if self.week == 0:
            return f"{self.name}: pre-season, starts {around}{self.starts.isoformat()}"
        if around:
            return f"{self.name}: about week {self.week}, {self.phase} phase"
        return f"{self.name}: week {self.week}, {self.phase} phase"


@dataclass(frozen=True)
class Advice:
    id: str
    section: str
    text: str
    confirmed: bool = True
    # Depends on the spend option, so it's never shared or sent to the model.
    private: bool = False
    season: bool = False  # depends on the season (or the break after it)


def problems(books: dict[str, dict[str, Any]]) -> list[str]:
    """What's wrong with the playbooks; empty when they're usable."""
    out: list[str] = []
    if PERMANENT not in books:
        return [f"{PERMANENT}.json is missing"]
    shared = {f["id"] for f in books[PERMANENT].get("facts", [])}
    all_advice = [a["id"] for b in books.values() for a in b.get("advice", [])]
    out += [f"advice id {i!r} is used twice" for i in {i for i in all_advice if all_advice.count(i) > 1}]
    for key, book in books.items():
        facts = {f["id"]: f for f in book.get("facts", [])}
        for f in facts.values():
            where = f"{key}: fact {f['id']!r}"
            if f.get("status") not in STATUSES:
                out.append(f"{where} has an unknown status")
            if not f.get("sources") or not f.get("text"):
                out.append(f"{where} needs a text and a source")
            try:
                date.fromisoformat(f.get("checked", ""))
            except ValueError:
                out.append(f"{where} needs a checked date")
        if key != PERMANENT and not book.get("length_days"):
            out.append(f"{key}: length_days is missing")
        for hero in book.get("heroes", []):
            if hero.get("fact") not in facts:
                out.append(f"{key}: hero {hero.get('name')!r} has no fact")
        for a in book.get("advice", []):
            where = f"{key}: advice {a['id']!r}"
            if a.get("section") not in SECTIONS or not a.get("text"):
                out.append(f"{where} needs a section and a text")
            out += [f"{where}: unknown condition {c!r}" for c in a.get("when", []) if c not in CONDITIONS]
            out += [f"{where}: unknown phase {p!r}" for p in a.get("phases", []) if p not in (*PHASES, BETWEEN)]
            out += [f"{where}: unknown fact {i!r}" for i in a.get("facts", []) if i not in facts and i not in shared]
            out += [f"{where}: replaces unknown {i!r}" for i in a.get("replaces", []) if i not in all_advice]
            if a.get("spend") not in (None, *SPENDS):
                out.append(f"{where}: unknown spend {a['spend']!r}")
    return out


@lru_cache(maxsize=1)
def load() -> dict[str, dict[str, Any]]:
    books = {}
    for path in sorted(PLAYBOOK_DIR.glob("*.json")):
        book = json.loads(path.read_text(encoding="utf-8"))
        books[book["season"]] = book
    if bad := problems(books):
        raise ValueError("Playbook problems: " + "; ".join(bad))
    return books


def seasons() -> dict[str, str]:
    """{key: name} of the seasons a server can pick in /setup."""
    return {
        k: " / ".join([b["name"], *b.get("known_as", [])[:1]])
        for k, b in load().items() if k != PERMANENT
    }


def season_on(key: str | None, starts: str | None, today: date) -> Season | None:
    """The server's season today; None if it isn't set up."""
    book = load().get(key or "")
    if book is None or not starts:
        return None
    start = date.fromisoformat(starts)
    day = (today - start).days
    length = book["length_days"]
    if day < -PRE_SEASON_DAYS or day >= length:
        phase = None
    elif day < 0:
        phase = "pre-season"
    elif day < OPENING_DAYS:
        phase = "opening"
    elif day >= length - CLOSING_DAYS:
        phase = "closing"
    else:
        phase = "middle"
    return Season(book["season"], book["name"], phase, day // 7 + 1 if day >= 0 else 0, start)


def has_advice(season: Season) -> bool:
    """False for a season that is only known by its dates so far."""
    return any(not a.get("draft") for a in load()[season.key].get("advice", []))


def season_end(season: Season) -> date:
    return season.starts + timedelta(days=load()[season.key]["length_days"])


def factions() -> list[str]:
    return list(dict.fromkeys(h["faction"] for b in load().values() for h in b.get("heroes", [])))


def hero_text(season: Season, faction: str | None) -> str:
    heroes = load()[season.key].get("heroes", [])
    match = next((h for h in heroes if h["faction"] == faction), None)
    if match:
        return f"{match['name']}, the new {match['faction']} hero"
    names = [f"{h['name']} ({h['faction']})" for h in heroes]
    return f"the new hero that matches your main squad: {', '.join(names[:-1])} or {names[-1]}"


def advice_for(
    conditions: Collection[str],
    season: Season | None,
    *,
    faction: str | None = None,
    spend: str | None = None,
    drafts: bool = False,
) -> list[Advice]:
    """The advice that applies, season advice overriding permanent advice.

    Advice marked ``"draft": true`` waits for a person's approval: it's left
    out unless ``drafts`` is set, which only previews do."""
    books = load()
    facts = {f["id"]: f for b in books.values() for f in b.get("facts", [])}
    seasonal: set[str] = set()
    chosen: list[tuple[int, dict[str, Any]]] = []
    replaced: set[str] = set()
    phase = season.phase if season is not None else None
    if season is not None and phase is None and season.week > 0:
        phase = BETWEEN
    active = [books[PERMANENT]]
    if season is not None and season.phase is not None:
        active.append(books[season.key])
    for book in active:
        for a in book.get("advice", []):
            if a.get("draft") and not drafts:
                continue
            if a.get("phases") and phase not in a["phases"]:
                continue
            if a.get("when") and not set(a["when"]) & set(conditions):
                continue
            if a.get("spend") and a["spend"] != spend:
                continue
            if any(facts[i]["status"] == "disputed" for i in a.get("facts", [])):
                continue
            chosen.append((a["priority"], a))
            if book["season"] != PERMANENT or a.get("phases"):
                seasonal.add(a["id"])
            replaced.update(a.get("replaces", []))
    out = []
    for _, a in sorted(chosen, key=lambda c: c[0]):
        if a["id"] in replaced:
            continue
        text = a["text"]
        if "{hero}" in text and season is not None:
            text = text.replace("{hero}", hero_text(season, faction))
        out.append(Advice(
            a["id"], a["section"], text,
            confirmed=all(facts[i]["status"] == "confirmed" for i in a.get("facts", [])),
            private="spend" in a,
            season=a["id"] in seasonal,
        ))
    return out
