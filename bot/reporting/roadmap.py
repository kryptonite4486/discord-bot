"""The /report roadmap card, chart and leader notes."""

from __future__ import annotations

import io
from collections.abc import Sequence
from datetime import date

import discord

from bot.reporting.charts import _fig_to_png, plt
from bot.reporting.detailed import COLORS, GRID, INK, INK_2, text_table
from bot.roadmap.playbook import Advice, Season, has_advice, season_end
from bot.roadmap.rules import PARTS, Analysis, fmt
from bot.roadmap.writer import Summary

STATUS_MARKS = {"behind": "🔻", "strength": "💪", "on par": "✅", "unknown": "▫️"}
CARD_COLOR = 0x257DE0


def _name(text: str) -> str:
    return discord.utils.escape_markdown(text)


def _bullets(advice: Sequence[Advice]) -> str:
    lines = []
    for n, a in enumerate(advice, 1):
        mark = "" if a.confirmed else " *(unconfirmed)*"
        line = f"{n}. {a.text}{mark}"
        if sum(len(x) + 1 for x in lines) + len(line) > 1000:
            break  # an embed field holds 1024 characters
        lines.append(line)
    return "\n".join(lines)


def _standing(a: Analysis) -> str:
    lines = [
        f"**{fmt(a.total)}** permanent power (no troops): **#{a.alliance_rank}** of "
        f"{a.alliance_size} in {_name(a.tag)}, #{a.overall_rank} of {a.overall_size:,} captured players"
    ]
    for p in a.parts:
        versus = f"{fmt(p.similar)} for similar accounts ({p.gap:+.0%})" if p.gap is not None else ""
        biggest = " **biggest gap**" if p.key == a.biggest_gap else ""
        lines.append(f"{STATUS_MARKS[p.status]} {p.label} **{fmt(p.value)}**"
                     f"{' vs ' + versus if versus else ''}, #{p.rank}{biggest}")
    if a.arena is not None:
        text = f"🏟️ Arena **{fmt(a.arena.value)}**"
        if a.arena_median:
            text += (f" vs {fmt(a.arena_median)} for similar hero power "
                     f"({a.arena.value / a.arena_median - 1:+.0%})")
        lines.append(text)
    if a.hq is not None:
        lines.append(f"🏠 HQ **{a.hq}**")
    return "\n".join(lines)


def _targets(a: Analysis) -> str:
    rows = [
        [str(n), *(fmt(s.parts[p]) for p in PARTS), fmt(s.total), f"#{s.rank}"]
        for n, s in enumerate(a.stages, 1)
    ]
    table = text_table(["Stage", "Struct", "Tech", "Hero", "Vehicle", "Total", "Rank"], rows)
    text = f"```\n{table}\n```Rank in the alliance if everyone else stood still."
    if a.arena_target:
        text += f" Arena target: **{fmt(a.arena_target)}**."
    return text


def card(
    a: Analysis,
    advice: Sequence[Advice],
    summary: Summary,
    season: Season | None,
    *,
    today: date,
    shared: bool = False,
    partial: bool = False,
) -> discord.Embed:
    """The player version. ``shared`` leaves out advice that depends on spend."""
    if shared:
        advice = [x for x in advice if not x.private]
    embed = discord.Embed(
        title=f"🗺️ Roadmap: {_name(a.player)} [{_name(a.tag)}]"[:256],
        description=summary.text[:4000],
        color=CARD_COLOR,
    )
    embed.add_field(name="Where you stand", value=_standing(a)[:1024], inline=False)
    for section, title in (("now", "Do now"), ("next", "Do next")):
        if text := _bullets([x for x in advice if x.section == section]):
            embed.add_field(name=title, value=text, inline=False)
    if a.stages:
        embed.add_field(name="Targets", value=_targets(a), inline=False)
    notes = []
    if season is None:
        notes.append("Season advice is off: an admin can set your state's number with /setup.")
    else:
        notes.append(season.describe() + ".")
        if season.origin == "estimated":
            notes.append(f"The start, {season.starts.isoformat()}, is estimated from your state's number, "
                         f"within about {season.margin} days. An admin can set the real date with /setup.")
        if not has_advice(season):
            notes.append("There's no advice for this season yet.")
        elif season.phase is None and season.week > 0:
            notes.append("There's no advice for the season after it yet.")
        if season.phase == "closing":
            notes.append(f"The end date, {season_end(season).isoformat()}, is an estimate.")
    notes.append(f"Stats from week {a.week}. Hero roster, stars and stockpiles aren't known.")
    if partial:
        notes.append("This alliance was only partly captured, so ranks may be off.")
    if summary.by_model:
        notes.append("Summary written by a local AI model from these figures.")
    embed.set_footer(text=" ".join(notes)[:2048])
    return embed


def leader_text(a: Analysis) -> str:
    """Activity notes, for people with Manage Server only."""
    findings = a.leader_findings()
    if not findings:
        return (f"**Leader notes: {_name(a.player)}**\nNo weekly stats found under this name, "
                "so there's nothing to say about activity.")
    lines = [f"**Leader notes: {_name(a.player)}** (private, not part of the shared card)"]
    lines += [f"• {f.text} {f.meaning}" for f in findings]
    lines.append("-# Weekly numbers depend on the day of the screenshot.")
    return "\n".join(lines)[:2000]


def chart(a: Analysis, watermark: bool = False) -> io.BytesIO | None:
    """The player beside similar accounts, and total power at each stage."""
    if not a.stages:
        return None
    fig, (left, right) = plt.subplots(1, 2, figsize=(11, 4), width_ratios=(3, 2))
    million = 1_000_000
    ys = range(len(a.parts))
    mine = left.barh([y - 0.19 for y in ys], [p.value / million for p in a.parts], 0.34, color=COLORS[0])
    theirs = left.barh([y + 0.19 for y in ys], [p.similar / million for p in a.parts], 0.34, color="#b9bec6")
    left.set_yticks(list(ys), [p.label for p in a.parts])
    left.invert_yaxis()
    left.legend([mine, theirs], ["This player", "Similar accounts (median)"],
                frameon=False, fontsize=9, loc="lower right")
    left.set_title("Power by part (millions)", loc="left", color=INK, fontsize=11)
    totals = [a.total, *(s.total for s in a.stages)]
    ranks = [a.alliance_rank, *(s.rank for s in a.stages)]
    bars = right.bar(["Now", "Stage 1", "Stage 2", "Stage 3"], [t / million for t in totals],
                     0.6, color=["#b9bec6", *[COLORS[0]] * 3])
    right.bar_label(bars, [f"{fmt(t)}\n#{r}" for t, r in zip(totals, ranks, strict=True)],
                    fontsize=9, color=INK, padding=2)
    right.set_ylim(0, max(totals) / million * 1.2)
    right.set_yticks([])
    right.set_title("Permanent power and alliance rank", loc="left", color=INK, fontsize=11)
    for bar in (mine, theirs):
        left.bar_label(bar, fmt="%.1f", fontsize=9, color=INK_2, padding=3)
    left.margins(x=0.12)
    left.set_xticks([])
    for ax in (left, right):
        ax.spines[["top", "right", "left"]].set_visible(False)
        ax.spines["bottom"].set_color(GRID)
        ax.tick_params(length=0, colors=INK_2)
    fig.tight_layout(w_pad=3)
    return _fig_to_png(fig, watermark)
