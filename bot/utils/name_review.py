"""Answering player-name suggestions (docs/name-matching-plan.md Part 3).

Name matching (bot/utils/names.py) saves an uncertain read under its own
spelling and stores a ``NameSuggestion`` row: "``Guogila`` may be
``GuoGilla``" (a misread) or "``NewName`` may be ``OldName``
renamed". People answer with buttons, in the ingest reply or in
``/admin name-review``:

* **Same player** / **Renamed — merge history** merges the two names'
  history (``rename_with_alias``, the same backup-then-rename flow as
  ``/admin rename-player``) and records an alias so the misread or old name
  lands on the right player next time.
* **New player** / **Different player** records a rejected pair in
  PlayerAlias, so the matcher never offers that pair again.

The buttons are ``discord.ui.DynamicItem`` s whose ``custom_id`` carries the
suggestion id and the answer, registered on the bot at startup
(``DYNAMIC_ITEMS``), so they keep working after a restart and after the
15-minute interaction window. Only the uploader of the data and server
admins (the Administrator permission ``/admin`` requires) can answer.

The review (``/admin name-review``, or **Review** on the bulk clean-up's
summary, plan Part 5) adds **Skip**, which leaves a suggestion open and
moves on, and **Merge all high-confidence**. Merges in one review session
share one backup (``rename_with_alias(session=True)``).
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import discord

from bot.utils.backup import create_backup
from bot.utils.guild import guild_id_from_interaction
from bot.utils.names import lookalike_key

log = logging.getLogger(__name__)

# custom_id formats:
#   "names:sug:<SuggestionId>:<yes|no|skip>" answers a suggestion (skip only
#     in a review: the suggestion stays open);
#   "names:from:<ChannelId>:<SuggestionId>" shows a review page starting
#     after that suggestion (0: from the start);
#   "names:review:<ChannelId>" opens a review (the bulk clean-up summary);
#   "names:all:<ChannelId>" merges the channel's high-confidence suggestions;
#   "names:page:<ChannelId>:<page>" is the first build's page button, kept so
#     older messages still open the review.
SUGGESTION_TEMPLATE = r"names:sug:(?P<id>[0-9]+):(?P<action>yes|no|skip)"
CURSOR_TEMPLATE = r"names:from:(?P<channel>[0-9]+):(?P<after>[0-9]+)"
REVIEW_TEMPLATE = r"names:review:(?P<channel>[0-9]+)"
MERGE_ALL_TEMPLATE = r"names:all:(?P<channel>[0-9]+)"
PAGE_TEMPLATE = r"names:page:(?P<channel>[0-9]+):(?P<page>[0-9]+)"
_SUGGESTION_RE = re.compile(SUGGESTION_TEMPLATE)

# Merges within this long of a backup, in the same server, don't take
# another one: one backup covers a review session (plan Part 5).
BACKUP_SESSION_SECONDS = 15 * 60

# Discord allows 5 action rows per message: one suggestion per row.
MAX_SUGGESTION_ROWS = 5
# /admin name-review keeps the last row for its page buttons.
REVIEW_PAGE_SIZE = MAX_SUGGESTION_ROWS - 1
# Discord's limit for a button label.
LABEL_MAX = 80

DENIED_MESSAGE = "Only the uploader or an admin can answer this."
REVIEW_DENIED_MESSAGE = (
    "Only a server admin (Administrator) or the uploader of these suggestions can review them."
)
GONE_MESSAGE = (
    "This suggestion no longer exists (the channel's data may have been deleted)."
)
BUSY_MESSAGE = "Someone is answering this suggestion right now."
MERGING_MESSAGE = "These suggestions are being merged right now."


def suggestion_custom_id(suggestion_id: int, action: str) -> str:
    return f"names:sug:{int(suggestion_id)}:{action}"


def parse_suggestion_custom_id(custom_id: str | None) -> tuple[int, str] | None:
    """(suggestion id, "yes"/"no"/"skip") for an answer button's custom_id, else None."""
    match = _SUGGESTION_RE.fullmatch(custom_id or "")
    if match is None:
        return None
    return int(match["id"]), match["action"]


def page_custom_id(channel_id: str, page: int) -> str:
    return f"names:page:{channel_id}:{page}"


def cursor_custom_id(channel_id: str, after_id: int) -> str:
    return f"names:from:{channel_id}:{int(after_id)}"


def _clip(text: str, limit: int = LABEL_MAX) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def merge_direction(suggestion: Mapping[str, Any]) -> tuple[str, str, str]:
    """(name whose rows move, name they move to, PlayerAlias source) on yes.

    A misread moves to the stored spelling. A rename goes the other way:
    the old stored name (SuggestedName) moves to the new one (ReadName),
    which is what future screenshots will show.
    """
    read, suggested = suggestion["ReadName"], suggestion["SuggestedName"]
    if suggestion["Kind"] == "rename":
        return suggested, read, "rename"
    return read, suggested, "suggestion_accept"


def suggestion_line(suggestion: Mapping[str, Any]) -> str:
    """The question, as in the ingest reply."""
    read, suggested = suggestion["ReadName"], suggestion["SuggestedName"]
    if suggestion["Kind"] == "rename":
        return f"🔁 `{read}` may be `{suggested}` renamed"
    return f"❓ `{read}` may be `{suggested}`"


def answer_labels(suggestion: Mapping[str, Any]) -> tuple[str, str]:
    """(yes, no) button labels; the yes label names the pair."""
    if suggestion["Kind"] == "rename":
        old, new, _ = merge_direction(suggestion)
        return _clip(f"Renamed — merge history: {old} → {new}"), "Different player"
    return (
        _clip(f"Same player: {suggestion['ReadName']} → {suggestion['SuggestedName']}"),
        "New player",
    )


def outcome_label(suggestion: Mapping[str, Any], by: str | None = None) -> tuple[str, discord.ButtonStyle]:
    """Label and style of the disabled button that replaces an answered row."""
    read, suggested = suggestion["ReadName"], suggestion["SuggestedName"]
    who = f" by {by}" if by else ""
    status = suggestion["Status"]
    if status == "accepted":
        if suggestion["Kind"] == "rename":
            old, new, _ = merge_direction(suggestion)
            text = f"✅ {old} renamed to {new}, history merged{who}"
        else:
            text = f"✅ {read} merged into {suggested}{who}"
        return _clip(text), discord.ButtonStyle.success
    if status == "rejected":
        return _clip(f"❌ {read} kept separate from {suggested}{who}"), discord.ButtonStyle.danger
    if status == "stale":
        return _clip(f"⚪ {read} / {suggested}: no longer applies"), discord.ButtonStyle.secondary
    if status == "skipped":  # only on a review page; the suggestion stays open
        return _clip(f"⏭ {read} / {suggested}: skipped, still open"), discord.ButtonStyle.secondary
    return _clip(f"{read} / {suggested}: {status}"), discord.ButtonStyle.secondary


# --- Buttons ------------------------------------------------------------------


class SuggestionButton(discord.ui.DynamicItem[discord.ui.Button], template=SUGGESTION_TEMPLATE):
    """One answer to one stored suggestion; works on any message, any time."""

    def __init__(
        self,
        suggestion_id: int,
        action: str,
        *,
        label: str | None = None,
        row: int | None = None,
    ) -> None:
        yes = action == "yes"
        default = {"yes": "Same player", "no": "New player", "skip": "Skip"}[action]
        super().__init__(
            discord.ui.Button(
                label=_clip(label or default),
                style=discord.ButtonStyle.success if yes else discord.ButtonStyle.secondary,
                custom_id=suggestion_custom_id(suggestion_id, action),
                row=row,
            )
        )
        self.suggestion_id = int(suggestion_id)
        self.action = action

    @classmethod
    async def from_custom_id(
        cls, interaction: discord.Interaction, item: discord.ui.Button, match: re.Match[str], /
    ) -> "SuggestionButton":
        return cls(int(match["id"]), match["action"], label=item.label)

    async def callback(self, interaction: discord.Interaction) -> None:  # type: ignore[override]
        await answer_suggestion(interaction, self.suggestion_id, self.action)


async def _show_review(
    interaction: discord.Interaction, channel_id: str, after_id: int, *, edit: bool
) -> None:
    """A review page for whoever may review the channel (``edit``: in place
    of the clicked message; otherwise a new private message)."""
    db = interaction.client.db  # type: ignore[attr-defined]
    guild_id = guild_id_from_interaction(interaction)
    if not await can_review(interaction, db, guild_id, channel_id):
        await interaction.response.send_message(REVIEW_DENIED_MESSAGE, ephemeral=True)
        return
    content, view = await review_page(db, guild_id, channel_id, after_id)
    kwargs = {"view": view} if view is not None else {}
    if edit:
        await interaction.response.edit_message(content=content, view=view)
    else:
        await interaction.response.send_message(
            content, ephemeral=True, allowed_mentions=discord.AllowedMentions.none(), **kwargs
        )


class ReviewCursorButton(discord.ui.DynamicItem[discord.ui.Button], template=CURSOR_TEMPLATE):
    """Next page of a review (the suggestions after the last one shown), or
    back to the start (``after_id`` 0)."""

    def __init__(self, channel_id: str, after_id: int, *, label: str = "Next ▶") -> None:
        super().__init__(
            discord.ui.Button(
                label=label,
                style=discord.ButtonStyle.primary,
                custom_id=cursor_custom_id(channel_id, after_id),
                row=MAX_SUGGESTION_ROWS - 1,
            )
        )
        self.channel_id = str(channel_id)
        self.after_id = int(after_id)

    @classmethod
    async def from_custom_id(
        cls, interaction: discord.Interaction, item: discord.ui.Button, match: re.Match[str], /
    ) -> "ReviewCursorButton":
        return cls(match["channel"], int(match["after"]), label=item.label or "Next ▶")

    async def callback(self, interaction: discord.Interaction) -> None:  # type: ignore[override]
        await _show_review(interaction, self.channel_id, self.after_id, edit=True)


class ReviewPageButton(discord.ui.DynamicItem[discord.ui.Button], template=PAGE_TEMPLATE):
    """The first build's page button, still on older review messages: it
    opens the review from the start (pages became a cursor, so a skipped
    or answered suggestion can't push others off the page)."""

    def __init__(self, channel_id: str, page: int, *, label: str = "Next ▶") -> None:
        super().__init__(
            discord.ui.Button(
                label=label,
                style=discord.ButtonStyle.primary,
                custom_id=page_custom_id(channel_id, page),
                row=MAX_SUGGESTION_ROWS - 1,
            )
        )
        self.channel_id = str(channel_id)
        self.page = int(page)

    @classmethod
    async def from_custom_id(
        cls, interaction: discord.Interaction, item: discord.ui.Button, match: re.Match[str], /
    ) -> "ReviewPageButton":
        return cls(match["channel"], int(match["page"]), label=item.label or "Next ▶")

    async def callback(self, interaction: discord.Interaction) -> None:  # type: ignore[override]
        await _show_review(interaction, self.channel_id, 0, edit=True)


class ReviewButton(discord.ui.DynamicItem[discord.ui.Button], template=REVIEW_TEMPLATE):
    """**Review** on the bulk clean-up's summary: opens a private review."""

    def __init__(self, channel_id: str, *, label: str = "Review") -> None:
        super().__init__(
            discord.ui.Button(
                label=label,
                style=discord.ButtonStyle.primary,
                custom_id=f"names:review:{channel_id}",
            )
        )
        self.channel_id = str(channel_id)

    @classmethod
    async def from_custom_id(
        cls, interaction: discord.Interaction, item: discord.ui.Button, match: re.Match[str], /
    ) -> "ReviewButton":
        return cls(match["channel"], label=item.label or "Review")

    async def callback(self, interaction: discord.Interaction) -> None:  # type: ignore[override]
        await _show_review(interaction, self.channel_id, 0, edit=False)


class MergeAllButton(discord.ui.DynamicItem[discord.ui.Button], template=MERGE_ALL_TEMPLATE):
    """**Merge all high-confidence** on a review page."""

    def __init__(self, channel_id: str, *, label: str = "Merge all high-confidence") -> None:
        super().__init__(
            discord.ui.Button(
                label=_clip(label),
                style=discord.ButtonStyle.success,
                custom_id=f"names:all:{channel_id}",
                row=MAX_SUGGESTION_ROWS - 1,
            )
        )
        self.channel_id = str(channel_id)

    @classmethod
    async def from_custom_id(
        cls, interaction: discord.Interaction, item: discord.ui.Button, match: re.Match[str], /
    ) -> "MergeAllButton":
        return cls(match["channel"], label=item.label or "Merge all high-confidence")

    async def callback(self, interaction: discord.Interaction) -> None:  # type: ignore[override]
        await merge_all_high(interaction, self.channel_id)


# Registered once on the bot (bot/main.py setup_hook) so clicks are routed
# here by custom_id, whatever message they come from and across restarts.
DYNAMIC_ITEMS = (
    SuggestionButton,
    ReviewCursorButton,
    ReviewPageButton,
    ReviewButton,
    MergeAllButton,
)


def detached(view: discord.ui.View) -> discord.ui.View:
    """Stop ``view`` before it is sent, so discord.py doesn't track it.

    A tracked view is dropped from the view store when it times out (an
    ephemeral message's view gets a 15-minute timeout), and dropping a view
    that holds DynamicItems unregisters their template bot-wide, which would
    silently break every suggestion button. A stopped view still renders its
    components; clicks reach the items registered from DYNAMIC_ITEMS.
    """
    view.stop()
    return view


def add_suggestion_rows(
    view: discord.ui.View,
    suggestions: Sequence[Mapping[str, Any]],
    *,
    first_row: int = 0,
    skip: bool = False,
) -> None:
    """One row per suggestion: its yes and no buttons (and Skip, in a review)."""
    for row, suggestion in enumerate(suggestions, start=first_row):
        yes, no = answer_labels(suggestion)
        sid = int(suggestion["SuggestionId"])
        view.add_item(SuggestionButton(sid, "yes", label=yes, row=row))
        view.add_item(SuggestionButton(sid, "no", label=no, row=row))
        if skip:
            view.add_item(SuggestionButton(sid, "skip", label="Skip", row=row))


def suggestion_view(suggestions: Sequence[Mapping[str, Any]]) -> discord.ui.View | None:
    """Answer buttons for the first MAX_SUGGESTION_ROWS suggestions (None if none)."""
    if not suggestions:
        return None
    view = discord.ui.View(timeout=None)
    add_suggestion_rows(view, suggestions[:MAX_SUGGESTION_ROWS])
    return detached(view)


def with_outcome(
    message: discord.Message | None, suggestion: Mapping[str, Any], by: str | None
) -> discord.ui.View:
    """``message``'s buttons, with ``suggestion``'s row replaced by its outcome
    (one disabled button). Every other row is kept as it is."""
    sid = int(suggestion["SuggestionId"])
    label, style = outcome_label(suggestion, by)
    view = discord.ui.View(timeout=None)
    for row, component in enumerate(getattr(message, "components", None) or []):
        children = [
            c
            for c in getattr(component, "children", [])
            if getattr(c, "type", None) is discord.ComponentType.button
        ]
        parsed = [parse_suggestion_custom_id(getattr(c, "custom_id", None)) for c in children]
        if any(p is not None and p[0] == sid for p in parsed):
            view.add_item(
                discord.ui.Button(
                    label=label,
                    style=style,
                    disabled=True,
                    custom_id=f"names:done:{sid}",
                    row=row,
                )
            )
            continue
        for child in children:
            view.add_item(
                discord.ui.Button(
                    label=child.label,
                    style=child.style,
                    disabled=child.disabled,
                    custom_id=None if child.url else child.custom_id,
                    url=child.url,
                    emoji=child.emoji,
                    row=row,
                )
            )
    return detached(view)


# --- Who may answer, and whether there is still a question ---------------------


def is_admin(interaction: discord.Interaction) -> bool:
    """The check /admin commands use: the Administrator permission."""
    permissions = getattr(interaction, "permissions", None)
    return bool(permissions is not None and permissions.administrator)


def can_answer(interaction: discord.Interaction, suggestion: Mapping[str, Any]) -> bool:
    """The uploader of the data, or a server admin."""
    if is_admin(interaction):
        return True
    uploader = suggestion.get("UploaderId")
    return uploader is not None and str(interaction.user.id) == str(uploader)


async def can_review(
    interaction: discord.Interaction, db: Any, guild_id: str, channel_id: str
) -> bool:
    """A server admin, or someone who may answer an open suggestion there
    (its uploader; for the bulk clean-up, whoever's upload started it)."""
    if is_admin(interaction):
        return True
    user = getattr(interaction, "user", None)
    if user is None:
        return False
    return any(
        str(s.get("UploaderId")) == str(user.id)
        for s in await db.open_name_suggestions(guild_id, channel_id)
    )


def is_stale(suggestion: Mapping[str, Any], counts: Mapping[str, int]) -> bool:
    """A name of the pair has no rows left in the channel (``counts``:
    player_name_counts), e.g. after another rename or a deletion."""
    return suggestion["ReadName"] not in counts or suggestion["SuggestedName"] not in counts


async def close_stale(db: Any, guild_id: str, channel_id: str) -> int:
    """Mark the channel's open suggestions that no longer apply stale."""
    counts = await db.player_name_counts(guild_id, channel_id)
    closed = 0
    for suggestion in await db.open_name_suggestions(guild_id, channel_id):
        if is_stale(suggestion, counts):
            closed += await db.mark_name_suggestion_stale(suggestion["SuggestionId"])
    return closed


# --- Merging two names (shared with /admin rename-player) ----------------------


@dataclass
class RenameOutcome:
    """What ``rename_with_alias`` did. ``result`` is rename_player's."""

    backup_note: str = ""
    backup_error: str | None = None
    rename_error: str | None = None
    result: dict[str, Any] | None = None
    stopped: bool = False  # conflicts, and on_conflict was "stop": nothing changed
    remembered: bool = False
    # Open suggestions naming the old name, pointed at the new one / closed.
    repointed: int = 0
    closed: int = 0

    @property
    def conflicts(self) -> list[dict[str, Any]]:
        return (self.result or {}).get("conflicts", [])


async def remember_rename(
    db: Any,
    guild_id: str,
    channel_ids: Iterable[str],
    old_name: str,
    new_name: str,
    *,
    source: str,
) -> bool:
    """Record ``old_name``'s look-alike key as an alias of ``new_name`` and
    repoint aliases that named ``old_name``, per channel. The rename has
    already happened, so a failure here is logged, not reported."""
    key = lookalike_key(old_name)
    channel_ids = list(channel_ids)
    if not key or not channel_ids:
        return False
    try:
        for channel_id in channel_ids:
            await db.repoint_aliases(guild_id, channel_id, old_name, new_name)
            await db.record_alias(guild_id, channel_id, key, new_name, source=source)
    except Exception:
        log.exception("Recording the alias for rename %r -> %r failed", old_name, new_name)
        return False
    return True


# Review sessions: guild id -> (time.monotonic() of its backup, file name).
_session_backups: dict[str, tuple[float, str]] = {}


def session_backup(guild_id: str, *, now: float | None = None) -> str | None:
    """The file name of the backup this server's review session took, if it
    was taken within BACKUP_SESSION_SECONDS."""
    entry = _session_backups.get(str(guild_id))
    now = time.monotonic() if now is None else now
    if entry is None or now - entry[0] > BACKUP_SESSION_SECONDS:
        return None
    return entry[1]


async def repoint_suggestions(
    db: Any,
    guild_id: str,
    channel_ids: Iterable[str],
    old_name: str,
    new_name: str,
    *,
    exclude_id: int | None = None,
) -> tuple[int, int]:
    """Point open suggestions naming ``old_name`` at ``new_name`` (it was
    just merged away) in each channel, rather than letting them go stale,
    so a chain answered newest-first still ends on one name. Logged, not
    raised: the merge already happened."""
    repointed = closed = 0
    try:
        for channel_id in channel_ids:
            r, c = await db.repoint_name_suggestions(
                guild_id, channel_id, old_name, new_name, exclude_id=exclude_id
            )
            repointed += r
            closed += c
    except Exception:
        log.exception("Repointing suggestions for %r -> %r failed", old_name, new_name)
    return repointed, closed


async def rename_with_alias(
    bot: Any,
    guild_id: str,
    old_name: str,
    new_name: str,
    *,
    channel_id: str | None,
    alias_channels: Iterable[str],
    source: str,
    on_conflict: str = "stop",
    session: bool = False,
    suggestion_id: int | None = None,
) -> RenameOutcome:
    """Take a backup, move ``old_name``'s rows to ``new_name`` (one channel,
    or the server with ``channel_id`` None), then remember the fix in each of
    ``alias_channels`` and point their open suggestions naming ``old_name``
    at ``new_name``: the single path for /admin rename-player and every
    answered suggestion. Nothing changes if the backup fails, or on
    conflicts with ``on_conflict="stop"``.

    With ``session`` (answering suggestions), a backup this server took in
    the last BACKUP_SESSION_SECONDS covers the merge, so a review takes one
    backup before its first merge rather than one per merge.
    ``suggestion_id``: the suggestion being accepted, left for the caller
    to close."""
    alias_channels = list(alias_channels)
    out = RenameOutcome(backup_note="⚠️ No backup taken (backups are disabled).")
    if getattr(bot, "backups_enabled", False):
        earlier = session_backup(guild_id) if session else None
        if earlier is not None:
            out.backup_note = f"Covered by this review session's backup: `{earlier}`."
        else:
            settings = bot.settings
            try:
                path = await create_backup(
                    bot.db, settings.backup_dir, "manual", keep=settings.backup_keep
                )
            except Exception as exc:
                log.exception("Backup before rename failed")
                out.backup_error = str(exc)
                return out
            out.backup_note = f"Backup saved first: `{path.name}`."
            if session:
                _session_backups[str(guild_id)] = (time.monotonic(), path.name)
    try:
        out.result = await bot.db.rename_player(
            guild_id, old_name, new_name, channel_id=channel_id, on_conflict=on_conflict
        )
    except ValueError as exc:
        out.rename_error = str(exc)
        return out
    if out.conflicts and on_conflict == "stop":
        out.stopped = True
        return out
    out.remembered = await remember_rename(
        bot.db, guild_id, alias_channels, old_name, new_name, source=source
    )
    out.repointed, out.closed = await repoint_suggestions(
        bot.db, guild_id, alias_channels, old_name, new_name, exclude_id=suggestion_id
    )
    return out


def conflict_message(old_name: str, new_name: str, conflicts: Sequence[Mapping[str, Any]]) -> str:
    shown = "\n".join(
        f"• {c['WeekStart']} {c['MetricType']}: {c['ValuesByName']}" for c in conflicts[:10]
    )
    more = f"\n…and {len(conflicts) - 10} more" if len(conflicts) > 10 else ""
    return (
        f"Nothing changed: `{old_name}` and `{new_name}` both have values for "
        f"{len(conflicts)} week/metric slot(s) in this channel:\n{shown}{more}\n"
        f"The suggestion stays open. To merge anyway, run `/admin rename-player "
        f"old_name:{old_name} new_name:{new_name}` with `on_conflict` set to keep "
        "one of the values."
    )


# --- Answering ------------------------------------------------------------------

# One answer at a time per suggestion (a double click, or two admins).
_answering: dict[int, asyncio.Lock] = {}


async def _show_outcome(
    interaction: discord.Interaction, suggestion: Mapping[str, Any], by: str | None
) -> None:
    view = with_outcome(interaction.message, suggestion, by)
    if interaction.response.is_done():
        await interaction.edit_original_response(view=view)
    else:
        await interaction.response.edit_message(view=view)


async def reject_suggestion(db: Any, suggestion: Mapping[str, Any], by: str | int | None) -> bool:
    """Record the pair as not the same player and close the suggestion."""
    await db.record_alias(
        suggestion["GuildId"],
        suggestion["ChannelId"],
        lookalike_key(suggestion["ReadName"]),
        None,
        source="suggestion_reject",
        rejected=suggestion["SuggestedName"],
    )
    return await db.resolve_name_suggestion(suggestion["SuggestionId"], "rejected", by)


async def answer_suggestion(
    interaction: discord.Interaction, suggestion_id: int, action: str
) -> None:
    """Handle a click on a suggestion's yes/no/skip button."""
    bot: Any = interaction.client
    db = bot.db
    suggestion = await db.get_name_suggestion(suggestion_id)
    if suggestion is None or suggestion["GuildId"] != guild_id_from_interaction(interaction):
        await interaction.response.send_message(GONE_MESSAGE, ephemeral=True)
        return
    if not can_answer(interaction, suggestion):
        await interaction.response.send_message(DENIED_MESSAGE, ephemeral=True)
        return
    if action == "skip":
        # Nothing is stored: the suggestion stays open (for /admin
        # name-review, or Back to start) and this review moves past it.
        if suggestion["Status"] == "open":
            suggestion = {**suggestion, "Status": "skipped"}
        await _show_outcome(interaction, suggestion, None)
        return
    lock = _answering.setdefault(int(suggestion_id), asyncio.Lock())
    if lock.locked():
        await interaction.response.send_message(BUSY_MESSAGE, ephemeral=True)
        return
    async with lock:
        try:
            await _answer(interaction, bot, suggestion_id, action)
        finally:
            _answering.pop(int(suggestion_id), None)


async def _answer(interaction: discord.Interaction, bot: Any, suggestion_id: int, action: str) -> None:
    db = bot.db
    suggestion = await db.get_name_suggestion(suggestion_id)
    if suggestion is None:
        await interaction.response.send_message(GONE_MESSAGE, ephemeral=True)
        return
    if suggestion["Status"] != "open":  # answered elsewhere, or stale
        await _show_outcome(interaction, suggestion, None)
        return
    guild_id, channel_id = suggestion["GuildId"], suggestion["ChannelId"]
    if is_stale(suggestion, await db.player_name_counts(guild_id, channel_id)):
        await db.mark_name_suggestion_stale(suggestion_id)
        await _show_outcome(interaction, {**suggestion, "Status": "stale"}, None)
        return

    user = interaction.user
    who = getattr(user, "display_name", None) or str(user)
    if action == "no":
        await reject_suggestion(db, suggestion, user.id)
        log.info(
            "Name suggestion %s rejected by %s: %r is not %r (guild=%s channel=%s)",
            suggestion_id, user.id, suggestion["ReadName"], suggestion["SuggestedName"],
            guild_id, channel_id,
        )
        await _show_outcome(interaction, {**suggestion, "Status": "rejected"}, who)
        return

    old_name, new_name, _ = merge_direction(suggestion)
    # Checked before deferring (and the backup), so a conflict doesn't cost one.
    conflicts = await db.name_conflicts(guild_id, [old_name, new_name], channel_id=channel_id)
    if conflicts:
        await interaction.response.send_message(
            conflict_message(old_name, new_name, conflicts), ephemeral=True
        )
        return
    await interaction.response.defer()  # the backup can take a few seconds
    failure = await merge_suggestion(bot, suggestion, user.id)
    if failure is not None:
        await interaction.followup.send(failure, ephemeral=True)
        return
    await _show_outcome(interaction, {**suggestion, "Status": "accepted"}, who)


async def merge_suggestion(
    bot: Any, suggestion: Mapping[str, Any], user_id: int | str
) -> str | None:
    """Accept an open suggestion: merge its names (one backup per review
    session) and close it. None when done; otherwise why nothing changed
    (the suggestion stays open)."""
    db = bot.db
    suggestion_id = int(suggestion["SuggestionId"])
    guild_id, channel_id = suggestion["GuildId"], suggestion["ChannelId"]
    old_name, new_name, source = merge_direction(suggestion)
    conflicts = await db.name_conflicts(guild_id, [old_name, new_name], channel_id=channel_id)
    if conflicts:
        return conflict_message(old_name, new_name, conflicts)
    outcome = await rename_with_alias(
        bot,
        guild_id,
        old_name,
        new_name,
        channel_id=channel_id,
        alias_channels=[channel_id],
        source=source,
        session=True,
        suggestion_id=suggestion_id,
    )
    if outcome.backup_error or outcome.rename_error:
        reason = (
            f"the safety backup failed (`{outcome.backup_error}`)"
            if outcome.backup_error
            else outcome.rename_error
        )
        return f"Nothing changed: {reason}. The suggestion stays open."
    if outcome.stopped:
        return conflict_message(old_name, new_name, outcome.conflicts)
    await db.resolve_name_suggestion(suggestion_id, "accepted", user_id)
    log.info(
        "Name suggestion %s accepted by %s: %r -> %r (%s, guild=%s channel=%s): %s; "
        "%d open suggestion(s) repointed, %d closed",
        suggestion_id, user_id, old_name, new_name, suggestion["Kind"], guild_id, channel_id,
        {k: v for k, v in (outcome.result or {}).items() if k != "conflicts"},
        outcome.repointed, outcome.closed,
    )
    return None


# --- Merge all high-confidence ----------------------------------------------------

# One "merge all" at a time per channel (a double click, or two admins).
_merging_all: dict[str, asyncio.Lock] = {}


async def merge_all_high(interaction: discord.Interaction, channel_id: str) -> None:
    """Merge the channel's open high-confidence misreads the clicker may
    answer (``can_answer``), one by one after one backup. Stops at the first
    conflict or error; the rest stay open."""
    bot: Any = interaction.client
    db = bot.db
    guild_id = guild_id_from_interaction(interaction)
    pending = [
        s
        for s in await db.open_name_suggestions(guild_id, channel_id, confidence="high")
        if s["Kind"] == "misread"
    ]
    mine = [s for s in pending if can_answer(interaction, s)]
    if not mine:
        message = DENIED_MESSAGE if pending else "No high-confidence suggestions are open here."
        await interaction.response.send_message(message, ephemeral=True)
        return
    lock = _merging_all.setdefault(f"{guild_id}:{channel_id}", asyncio.Lock())
    if lock.locked():
        await interaction.response.send_message(MERGING_MESSAGE, ephemeral=True)
        return
    async with lock:
        await interaction.response.defer()
        merged, stopped = 0, None
        for s in mine:
            sid = int(s["SuggestionId"])
            answering = _answering.setdefault(sid, asyncio.Lock())
            if answering.locked():
                stopped = f"`{s['ReadName']}` → `{s['SuggestedName']}`: {BUSY_MESSAGE}"
                break
            async with answering:
                try:
                    current = await db.get_name_suggestion(sid)
                    if current is None or current["Status"] != "open":
                        continue  # answered meanwhile
                    counts = await db.player_name_counts(guild_id, current["ChannelId"])
                    if is_stale(current, counts):
                        await db.mark_name_suggestion_stale(sid)
                        continue
                    try:
                        failure = await merge_suggestion(bot, current, interaction.user.id)
                    except Exception as exc:
                        log.exception("Merge all: suggestion %s failed", sid)
                        failure = f"Nothing changed: `{exc}`."
                    if failure is not None:
                        stopped = f"`{current['ReadName']}` → `{current['SuggestedName']}`: {failure}"
                        break
                    merged += 1
                finally:
                    _answering.pop(sid, None)
        backup = session_backup(guild_id)
        lines = [f"Merged **{merged}** of **{len(mine)}** high-confidence suggestion(s)."]
        if backup:
            lines.append(f"Backup taken before the first merge: `{backup}`.")
        if stopped:
            remaining = await db.count_open_name_suggestions(
                guild_id, channel_id, confidence="high"
            )
            lines.append(f"Stopped at {stopped}"[:1500])
            lines.append(f"**{remaining}** high-confidence suggestion(s) stay open.")
        log.info(
            "Merge all high-confidence by %s (guild=%s channel=%s): %d of %d merged%s",
            interaction.user.id, guild_id, channel_id, merged, len(mine),
            ", stopped" if stopped else "",
        )
        await interaction.followup.send("\n".join(lines), ephemeral=True)
        content, view = await review_page(db, guild_id, channel_id, 0)
        try:
            await interaction.edit_original_response(content=content, view=view)
        except discord.HTTPException:
            pass


# --- /admin name-review -----------------------------------------------------------


async def review_page(
    db: Any, guild_id: str, channel_id: str, after_id: int = 0
) -> tuple[str, discord.ui.View | None]:
    """Text and buttons for one page of a channel's open suggestions: the
    next REVIEW_PAGE_SIZE stored after suggestion ``after_id`` (0: from the
    start). A cursor rather than a page number, so suggestions answered or
    skipped on one page never push unseen ones past the next.

    Suggestions whose names lost their rows are closed as stale first. The
    bulk clean-up (plan Part 5) stores its findings as NameSuggestion rows,
    so they show up here; ``rescan`` runs before this, in the command.
    """
    await close_stale(db, guild_id, channel_id)
    total = await db.count_open_name_suggestions(guild_id, channel_id)
    if not total:
        return f"No open name suggestions in <#{channel_id}>.", None
    shown = await db.open_name_suggestions(
        guild_id, channel_id, limit=REVIEW_PAGE_SIZE, after_id=after_id
    )
    if not shown and after_id:  # past the end: wrap around
        after_id = 0
        shown = await db.open_name_suggestions(guild_id, channel_id, limit=REVIEW_PAGE_SIZE)
    before = total - await db.count_open_name_suggestions(guild_id, channel_id, after_id=after_id)
    last_id = int(shown[-1]["SuggestionId"])
    more = await db.count_open_name_suggestions(guild_id, channel_id, after_id=last_id)
    high = await db.count_open_name_suggestions(guild_id, channel_id, confidence="high")
    lines = [
        f"**{total} open name suggestion(s) in <#{channel_id}>**"
        + (
            f" (showing {before + 1}–{before + len(shown)})"
            if len(shown) < total
            else ""
        ),
        "",
    ]
    for n, s in enumerate(shown, start=before + 1):
        details = ["⭐ high confidence"] if s.get("Confidence") == "high" else []
        if s.get("WeekStart"):
            details.append(f"week {s['WeekStart']}")
        if s.get("Score") is not None:
            details.append(f"score {float(s['Score']):.2f}")
        if s.get("UploaderId"):
            details.append(f"uploaded by <@{s['UploaderId']}>")
        lines.append(f"**{n}.** {suggestion_line(s)}" + (f" ({', '.join(details)})" if details else ""))
    lines += [
        "",
        "Yes merges the two names' history in this channel (one backup is taken "
        "before the first merge of a review); no remembers that they are different "
        "players; skip leaves it open for later.",
    ]
    if high:
        lines.append(
            f"**Merge all high-confidence** merges the {high} ⭐ name(s) the matcher "
            "would have matched by itself, with stored values that agree."
        )
    view = discord.ui.View(timeout=None)
    add_suggestion_rows(view, shown, skip=True)
    if after_id:
        view.add_item(ReviewCursorButton(channel_id, 0, label="◀ Back to start"))
    if more:
        view.add_item(ReviewCursorButton(channel_id, last_id, label="Next ▶"))
    if high:
        view.add_item(MergeAllButton(channel_id, label=f"Merge all high-confidence ({high})"))
    return "\n".join(lines), detached(view)
