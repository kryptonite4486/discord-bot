"""The model step of a roadmap: choose the lead findings, write the summary.

The model gets the findings and advice the rules produced, never raw rows,
the player's name, leader-only findings or anything about spending. Its reply
is checked, and any problem (model off, oMLX down, slow, or a reply that
fails the checks twice) falls back to standard_summary, so a roadmap never
depends on it.

The checks can't catch a real number attached to the wrong thing, or advice
in words that no finding supports. That depends on the model: see "Choosing
the model" in docs/season-roadmap-plan.md before changing ROADMAP_LLM_MODEL.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass

import httpx

from bot.roadmap.playbook import Advice
from bot.roadmap.rules import Analysis, Finding

log = logging.getLogger(__name__)

MAX_TOKENS = 600
MAX_SUMMARY = 900
MAX_SENTENCES = 6
ATTEMPTS = 2
_NUMBER = re.compile(r"\d[\d,]*(?:\.\d+)?")
_BANNED = re.compile(
    r"\btroops?\b|\bdonat|\bversus\b(?! day)|\bkills?\b|\bpurchas|\bbuy|\bpacks?\b|\$|https?:|@|<|\bspend(?:ing)? money",
    re.IGNORECASE,
)

RULES = """Rules:
- Use only the numbers given. Never calculate or invent a number.
- Give only advice listed below. Do not add game knowledge of your own.
- Advice for the current season comes first when it conflicts with a gap.
- Do not mention troops, donations, Versus points, kills, or buying anything.
- Write to the player as "you". Be encouraging and plain.
- Do not present a possibility as a certainty. If you use advice marked (unconfirmed), word it as
  something guides suggest, like "guides suggest saving for".
- Plain text only, no Markdown."""


@dataclass(frozen=True)
class Summary:
    text: str
    picks: tuple[str, ...]
    by_model: bool = False


class SummaryRejected(ValueError):
    """The model's reply failed a check."""


def standard_picks(findings: Sequence[Finding]) -> tuple[str, ...]:
    return tuple(f.id for f in findings[:3])


def standard_summary(a: Analysis, advice: Sequence[Advice]) -> Summary:
    """The summary without a model: the first findings and the first advice."""
    findings = a.player_findings()
    lead = " ".join(f"{f.meaning}" for f in findings[:2] if f.id != "position")
    first = next((x.text for x in advice if x.section == "now" and not x.private), "")
    return Summary(" ".join(t for t in (lead, first) if t), standard_picks(findings))


def build_prompt(findings: Sequence[Finding], advice: Sequence[Advice], season: str | None) -> str:
    facts = "\n".join(f"[{f.id}] {f.text} Meaning: {f.meaning}" for f in findings)
    tips = "\n".join(f"- {a.text}{'' if a.confirmed else ' (unconfirmed)'}" for a in advice if not a.private)
    return (
        "You advise a player of the mobile game Last Z about growing their account.\n"
        f"{RULES}\n\n"
        f"Season: {season or 'not known'}\n\n"
        f"Findings:\n{facts}\n\n"
        f"Allowed advice, most urgent first:\n{tips}\n\n"
        "Choose the two or three findings that matter most for what this player should do "
        "now, and write a summary of two to four sentences that connects them. "
        'Reply with JSON only: {"picks": ["id", ...], "summary": "..."}'
    )


def _numbers(text: str) -> set[str]:
    return {n.replace(",", "") for n in _NUMBER.findall(text)}


def check_reply(reply: str, findings: Sequence[Finding], prompt: str) -> Summary:
    """The reply as a Summary; raises SummaryRejected if it can't be used."""
    start, end = reply.find("{"), reply.rfind("}")
    try:
        data = json.loads(reply[start : end + 1])
        picks, text = data["picks"], data["summary"]
    except (ValueError, KeyError, TypeError) as exc:
        raise SummaryRejected("not the JSON asked for") from exc
    known = {f.id for f in findings}
    if not isinstance(picks, list) or not all(isinstance(p, str) for p in picks):
        raise SummaryRejected("picks isn't a list of ids")
    if unknown := [p for p in picks if p not in known]:
        raise SummaryRejected(f"unknown findings {unknown}")
    if not 1 <= len(set(picks)) == len(picks) <= 3:
        raise SummaryRejected(f"{len(picks)} picks")
    if not isinstance(text, str) or not text.strip():
        raise SummaryRejected("no summary")
    text = " ".join(text.split())
    if len(text) > MAX_SUMMARY or len(re.findall(r"[.!?](?:\s|$)", text)) > MAX_SENTENCES:
        raise SummaryRejected("too long")
    if banned := _BANNED.search(text):
        raise SummaryRejected(f"banned topic {banned.group()!r}")
    if invented := _numbers(text) - _numbers(prompt):
        raise SummaryRejected(f"numbers not in the facts: {sorted(invented)}")
    return Summary(text, tuple(picks), by_model=True)


async def write_summary(
    a: Analysis,
    advice: Sequence[Advice],
    season: str | None,
    *,
    base_url: str,
    model: str,
    api_key: str,
    timeout: float,
    transport: httpx.AsyncBaseTransport | None = None,
) -> Summary | None:
    """The model's checked summary, or None if it couldn't give one."""
    findings = a.player_findings()
    prompt = build_prompt(findings, advice, season)
    body = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.3,
        "max_tokens": MAX_TOKENS,
        # Thinking took two to four times as long for no clear gain.
        "chat_template_kwargs": {"enable_thinking": False},
    }
    async with httpx.AsyncClient(timeout=timeout, transport=transport) as client:
        for attempt in range(1, ATTEMPTS + 1):
            try:
                resp = await client.post(
                    base_url.rstrip("/") + "/chat/completions",
                    headers={"Authorization": f"Bearer {api_key}"},
                    json=body,
                )
                resp.raise_for_status()
                reply = resp.json()["choices"][0]["message"]["content"] or ""
                summary = check_reply(reply, findings, prompt)
            except SummaryRejected as exc:
                log.warning("Roadmap summary rejected (attempt %d): %s", attempt, exc)
                continue
            except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError) as exc:
                log.warning("Roadmap model %s failed: %s: %s", model, type(exc).__name__, exc)
                return None
            log.info(
                "Roadmap picks: model=%s default=%s",
                ",".join(summary.picks), ",".join(standard_picks(findings)),
            )
            return summary
    return None
