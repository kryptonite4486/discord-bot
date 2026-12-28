"""Read the vm-bot's "detailed player stats" captures with the vision model.

Two screens: an alliance's summary (tag, name, leader, power, members) and one
player's Details panel (total power, kills and the five parts of the power).
The game shows every number in full, and the five parts add up to the total
exactly, so a misread digit shows: such a reading is asked for a second time
with a larger picture, and refused if it still doesn't add up. Kills aren't
part of the sum, so nothing checks them.
"""

from __future__ import annotations

import logging
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from PIL import Image

from bot.ocr.pipeline import VisionOCR
from bot.ocr.vision import VisionOCRError, VisionReplyError, request_rows

log = logging.getLogger(__name__)

# The parts of total power, in the game's order: field -> label on screen.
POWER_PARTS = {
    "structure": "Structure Power",
    "tech": "Tech Power",
    "troop": "Troop Power",
    "hero": "Hero Power",
    "mod_vehicle": "Mod Vehicle Power",
}

# "178,548,947", also with dots or spaces between the groups, or none at all.
_FULL_NUMBER_RE = re.compile(r"\d{1,3}(?:[,. ]\d{3})+|\d+")

# How much bigger the picture is on the second look.
SECOND_LOOK_SCALE = 2


class DetailedReadError(ValueError):
    """The picture was read, but the result can't be used."""


@dataclass(frozen=True)
class AllianceSummary:
    tag: str
    name: str
    leader: str
    power: int | None
    members: int | None


@dataclass(frozen=True)
class PlayerDetails:
    player: str
    power: int
    kills: int
    structure: int
    tech: int
    troop: int
    hero: int
    mod_vehicle: int

    @property
    def parts_sum(self) -> int:
        return sum(getattr(self, part) for part in POWER_PARTS)

    @property
    def adds_up(self) -> bool:
        return self.parts_sum == self.power


_ALLIANCE_PROMPT = (
    "This is the summary of one alliance in a mobile game.\n"
    "Return ONLY a JSON object (no markdown fences, no commentary) with keys:\n"
    '  "tag" (the short text between < and >, without the < and >),\n'
    '  "name" (the alliance name next to or under the tag),\n'
    '  "leader" (the Alliance Leader),\n'
    '  "power" (the Power number copied exactly as displayed, as a string),\n'
    '  "members" (the Members figure copied exactly, as a string, e.g. "97/100").\n'
    "Copy upper and lower case exactly. Use null for anything unreadable."
)

_PLAYER_PROMPT = (
    "This is the Details panel of one player in a mobile game.\n"
    "At the top are the player's name, and under it the total power (next to the "
    "shield) and the kills (next to the skull). Below is a table of five powers.\n"
    "Return ONLY a JSON object (no markdown fences, no commentary) with keys:\n"
    '  "player" (the name exactly as shown, upper and lower case included),\n'
    '  "power" (the number next to the shield),\n'
    '  "kills" (the number next to the skull),\n'
    + "".join(f'  "{key}" (the {label} number),\n' for key, label in POWER_PARTS.items())
    + "Copy every number digit by digit exactly as displayed, as a string with its "
    'commas, e.g. "51,136,669". Use null for anything unreadable. Never calculate.'
)


def parse_full_number(raw: Any, what: str) -> int:
    """A whole number shown in full. Refuses "65.4M", "65.4" and the like."""
    text = "" if raw is None else str(raw).strip()
    if not _FULL_NUMBER_RE.fullmatch(text):
        raise DetailedReadError(f"{what} was not readable ({text or 'empty'!r})")
    return int(re.sub(r"\D", "", text))


def _clean(raw: Any) -> str:
    text = "" if raw is None else str(raw).strip()
    return "" if text.lower() in {"null", "none"} else text


def clean_tag(raw: Any) -> str:
    """An alliance tag without the brackets the game draws around it."""
    return _clean(raw).strip("<>[]() ")


def parse_alliance(row: dict[str, Any]) -> AllianceSummary:
    tag = clean_tag(row.get("tag"))
    if not tag:
        raise DetailedReadError("the alliance tag was not readable")
    try:
        power = parse_full_number(row.get("power"), "Power")
    except DetailedReadError:
        power = None
    members = re.match(r"\s*(\d{1,3})\b", _clean(row.get("members")))
    return AllianceSummary(
        tag=tag,
        name=_clean(row.get("name")),
        leader=_clean(row.get("leader")),
        power=power,
        members=int(members.group(1)) if members else None,
    )


def parse_player(row: dict[str, Any]) -> PlayerDetails:
    """One player's numbers; they may not add up (see ``adds_up``)."""
    player = _clean(row.get("player"))
    if not player:
        raise DetailedReadError("the player name was not readable")
    return PlayerDetails(
        player=player,
        power=parse_full_number(row.get("power"), "Total power"),
        kills=parse_full_number(row.get("kills"), "Kills"),
        **{
            key: parse_full_number(row.get(key), label)
            for key, label in POWER_PARTS.items()
        },
    )


def _request(path: Path, prompt: str, ocr: VisionOCR, label: str, source: str) -> dict[str, Any]:
    # Lazy import, as in bot.ocr.pipeline.
    from bot.utils.health import record_ocr_call, short_reason

    try:
        rows, _ = request_rows(
            path,
            prompt,
            label=label,
            base_url=ocr.base_url,
            model=ocr.model,
            api_key=ocr.api_key,
            timeout=ocr.timeout,
            source_name=source,
        )
    except VisionReplyError:
        record_ocr_call(True)  # the server answered; the reply was unreadable
        raise
    except VisionOCRError as exc:
        record_ocr_call(False, short_reason(exc))
        raise
    record_ocr_call(True)
    if not rows:
        raise DetailedReadError("nothing was read from the picture")
    return rows[0]


def read_alliance(path: Path, ocr: VisionOCR, *, source_name: str) -> AllianceSummary:
    return parse_alliance(_request(path, _ALLIANCE_PROMPT, ocr, "detailed alliance", source_name))


def _enlarged(path: Path, folder: str) -> Path:
    with Image.open(path) as img:
        big = img.convert("RGB").resize(
            (img.width * SECOND_LOOK_SCALE, img.height * SECOND_LOOK_SCALE),
            Image.Resampling.LANCZOS,
        )
    out = Path(folder) / "enlarged.png"
    big.save(out)
    return out


def read_player(path: Path, ocr: VisionOCR, *, source_name: str) -> PlayerDetails:
    """
    One player's stats, whose parts add up to the total.

    Raises DetailedReadError when they still don't after a second look.
    """
    try:
        details = parse_player(
            _request(path, _PLAYER_PROMPT, ocr, "detailed player", source_name)
        )
        if details.adds_up:
            return details
        problem = _mismatch(details)
    except DetailedReadError as exc:
        problem = str(exc)
    log.warning("Second look at %s: %s", source_name, problem)
    with tempfile.TemporaryDirectory() as folder:
        details = parse_player(
            _request(
                _enlarged(path, folder),
                _PLAYER_PROMPT,
                ocr,
                "detailed player, second look",
                source_name,
            )
        )
    if not details.adds_up:
        raise DetailedReadError(_mismatch(details))
    return details


def _mismatch(d: PlayerDetails) -> str:
    return (
        f"{d.player}: the five parts add up to {d.parts_sum:,}, "
        f"but the total was read as {d.power:,}"
    )
