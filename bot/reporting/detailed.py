"""Text and charts for the detailed player stats (/detailed).

Works on the rows of Database.detailed_players and detailed_alliances. An
alliance's average is per captured member. The "state" is every captured
alliance together, not the whole game state: only the alliances someone
uploaded are in it.

A few members say little about an alliance, and often they're its top ranks.
Alliances with under COMPLETE_SHARE of their members read are marked ``*`` and
left out of the state average and the "best alliance" picks. One whose member
count isn't known is taken to be full (FULL_ALLIANCE), so a single uploaded
profile never counts as a whole alliance.
"""

from __future__ import annotations

import io
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from matplotlib.patches import Rectangle

from bot.reporting.charts import _fig_to_png, plt
from bot.roadmap.rules import permanent
from bot.utils.parsing import format_value

Row = dict[str, Any]

# Column -> (report name, short heading). The order is the game's.
METRICS = {
    "power": ("Total Power", "Power"),
    "structure": ("Structure Power", "Struct"),
    "tech": ("Tech Power", "Tech"),
    "troop": ("Troop Power", "Troop"),
    "hero": ("Hero Power", "Hero"),
    "mod_vehicle": ("Mod Vehicle Power", "Vehicle"),
    "kills": ("Kills", "Kills"),
}
PARTS = ("structure", "tech", "troop", "hero", "mod_vehicle")
STATE = "State"
COMPLETE_SHARE = 0.8
FULL_ALLIANCE = 100  # members; the most the game allows
PARTIAL_NOTE = (
    "* Partly captured (under 80% of its members), so its average may be off, "
    "often too high. Left out of the State average and the best-alliance picks."
)

# Validated categorical order (light surface); lines are also named directly.
COLORS = (
    "#257de0", "#f47230", "#00b894", "#f2a600",
    "#ee7fac", "#008a17", "#6a4ce2", "#ec4647",
)
INK, INK_2, GRID = "#191919", "#666666", "#e7e7e7"
MAX_LINES = 8


def fmt(value: float) -> str:
    return format_value("Power", value)


def fmt_change(old: float, new: float) -> str:
    """e.g. "+12.3M (+7.4%)"."""
    diff = new - old
    pct = f" ({diff / old:+.1%})" if old else ""
    return f"{'+' if diff >= 0 else ''}{fmt(diff)}{pct}"


def text_table(headers: Sequence[str], rows: Iterable[Sequence[str]], *, left: int = 1) -> str:
    """Aligned columns for a code block; the first ``left`` are left-aligned."""
    cells = [list(headers), *(list(r) for r in rows)]
    widths = [max(len(r[i]) for r in cells) for i in range(len(headers))]

    def line(row: Sequence[str]) -> str:
        return "  ".join(
            c.ljust(w) if i < left else c.rjust(w)
            for i, (c, w) in enumerate(zip(row, widths, strict=True))
        ).rstrip()

    return "\n".join([line(cells[0]), "  ".join("-" * w for w in widths), *map(line, cells[1:])])


def average(rows: Sequence[Row], metric: str) -> float:
    return sum(r[metric] for r in rows) / len(rows)


def by_alliance(rows: Iterable[Row]) -> dict[str, list[Row]]:
    out: dict[str, list[Row]] = defaultdict(list)
    for r in rows:
        out[r["tag"]].append(r)
    return dict(out)


def by_week(rows: Iterable[Row]) -> dict[str, list[Row]]:
    out: dict[str, list[Row]] = defaultdict(list)
    for r in rows:
        out[r["week"]].append(r)
    return dict(sorted(out.items()))


def partial_captures(rows: Iterable[Row], alliances: Iterable[Row]) -> set[tuple[str, str]]:
    """(week, tag) of the captures missing too many members."""
    read: dict[tuple[str, str], int] = defaultdict(int)
    for r in rows:
        read[(r["week"], r["tag"])] += 1
    members = {(a["week"], a["tag"]): a["members"] for a in alliances}
    return {
        key for key, n in read.items()
        if n < (members.get(key) or FULL_ALLIANCE) * COMPLETE_SHARE
    }


def _complete(rows: Iterable[Row], partial: set[tuple[str, str]]) -> list[Row]:
    return [r for r in rows if (r["week"], r["tag"]) not in partial]


def alliances_text(week: str, rows: list[Row], alliances: list[Row]) -> tuple[str, str]:
    """(headline, text): one week's alliances side by side, averages per member."""
    if not rows:
        return "", f"No detailed stats for week {week}."
    partial = partial_captures(rows, alliances)
    info = {a["tag"]: a for a in alliances if a["week"] == week}
    groups = by_alliance(rows)
    complete = _complete(rows, partial)

    def cells(name: str, read: str, members: list[Row]) -> list[str]:
        return [name, read, *(fmt(average(members, m)) for m in METRICS)]

    table = []
    for tag, members in sorted(groups.items(), key=lambda kv: -average(kv[1], "power")):
        total = (info.get(tag) or {}).get("members")
        mark = "*" if (week, tag) in partial else ""
        table.append(cells(tag + mark, f"{len(members)}/{total or '?'}", members))
    if complete:
        table.append(cells(STATE, str(len(complete)), complete))

    totals = [
        f"  {tag}: {info[tag]['name'] or '?'}, led by {info[tag]['leader'] or '?'}, "
        f"alliance power {fmt(info[tag]['power']) if info[tag]['power'] else '?'}"
        for tag in groups if tag in info
    ]
    text = "\n".join([
        f"## Alliances, week {week} (average per member)",
        text_table(["Tag", "Read", *(short for _, short in METRICS.values())], table),
        "",
        "Alliances:",
        *totals,
        "",
        f"{STATE} = all members of the fully captured alliances together.",
        *([PARTIAL_NOTE] if partial else []),
    ])

    best = [f"**Best in each category, week {week}**"]
    whole = by_alliance(complete)
    for metric, (label, _) in METRICS.items():
        top = max(rows, key=lambda r: r[metric])
        line = f"{label}: "
        if len(whole) > 1:  # with one, it would always be the best
            tag = max(whole, key=lambda t: average(whole[t], metric))
            line += f"alliance **{tag}** (avg {fmt(average(whole[tag], metric))}), "
        best.append(f"• {line}player **{md(top['player'])}** [{top['tag']}] ({fmt(top[metric])})")
    return "\n".join(best), text


def md(name: str) -> str:
    """A player name with Discord's markdown switched off."""
    return "".join("\\" + c if c in "\\*_~`|>#[]" else c for c in name)


def top_text(
    week: str, rows: list[Row], metric: str, *, tag: str | None = None, limit: int = 25
) -> str:
    label = METRICS[metric][0]
    where = f"[{tag}]" if tag else "all captured alliances"
    if not rows:
        return f"No detailed stats for {where}, week {week}."
    ranked = sorted(rows, key=lambda r: -r[metric])
    table = [
        [str(i), r["player"], r["tag"], f"{r[metric]:,}",
         *([f"{r[metric] / r['power']:.0%}"] if metric in PARTS and r["power"] else [])]
        for i, r in enumerate(ranked[:limit], start=1)
    ]
    share = ["Share"] if metric in PARTS else []
    return "\n".join([
        f"## Top {label}, week {week}, {where}",
        text_table(["#", "Player", "Tag", label, *share], table, left=3),
        "",
        f"Average of {len(rows)} players: {fmt(average(rows, metric))}",
        *(["Share = part of the player's total power."] if share else []),
    ])


Series = dict[str, dict[str, float]]  # name -> week -> value


def alliance_series(rows: list[Row], alliances: list[Row], metric: str) -> Series:
    """Average per member by week, per alliance and for the state.

    Partly captured weeks are left out: they'd show as a false jump.
    """
    series: Series = {STATE: {}}
    for week, week_rows in by_week(_complete(rows, partial_captures(rows, alliances))).items():
        series[STATE][week] = average(week_rows, metric)
        for tag, members in by_alliance(week_rows).items():
            series.setdefault(tag, {})[week] = average(members, metric)
    if not series[STATE]:
        del series[STATE]
    return series


def member_series(rows: list[Row], metric: str) -> Series:
    """Each player's value by week (``rows`` of one alliance)."""
    series: Series = {}
    for r in rows:
        series.setdefault(r["player"], {})[r["week"]] = r[metric]
    return series


def _latest(points: Mapping[str, float]) -> float:
    return points[max(points)]


def trend_text(title: str, series: Series, *, limit: int = 40) -> str:
    """First and latest value of each series, with the change and pace."""
    if not series:
        return f"{title}: no complete captures in this period."
    table = []
    for name, points in sorted(series.items(), key=lambda kv: -_latest(kv[1]))[:limit]:
        first, last = min(points), max(points)
        if first == last:
            change, pace = "-", "-"
        else:
            weeks = _weeks_between(first, last)
            change = fmt_change(points[first], points[last])
            pace = f"{fmt((points[last] - points[first]) / weeks)}"
        table.append([name, str(len(points)), first, fmt(points[first]), last,
                      fmt(points[last]), change, pace])
    return "\n".join([
        f"## {title}",
        text_table(["Name", "Wks", "First", "Value", "Latest", "Value", "Change", "Per week"], table),
        *(["", "Only one week so far: trends start with the second capture."]
          if all(len(p) == 1 for p in series.values()) else []),
    ])


def _weeks_between(first: str, last: str) -> float:
    from datetime import date

    return (date.fromisoformat(last) - date.fromisoformat(first)).days / 7


def growth_text(rows: list[Row], metric: str, *, tag: str | None = None, limit: int = 25) -> str:
    """Players ranked by how much they gained between their first and latest week."""
    label = METRICS[metric][0]
    where = f"[{tag}]" if tag else "all captured alliances"
    history: dict[str, list[Row]] = defaultdict(list)
    for r in rows:
        # By name across alliances, so someone who moved keeps their history.
        history[r["player"]].append(r)
    grown = []
    for name, points in history.items():
        points.sort(key=lambda r: r["week"])
        old, new = points[0], points[-1]
        if old["week"] == new["week"] or (tag and new["tag"] != tag):
            continue
        grown.append((new[metric] - old[metric], name, old, new))
    title = f"## Growth in {label}, {where}"
    if not grown:
        return f"{title}\nNobody has two weeks of detailed stats in this period yet."
    grown.sort(key=lambda g: (-g[0], g[1]))
    table = [
        [str(i), name, new["tag"], fmt(old[metric]), fmt(new[metric]),
         fmt_change(old[metric], new[metric]), str(round(_weeks_between(old["week"], new["week"])))]
        for i, (_, name, old, new) in enumerate(grown[:limit], start=1)
    ]
    gains = [g[0] for g in grown]
    return "\n".join([
        title,
        text_table(["#", "Player", "Tag", "From", "To", "Change", "Weeks"], table, left=3),
        "",
        f"Average change of {len(gains)} players: {fmt(sum(gains) / len(gains))}",
    ])


def player_text(name: str, rows: list[Row], everyone: list[Row], alliances: list[Row]) -> str:
    """One player's parts by week, and where they stand in their latest week."""
    rows = sorted(rows, key=lambda r: r["week"])
    latest, first = rows[-1], rows[0]
    heads = [short for _, short in METRICS.values()]
    history = [
        [r["week"], r["tag"], *(fmt(r[m]) for m in METRICS)] for r in rows
    ]
    if first is not latest:
        history.append(["Change", "", *(
            f"{(latest[m] - first[m]) / first[m]:+.1%}" if first[m] else "-" for m in METRICS
        )])
    peers = [r for r in everyone if r["week"] == latest["week"]]
    allies = [r for r in peers if r["tag"] == latest["tag"]]
    state = _complete(peers, partial_captures(peers, alliances))
    standing = [
        [
            label,
            f"{latest[m]:,}",
            f"{1 + sum(r[m] > latest[m] for r in allies)}/{len(allies)}",
            f"{1 + sum(r[m] > latest[m] for r in peers)}/{len(peers)}",
            fmt(average(allies, m)),
            fmt(average(state, m)) if state else "-",
        ]
        for m, (label, _) in METRICS.items()
    ]
    return "\n".join([
        f"## {name} [{latest['tag']}]",
        text_table(["Week", "Tag", *heads], history, left=2),
        "",
        f"Standing in week {latest['week']}:",
        text_table(
            ["", "Value", "In alliance", "In state", "Alliance avg", "State avg"], standing
        ),
        "",
        "In state = among all captured players.",
    ])


# ----------------------------------------------------------- leaderboard

# Troops are lost and rebuilt, so permanent power leaves them out (see permanent()).
LEADERBOARD = {
    "permanent": "Permanent Power",
    "total": "Total Power",
    "structure": "Structure Power",
    "tech": "Tech Power",
    "hero": "Hero Power",
    "mod_vehicle": "Vehicle Power",
    "troop": "Troop Power",
}
LEADERBOARD_NOTE = (
    "Total Power = Structure + Tech + Hero + Vehicle + Troop.  "
    "Permanent Power = the same without Troop, because troops can be lost and rebuilt."
)
RANKS_PER_IMAGE = 50


def leaderboard_ranking(rows: Iterable[Row]) -> dict[str, list[Row]]:
    """Column -> every player, highest first. Each column has its own order."""
    players = [
        {**r, "permanent": permanent(r), "total": sum(r[p] for p in PARTS)} for r in rows
    ]
    return {
        key: sorted(players, key=lambda r: (-r[key], r["player"].casefold(), r["tag"]))
        for key in LEADERBOARD
    }


def leaderboard_images(
    title: str, week: str, ranking: Mapping[str, list[Row]], start: int, end: int, *, tags: bool
) -> list[bytes]:
    """Ranks ``start``+1 to ``end`` as pictures of RANKS_PER_IMAGE each."""
    return [
        _leaderboard_image(title, week, ranking, i, min(i + RANKS_PER_IMAGE, end), tags)
        for i in range(start, end, RANKS_PER_IMAGE)
    ]


def _leaderboard_image(
    title: str, week: str, ranking: Mapping[str, list[Row]], start: int, end: int, tags: bool
) -> bytes:
    # In inches, from the top left.
    column, row_height, top = 3.4, 0.27, 1.3
    bottom = top + (end - start) * row_height + 0.15  # of the columns; the note is below
    width, height = column * len(LEADERBOARD) + 0.2, bottom + 0.4
    fig = plt.figure(figsize=(width, height))
    ax = fig.add_axes((0, 0, 1, 1))
    ax.set_xlim(0, width)
    ax.set_ylim(height, 0)
    ax.axis("off")
    renderer = fig.canvas.get_renderer()

    def text(x: float, y: float, value: str, size: float, **kwargs: Any) -> Any:
        # Names are player input: a "$" in one must not start a formula.
        return ax.text(x, y, value, fontsize=size, va="center", parse_math=False,
                       **{"color": INK, **kwargs})

    def right_edge(item: Any) -> float:
        return item.get_window_extent(renderer).x1 / fig.dpi

    count = len(ranking["total"])
    text(0.25, 0.36, title, 19, weight="bold")
    text(0.25, 0.7, f"Week {week}  ·  ranks {start + 1:,}–{end:,} of {count:,}", 11, color=INK_2)
    text(0.25, bottom + 0.17, LEADERBOARD_NOTE, 12, color=INK_2)
    for i, (key, label) in enumerate(LEADERBOARD.items()):
        x = 0.1 + i * column
        color = COLORS[0] if key == "permanent" else INK
        if key == "permanent":
            ax.add_patch(Rectangle((x, 0.92), column - 0.08, bottom - 0.97, color="#eef5fd", lw=0))
        text(x + 0.1, 1.1, label, 12, weight="bold", color=color)
        ax.plot([x + 0.05, x + column - 0.13], [top - 0.04] * 2, color=color, linewidth=1.5)
        for j, r in enumerate(ranking[key][start:end]):
            rank, y = start + j + 1, top + (j + 0.5) * row_height
            if j % 2:
                ax.add_patch(Rectangle((x + 0.03, y - row_height / 2), column - 0.14, row_height,
                                       color="black", alpha=0.03, lw=0))
            weight = "bold" if rank <= 3 else "normal"
            text(x + 0.45, y, str(rank), 9.5, ha="right", color=INK_2, weight=weight)
            power = text(x + column - 0.17, y, fmt(r[key]), 10.5, ha="right", weight=weight)
            name = text(x + 0.53, y, r["player"], 10.5, weight=weight)
            tag = text(0, y, r["tag"], 8, color=INK_2) if tags else None
            tag_width = right_edge(tag) + 0.07 if tag else 0
            # Shrink a name too wide for its column instead of covering the number.
            room = power.get_window_extent(renderer).x0 / fig.dpi - 0.08 - tag_width - (x + 0.53)
            wide = right_edge(name) - (x + 0.53)
            if wide > room:
                name.set_fontsize(10.5 * room / wide)
            if tag:
                tag.set_x(right_edge(name) + 0.07)
    return _fig_to_png(fig).getvalue()


# ---------------------------------------------------------------- charts


def _axis_label(value: float) -> str:
    """Short, with enough digits that neighbouring gridlines differ."""
    for size, suffix in ((1e9, "B"), (1e6, "M"), (1e3, "K")):
        if abs(value) >= size:
            return f"{value / size:.4g}{suffix}"
    return f"{value:,.0f}"


def _style(ax: Any, title: str) -> None:
    ax.set_title(title, loc="left", color=INK, fontsize=12)
    ax.spines[["top", "right", "left"]].set_visible(False)
    ax.spines["bottom"].set_color("#c2c2c2")
    ax.tick_params(colors=INK_2, length=0)
    ax.yaxis.set_major_formatter(lambda v, _: _axis_label(v))
    ax.grid(axis="y", color=GRID, linewidth=0.8)
    ax.set_axisbelow(True)


def alliances_chart(week: str, rows: list[Row], alliances: list[Row]) -> io.BytesIO | None:
    """Small multiples: each category's average per alliance, on its own scale."""
    partial = partial_captures(rows, alliances)
    groups = by_alliance(rows)
    if len(groups) < 2:
        return None
    order = sorted(groups, key=lambda t: -average(groups[t], "power"))
    complete = _complete(rows, partial)
    labels = [t + ("*" if (week, t) in partial else "") for t in order]
    fig, axes = plt.subplots(2, 4, figsize=(max(13, 1.1 * len(order) * 4), 6.4))
    flat = list(axes.flat)
    for ax, (metric, (label, _)) in zip(flat, METRICS.items()):
        _style(ax, label)
        values = [average(groups[t], metric) for t in order]
        ax.bar(range(len(order)), values, width=0.6, color=COLORS[0])
        for x, value in enumerate(values):
            ax.text(x, value, fmt(value), ha="center", va="bottom", fontsize=8, color=INK)
        ax.set_xticks(range(len(order)), labels)
        if complete:
            ax.axhline(average(complete, metric), color=INK_2, linewidth=1.2, linestyle="--")
    flat[-1].axis("off")
    notes = ["Average per member"]
    if complete:
        notes.append("Dashed line: State average")
    if partial:
        notes.append("* partly captured,\n  average may be off")
    flat[-1].text(0, 0.9, "\n".join(notes), va="top", color=INK_2, fontsize=10)
    fig.suptitle(f"Alliances, week {week}", x=0.01, ha="left", color=INK, fontsize=14)
    fig.tight_layout()
    return _fig_to_png(fig)


def _week_axis(ax: Any, weeks: Sequence[str]) -> dict[str, float]:
    """Weeks at their real distance, so a skipped week shows as a gap in time."""
    at = {w: _weeks_between(weeks[0], w) for w in weeks}
    step = max(1, -(-len(weeks) // 8))
    shown = list(weeks)[::step]
    ax.set_xticks([at[w] for w in shown], [w[5:] for w in shown])
    return at


def trend_chart(title: str, series: Series) -> io.BytesIO | None:
    """Lines over the weeks: the highest MAX_LINES, plus the state's dashed."""
    weeks = sorted({w for points in series.values() for w in points})
    if len(weeks) < 2:
        return None
    named = sorted((n for n in series if n != STATE), key=lambda n: -_latest(series[n]))
    fig, ax = plt.subplots(figsize=(10, 5.5))
    _style(ax, title)
    at = _week_axis(ax, weeks)
    # Colours go by name, not by rank, so a line keeps its colour as ranks change.
    colors = dict(zip(sorted(named[:MAX_LINES]), COLORS))
    for name in named[:MAX_LINES] + ([STATE] if STATE in series else []):
        points = sorted(series[name].items())
        is_state = name == STATE
        ax.plot(
            [at[w] for w, _ in points],
            [v for _, v in points],
            color=INK_2 if is_state else colors[name],
            linestyle="--" if is_state else "-",
            linewidth=2, marker="o", markersize=5, label=name.replace("$", r"\$"),
        )
    ax.legend(loc="upper left", bbox_to_anchor=(1.01, 1), frameon=False, labelcolor=INK_2)
    fig.tight_layout()
    return _fig_to_png(fig)


def player_chart(name: str, rows: list[Row]) -> io.BytesIO | None:
    """Small multiples of every category over the weeks, each on its own scale."""
    rows = sorted(rows, key=lambda r: r["week"])
    weeks = [r["week"] for r in rows]
    if len(set(weeks)) < 2:
        return None
    fig, axes = plt.subplots(2, 4, figsize=(13, 6))
    flat = list(axes.flat)
    for ax, (metric, (label, _)) in zip(flat, METRICS.items()):
        _style(ax, label)
        at = _week_axis(ax, sorted(set(weeks)))
        ax.plot([at[w] for w in weeks], [r[metric] for r in rows],
                color=COLORS[0], linewidth=2, marker="o", markersize=5)
    flat[-1].axis("off")
    fig.suptitle(name.replace("$", r"\$"), x=0.01, ha="left", color=INK, fontsize=14)
    fig.tight_layout()
    return _fig_to_png(fig)
