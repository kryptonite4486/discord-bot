"""Vision-model OCR via OpenAI-compatible chat/completions (e.g. oMLX)."""

from __future__ import annotations

import base64
import json
import logging
import mimetypes
import re
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from bot.config import LEADERBOARD_DATASETS, MEMBER_CARD_DATASETS
from bot.ocr.pipeline import (
    NOT_SAVED,
    DatasetKind,
    ExtractedMetric,
    OCRResult,
    relabel_member_cards,
)
from bot.utils.parsing import parse_metric_value

log = logging.getLogger(__name__)

_FENCE_RE = re.compile(r"```(?:json)?\s*([\s\S]*?)```", re.IGNORECASE)
# A backslash JSON doesn't allow (e.g. the model reading "HaxOTeK" as
# "HaxOTE\K"). Such backslashes are misread symbols, not escapes.
_INVALID_ESCAPE_RE = re.compile(r'\\(?!["\\/bfnrt]|u[0-9a-fA-F]{4})')

# A full screenshot's JSON is ~100-350 tokens. The cap stops runaway
# (repeating) generations in seconds; oMLX's keep-alive chunks mean the HTTP
# timeout alone never fires while a runaway is still generating.
MAX_TOKENS = 1024
# With a roster in the prompt every row carries two names ("read" and
# "player"), so the reply is longer.
ROSTER_MAX_TOKENS = 1536
# Pauses before each retry of a transient failure (connection dropped, server
# error, unreadable reply).
RETRY_DELAYS = (2.0, 5.0)


class VisionOCRError(RuntimeError):
    """Vision OCR failed in a way retrying won't fix (e.g. auth, unknown model)."""


class VisionTransientError(VisionOCRError):
    """Connection dropped, server error, or empty reply; worth retrying."""


class VisionReplyError(VisionTransientError):
    """The model replied with something that isn't usable JSON; worth retrying."""


def _mime_for(path: Path) -> str:
    guessed, _ = mimetypes.guess_type(str(path))
    if guessed and guessed.startswith("image/"):
        return guessed
    suffix = path.suffix.lower()
    return {
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".png": "image/png",
        ".webp": "image/webp",
        ".gif": "image/gif",
        ".bmp": "image/bmp",
    }.get(suffix, "image/png")


def _image_data_url(path: Path) -> str:
    raw = path.read_bytes()
    b64 = base64.b64encode(raw).decode("ascii")
    return f"data:{_mime_for(path)};base64,{b64}"


def _prompt_for_kind(kind: DatasetKind, roster: Sequence[str] | None = None) -> str:
    """
    The extraction prompt for ``kind``. With a ``roster`` (the channel's known
    players, plan Part 1) each row also names the known member it matches;
    without one (cold start, or OCR_ROSTER_HINTS off) the prompt is unchanged.
    """
    if roster:
        return _roster_prompt_for_kind(kind, roster)
    if kind in MEMBER_CARD_DATASETS:
        # Ask for the power text verbatim: models converting "8.3M" themselves
        # tend to drop the decimal (83000000). parse_metric_value converts.
        return (
            "You are extracting structured data from a mobile game member-list screenshot.\n"
            "Read every visible player card.\n"
            "Return ONLY a JSON array (no markdown fences, no commentary) of objects with keys:\n"
            '  "player" (string name, strip alliance tags like [TAG] if present),\n'
            '  "hq" (integer HQ level),\n'
            '  "power" (the power figure copied exactly as displayed, as a string,\n'
            '           including any decimal point and K/M/B suffix, e.g. "8.3M").\n'
            'Example: [{"player":"Alice","hq":30,"power":"65.4M"}]\n'
            "If a field is unreadable, omit that object. Do not invent players."
        )
    metric_hint = _METRIC_HINTS[kind]
    return (
        "You are extracting structured data from a mobile game leaderboard screenshot.\n"
        f"Read every visible ranked player row and their {metric_hint}.\n"
        "Return ONLY a JSON array (no markdown fences, no commentary) of objects with keys:\n"
        '  "player" (string name, strip alliance tags like [TAG] if present),\n'
        + _VALUE_KEY
        + 'Example: [{"player":"Alice","value":"167,040"}]\n'
        "If a row is unreadable, skip it. Do not invent players."
    )


_METRIC_HINTS = {
    "versus": "versus / VS points",
    "tech": "tech contribution points",
    "kills": "total kill counts",
}

# Verbatim, like the member cards' power: asked for a number, the model turned
# "50.0M" into 50.0. parse_metric_value converts.
_VALUE_KEY = (
    '  "value" (the number copied exactly as displayed, as a string,\n'
    '           including commas, any decimal point and K/M/B suffix, e.g. "65.4M").\n'
)

# The roster prompt's two name fields. "read" is what the deterministic
# matcher works from; "player" is only the model's claim (plan Part 2, tier 4).
_ROSTER_NAME_KEYS = (
    '  "read" (the name exactly as shown on screen, strip alliance tags like [TAG]),\n'
    '  "player" (the known member it matches, copied exactly from the list,\n'
    "            or null if none clearly matches; new players do appear),\n"
)
_ROSTER_RULES = (
    "Never output a known member who is not visible in the screenshot. "
    "Do not invent players."
)


def _roster_json(roster: Sequence[str]) -> str:
    """The roster as a JSON array, so unusual characters arrive intact."""
    return json.dumps(list(roster), ensure_ascii=False)


def _roster_prompt_for_kind(kind: DatasetKind, roster: Sequence[str]) -> str:
    known = f"Known members of this alliance (JSON): {_roster_json(roster)}\n"
    if kind in MEMBER_CARD_DATASETS:
        # Power stays a verbatim string, as in the plain prompt.
        return (
            "You are extracting structured data from a mobile game member-list screenshot.\n"
            "Read every visible player card.\n"
            + known
            + "Return ONLY a JSON array (no markdown fences, no commentary) with one object\n"
            "per card, with keys:\n"
            + _ROSTER_NAME_KEYS
            + '  "hq" (integer HQ level),\n'
            '  "power" (the power figure copied exactly as displayed, as a string,\n'
            '           including any decimal point and K/M/B suffix, e.g. "8.3M").\n'
            'Example: [{"read":"Alice","player":"Alice","hq":30,"power":"65.4M"},'
            '{"read":"NewGuy","player":null,"hq":12,"power":"1.2M"}]\n'
            "If a field is unreadable, omit that object. " + _ROSTER_RULES
        )
    return (
        "You are extracting structured data from a mobile game leaderboard screenshot.\n"
        f"Read every visible ranked player row and their {_METRIC_HINTS[kind]}.\n"
        + known
        + "Return ONLY a JSON array (no markdown fences, no commentary) with one object\n"
        "per row, with keys:\n"
        + _ROSTER_NAME_KEYS
        + _VALUE_KEY
        + 'Example: [{"read":"Alice","player":"Alice","value":"167,040"},'
        '{"read":"NewGuy","player":null,"value":"9,050"}]\n'
        "If a row is unreadable, skip it. " + _ROSTER_RULES
    )


def _strip_json_payload(text: str) -> str:
    text = text.strip()
    fence = _FENCE_RE.search(text)
    if fence:
        text = fence.group(1).strip()
    # Truncate to outermost JSON array/object if model added prose
    start_arr = text.find("[")
    start_obj = text.find("{")
    if start_arr >= 0 and (start_obj < 0 or start_arr < start_obj):
        end = text.rfind("]")
        if end > start_arr:
            return text[start_arr : end + 1]
    if start_obj >= 0:
        end = text.rfind("}")
        if end > start_obj:
            return text[start_obj : end + 1]
    return text


def _parse_json_rows(text: str) -> list[dict[str, Any]]:
    payload = _strip_json_payload(text)
    try:
        data = json.loads(payload)
    except json.JSONDecodeError:
        repaired = _INVALID_ESCAPE_RE.sub("", payload)
        if repaired == payload:
            raise
        data = json.loads(repaired)
        log.warning("Dropped stray backslash(es) from vision reply")
    if isinstance(data, dict):
        for key in ("rows", "players", "data", "results", "items"):
            if isinstance(data.get(key), list):
                data = data[key]
                break
        else:
            data = [data]
    if not isinstance(data, list):
        raise ValueError("Vision model response is not a JSON array")
    return [row for row in data if isinstance(row, dict)]


def _player_name(row: dict[str, Any]) -> str | None:
    for key in ("player", "player_name", "name", "NickName", "nickname"):
        val = row.get(key)
        if val is None:
            continue
        name = str(val).strip()
        if name:
            return name
    return None


def _text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return None if text.lower() in {"", "null", "none"} else text


def _first_text(row: dict[str, Any], keys: Sequence[str]) -> str | None:
    return next((t for t in (_text(row.get(k)) for k in keys) if t), None)


def _row_names(
    row: dict[str, Any], roster: frozenset[str] | None
) -> tuple[str | None, str | None, str | None]:
    """
    ``(player_name, read_name, model_match)`` for one reply row.

    Without a roster the model's "player" is its read. With one, "read" is
    the read and "player" the model's claim; a claim that isn't in the roster
    is no claim. ``player_name`` is always the read, so the deterministic
    matcher (bot/utils/names.py) stays the authority.

    If the model left "read" out, its "player" stands in as the name, but
    ``read_name`` and ``model_match`` stay None: with no independent read
    there is nothing to check the claim against, so it can never take tier 4.
    The matcher then treats it like any other read.
    """
    if roster is None:
        name = _player_name(row)
        return name, name, None
    read = _first_text(row, ("read", "read_name"))
    claim = _first_text(row, ("player", "player_name"))
    if read is not None:
        return read, read, claim if claim in roster else None
    return claim or _first_text(row, ("name", "NickName", "nickname")), None, None


def _rows_to_metrics(
    rows: list[dict[str, Any]],
    *,
    kind: str,
    roster: Sequence[str] | None = None,
) -> tuple[list[ExtractedMetric], list[str]]:
    metrics: list[ExtractedMetric] = []
    warnings: list[str] = []
    known = frozenset(roster) if roster else None
    no_read = 0

    if kind in MEMBER_CARD_DATASETS:
        power_metric = MEMBER_CARD_DATASETS[kind]
        for row in rows:
            player, read, claim = _row_names(row, known)
            if not player:
                continue
            no_read += known is not None and read is None
            hq_raw = row.get("hq", row.get("hq_level", row.get("HQLevel")))
            power_raw = row.get("power", row.get("Power"))
            if hq_raw is not None:
                try:
                    metrics.append(
                        ExtractedMetric(
                            player,
                            "HQLevel",
                            parse_metric_value("HQLevel", hq_raw),
                            read_name=read,
                            model_match=claim,
                        )
                    )
                except ValueError as exc:
                    warnings.append(f"{NOT_SAVED}HQLevel for {player}: {exc}")
            if power_raw is not None:
                try:
                    metrics.append(
                        ExtractedMetric(
                            player,
                            "Power",
                            parse_metric_value(power_metric, power_raw),
                            read_name=read,
                            model_match=claim,
                        )
                    )
                except ValueError as exc:
                    warnings.append(f"{NOT_SAVED}{power_metric} for {player}: {exc}")
        if no_read:
            log.warning('Vision reply gave %d card(s) without a "read" name', no_read)
        return relabel_member_cards(metrics, kind), warnings

    metric_type = LEADERBOARD_DATASETS[kind]

    for row in rows:
        player, read, claim = _row_names(row, known)
        if not player:
            continue
        value_raw = row.get("value", row.get("score", row.get("points")))
        if value_raw is None:
            continue
        no_read += known is not None and read is None
        try:
            metrics.append(
                ExtractedMetric(
                    player,
                    metric_type,
                    parse_metric_value(metric_type, value_raw),
                    read_name=read,
                    model_match=claim,
                )
            )
        except ValueError as exc:
            warnings.append(f"{NOT_SAVED}{metric_type} for {player}: {exc}")
    if no_read:
        log.warning('Vision reply gave %d row(s) without a "read" name', no_read)
    return metrics, warnings


def _chat_completions(
    *,
    base_url: str,
    model: str,
    api_key: str,
    timeout: float,
    prompt: str,
    data_url: str,
    max_tokens: int = MAX_TOKENS,
) -> str:
    import httpx

    url = base_url.rstrip("/") + "/chat/completions"
    headers = {"Content-Type": "application/json"}
    # oMLX may accept empty/any key; still send Authorization when present
    headers["Authorization"] = f"Bearer {api_key}" if api_key else "Bearer "

    body = {
        "model": model,
        "temperature": 0,
        "max_tokens": max_tokens,
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {
                        "type": "image_url",
                        "image_url": {"url": data_url},
                    },
                ],
            }
        ],
    }

    with httpx.Client(timeout=timeout) as client:
        try:
            resp = client.post(url, headers=headers, json=body)
        except httpx.RequestError as exc:
            raise VisionTransientError(
                f"Vision OCR request failed contacting {url}: {exc}"
            ) from exc
        if resp.status_code >= 400:
            # Keep body short; never log Authorization / full keys
            detail = (resp.text or "")[:300].replace("\n", " ")
            error = VisionTransientError if resp.status_code >= 500 else VisionOCRError
            raise error(
                f"Vision OCR HTTP {resp.status_code} from {url} "
                f"(model={model}): {detail}"
            )
        try:
            payload = resp.json()
        except ValueError as exc:
            raise VisionTransientError(f"Vision API returned non-JSON body: {exc}") from exc

    try:
        content = payload["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise VisionTransientError(
            f"Unexpected vision API response shape: {exc}"
        ) from exc

    if isinstance(content, list):
        # Some servers return multimodal content parts
        parts = []
        for part in content:
            if isinstance(part, dict) and part.get("type") == "text":
                parts.append(str(part.get("text", "")))
            elif isinstance(part, str):
                parts.append(part)
        content = "\n".join(parts)
    if not isinstance(content, str) or not content.strip():
        raise VisionTransientError("Vision API returned empty content")
    return content


def request_rows(
    path: Path,
    prompt: str,
    *,
    label: str,
    base_url: str,
    model: str,
    api_key: str = "",
    timeout: float = 120.0,
    max_tokens: int = MAX_TOKENS,
    source_name: str | None = None,
) -> tuple[list[dict[str, Any]], str]:
    """
    Send one image and prompt; return the reply's JSON rows and its raw text.

    Transient failures (dropped connection, server error, unreadable reply)
    are retried after RETRY_DELAYS. ``label`` describes the request in logs.
    """
    name = source_name or path.name
    data_url = _image_data_url(path)

    attempts = 1 + len(RETRY_DELAYS)
    for attempt in range(1, attempts + 1):
        log.info(
            "Vision OCR request model=%s %s attempt=%d/%d url=%s",
            model,
            label,
            attempt,
            attempts,
            base_url.rstrip("/") + "/chat/completions",
        )
        try:
            raw_text = _chat_completions(
                base_url=base_url,
                model=model,
                api_key=api_key,
                timeout=timeout,
                prompt=prompt,
                data_url=data_url,
                max_tokens=max_tokens,
            )
            try:
                rows = _parse_json_rows(raw_text)
            except (json.JSONDecodeError, ValueError) as exc:
                # Keep the start of the reply so bad output can be diagnosed.
                log.warning(
                    "Unreadable vision reply for %s (attempt %d/%d): %s | reply: %r",
                    name,
                    attempt,
                    attempts,
                    exc,
                    raw_text[:500],
                )
                raise VisionReplyError(
                    f"model reply was not valid JSON ({exc})"
                ) from exc
            break
        except VisionTransientError as exc:
            if attempt == attempts:
                raise
            delay = RETRY_DELAYS[attempt - 1]
            log.warning(
                "Vision OCR attempt %d/%d failed for %s: %s; retrying in %.0fs",
                attempt,
                attempts,
                name,
                exc,
                delay,
            )
            time.sleep(delay)
    return rows, raw_text


def extract_metrics_via_vision(
    image_path: Path | str,
    *,
    kind: DatasetKind,
    base_url: str,
    model: str,
    api_key: str = "",
    timeout: float = 120.0,
    source_name: str | None = None,
    roster: Sequence[str] | None = None,
) -> OCRResult:
    """
    Call a local OpenAI-compatible vision model and map rows to ExtractedMetric.

    ``source_name`` labels log lines (the image is usually a temp file).
    ``roster`` (the channel's known players) switches to the roster prompt;
    each metric's ``player_name`` is still the name as read, and
    ``model_match`` the known member the model says it is. None or empty
    keeps the plain prompt.
    """
    path = Path(image_path)
    name = source_name or path.name
    if not path.is_file():
        raise ValueError(f"Could not read image: {path}")

    # Sorted, so the prompt doesn't change between runs.
    roster = sorted(set(roster), key=lambda n: (n.casefold(), n)) if roster else None
    prompt = _prompt_for_kind(kind, roster)
    max_tokens = ROSTER_MAX_TOKENS if roster else MAX_TOKENS
    rows, raw_text = request_rows(
        path,
        prompt,
        label=f"kind={kind} roster={len(roster or ())}",
        base_url=base_url,
        model=model,
        api_key=api_key,
        timeout=timeout,
        max_tokens=max_tokens,
        source_name=name,
    )

    warnings: list[str] = []
    metrics, row_warnings = _rows_to_metrics(rows, kind=kind, roster=roster)
    warnings.extend(row_warnings)

    # A model repeating a row. ``player_name`` is the read, so this keys on
    # the read and never on the model's claim: two different reads the model
    # pinned on one known member stay two rows, and the matcher decides.
    dedup: dict[tuple[str, str], ExtractedMetric] = {}
    for m in metrics:
        dedup[(m.player_name.lower(), m.metric_type)] = m
    metrics = list(dedup.values())

    if not metrics and not row_warnings:
        warnings.append(
            "No player metrics parsed from vision model. "
            "Try a tighter crop or check the dataset type."
        )

    log.info("Vision OCR kind=%s rows=%d metrics=%d", kind, len(rows), len(metrics))
    return OCRResult(kind=kind, metrics=metrics, raw_text=raw_text, warnings=warnings)
