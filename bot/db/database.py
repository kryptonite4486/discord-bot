"""SQLite datastore for WeeklyMetrics."""

from __future__ import annotations

import asyncio
import logging
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterable, Sequence

import aiosqlite

from bot.config import METRIC_TYPES
from bot.utils.gametime import game_today

if TYPE_CHECKING:
    from bot.ocr.detailed import AllianceSummary, PlayerDetails

log = logging.getLogger(__name__)

# Empty string = unassigned channel (Phase 1 pre-migration).
UNASSIGNED_CHANNEL_ID = ""

# Roster sent in the OCR prompt (roster_for_prompt; name-matching plan, Part 1).
ROSTER_PROMPT_WEEKS = 8
ROSTER_PROMPT_CAP = 150
ROSTER_CARD_DAYS = 14

# UsageLedger measures. ocr_images counts every image sent to the vision
# model (failed ones too: they still cost GPU time); detailed_images says how
# many of those were /detailed's, which has its own weekly allowance.
USAGE_KINDS = (
    "ocr_batches",
    "ocr_images",
    "detailed_images",
    "ocr_failed",
    "ocr_seconds",
    "ocr_wait_seconds",
    # Name matching (bot/utils/names.py): reads saved under a stored name
    # automatically, and reads offered to a person as a possible match.
    "names_auto",
    "names_suggested",
)

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS WeeklyMetrics (
    GuildId     TEXT    NOT NULL,
    ChannelId   TEXT    NOT NULL DEFAULT '',
    WeekStart   TEXT    NOT NULL,
    PlayerName  TEXT    NOT NULL,
    MetricType  TEXT    NOT NULL,
    Value       REAL    NOT NULL,
    UpdatedAt   TEXT    NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (GuildId, ChannelId, WeekStart, PlayerName, MetricType)
);

CREATE INDEX IF NOT EXISTS idx_weekly_player
    ON WeeklyMetrics (GuildId, ChannelId, PlayerName, MetricType, WeekStart);

CREATE INDEX IF NOT EXISTS idx_weekly_week
    ON WeeklyMetrics (GuildId, ChannelId, WeekStart, MetricType);

CREATE INDEX IF NOT EXISTS idx_weekly_unassigned
    ON WeeklyMetrics (GuildId, ChannelId);

-- Servers that removed the bot. The deletion date isn't stored: it depends
-- on subscriptions, which can change (see bot/cogs/data.py). Times are UTC
-- 'YYYY-MM-DD HH:MM:SS'.
CREATE TABLE IF NOT EXISTS PendingPurge (
    GuildId   TEXT PRIMARY KEY,
    RemovedAt TEXT NOT NULL
);

-- Servers the bot is in, to notice joins and removals it was offline for
-- (bot/cogs/installs.py). RemovedAt is set once it's removed; the row goes
-- when the server's data is purged.
CREATE TABLE IF NOT EXISTS KnownGuild (
    GuildId   TEXT PRIMARY KEY,
    Name      TEXT NOT NULL DEFAULT '',
    JoinedAt  TEXT NOT NULL,
    RemovedAt TEXT
);

-- Paid subscriptions, gifts and trials per server (docs/monetization-plan.md
-- section 5). Active: not revoked, started, and EndsAt empty or in the future.
CREATE TABLE IF NOT EXISTS GuildEntitlement (
    Id          INTEGER PRIMARY KEY,
    GuildId     TEXT NOT NULL,
    Tier        TEXT NOT NULL,  -- 'mid' | 'full'
    Source      TEXT NOT NULL,  -- 'discord' | 'stripe' | 'gift' | 'trial' | 'code'
    ExternalId  TEXT,
    StartsAt    TEXT NOT NULL,
    EndsAt      TEXT,           -- NULL = no expiry
    GrantedBy   TEXT,
    Reason      TEXT,
    RevokedAt   TEXT,
    CreatedAt   TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_ent_guild
    ON GuildEntitlement (GuildId, RevokedAt, EndsAt);

-- One row per Discord entitlement (bot/utils/billing.py); ExternalId is its ID.
CREATE UNIQUE INDEX IF NOT EXISTS idx_ent_discord
    ON GuildEntitlement (ExternalId) WHERE Source = 'discord';

-- Who granted, revoked or extended which entitlement, and why.
CREATE TABLE IF NOT EXISTS EntitlementAudit (
    Id      INTEGER PRIMARY KEY,
    At      TEXT NOT NULL DEFAULT (datetime('now')),
    ActorId TEXT,
    Action  TEXT NOT NULL,  -- grant | revoke | extend | redeem | code_create | code_revoke
                            -- | trial | trial_reset | discord_add | discord_update
                            -- | discord_revoke
    GuildId TEXT NOT NULL,  -- '' for code_create and code_revoke
    Detail  TEXT
);

-- Redeemable gift codes (/ops code, /redeem). Only a hash of the code is
-- kept; Hint is its last four characters. DurationDays NULL = permanent.
-- ExpiresAt NULL = can be redeemed until used up or revoked.
CREATE TABLE IF NOT EXISTS GiftCode (
    Id           INTEGER PRIMARY KEY,
    CodeHash     TEXT    NOT NULL UNIQUE,
    Hint         TEXT    NOT NULL,
    Tier         TEXT    NOT NULL,
    DurationDays INTEGER,
    MaxUses      INTEGER NOT NULL,
    Uses         INTEGER NOT NULL DEFAULT 0,
    ExpiresAt    TEXT,
    CreatedBy    TEXT,
    Note         TEXT,
    CreatedAt    TEXT    NOT NULL DEFAULT (datetime('now')),
    RevokedAt    TEXT
);

-- One row per server that redeemed a code; the key allows one per server.
CREATE TABLE IF NOT EXISTS GiftCodeRedemption (
    CodeId        INTEGER NOT NULL REFERENCES GiftCode (Id),
    GuildId       TEXT    NOT NULL,
    UserId        TEXT    NOT NULL,
    EntitlementId INTEGER NOT NULL,
    RedeemedAt    TEXT    NOT NULL,
    PRIMARY KEY (CodeId, GuildId)
);

-- Servers that have started their free trial (on join or from /premium),
-- one row each. This is what keeps the trial to once per server, and
-- OwnerId (the server owner's Discord user ID when the trial started) to
-- once per owner. It's deliberately not removed by /data delete or the
-- purge after the bot is removed, and holds only these three values.
-- /ops trial-reset deletes it.
CREATE TABLE IF NOT EXISTS TrialClaim (
    GuildId   TEXT PRIMARY KEY,
    ClaimedAt TEXT NOT NULL,
    OwnerId   TEXT
);

-- Abuse control (bot/utils/abuse.py): which people use OCR in which Free
-- servers, so one person can't farm the Free quota across many servers.
-- One row per person, role and server: the Discord user ID of the server's
-- owner ('owner') and of whoever ran the OCR command ('runner'). Nothing
-- else about them. Rows unused for FREE_LINK_DAYS are deleted, and a
-- server's rows go with /data delete (whole server) and the removal purge.
CREATE TABLE IF NOT EXISTS FreeOcrLink (
    UserId  TEXT NOT NULL,
    GuildId TEXT NOT NULL,
    Role    TEXT NOT NULL,  -- 'owner' | 'runner'
    FirstAt TEXT NOT NULL,
    LastAt  TEXT NOT NULL,
    PRIMARY KEY (UserId, GuildId, Role)
);
CREATE INDEX IF NOT EXISTS idx_free_ocr_guild ON FreeOcrLink (GuildId);

-- Gift expiry reminders already sent (bot/utils/gift_reminders.py), one row
-- per entitlement, stage and end date. Keyed on EndsAt so extending an
-- entitlement re-arms its reminders.
CREATE TABLE IF NOT EXISTS EntitlementReminder (
    EntitlementId INTEGER NOT NULL,
    Stage         TEXT    NOT NULL,  -- 'operator_7d' | 'server_3d'
    EndsAt        TEXT    NOT NULL,
    SentAt        TEXT    NOT NULL,
    PRIMARY KEY (EntitlementId, Stage, EndsAt)
);

-- Per-server usage, one row per game day and measure (see USAGE_KINDS).
CREATE TABLE IF NOT EXISTS UsageLedger (
    GuildId TEXT NOT NULL,
    Day     TEXT NOT NULL,  -- game day (UTC-2) YYYY-MM-DD
    Kind    TEXT NOT NULL,
    Amount  REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (GuildId, Day, Kind)
);

-- Trivia totals per player per server, split by match mode ('server' |
-- 'global'). A player's cross-server points count for the server they
-- played from. GuildName is kept for the cross-server leaderboard.
CREATE TABLE IF NOT EXISTS TriviaScore (
    GuildId     TEXT    NOT NULL,
    UserId      TEXT    NOT NULL,
    Mode        TEXT    NOT NULL,
    DisplayName TEXT    NOT NULL,
    GuildName   TEXT    NOT NULL DEFAULT '',
    Points      INTEGER NOT NULL DEFAULT 0,
    Correct     INTEGER NOT NULL DEFAULT 0,
    Answered    INTEGER NOT NULL DEFAULT 0,
    Games       INTEGER NOT NULL DEFAULT 0,
    Wins        INTEGER NOT NULL DEFAULT 0,
    UpdatedAt   TEXT    NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (GuildId, UserId, Mode)
);

CREATE INDEX IF NOT EXISTS idx_trivia_mode ON TriviaScore (Mode, Points);

-- Per-server trivia options. No row = default (cross-server play allowed).
CREATE TABLE IF NOT EXISTS TriviaSettings (
    GuildId     TEXT PRIMARY KEY,
    AllowGlobal INTEGER NOT NULL DEFAULT 1
);

-- Learned player-name corrections, per channel (docs/name-matching-plan.md
-- Part 3). AliasKey is the lookalike_key (bot/utils/names.py) of a misread
-- or old name. With RejectedName '' the row is the key's answer: PlayerName
-- is the stored name it means, or NULL for "this is not an alias" (it
-- blocks fuzzy matching for that read against everyone). A non-empty
-- RejectedName (PlayerName NULL) is a rejected pair: the key is not that
-- one stored player, and every other match stays possible. Source: one of
-- ALIAS_SOURCES. Deleted with the channel's or server's metrics. Older
-- databases get RejectedName from _migrate_player_alias_rejected.
CREATE TABLE IF NOT EXISTS PlayerAlias (
    GuildId      TEXT NOT NULL,
    ChannelId    TEXT NOT NULL,
    AliasKey     TEXT NOT NULL,
    PlayerName   TEXT,
    Source       TEXT NOT NULL,
    CreatedAt    TEXT NOT NULL,
    RejectedName TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (GuildId, ChannelId, AliasKey, RejectedName)
);

-- Name matches offered to a person (plan Part 3): a misread (ReadName may be
-- the stored SuggestedName) or an in-game rename (ReadName is SuggestedName's
-- new name). The rows were saved under ReadName. Answered with the buttons
-- in the ingest reply or /admin name-review, by UploaderId or a server admin.
-- Status: one of SUGGESTION_STATUSES; MessageId/MessageChannelId: the reply
-- carrying the buttons, if any. AUTOINCREMENT so an id is never reused: a
-- button on an old message must not answer a newer suggestion. Deleted with
-- the channel's or server's metrics. Confidence: one of SUGGESTION_CONFIDENCE;
-- 'high' only for bulk clean-up misreads that the matcher would have applied
-- automatically, with agreeing values (they can be merged in one go). Older
-- databases get it from _migrate_name_suggestion_confidence.
CREATE TABLE IF NOT EXISTS NameSuggestion (
    SuggestionId     INTEGER PRIMARY KEY AUTOINCREMENT,
    GuildId          TEXT NOT NULL,
    ChannelId        TEXT NOT NULL,
    ReadName         TEXT NOT NULL,
    SuggestedName    TEXT NOT NULL,
    Kind             TEXT NOT NULL,
    Score            REAL,
    WeekStart        TEXT,
    UploaderId       TEXT,
    MessageId        TEXT,
    MessageChannelId TEXT,
    Status           TEXT NOT NULL DEFAULT 'open',
    CreatedAt        TEXT NOT NULL,
    ResolvedAt       TEXT,
    ResolvedBy       TEXT,
    Confidence       TEXT NOT NULL DEFAULT 'normal'
);
-- At most one open suggestion per pair in a channel.
CREATE UNIQUE INDEX IF NOT EXISTS idx_name_suggestion_open
    ON NameSuggestion (GuildId, ChannelId, ReadName, SuggestedName)
    WHERE Status = 'open';

-- Channels the one-off bulk name clean-up (docs/name-matching-plan.md Part 5)
-- has run in. No row = never: the next premium ingest there queues it. Kept
-- when a plan lapses, so a re-upgrade doesn't run it again; deleted with the
-- channel's or server's metrics.
CREATE TABLE IF NOT EXISTS NameBackfill (
    GuildId     TEXT NOT NULL,
    ChannelId   TEXT NOT NULL,
    CompletedAt TEXT NOT NULL,
    PRIMARY KEY (GuildId, ChannelId)
);

-- Per-server options set with /setup. No row = defaults. TriviaChannelId:
-- the only channel trivia runs in (and where cross-server invitations go);
-- NULL = trivia anywhere. ReportChannelId: where the bot posts to the server
-- on its own (gift notices); NULL = only a trial's reminder and a new
-- subscription's thank-you, in the welcome channel; '' = an admin cleared
-- it, so nowhere. DefaultWeek: 'current' or
-- 'last', the week /add, /ingest and /report week use when none is given;
-- NULL = the bot's default (DEFAULT_WEEK_START, else the current week).
-- Season (a playbook in bot/roadmap/playbooks) and SeasonStart (YYYY-MM-DD)
-- are for /report roadmap. State is the server's game state number: without
-- a SeasonStart, the date is estimated from it (bot/roadmap/states.py).
-- ReportVisibility: 'public' = /report replies are posted for everyone;
-- NULL = only the person who ran it sees them, until they share.
-- Older databases get the columns after UpdatedAt from _migrate_guild_settings_columns.
CREATE TABLE IF NOT EXISTS GuildSettings (
    GuildId         TEXT PRIMARY KEY,
    TriviaChannelId TEXT,
    UpdatedAt       TEXT NOT NULL DEFAULT (datetime('now')),
    ReportChannelId TEXT,
    DefaultWeek     TEXT,
    Season          TEXT,
    SeasonStart     TEXT,
    State           TEXT,
    ReportVisibility TEXT
);

-- The master reference of game dates, shared by all servers: the day a state
-- opened (Kind 'opened') or a season started there (Kind = playbook key).
-- One row per server that gave a date with /setup; GuildId '' = the operator,
-- whose date wins. Kept when a server moves on to its next season; deleted
-- with the server's settings.
CREATE TABLE IF NOT EXISTS StateDate (
    State     INTEGER NOT NULL,
    Kind      TEXT    NOT NULL,
    GuildId   TEXT    NOT NULL,
    Day       TEXT    NOT NULL,
    UpdatedAt TEXT    NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (State, Kind, GuildId)
);

-- Detailed player stats (/detailed): one row per week for each
-- captured alliance, rivals included, and one per member. Kept apart from
-- WeeklyMetrics so rivals never reach its reports or name matching. Not split
-- by channel: the data is about the game's state, not one alliance's channel.
-- Power and Members are the alliance's own figures from its summary screen
-- (NULL if unreadable); Members says how complete the capture is.
CREATE TABLE IF NOT EXISTS AllianceCapture (
    GuildId      TEXT NOT NULL,
    WeekStart    TEXT NOT NULL,
    AllianceTag  TEXT NOT NULL,
    AllianceName TEXT NOT NULL DEFAULT '',
    Leader       TEXT NOT NULL DEFAULT '',
    Power        INTEGER,
    Members      INTEGER,
    UpdatedAt    TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (GuildId, WeekStart, AllianceTag)
);

CREATE TABLE IF NOT EXISTS PlayerDetail (
    GuildId     TEXT    NOT NULL,
    WeekStart   TEXT    NOT NULL,
    AllianceTag TEXT    NOT NULL,
    PlayerName  TEXT    NOT NULL,
    Power       INTEGER NOT NULL,
    Kills       INTEGER NOT NULL,
    Structure   INTEGER NOT NULL,
    Tech        INTEGER NOT NULL,
    Troop       INTEGER NOT NULL,
    Hero        INTEGER NOT NULL,
    ModVehicle  INTEGER NOT NULL,
    UpdatedAt   TEXT    NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (GuildId, WeekStart, AllianceTag, PlayerName)
);

-- Names corrected with /detailed rename: later imports that read ReadName in
-- this alliance save it as PlayerName. Exact names, unlike PlayerAlias's
-- look-alike keys: rivals such as Kry0GEN and KryOGeN share a key.
CREATE TABLE IF NOT EXISTS DetailedAlias (
    GuildId     TEXT NOT NULL,
    AllianceTag TEXT NOT NULL,
    ReadName    TEXT NOT NULL,
    PlayerName  TEXT NOT NULL,
    CreatedAt   TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (GuildId, AllianceTag, ReadName)
);
"""

LEGACY_GUILD_FALLBACK = "legacy"
# Timestamp format of entitlement and gift-code columns (UTC).
_TS = "%Y-%m-%d %H:%M:%S"

# PlayerAlias.Source: an /admin rename-player, an answered ingest suggestion
# (same player / new player), or a confirmed in-game rename.
ALIAS_SOURCES = ("admin_rename", "suggestion_accept", "suggestion_reject", "rename")

# NameSuggestion.Kind and .Status.
SUGGESTION_KINDS = ("misread", "rename")
SUGGESTION_STATUSES = ("open", "accepted", "rejected", "stale")
SUGGESTION_CONFIDENCE = ("normal", "high")

# GuildSettings columns added after the table first shipped (TEXT, NULL = unset).
GUILD_SETTINGS_ADDED_COLUMNS = (
    "ReportChannelId", "DefaultWeek", "Season", "SeasonStart", "State", "ReportVisibility",
)
DEFAULT_WEEK_CHOICES = ("current", "last")


class Database:
    """Async SQLite helper around the WeeklyMetrics fact table."""

    def __init__(
        self,
        path: Path | str,
        legacy_guild_id: str | None = None,
    ) -> None:
        self.path = Path(path)
        self.legacy_guild_id = legacy_guild_id
        self._conn: aiosqlite.Connection | None = None
        # The bot shares one connection; a commit from any coroutine commits all
        # pending statements. Writers hold this lock across execute + commit so
        # a multi-statement change (rename_player) can't be committed half-done.
        self._write_lock = asyncio.Lock()

    async def connect(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = await aiosqlite.connect(self.path)
        self._conn.row_factory = aiosqlite.Row
        await self._conn.execute("PRAGMA journal_mode=WAL;")
        await self._conn.execute("PRAGMA foreign_keys=ON;")
        await self._migrate_add_guild_id()
        await self._migrate_add_channel_id()
        await self._conn.executescript(SCHEMA_SQL)
        await self._migrate_guild_settings_columns()
        await self._migrate_trivia_announce_channel()
        await self._migrate_trial_claim_owner()
        await self._migrate_player_alias_rejected()
        await self._migrate_name_suggestion_confidence()
        await self._conn.commit()
        log.info("Database ready at %s", self.path)

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None
            log.info("Database connection closed")

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("Database is not connected")
        return self._conn

    async def _table_columns(self, table: str) -> set[str]:
        async with self.conn.execute(f"PRAGMA table_info({table})") as cursor:
            rows = await cursor.fetchall()
        return {r["name"] for r in rows}

    async def _migrate_add_guild_id(self) -> None:
        """Rebuild WeeklyMetrics with GuildId if upgrading a pre-partition DB."""
        cols = await self._table_columns("WeeklyMetrics")
        if not cols or "GuildId" in cols:
            return

        guild_id = (self.legacy_guild_id or "").strip() or LEGACY_GUILD_FALLBACK
        if not (self.legacy_guild_id or "").strip():
            log.warning(
                "Migrating WeeklyMetrics without LEGACY_GUILD_ID; "
                "assigning existing rows to GuildId=%r.",
                LEGACY_GUILD_FALLBACK,
            )
        else:
            log.info(
                "Migrating WeeklyMetrics: assigning existing rows to GuildId=%s",
                guild_id,
            )

        await self.conn.execute(
            """
            CREATE TABLE WeeklyMetrics_new (
                GuildId     TEXT    NOT NULL,
                WeekStart   TEXT    NOT NULL,
                PlayerName  TEXT    NOT NULL,
                MetricType  TEXT    NOT NULL,
                Value       REAL    NOT NULL,
                UpdatedAt   TEXT    NOT NULL DEFAULT (datetime('now')),
                PRIMARY KEY (GuildId, WeekStart, PlayerName, MetricType)
            )
            """
        )
        await self.conn.execute(
            """
            INSERT INTO WeeklyMetrics_new
                (GuildId, WeekStart, PlayerName, MetricType, Value, UpdatedAt)
            SELECT ?, WeekStart, PlayerName, MetricType, Value, UpdatedAt
            FROM WeeklyMetrics
            """,
            (guild_id,),
        )
        await self.conn.execute("DROP TABLE WeeklyMetrics")
        await self.conn.execute(
            "ALTER TABLE WeeklyMetrics_new RENAME TO WeeklyMetrics"
        )
        await self.conn.execute("DROP INDEX IF EXISTS idx_weekly_player")
        await self.conn.execute("DROP INDEX IF EXISTS idx_weekly_week")
        await self.conn.commit()
        log.info("WeeklyMetrics GuildId migration complete")

    async def _migrate_add_channel_id(self) -> None:
        """Add ChannelId (default '') for Phase 1 optional channel tagging."""
        cols = await self._table_columns("WeeklyMetrics")
        if not cols:
            return
        if "ChannelId" in cols:
            return
        if "GuildId" not in cols:
            return

        log.info(
            "Migrating WeeklyMetrics: adding ChannelId DEFAULT '' "
            "(unassigned until /admin assign-channel)"
        )
        await self.conn.execute(
            """
            CREATE TABLE WeeklyMetrics_new (
                GuildId     TEXT    NOT NULL,
                ChannelId   TEXT    NOT NULL DEFAULT '',
                WeekStart   TEXT    NOT NULL,
                PlayerName  TEXT    NOT NULL,
                MetricType  TEXT    NOT NULL,
                Value       REAL    NOT NULL,
                UpdatedAt   TEXT    NOT NULL DEFAULT (datetime('now')),
                PRIMARY KEY (GuildId, ChannelId, WeekStart, PlayerName, MetricType)
            )
            """
        )
        await self.conn.execute(
            """
            INSERT INTO WeeklyMetrics_new
                (GuildId, ChannelId, WeekStart, PlayerName, MetricType, Value, UpdatedAt)
            SELECT GuildId, '', WeekStart, PlayerName, MetricType, Value, UpdatedAt
            FROM WeeklyMetrics
            """
        )
        await self.conn.execute("DROP TABLE WeeklyMetrics")
        await self.conn.execute(
            "ALTER TABLE WeeklyMetrics_new RENAME TO WeeklyMetrics"
        )
        await self.conn.execute("DROP INDEX IF EXISTS idx_weekly_player")
        await self.conn.execute("DROP INDEX IF EXISTS idx_weekly_week")
        await self.conn.commit()
        log.info("WeeklyMetrics ChannelId migration complete")

    async def _migrate_guild_settings_columns(self) -> None:
        """Add the /setup columns that came after TriviaChannelId."""
        cols = await self._table_columns("GuildSettings")
        for name in GUILD_SETTINGS_ADDED_COLUMNS:
            if name not in cols:
                await self.conn.execute(f"ALTER TABLE GuildSettings ADD COLUMN {name} TEXT")
                log.info("Migrating GuildSettings: added %s", name)

    async def _migrate_trial_claim_owner(self) -> None:
        """Add TrialClaim.OwnerId (trials became once per owner too)."""
        if "OwnerId" not in await self._table_columns("TrialClaim"):
            await self.conn.execute("ALTER TABLE TrialClaim ADD COLUMN OwnerId TEXT")
            log.info("Migrating TrialClaim: added OwnerId")
        await self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_trial_claim_owner ON TrialClaim (OwnerId)"
        )

    async def _migrate_player_alias_rejected(self) -> None:
        """Add PlayerAlias.RejectedName to the primary key (rejected pairs).

        SQLite can't change a primary key in place, so the table is rebuilt.
        Existing rows keep their meaning with RejectedName ''.
        """
        if "RejectedName" in await self._table_columns("PlayerAlias"):
            return
        await self.conn.execute("ALTER TABLE PlayerAlias RENAME TO PlayerAlias_old")
        await self.conn.executescript(SCHEMA_SQL)
        await self.conn.execute(
            """
            INSERT INTO PlayerAlias
                (GuildId, ChannelId, AliasKey, PlayerName, Source, CreatedAt)
            SELECT GuildId, ChannelId, AliasKey, PlayerName, Source, CreatedAt
            FROM PlayerAlias_old
            """
        )
        await self.conn.execute("DROP TABLE PlayerAlias_old")
        log.info("Migrating PlayerAlias: added RejectedName")

    async def _migrate_name_suggestion_confidence(self) -> None:
        """Add NameSuggestion.Confidence (the bulk clean-up's bands)."""
        if "Confidence" not in await self._table_columns("NameSuggestion"):
            await self.conn.execute(
                "ALTER TABLE NameSuggestion ADD COLUMN Confidence TEXT NOT NULL DEFAULT 'normal'"
            )
            log.info("Migrating NameSuggestion: added Confidence")

    async def _migrate_trivia_announce_channel(self) -> None:
        """Move TriviaSettings.AnnounceChannelId into GuildSettings.TriviaChannelId.

        The first trivia build had a separate invitation channel; /setup's
        trivia channel now does that job.
        """
        if "AnnounceChannelId" not in await self._table_columns("TriviaSettings"):
            return
        cur = await self.conn.execute(
            """
            INSERT INTO GuildSettings (GuildId, TriviaChannelId)
            SELECT GuildId, AnnounceChannelId FROM TriviaSettings
            WHERE COALESCE(AnnounceChannelId, '') != ''
            ON CONFLICT(GuildId) DO NOTHING
            """
        )
        await self.conn.execute("ALTER TABLE TriviaSettings DROP COLUMN AnnounceChannelId")
        log.info(
            "Moved %d trivia announcement channel(s) to GuildSettings.TriviaChannelId",
            cur.rowcount,
        )

    @staticmethod
    def _channel_scope_sql(
        *,
        channel_id: str | None = None,
        channel_ids: Sequence[str] | None = None,
        include_unassigned: bool = False,
    ) -> tuple[str, list[Any]]:
        """
        Build ChannelId filter.

        - channel_ids set: ChannelId IN (...)
        - channel_id set + include_unassigned: ChannelId IN (channel, '')
        - channel_id set: ChannelId = channel
        - neither: no channel filter (guild-wide)
        """
        ids: list[str] | None = None
        if channel_ids is not None:
            ids = [str(c) for c in channel_ids]
        elif channel_id is not None:
            ids = [str(channel_id)]

        if ids is None:
            return "", []

        if include_unassigned and UNASSIGNED_CHANNEL_ID not in ids:
            ids = [*ids, UNASSIGNED_CHANNEL_ID]

        if not ids:
            return " AND 0", []

        if len(ids) == 1:
            return " AND ChannelId = ?", ids
        placeholders = ",".join("?" * len(ids))
        return f" AND ChannelId IN ({placeholders})", ids

    @classmethod
    def _report_scope_sql(
        cls,
        *,
        channel_id: str | None = None,
        channel_ids: Sequence[str] | None = None,
        include_unassigned: bool = False,
        min_week: str | None = None,
    ) -> tuple[str, list[Any]]:
        """Channel filter plus the tier history window; every report query uses it.

        ``min_week`` (ISO Sunday) hides older weeks; None shows all. Rows are
        hidden, never deleted (docs/monetization-plan.md section 3).
        """
        sql, params = cls._channel_scope_sql(
            channel_id=channel_id,
            channel_ids=channel_ids,
            include_unassigned=include_unassigned,
        )
        if min_week is not None:
            sql += " AND WeekStart >= ?"
            params = [*params, min_week]
        return sql, params

    async def upsert_metric(
        self,
        guild_id: str,
        week_start: str,
        player_name: str,
        metric_type: str,
        value: float,
        *,
        channel_id: str,
    ) -> None:
        if metric_type not in METRIC_TYPES:
            raise ValueError(f"Invalid MetricType: {metric_type}")
        player_name = player_name.strip()
        if not player_name:
            raise ValueError("PlayerName cannot be empty")
        if not guild_id:
            raise ValueError("GuildId cannot be empty")
        channel_id = str(channel_id or UNASSIGNED_CHANNEL_ID)

        async with self._write_lock:
            await self.conn.execute(
                """
                INSERT INTO WeeklyMetrics
                    (GuildId, ChannelId, WeekStart, PlayerName, MetricType, Value, UpdatedAt)
                VALUES (?, ?, ?, ?, ?, ?, datetime('now'))
                ON CONFLICT(GuildId, ChannelId, WeekStart, PlayerName, MetricType)
                DO UPDATE SET
                    Value = excluded.Value,
                    UpdatedAt = datetime('now')
                """,
                (
                    guild_id,
                    channel_id,
                    week_start,
                    player_name,
                    metric_type,
                    float(value),
                ),
            )
            await self.conn.commit()

    async def upsert_metrics(
        self,
        guild_id: str,
        rows: Iterable[tuple[str, str, str, float]],
        *,
        channel_id: str,
    ) -> int:
        """Bulk upsert (week, player, metric_type, value) for one guild+channel."""
        if not guild_id:
            raise ValueError("GuildId cannot be empty")
        channel_id = str(channel_id or UNASSIGNED_CHANNEL_ID)
        payload = [
            (guild_id, channel_id, week, player.strip(), metric, float(value))
            for week, player, metric, value in rows
            if player and player.strip() and metric in METRIC_TYPES
        ]
        if not payload:
            return 0

        async with self._write_lock:
            await self.conn.executemany(
                """
                INSERT INTO WeeklyMetrics
                    (GuildId, ChannelId, WeekStart, PlayerName, MetricType, Value, UpdatedAt)
                VALUES (?, ?, ?, ?, ?, ?, datetime('now'))
                ON CONFLICT(GuildId, ChannelId, WeekStart, PlayerName, MetricType)
                DO UPDATE SET
                    Value = excluded.Value,
                    UpdatedAt = datetime('now')
                """,
                payload,
            )
            await self.conn.commit()
            return len(payload)

    async def player_name_counts(self, guild_id: str, channel_id: str) -> dict[str, int]:
        """Stored player names in one guild+channel with their row counts."""
        async with self.conn.execute(
            """
            SELECT PlayerName, count(*) AS n FROM WeeklyMetrics
            WHERE GuildId = ? AND ChannelId = ?
            GROUP BY PlayerName
            """,
            (guild_id, str(channel_id)),
        ) as cursor:
            return {row["PlayerName"]: row["n"] async for row in cursor}

    async def roster_for_prompt(
        self,
        guild_id: str,
        channel_id: str,
        *,
        as_of: date | None = None,
        weeks: int = ROSTER_PROMPT_WEEKS,
        cap: int = ROSTER_PROMPT_CAP,
        card_days: int = ROSTER_CARD_DAYS,
    ) -> list[str]:
        """
        The known players of one guild+channel to put in the OCR prompt,
        sorted alphabetically (so the prompt is stable). Empty on cold start.

        Every name from the latest member-card upload in the last
        ``card_days`` is always in: member cards list the whole alliance.
        HQLevel is only stored from member cards (``general``), so the latest
        week with HQLevel rows is that upload. The rest are names with rows in
        the last ``weeks`` weeks, most recently seen first, up to ``cap``
        names in total (an alliance holds 100, which leaves room for recent
        leavers). Weeks are compared by WeekStart, relative to ``as_of``
        (today, game time, by default).
        """
        as_of = as_of or game_today()
        channel_id = str(channel_id)
        since = (as_of - timedelta(weeks=weeks)).isoformat()
        card_since = (as_of - timedelta(days=card_days)).isoformat()
        names: dict[str, None] = {}
        async with self.conn.execute(
            """
            SELECT DISTINCT PlayerName FROM WeeklyMetrics
            WHERE GuildId = ? AND ChannelId = ? AND MetricType = 'HQLevel'
              AND WeekStart = (
                  SELECT max(WeekStart) FROM WeeklyMetrics
                  WHERE GuildId = ? AND ChannelId = ? AND MetricType = 'HQLevel'
                    AND WeekStart >= ?
              )
            """,
            (guild_id, channel_id, guild_id, channel_id, card_since),
        ) as cursor:
            async for row in cursor:
                names[row["PlayerName"]] = None
        async with self.conn.execute(
            """
            SELECT PlayerName, max(WeekStart) AS LastWeek, count(*) AS n
            FROM WeeklyMetrics
            WHERE GuildId = ? AND ChannelId = ? AND WeekStart >= ?
            GROUP BY PlayerName
            ORDER BY LastWeek DESC, n DESC, PlayerName
            """,
            (guild_id, channel_id, since),
        ) as cursor:
            async for row in cursor:
                if len(names) >= cap:
                    break
                names.setdefault(row["PlayerName"], None)
        return sorted(names, key=lambda n: (n.casefold(), n))

    async def player_name_summary(
        self, guild_id: str, *, channel_id: str | None = None
    ) -> list[dict[str, Any]]:
        """Per channel+player: row count and first/last week (one channel or whole guild)."""
        extra_sql, extra_params = self._channel_scope_sql(channel_id=channel_id)
        async with self.conn.execute(
            f"""
            SELECT ChannelId, PlayerName, count(*) AS Rows,
                   min(WeekStart) AS FirstWeek, max(WeekStart) AS LastWeek
            FROM WeeklyMetrics
            WHERE GuildId = ?{extra_sql}
            GROUP BY ChannelId, PlayerName
            """,
            (guild_id, *extra_params),
        ) as cursor:
            return [dict(r) async for r in cursor]

    async def name_conflicts(
        self,
        guild_id: str,
        names: Sequence[str],
        *,
        channel_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """(channel, week, metric) slots where more than one of ``names`` has a value."""
        if len(names) < 2:
            return []
        extra_sql, extra_params = self._channel_scope_sql(channel_id=channel_id)
        placeholders = ",".join("?" * len(names))
        async with self.conn.execute(
            f"""
            SELECT ChannelId, WeekStart, MetricType,
                   group_concat(PlayerName || '=' || Value, ', ') AS ValuesByName
            FROM WeeklyMetrics
            WHERE GuildId = ? AND PlayerName IN ({placeholders}){extra_sql}
            GROUP BY ChannelId, WeekStart, MetricType
            HAVING count(*) > 1
            ORDER BY WeekStart, ChannelId, MetricType
            """,
            (guild_id, *names, *extra_params),
        ) as cursor:
            return [dict(r) async for r in cursor]

    async def rename_player(
        self,
        guild_id: str,
        from_name: str,
        to_name: str,
        *,
        channel_id: str | None = None,
        on_conflict: str = "stop",
    ) -> dict[str, Any]:
        """
        Move every row for ``from_name`` to ``to_name`` (one channel or whole guild).

        When both names have a value for the same channel/week/metric:
        ``on_conflict="stop"`` changes nothing and returns the conflicts,
        ``"keep_target"`` drops ``from_name``'s value, ``"keep_source"`` replaces
        ``to_name``'s value. Returns {"moved", "replaced", "dropped", "conflicts"}.
        """
        if on_conflict not in {"stop", "keep_target", "keep_source"}:
            raise ValueError(f"Invalid on_conflict: {on_conflict}")
        from_name, to_name = from_name.strip(), to_name.strip()
        if not from_name or not to_name:
            raise ValueError("Player names cannot be empty")
        if from_name == to_name:
            raise ValueError("Old and new names are the same")

        async with self._write_lock:
            conflicts = await self.name_conflicts(
                guild_id, [from_name, to_name], channel_id=channel_id
            )
            result: dict[str, Any] = {
                "moved": 0,
                "replaced": 0,
                "dropped": 0,
                "conflicts": conflicts,
            }
            if conflicts and on_conflict == "stop":
                return result

            extra_sql, extra_params = self._channel_scope_sql(channel_id=channel_id)
            # Rows of ``loser`` that share a channel/week/metric with the other name.
            clash_sql = f"""
                DELETE FROM WeeklyMetrics
                WHERE GuildId = ? AND PlayerName = ?{extra_sql}
                  AND EXISTS (
                    SELECT 1 FROM WeeklyMetrics o
                    WHERE o.GuildId = WeeklyMetrics.GuildId
                      AND o.ChannelId = WeeklyMetrics.ChannelId
                      AND o.WeekStart = WeeklyMetrics.WeekStart
                      AND o.MetricType = WeeklyMetrics.MetricType
                      AND o.PlayerName = ?
                  )
            """
            try:
                if conflicts:
                    loser, winner = (
                        (from_name, to_name)
                        if on_conflict == "keep_target"
                        else (to_name, from_name)
                    )
                    cur = await self.conn.execute(
                        clash_sql, (guild_id, loser, *extra_params, winner)
                    )
                    key = "dropped" if on_conflict == "keep_target" else "replaced"
                    result[key] = cur.rowcount
                cur = await self.conn.execute(
                    f"""
                    UPDATE WeeklyMetrics SET PlayerName = ?, UpdatedAt = datetime('now')
                    WHERE GuildId = ? AND PlayerName = ?{extra_sql}
                    """,
                    (to_name, guild_id, from_name, *extra_params),
                )
                result["moved"] = cur.rowcount
                await self.conn.commit()
            except Exception:
                await self.conn.rollback()
                raise
        log.info(
            "Renamed player %r -> %r guild=%s channel=%s: %s",
            from_name,
            to_name,
            guild_id,
            channel_id or "*",
            {k: v for k, v in result.items() if k != "conflicts"},
        )
        return result

    async def player_aliases(self, guild_id: str, channel_id: str) -> dict[str, str | None]:
        """{alias key: stored name, or None for a negative alias} for one channel
        (rejected pairs are in rejected_aliases)."""
        async with self.conn.execute(
            """
            SELECT AliasKey, PlayerName FROM PlayerAlias
            WHERE GuildId = ? AND ChannelId = ? AND RejectedName = ''
            """,
            (guild_id, str(channel_id)),
        ) as cursor:
            return {row["AliasKey"]: row["PlayerName"] async for row in cursor}

    async def rejected_aliases(self, guild_id: str, channel_id: str) -> dict[str, set[str]]:
        """{alias key: stored names a person said it is not} for one channel."""
        out: dict[str, set[str]] = {}
        async with self.conn.execute(
            """
            SELECT AliasKey, RejectedName FROM PlayerAlias
            WHERE GuildId = ? AND ChannelId = ? AND RejectedName != ''
            """,
            (guild_id, str(channel_id)),
        ) as cursor:
            async for row in cursor:
                out.setdefault(row["AliasKey"], set()).add(row["RejectedName"])
        return out

    async def record_alias(
        self,
        guild_id: str,
        channel_id: str,
        alias_key: str,
        player_name: str | None,
        *,
        source: str,
        rejected: str | None = None,
    ) -> None:
        """Remember that ``alias_key`` means ``player_name`` in one channel
        (None: it is nobody stored). Replaces an earlier answer for the key.

        With ``rejected`` (``player_name`` must be None) it records only that
        the key is not that stored player; other matches for the key stay
        possible. The newest answer about a pair wins: a rejection drops a
        positive alias to that player, and a positive alias drops the
        rejection of its player.
        """
        if source not in ALIAS_SOURCES:
            raise ValueError(f"Invalid alias source: {source}")
        if not alias_key:
            raise ValueError("AliasKey cannot be empty")
        if rejected is not None and (player_name is not None or not rejected):
            raise ValueError("A rejected pair needs a name and no PlayerName")
        channel_id = str(channel_id)
        async with self._write_lock:
            if rejected is not None:
                await self.conn.execute(
                    """
                    DELETE FROM PlayerAlias
                    WHERE GuildId = ? AND ChannelId = ? AND AliasKey = ?
                      AND RejectedName = '' AND PlayerName = ?
                    """,
                    (guild_id, channel_id, alias_key, rejected),
                )
            elif player_name is not None:
                await self.conn.execute(
                    """
                    DELETE FROM PlayerAlias
                    WHERE GuildId = ? AND ChannelId = ? AND AliasKey = ?
                      AND RejectedName = ?
                    """,
                    (guild_id, channel_id, alias_key, player_name),
                )
            await self.conn.execute(
                """
                INSERT INTO PlayerAlias
                    (GuildId, ChannelId, AliasKey, PlayerName, Source, CreatedAt,
                     RejectedName)
                VALUES (?, ?, ?, ?, ?, datetime('now'), ?)
                ON CONFLICT(GuildId, ChannelId, AliasKey, RejectedName) DO UPDATE SET
                    PlayerName = excluded.PlayerName,
                    Source = excluded.Source,
                    CreatedAt = excluded.CreatedAt
                """,
                (guild_id, channel_id, alias_key, player_name, source, rejected or ""),
            )
            await self.conn.commit()

    async def repoint_aliases(
        self,
        guild_id: str,
        channel_id: str | None,
        old_name: str,
        new_name: str,
    ) -> int:
        """Point aliases for ``old_name`` at ``new_name`` after a rename (one
        channel, or every channel when ``channel_id`` is None), so no alias is
        left naming a player without rows. Rejected pairs naming ``old_name``
        follow it too. Returns aliases changed (rejected pairs not counted)."""
        extra_sql, extra_params = self._channel_scope_sql(channel_id=channel_id)
        async with self._write_lock:
            cursor = await self.conn.execute(
                f"""
                UPDATE PlayerAlias SET PlayerName = ?
                WHERE GuildId = ? AND PlayerName = ?{extra_sql}
                """,
                (new_name, guild_id, old_name, *extra_params),
            )
            changed = cursor.rowcount
            # OR REPLACE: the key may already be rejected for new_name.
            await self.conn.execute(
                f"""
                UPDATE OR REPLACE PlayerAlias SET RejectedName = ?
                WHERE GuildId = ? AND RejectedName = ?{extra_sql}
                """,
                (new_name, guild_id, old_name, *extra_params),
            )
            await self.conn.commit()
        return changed

    # --- Name suggestions (NameSuggestion) ------------------------------------

    async def create_name_suggestion(
        self,
        guild_id: str,
        channel_id: str,
        read_name: str,
        suggested_name: str,
        *,
        kind: str,
        score: float | None = None,
        week_start: str | None = None,
        uploader_id: str | int | None = None,
        confidence: str = "normal",
    ) -> tuple[dict[str, Any], bool]:
        """Store a suggestion; (row, created). While the same pair is already
        open in the channel, nothing is added and the open row is returned."""
        if kind not in SUGGESTION_KINDS:
            raise ValueError(f"Invalid suggestion kind: {kind}")
        if confidence not in SUGGESTION_CONFIDENCE:
            raise ValueError(f"Invalid suggestion confidence: {confidence}")
        if not read_name or not suggested_name or read_name == suggested_name:
            raise ValueError("A suggestion needs two different names")
        channel_id = str(channel_id)
        async with self._write_lock:
            cursor = await self.conn.execute(
                """
                INSERT OR IGNORE INTO NameSuggestion
                    (GuildId, ChannelId, ReadName, SuggestedName, Kind, Score,
                     WeekStart, UploaderId, Status, CreatedAt, Confidence)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'open', datetime('now'), ?)
                """,
                (
                    guild_id,
                    channel_id,
                    read_name,
                    suggested_name,
                    kind,
                    score,
                    week_start,
                    None if uploader_id is None else str(uploader_id),
                    confidence,
                ),
            )
            created = cursor.rowcount > 0
            await self.conn.commit()
            async with self.conn.execute(
                """
                SELECT * FROM NameSuggestion
                WHERE GuildId = ? AND ChannelId = ? AND ReadName = ?
                  AND SuggestedName = ? AND Status = 'open'
                """,
                (guild_id, channel_id, read_name, suggested_name),
            ) as cur:
                row = await cur.fetchone()
        return dict(row), created

    async def get_name_suggestion(self, suggestion_id: int) -> dict[str, Any] | None:
        async with self.conn.execute(
            "SELECT * FROM NameSuggestion WHERE SuggestionId = ?", (int(suggestion_id),)
        ) as cursor:
            row = await cursor.fetchone()
        return dict(row) if row else None

    async def open_name_suggestions(
        self,
        guild_id: str,
        channel_id: str,
        *,
        limit: int | None = None,
        offset: int = 0,
        after_id: int | None = None,
        confidence: str | None = None,
    ) -> list[dict[str, Any]]:
        """Open suggestions in one channel, oldest first; with ``after_id``
        only those stored after that one (a review moving on), and with
        ``confidence`` only that band."""
        extra, params = self._suggestion_filter(after_id, confidence)
        async with self.conn.execute(
            f"""
            SELECT * FROM NameSuggestion
            WHERE GuildId = ? AND ChannelId = ? AND Status = 'open'{extra}
            ORDER BY SuggestionId
            LIMIT ? OFFSET ?
            """,
            (guild_id, str(channel_id), *params, -1 if limit is None else limit, offset),
        ) as cursor:
            return [dict(r) for r in await cursor.fetchall()]

    async def count_open_name_suggestions(
        self,
        guild_id: str,
        channel_id: str,
        *,
        after_id: int | None = None,
        confidence: str | None = None,
    ) -> int:
        extra, params = self._suggestion_filter(after_id, confidence)
        async with self.conn.execute(
            f"""
            SELECT count(*) AS n FROM NameSuggestion
            WHERE GuildId = ? AND ChannelId = ? AND Status = 'open'{extra}
            """,
            (guild_id, str(channel_id), *params),
        ) as cursor:
            row = await cursor.fetchone()
        return int(row["n"])

    @staticmethod
    def _suggestion_filter(
        after_id: int | None, confidence: str | None
    ) -> tuple[str, tuple[Any, ...]]:
        extra = ""
        params: list[Any] = []
        if after_id is not None:
            extra += " AND SuggestionId > ?"
            params.append(int(after_id))
        if confidence is not None:
            extra += " AND Confidence = ?"
            params.append(confidence)
        return extra, tuple(params)

    async def answered_name_pairs(self, guild_id: str, channel_id: str) -> set[tuple[str, str]]:
        """(ReadName, SuggestedName) of the channel's accepted and rejected
        suggestions: pairs a person already decided."""
        async with self.conn.execute(
            """
            SELECT ReadName, SuggestedName FROM NameSuggestion
            WHERE GuildId = ? AND ChannelId = ? AND Status IN ('accepted', 'rejected')
            """,
            (guild_id, str(channel_id)),
        ) as cursor:
            return {(r["ReadName"], r["SuggestedName"]) for r in await cursor.fetchall()}

    async def repoint_name_suggestions(
        self,
        guild_id: str,
        channel_id: str,
        old_name: str,
        new_name: str,
        *,
        exclude_id: int | None = None,
    ) -> tuple[int, int]:
        """After ``old_name``'s rows moved to ``new_name`` in one channel,
        point the open suggestions naming ``old_name`` at ``new_name`` rather
        than letting them go stale. With a chain (Tango renamed to Uniform,
        then to Victor), accepting Uniform -> Victor first must leave
        "Uniform may be Tango renamed" asking about Victor, or Tango stays
        split. A suggestion that would pair a name with itself, or repeat a
        pair already open, is closed as stale. ``exclude_id``: the suggestion
        whose answer did the merge (it is closed as accepted instead).
        Returns (repointed, closed)."""
        channel_id = str(channel_id)
        repointed = closed = 0
        async with self._write_lock:
            async with self.conn.execute(
                """
                SELECT SuggestionId, ReadName, SuggestedName FROM NameSuggestion
                WHERE GuildId = ? AND ChannelId = ? AND Status = 'open'
                  AND (ReadName = ? OR SuggestedName = ?) AND SuggestionId != ?
                ORDER BY SuggestionId
                """,
                (guild_id, channel_id, old_name, old_name, -1 if exclude_id is None else int(exclude_id)),
            ) as cursor:
                rows = [dict(r) for r in await cursor.fetchall()]
            try:
                for row in rows:
                    read = new_name if row["ReadName"] == old_name else row["ReadName"]
                    suggested = (
                        new_name if row["SuggestedName"] == old_name else row["SuggestedName"]
                    )
                    duplicate = False
                    if read != suggested:
                        async with self.conn.execute(
                            """
                            SELECT 1 FROM NameSuggestion
                            WHERE GuildId = ? AND ChannelId = ? AND Status = 'open'
                              AND ReadName = ? AND SuggestedName = ?
                            """,
                            (guild_id, channel_id, read, suggested),
                        ) as cursor:
                            duplicate = await cursor.fetchone() is not None
                    if read == suggested or duplicate:
                        await self.conn.execute(
                            """
                            UPDATE NameSuggestion
                            SET Status = 'stale', ResolvedAt = datetime('now')
                            WHERE SuggestionId = ?
                            """,
                            (row["SuggestionId"],),
                        )
                        closed += 1
                    else:
                        await self.conn.execute(
                            "UPDATE NameSuggestion SET ReadName = ?, SuggestedName = ? "
                            "WHERE SuggestionId = ?",
                            (read, suggested, row["SuggestionId"]),
                        )
                        repointed += 1
                await self.conn.commit()
            except Exception:
                await self.conn.rollback()
                raise
        return repointed, closed

    # --- Bulk name clean-up (NameBackfill) --------------------------------------

    async def name_backfill_at(self, guild_id: str, channel_id: str) -> str | None:
        """When the bulk name clean-up completed in a channel (None: never)."""
        async with self.conn.execute(
            "SELECT CompletedAt FROM NameBackfill WHERE GuildId = ? AND ChannelId = ?",
            (guild_id, str(channel_id)),
        ) as cursor:
            row = await cursor.fetchone()
        return row["CompletedAt"] if row else None

    async def set_name_backfill(self, guild_id: str, channel_id: str) -> None:
        """Record that the bulk name clean-up completed in a channel (now)."""
        async with self._write_lock:
            await self.conn.execute(
                """
                INSERT INTO NameBackfill (GuildId, ChannelId, CompletedAt)
                VALUES (?, ?, datetime('now'))
                ON CONFLICT(GuildId, ChannelId) DO UPDATE SET CompletedAt = excluded.CompletedAt
                """,
                (guild_id, str(channel_id)),
            )
            await self.conn.commit()

    async def channel_history(
        self, guild_id: str, channel_id: str
    ) -> dict[str, dict[str, dict[str, float]]]:
        """Every stored value of one guild+channel, {week: {player: {metric:
        value}}}, for the bulk name clean-up (bot/utils/name_scan.py)."""
        out: dict[str, dict[str, dict[str, float]]] = {}
        async with self.conn.execute(
            """
            SELECT WeekStart, PlayerName, MetricType, Value FROM WeeklyMetrics
            WHERE GuildId = ? AND ChannelId = ?
            """,
            (guild_id, str(channel_id)),
        ) as cursor:
            async for row in cursor:
                week = out.setdefault(row["WeekStart"], {})
                week.setdefault(row["PlayerName"], {})[row["MetricType"]] = float(row["Value"])
        return out

    async def set_name_suggestion_message(
        self, suggestion_ids: Iterable[int], message_id: int | str, channel_id: int | str
    ) -> None:
        """Record the message whose buttons answer these suggestions."""
        ids = [int(i) for i in suggestion_ids]
        if not ids:
            return
        async with self._write_lock:
            await self.conn.executemany(
                """
                UPDATE NameSuggestion SET MessageId = ?, MessageChannelId = ?
                WHERE SuggestionId = ?
                """,
                [(str(message_id), str(channel_id), i) for i in ids],
            )
            await self.conn.commit()

    async def resolve_name_suggestion(
        self, suggestion_id: int, status: str, resolved_by: str | int | None = None
    ) -> bool:
        """Close an open suggestion; False if it wasn't open (already answered)."""
        if status not in SUGGESTION_STATUSES or status == "open":
            raise ValueError(f"Invalid resolved status: {status}")
        async with self._write_lock:
            cursor = await self.conn.execute(
                """
                UPDATE NameSuggestion
                SET Status = ?, ResolvedAt = datetime('now'), ResolvedBy = ?
                WHERE SuggestionId = ? AND Status = 'open'
                """,
                (status, None if resolved_by is None else str(resolved_by), int(suggestion_id)),
            )
            await self.conn.commit()
        return cursor.rowcount > 0

    async def mark_name_suggestion_stale(self, suggestion_id: int) -> bool:
        """Close a suggestion that no longer applies (a name has no rows left)."""
        return await self.resolve_name_suggestion(suggestion_id, "stale")

    async def name_record_count(self, guild_id: str, *, channel_id: str | None = None) -> int:
        """Learned aliases plus name suggestions stored for a channel or server
        (what /data delete removes besides metric rows)."""
        where = "WHERE GuildId = ?"
        params: tuple[str, ...] = (guild_id,)
        if channel_id is not None:
            where += " AND ChannelId = ?"
            params = (guild_id, str(channel_id))
        async with self.conn.execute(
            f"""
            SELECT (SELECT count(*) FROM PlayerAlias {where})
                 + (SELECT count(*) FROM NameSuggestion {where}) AS n
            """,
            params + params,
        ) as cursor:
            row = await cursor.fetchone()
        return int(row["n"])

    async def vacuum_into(self, path: Path) -> None:
        """Write a consistent, compacted copy of the database to ``path``."""
        await self.conn.execute("VACUUM INTO ?", (str(path),))

    async def get_latest_values(
        self,
        guild_id: str,
        metric_type: str,
        players: Iterable[str],
        *,
        channel_id: str,
        week_start: str,
        include_week: bool,
    ) -> dict[str, float]:
        """
        Most recent value per player (keyed by lowercased name) for one
        guild+channel, from weeks before ``week_start`` (or on/before it when
        ``include_week``).
        """
        names = sorted({p.strip().lower() for p in players if p and p.strip()})
        if not names:
            return {}
        placeholders = ",".join("?" for _ in names)
        op = "<=" if include_week else "<"
        sql = f"""
            SELECT PlayerName, Value
            FROM WeeklyMetrics
            WHERE GuildId = ? AND ChannelId = ? AND MetricType = ?
              AND WeekStart {op} ? AND lower(PlayerName) IN ({placeholders})
            ORDER BY WeekStart
        """
        params = [guild_id, str(channel_id), metric_type, week_start, *names]
        latest: dict[str, float] = {}
        async with self.conn.execute(sql, params) as cursor:
            async for row in cursor:
                latest[row["PlayerName"].lower()] = float(row["Value"])
        return latest

    async def last_metric_values(
        self,
        guild_id: str,
        channel_id: str,
        metric_type: str,
        *,
        before_week: str,
        since_week: str | None = None,
    ) -> dict[str, float]:
        """
        Every player's most recent ``metric_type`` value in one guild+channel
        from weeks before ``before_week`` (and on/after ``since_week``), keyed
        by the stored spelling. Name matching uses it for value continuity
        and to find roster members missing from a batch.
        """
        since_sql = " AND WeekStart >= ?" if since_week else ""
        params: list[Any] = [guild_id, str(channel_id), metric_type, before_week]
        if since_week:
            params.append(since_week)
        latest: dict[str, float] = {}
        async with self.conn.execute(
            f"""
            SELECT PlayerName, Value FROM WeeklyMetrics
            WHERE GuildId = ? AND ChannelId = ? AND MetricType = ?
              AND WeekStart < ?{since_sql}
            ORDER BY WeekStart
            """,
            params,
        ) as cursor:
            async for row in cursor:
                latest[row["PlayerName"]] = float(row["Value"])
        return latest

    async def rename_candidates(
        self,
        guild_id: str,
        channel_id: str,
        week_start: str,
        *,
        since_week: str,
    ) -> dict[str, dict[str, Any]]:
        """
        Players of one guild+channel with rows from ``since_week`` up to (not
        including) ``week_start`` but none in ``week_start``: the players a
        new name in this week's upload may be a renamed one of (plan Part 4).
        {stored name: {"last_week": their latest week, "values": {metric:
        latest value in that range}}}.
        """
        channel_id = str(channel_id)
        out: dict[str, dict[str, Any]] = {}
        async with self.conn.execute(
            """
            SELECT PlayerName, WeekStart, MetricType, Value FROM WeeklyMetrics
            WHERE GuildId = ? AND ChannelId = ? AND WeekStart >= ? AND WeekStart < ?
              AND PlayerName NOT IN (
                  SELECT PlayerName FROM WeeklyMetrics
                  WHERE GuildId = ? AND ChannelId = ? AND WeekStart = ?
              )
            ORDER BY WeekStart
            """,
            (guild_id, channel_id, since_week, week_start, guild_id, channel_id, week_start),
        ) as cursor:
            async for row in cursor:
                entry = out.setdefault(row["PlayerName"], {"last_week": None, "values": {}})
                entry["last_week"] = row["WeekStart"]
                entry["values"][row["MetricType"]] = float(row["Value"])
        return out

    async def assign_channel(
        self,
        guild_id: str,
        channel_id: str,
        *,
        only_unassigned: bool = True,
    ) -> int:
        """
        Set ChannelId for rows in a guild.

        Phase 1 backfill: only_unassigned=True updates ChannelId='' rows.
        Returns number of rows updated.
        """
        if not guild_id or not channel_id:
            raise ValueError("guild_id and channel_id are required")
        channel_id = str(channel_id)
        async with self._write_lock:
            if only_unassigned:
                cursor = await self.conn.execute(
                    """
                    UPDATE WeeklyMetrics
                    SET ChannelId = ?, UpdatedAt = datetime('now')
                    WHERE GuildId = ? AND ChannelId = ?
                    """,
                    (channel_id, guild_id, UNASSIGNED_CHANNEL_ID),
                )
            else:
                cursor = await self.conn.execute(
                    """
                    UPDATE WeeklyMetrics
                    SET ChannelId = ?, UpdatedAt = datetime('now')
                    WHERE GuildId = ?
                    """,
                    (channel_id, guild_id),
                )
            await self.conn.commit()
            return cursor.rowcount

    async def count_unassigned(self, guild_id: str) -> int:
        async with self.conn.execute(
            """
            SELECT COUNT(*) AS c FROM WeeklyMetrics
            WHERE GuildId = ? AND ChannelId = ?
            """,
            (guild_id, UNASSIGNED_CHANNEL_ID),
        ) as cursor:
            return int((await cursor.fetchone())["c"])

    async def count_all_unassigned(self) -> int:
        async with self.conn.execute(
            """
            SELECT COUNT(*) AS c FROM WeeklyMetrics
            WHERE ChannelId = ?
            """,
            (UNASSIGNED_CHANNEL_ID,),
        ) as cursor:
            return int((await cursor.fetchone())["c"])

    async def get_player_metrics(
        self,
        guild_id: str,
        player_name: str,
        metric_type: str | None = None,
        limit: int | None = None,
        *,
        channel_id: str | None = None,
        channel_ids: Sequence[str] | None = None,
        include_unassigned: bool = False,
        min_week: str | None = None,
    ) -> list[dict[str, Any]]:
        """
        Return a player's rows with Rank and Population within their data channel.

        Rank is 1-based among all players in the same GuildId + ChannelId +
        WeekStart + MetricType (ordered by Value descending). Population is
        that group's size.
        """
        extra_sql, extra_params = self._report_scope_sql(
            channel_id=channel_id,
            channel_ids=channel_ids,
            include_unassigned=include_unassigned,
            min_week=min_week,
        )
        player_clauses = ["PlayerName = ? COLLATE NOCASE"]
        player_params: list[Any] = [player_name]
        if metric_type:
            player_clauses.append("MetricType = ?")
            player_params.append(metric_type)
        player_where = " AND ".join(player_clauses) + extra_sql
        player_params.extend(extra_params)

        sql = f"""
            WITH ranked AS (
                SELECT
                    GuildId,
                    ChannelId,
                    WeekStart,
                    PlayerName,
                    MetricType,
                    Value,
                    UpdatedAt,
                    RANK() OVER (
                        PARTITION BY GuildId, ChannelId, WeekStart, MetricType
                        ORDER BY Value DESC, PlayerName COLLATE NOCASE
                    ) AS Rank,
                    COUNT(*) OVER (
                        PARTITION BY GuildId, ChannelId, WeekStart, MetricType
                    ) AS Population
                FROM WeeklyMetrics
                WHERE GuildId = ?
            )
            SELECT
                GuildId, ChannelId, WeekStart, PlayerName, MetricType, Value,
                UpdatedAt, Rank, Population
            FROM ranked
            WHERE {player_where}
            ORDER BY WeekStart DESC, MetricType
        """
        params: list[Any] = [guild_id, *player_params]
        if limit:
            sql += " LIMIT ?"
            params.append(limit)

        async with self.conn.execute(sql, params) as cursor:
            rows = await cursor.fetchall()
        return [dict(r) for r in rows]

    async def get_week_metrics(
        self,
        guild_id: str,
        week_start: str,
        metric_type: str | None = None,
        *,
        channel_id: str | None = None,
        channel_ids: Sequence[str] | None = None,
        include_unassigned: bool = False,
        min_week: str | None = None,
    ) -> list[dict[str, Any]]:
        extra_sql, extra_params = self._report_scope_sql(
            channel_id=channel_id,
            channel_ids=channel_ids,
            include_unassigned=include_unassigned,
            min_week=min_week,
        )
        if metric_type:
            sql = f"""
                SELECT GuildId, ChannelId, WeekStart, PlayerName, MetricType, Value, UpdatedAt
                FROM WeeklyMetrics
                WHERE GuildId = ? AND WeekStart = ? AND MetricType = ?{extra_sql}
                ORDER BY Value DESC, PlayerName
            """
            params: list[Any] = [guild_id, week_start, metric_type, *extra_params]
        else:
            sql = f"""
                SELECT GuildId, ChannelId, WeekStart, PlayerName, MetricType, Value, UpdatedAt
                FROM WeeklyMetrics
                WHERE GuildId = ? AND WeekStart = ?{extra_sql}
                ORDER BY MetricType, Value DESC, PlayerName
            """
            params = [guild_id, week_start, *extra_params]

        async with self.conn.execute(sql, params) as cursor:
            rows = await cursor.fetchall()
        return [dict(r) for r in rows]

    async def get_trends(
        self,
        guild_id: str,
        metric_type: str,
        weeks: int = 8,
        player_name: str | None = None,
        *,
        channel_id: str | None = None,
        channel_ids: Sequence[str] | None = None,
        include_unassigned: bool = False,
        min_week: str | None = None,
    ) -> list[dict[str, Any]]:
        """Return recent weekly values for a metric, optionally for one player."""
        extra_sql, extra_params = self._report_scope_sql(
            channel_id=channel_id,
            channel_ids=channel_ids,
            include_unassigned=include_unassigned,
            min_week=min_week,
        )
        week_filter_sql = f"""
            SELECT DISTINCT WeekStart
            FROM WeeklyMetrics
            WHERE GuildId = ? AND MetricType = ?{extra_sql}
            ORDER BY WeekStart DESC
            LIMIT ?
        """
        async with self.conn.execute(
            week_filter_sql, (guild_id, metric_type, *extra_params, weeks)
        ) as cursor:
            week_rows = await cursor.fetchall()
        week_list = [r["WeekStart"] for r in week_rows]
        if not week_list:
            return []

        placeholders = ",".join("?" * len(week_list))
        clauses = [
            "GuildId = ?",
            f"WeekStart IN ({placeholders})",
            "MetricType = ?",
        ]
        params: list[Any] = [guild_id, *week_list, metric_type]
        if player_name:
            clauses.append("PlayerName = ? COLLATE NOCASE")
            params.append(player_name)
        # Channel scope binds after all clause params (extra_sql starts with AND).
        params.extend(extra_params)

        sql = f"""
            SELECT GuildId, ChannelId, WeekStart, PlayerName, MetricType, Value
            FROM WeeklyMetrics
            WHERE {' AND '.join(clauses)}{extra_sql}
            ORDER BY WeekStart ASC, PlayerName
        """
        async with self.conn.execute(sql, params) as cursor:
            rows = await cursor.fetchall()
        return [dict(r) for r in rows]

    async def get_growth_rates(
        self,
        guild_id: str,
        metric_type: str,
        weeks: int = 4,
        *,
        channel_id: str | None = None,
        channel_ids: Sequence[str] | None = None,
        include_unassigned: bool = False,
        min_week: str | None = None,
    ) -> list[dict[str, Any]]:
        trends = await self.get_trends(
            guild_id,
            metric_type,
            weeks=weeks,
            channel_id=channel_id,
            channel_ids=channel_ids,
            include_unassigned=include_unassigned,
            min_week=min_week,
        )
        by_key: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for row in trends:
            key = (row["PlayerName"], str(row.get("ChannelId") or ""))
            by_key.setdefault(key, []).append(row)

        results: list[dict[str, Any]] = []
        for (player, ch_id), series in by_key.items():
            if len(series) < 2:
                continue
            first, last = series[0], series[-1]
            delta = last["Value"] - first["Value"]
            growth = (delta / first["Value"] * 100.0) if first["Value"] else None
            results.append(
                {
                    "PlayerName": player,
                    "ChannelId": ch_id,
                    "FirstWeek": first["WeekStart"],
                    "LastWeek": last["WeekStart"],
                    "FirstValue": first["Value"],
                    "LastValue": last["Value"],
                    "Delta": delta,
                    "GrowthPct": growth,
                }
            )

        results.sort(
            key=lambda r: (r["GrowthPct"] is None, -(r["GrowthPct"] or 0), -r["Delta"])
        )
        return results

    async def get_leaderboard(
        self,
        guild_id: str,
        metric_type: str,
        week_start: str | None = None,
        limit: int | None = None,
        *,
        channel_id: str | None = None,
        channel_ids: Sequence[str] | None = None,
        include_unassigned: bool = False,
        min_week: str | None = None,
    ) -> list[dict[str, Any]]:
        extra_sql, extra_params = self._report_scope_sql(
            channel_id=channel_id,
            channel_ids=channel_ids,
            include_unassigned=include_unassigned,
            min_week=min_week,
        )
        if week_start is None:
            async with self.conn.execute(
                f"""
                SELECT WeekStart FROM WeeklyMetrics
                WHERE GuildId = ? AND MetricType = ?{extra_sql}
                ORDER BY WeekStart DESC LIMIT 1
                """,
                (guild_id, metric_type, *extra_params),
            ) as cursor:
                row = await cursor.fetchone()
            if row is None:
                return []
            week_start = row["WeekStart"]

        sql = f"""
            SELECT GuildId, ChannelId, WeekStart, PlayerName, MetricType, Value
            FROM WeeklyMetrics
            WHERE GuildId = ? AND WeekStart = ? AND MetricType = ?{extra_sql}
            ORDER BY Value DESC, PlayerName
        """
        params: list[Any] = [guild_id, week_start, metric_type, *extra_params]
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)

        async with self.conn.execute(sql, params) as cursor:
            rows = await cursor.fetchall()
        return [dict(r) for r in rows]

    async def hidden_weeks(
        self,
        guild_id: str,
        min_week: str,
        *,
        metric_type: str | None = None,
        player_name: str | None = None,
        week_start: str | None = None,
        recent: int | None = None,
        channel_id: str | None = None,
        channel_ids: Sequence[str] | None = None,
        include_unassigned: bool = False,
    ) -> list[str]:
        """Weeks with data older than ``min_week`` that a report would have shown.

        Filters match the report: one ``week_start``, the ``recent`` N weeks
        with data (trend, growth, latest leaderboard), or all (player).
        """
        extra_sql, extra_params = self._channel_scope_sql(
            channel_id=channel_id,
            channel_ids=channel_ids,
            include_unassigned=include_unassigned,
        )
        clauses = ["GuildId = ?"]
        params: list[Any] = [guild_id]
        if metric_type:
            clauses.append("MetricType = ?")
            params.append(metric_type)
        if player_name:
            clauses.append("PlayerName = ? COLLATE NOCASE")
            params.append(player_name)
        if week_start:
            clauses.append("WeekStart = ?")
            params.append(week_start)
        sql = f"""
            SELECT DISTINCT WeekStart FROM WeeklyMetrics
            WHERE {' AND '.join(clauses)}{extra_sql}
            ORDER BY WeekStart DESC
        """
        params.extend(extra_params)
        if recent is not None:
            sql += " LIMIT ?"
            params.append(recent)
        async with self.conn.execute(sql, params) as cursor:
            rows = await cursor.fetchall()
        return [r["WeekStart"] for r in rows if r["WeekStart"] < min_week]

    async def list_weeks(
        self,
        guild_id: str,
        limit: int = 52,
        *,
        channel_id: str | None = None,
        channel_ids: Sequence[str] | None = None,
        include_unassigned: bool = False,
    ) -> list[str]:
        extra_sql, extra_params = self._channel_scope_sql(
            channel_id=channel_id,
            channel_ids=channel_ids,
            include_unassigned=include_unassigned,
        )
        async with self.conn.execute(
            f"""
            SELECT DISTINCT WeekStart FROM WeeklyMetrics
            WHERE GuildId = ?{extra_sql}
            ORDER BY WeekStart DESC LIMIT ?
            """,
            (guild_id, *extra_params, limit),
        ) as cursor:
            rows = await cursor.fetchall()
        return [r["WeekStart"] for r in rows]

    async def list_players(
        self,
        guild_id: str,
        *,
        channel_id: str | None = None,
        channel_ids: Sequence[str] | None = None,
        include_unassigned: bool = False,
        min_week: str | None = None,
    ) -> list[str]:
        extra_sql, extra_params = self._report_scope_sql(
            channel_id=channel_id,
            channel_ids=channel_ids,
            include_unassigned=include_unassigned,
            min_week=min_week,
        )
        async with self.conn.execute(
            f"""
            SELECT DISTINCT PlayerName FROM WeeklyMetrics
            WHERE GuildId = ?{extra_sql}
            ORDER BY PlayerName COLLATE NOCASE
            """,
            (guild_id, *extra_params),
        ) as cursor:
            rows = await cursor.fetchall()
        return [r["PlayerName"] for r in rows]

    async def stats(
        self,
        guild_id: str,
        *,
        channel_id: str | None = None,
        channel_ids: Sequence[str] | None = None,
        include_unassigned: bool = False,
    ) -> dict[str, Any]:
        extra_sql, extra_params = self._channel_scope_sql(
            channel_id=channel_id,
            channel_ids=channel_ids,
            include_unassigned=include_unassigned,
        )
        async with self.conn.execute(
            f"SELECT COUNT(*) AS c FROM WeeklyMetrics WHERE GuildId = ?{extra_sql}",
            (guild_id, *extra_params),
        ) as cursor:
            total = (await cursor.fetchone())["c"]
        async with self.conn.execute(
            f"""
            SELECT COUNT(DISTINCT PlayerName) AS c FROM WeeklyMetrics
            WHERE GuildId = ?{extra_sql}
            """,
            (guild_id, *extra_params),
        ) as cursor:
            players = (await cursor.fetchone())["c"]
        async with self.conn.execute(
            f"""
            SELECT COUNT(DISTINCT WeekStart) AS c FROM WeeklyMetrics
            WHERE GuildId = ?{extra_sql}
            """,
            (guild_id, *extra_params),
        ) as cursor:
            weeks = (await cursor.fetchone())["c"]
        async with self.conn.execute(
            f"""
            SELECT MetricType, COUNT(*) AS c
            FROM WeeklyMetrics
            WHERE GuildId = ?{extra_sql}
            GROUP BY MetricType
            """,
            (guild_id, *extra_params),
        ) as cursor:
            by_metric = {r["MetricType"]: r["c"] for r in await cursor.fetchall()}
        unassigned = await self.count_unassigned(guild_id)
        return {
            "rows": total,
            "players": players,
            "weeks": weeks,
            "by_metric": by_metric,
            "path": str(self.path),
            "guild_id": guild_id,
            "channel_id": channel_id,
            "unassigned_rows": unassigned,
        }

    async def channel_row_counts(self, guild_id: str) -> list[tuple[str, int]]:
        """Return (ChannelId, row_count) for every channel bucket in a guild."""
        async with self.conn.execute(
            """
            SELECT ChannelId, COUNT(*) AS c
            FROM WeeklyMetrics
            WHERE GuildId = ?
            GROUP BY ChannelId
            ORDER BY c DESC, ChannelId
            """,
            (guild_id,),
        ) as cursor:
            rows = await cursor.fetchall()
        return [(str(r["ChannelId"]), int(r["c"])) for r in rows]

    async def deletable_channels(self, guild_id: str) -> list[tuple[str, int]]:
        """(ChannelId, metric_rows) for every channel /data delete can clear.

        Includes channels whose metrics are gone but whose learned name
        fixes, suggestions or clean-up state remain (metric_rows 0), and
        channels deleted in Discord. Unassigned rows aren't a channel and are
        left out. Most metric rows first, then by ChannelId.
        """
        async with self.conn.execute(
            """
            SELECT ChannelId, SUM(n) AS rows FROM (
                SELECT ChannelId, COUNT(*) AS n FROM WeeklyMetrics
                    WHERE GuildId = ? GROUP BY ChannelId
                UNION ALL SELECT ChannelId, 0 FROM PlayerAlias WHERE GuildId = ?
                UNION ALL SELECT ChannelId, 0 FROM NameSuggestion WHERE GuildId = ?
                UNION ALL SELECT ChannelId, 0 FROM NameBackfill WHERE GuildId = ?
            )
            WHERE ChannelId != ?
            GROUP BY ChannelId
            ORDER BY rows DESC, ChannelId
            """,
            (guild_id, guild_id, guild_id, guild_id, UNASSIGNED_CHANNEL_ID),
        ) as cursor:
            rows = await cursor.fetchall()
        return [(str(r["ChannelId"]), int(r["rows"])) for r in rows]

    async def tracked_channels(self, guild_id: str) -> list[str]:
        """Channels holding data in a guild, most recently written first.

        Unassigned rows (ChannelId '') aren't a channel and are left out.
        Ties on UpdatedAt fall back to ChannelId so the order is stable.
        """
        async with self.conn.execute(
            """
            SELECT ChannelId, MAX(UpdatedAt) AS last
            FROM WeeklyMetrics
            WHERE GuildId = ? AND ChannelId != ?
            GROUP BY ChannelId
            ORDER BY last DESC, ChannelId
            """,
            (guild_id, UNASSIGNED_CHANNEL_ID),
        ) as cursor:
            return [str(r["ChannelId"]) async for r in cursor]

    async def add_usage(
        self, guild_id: str, day: str, amounts: dict[str, float]
    ) -> None:
        """Add to a server's usage counters for one game day (game_today)."""
        unknown = set(amounts) - set(USAGE_KINDS)
        if unknown:
            raise ValueError(f"Invalid usage kind(s): {sorted(unknown)}")
        rows = [(guild_id, day, k, float(v)) for k, v in amounts.items() if v]
        if not rows:
            return
        async with self._write_lock:
            await self.conn.executemany(
                """
                INSERT INTO UsageLedger (GuildId, Day, Kind, Amount)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(GuildId, Day, Kind)
                DO UPDATE SET Amount = Amount + excluded.Amount
                """,
                rows,
            )
            await self.conn.commit()

    async def usage_by_guild(self, since_day: str) -> dict[str, dict[str, float]]:
        """Totals per server and measure from ``since_day`` (inclusive)."""
        async with self.conn.execute(
            """
            SELECT GuildId, Kind, SUM(Amount) AS total
            FROM UsageLedger
            WHERE Day >= ?
            GROUP BY GuildId, Kind
            """,
            (since_day,),
        ) as cursor:
            rows = await cursor.fetchall()
        out: dict[str, dict[str, float]] = {}
        for r in rows:
            out.setdefault(str(r["GuildId"]), {})[str(r["Kind"])] = float(r["total"])
        return out

    async def usage_by_day(self, since_day: str, kind: str) -> list[tuple[str, float]]:
        """One measure summed across servers per day, oldest first."""
        async with self.conn.execute(
            """
            SELECT Day, SUM(Amount) AS total
            FROM UsageLedger
            WHERE Day >= ? AND Kind = ?
            GROUP BY Day
            ORDER BY Day
            """,
            (since_day, kind),
        ) as cursor:
            rows = await cursor.fetchall()
        return [(str(r["Day"]), float(r["total"])) for r in rows]

    async def export_metrics(
        self,
        guild_id: str,
        *,
        channel_id: str | None = None,
        from_week: str | None = None,
        to_week: str | None = None,
    ) -> list[dict[str, Any]]:
        """A server's metric rows for /data export, oldest week first.

        ``channel_id`` None means every row in the server, unassigned ones
        included (the same rows /data delete removes). Weeks are inclusive.
        """
        clauses = ["GuildId = ?"]
        params: list[Any] = [guild_id]
        if channel_id is not None:
            clauses.append("ChannelId = ?")
            params.append(channel_id)
        if from_week is not None:
            clauses.append("WeekStart >= ?")
            params.append(from_week)
        if to_week is not None:
            clauses.append("WeekStart <= ?")
            params.append(to_week)
        async with self.conn.execute(
            f"""
            SELECT PlayerName, MetricType, Value, WeekStart, ChannelId, UpdatedAt
            FROM WeeklyMetrics
            WHERE {' AND '.join(clauses)}
            ORDER BY WeekStart, ChannelId, PlayerName COLLATE NOCASE, MetricType
            """,
            params,
        ) as cursor:
            return [dict(r) for r in await cursor.fetchall()]

    async def delete_guild_data(
        self, guild_id: str, *, channel_id: str | None = None
    ) -> int:
        """Delete a server's metrics (one channel, or all of them); return rows removed.

        Usage counters are kept: they hold only counts per day, no player data.
        The same channel(s)' learned name aliases, name suggestions and bulk
        name clean-up state go too. Deleting the whole
        server also drops its FreeOcrLink rows and detailed player stats.
        """
        if not guild_id:
            raise ValueError("GuildId cannot be empty")
        where = "WHERE GuildId = ?"
        params: tuple[str, ...] = (guild_id,)
        if channel_id is not None:
            where += " AND ChannelId = ?"
            params = (guild_id, channel_id)
        async with self._write_lock:
            cursor = await self.conn.execute(f"DELETE FROM WeeklyMetrics {where}", params)
            await self.conn.execute(f"DELETE FROM PlayerAlias {where}", params)
            await self.conn.execute(f"DELETE FROM NameSuggestion {where}", params)
            await self.conn.execute(f"DELETE FROM NameBackfill {where}", params)
            if channel_id is None:
                for table in (
                    "FreeOcrLink", "AllianceCapture", "PlayerDetail", "DetailedAlias"
                ):
                    await self.conn.execute(
                        f"DELETE FROM {table} WHERE GuildId = ?", (guild_id,)
                    )
            await self.conn.commit()
        return cursor.rowcount

    async def save_detailed(
        self,
        guild_id: str,
        week_start: str,
        summary: AllianceSummary,
        players: Iterable[PlayerDetails],
    ) -> int:
        """Store one alliance's capture for a week; returns players saved.

        Importing the same week again updates it: figures the new summary
        couldn't read keep their stored value, and players only in the
        earlier import stay.
        """
        if not guild_id or not summary.tag:
            raise ValueError("GuildId and AllianceTag cannot be empty")
        payload = [
            (guild_id, week_start, summary.tag, p.player, p.power, p.kills,
             p.structure, p.tech, p.troop, p.hero, p.mod_vehicle)
            for p in players
        ]
        async with self._write_lock:
            await self.conn.execute(
                """
                INSERT INTO AllianceCapture
                    (GuildId, WeekStart, AllianceTag, AllianceName, Leader, Power, Members)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(GuildId, WeekStart, AllianceTag) DO UPDATE SET
                    AllianceName = COALESCE(NULLIF(excluded.AllianceName, ''), AllianceName),
                    Leader = COALESCE(NULLIF(excluded.Leader, ''), Leader),
                    Power = COALESCE(excluded.Power, Power),
                    Members = COALESCE(excluded.Members, Members),
                    UpdatedAt = datetime('now')
                """,
                (guild_id, week_start, summary.tag, summary.name, summary.leader,
                 summary.power, summary.members),
            )
            await self.conn.executemany(
                """
                INSERT OR REPLACE INTO PlayerDetail
                    (GuildId, WeekStart, AllianceTag, PlayerName, Power, Kills,
                     Structure, Tech, Troop, Hero, ModVehicle)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                payload,
            )
            await self.conn.commit()
        return len(payload)

    async def detailed_alliances(self, guild_id: str) -> list[dict[str, Any]]:
        """Every captured alliance and week, oldest week first."""
        async with self.conn.execute(
            """
            SELECT WeekStart AS week, AllianceTag AS tag, AllianceName AS name,
                   Leader AS leader, Power AS power, Members AS members
            FROM AllianceCapture WHERE GuildId = ? ORDER BY WeekStart, AllianceTag
            """,
            (guild_id,),
        ) as cursor:
            return [dict(r) for r in await cursor.fetchall()]

    async def detailed_players(
        self, guild_id: str, *, since: str = "", until: str = "9999"
    ) -> list[dict[str, Any]]:
        """Captured players of the weeks from ``since`` to ``until``, oldest first."""
        async with self.conn.execute(
            """
            SELECT WeekStart AS week, AllianceTag AS tag, PlayerName AS player,
                   Power AS power, Kills AS kills, Structure AS structure, Tech AS tech,
                   Troop AS troop, Hero AS hero, ModVehicle AS mod_vehicle
            FROM PlayerDetail
            WHERE GuildId = ? AND WeekStart BETWEEN ? AND ?
            ORDER BY WeekStart, AllianceTag, Power DESC
            """,
            (guild_id, since, until),
        ) as cursor:
            return [dict(r) for r in await cursor.fetchall()]

    async def detailed_name_weeks(self, guild_id: str, tag: str, player: str) -> set[str]:
        """Weeks one alliance has a captured player of exactly this name."""
        async with self.conn.execute(
            """
            SELECT WeekStart FROM PlayerDetail
            WHERE GuildId = ? AND AllianceTag = ? AND PlayerName = ?
            """,
            (guild_id, tag, player),
        ) as cursor:
            return {row["WeekStart"] async for row in cursor}

    async def detailed_aliases(self, guild_id: str, tag: str) -> dict[str, str]:
        """{name as read: corrected name} for one alliance."""
        async with self.conn.execute(
            """
            SELECT ReadName, PlayerName FROM DetailedAlias
            WHERE GuildId = ? AND AllianceTag = ?
            """,
            (guild_id, tag),
        ) as cursor:
            return {row["ReadName"]: row["PlayerName"] async for row in cursor}

    async def rename_detailed(
        self, guild_id: str, tag: str, old_name: str, new_name: str
    ) -> int:
        """
        Correct a player's name in every captured week of one alliance, and
        remember it for later imports. Returns the weeks changed.

        Raises ValueError, changing nothing, if ``old_name`` isn't stored or
        both names are in the same week (two members, or one read twice).
        """
        old_name, new_name = old_name.strip(), new_name.strip()
        if not old_name or not new_name:
            raise ValueError("Player names cannot be empty")
        if old_name == new_name:
            raise ValueError("Old and new names are the same")
        async with self._write_lock:
            old_weeks = await self.detailed_name_weeks(guild_id, tag, old_name)
            if not old_weeks:
                raise ValueError(f"No player '{old_name}' in {tag}")
            both = old_weeks & await self.detailed_name_weeks(guild_id, tag, new_name)
            if both:
                raise ValueError(f"Both names are in week(s) {', '.join(sorted(both))}")
            try:
                await self.conn.execute(
                    """
                    UPDATE PlayerDetail SET PlayerName = ?, UpdatedAt = datetime('now')
                    WHERE GuildId = ? AND AllianceTag = ? AND PlayerName = ?
                    """,
                    (new_name, guild_id, tag, old_name),
                )
                # new_name is right as it is (this may undo an earlier rename),
                # and earlier corrections to old_name now mean new_name.
                await self.conn.execute(
                    """
                    DELETE FROM DetailedAlias
                    WHERE GuildId = ? AND AllianceTag = ? AND ReadName = ?
                    """,
                    (guild_id, tag, new_name),
                )
                await self.conn.execute(
                    """
                    UPDATE DetailedAlias SET PlayerName = ?
                    WHERE GuildId = ? AND AllianceTag = ? AND PlayerName = ?
                    """,
                    (new_name, guild_id, tag, old_name),
                )
                await self.conn.execute(
                    """
                    INSERT OR REPLACE INTO DetailedAlias
                        (GuildId, AllianceTag, ReadName, PlayerName)
                    VALUES (?, ?, ?, ?)
                    """,
                    (guild_id, tag, old_name, new_name),
                )
                await self.conn.commit()
            except Exception:
                await self.conn.rollback()
                raise
        return len(old_weeks)

    async def guilds_with_data(self) -> set[str]:
        async with self.conn.execute(
            """
            SELECT GuildId FROM WeeklyMetrics UNION SELECT GuildId FROM TriviaScore
            UNION SELECT GuildId FROM TriviaSettings UNION SELECT GuildId FROM GuildSettings
            UNION SELECT GuildId FROM PlayerAlias UNION SELECT GuildId FROM NameSuggestion
            UNION SELECT GuildId FROM NameBackfill
            UNION SELECT GuildId FROM AllianceCapture
            UNION SELECT GuildId FROM KnownGuild
            """
        ) as cursor:
            return {str(r["GuildId"]) for r in await cursor.fetchall()}

    async def known_guilds(self) -> dict[str, str]:
        """{server ID: last seen name} for servers the bot is recorded as in."""
        async with self.conn.execute(
            "SELECT GuildId, Name FROM KnownGuild WHERE RemovedAt IS NULL ORDER BY JoinedAt, GuildId"
        ) as cursor:
            return {r["GuildId"]: r["Name"] for r in await cursor.fetchall()}

    async def known_guild_name(self, guild_id: str) -> str | None:
        async with self.conn.execute(
            "SELECT Name FROM KnownGuild WHERE GuildId = ?", (guild_id,)
        ) as cursor:
            row = await cursor.fetchone()
        return (row["Name"] or None) if row else None

    async def record_guild_join(self, guild_id: str, name: str, at: str) -> str:
        """Record that the bot is in a server: 'new', 'returned' (it had been
        removed) or 'known'. An empty name (server unavailable) keeps the old one."""
        async with self._write_lock:
            async with self.conn.execute(
                "SELECT RemovedAt FROM KnownGuild WHERE GuildId = ?", (guild_id,)
            ) as cursor:
                row = await cursor.fetchone()
            await self.conn.execute(
                """
                INSERT INTO KnownGuild (GuildId, Name, JoinedAt) VALUES (:guild, :name, :at)
                ON CONFLICT(GuildId) DO UPDATE SET
                    Name = CASE WHEN :name = '' THEN Name ELSE :name END,
                    JoinedAt = CASE WHEN RemovedAt IS NULL THEN JoinedAt ELSE :at END,
                    RemovedAt = NULL
                """,
                {"guild": guild_id, "name": name, "at": at},
            )
            await self.conn.commit()
        if row is None:
            return "new"
        return "known" if row["RemovedAt"] is None else "returned"

    async def record_guild_leave(self, guild_id: str, at: str) -> bool:
        """Record that the bot was removed; False if it wasn't recorded as in."""
        async with self._write_lock:
            cursor = await self.conn.execute(
                "UPDATE KnownGuild SET RemovedAt = ? WHERE GuildId = ? AND RemovedAt IS NULL",
                (at, guild_id),
            )
            await self.conn.commit()
        return cursor.rowcount > 0

    async def schedule_purge(self, guild_id: str, removed_at: str) -> bool:
        """Record that the bot was removed; False if already recorded.

        An existing record is kept, so a restart can't push the date back.
        """
        async with self._write_lock:
            cursor = await self.conn.execute(
                """
                INSERT INTO PendingPurge (GuildId, RemovedAt)
                VALUES (?, ?)
                ON CONFLICT(GuildId) DO NOTHING
                """,
                (guild_id, removed_at),
            )
            await self.conn.commit()
        return cursor.rowcount > 0

    async def cancel_purge(self, guild_id: str) -> bool:
        """Forget a removal (the bot is back); True if one was recorded."""
        async with self._write_lock:
            cursor = await self.conn.execute(
                "DELETE FROM PendingPurge WHERE GuildId = ?", (guild_id,)
            )
            await self.conn.commit()
        return cursor.rowcount > 0

    async def pending_purges(self) -> list[dict[str, str]]:
        """Servers that removed the bot, earliest removal first."""
        async with self.conn.execute(
            "SELECT GuildId, RemovedAt FROM PendingPurge ORDER BY RemovedAt"
        ) as cursor:
            return [dict(r) for r in await cursor.fetchall()]

    async def subscription_status(self, guild_id: str, now: str) -> tuple[bool, str | None]:
        """(has an active subscription, when the last one ended).

        Any entitlement counts: paid, gifted or trial. The end of an inactive
        one is the earlier of EndsAt and RevokedAt (never later than ``now``).
        """
        async with self.conn.execute(
            """
            SELECT
              MAX(RevokedAt IS NULL AND StartsAt <= :now
                  AND (EndsAt IS NULL OR EndsAt > :now)) AS active,
              MAX(MIN(COALESCE(EndsAt, :now), COALESCE(RevokedAt, :now), :now))
                  AS ended
            FROM GuildEntitlement
            WHERE GuildId = :guild AND StartsAt <= :now
            """,
            {"guild": guild_id, "now": now},
        ) as cursor:
            row = await cursor.fetchone()
        if row is None or row["active"] is None:
            return False, None
        return bool(row["active"]), row["ended"]

    async def purge_guild(self, guild_id: str) -> int:
        """Delete a server's metrics, name aliases, suggestions and trivia data; clear its schedule.

        Entitlements, their audit trail and TrialClaim are kept: they say
        what the server was entitled to, and stop a re-added server from
        starting a second free trial. Returns metric rows removed.
        """
        async with self._write_lock:
            cursor = await self.conn.execute(
                "DELETE FROM WeeklyMetrics WHERE GuildId = ?", (guild_id,)
            )
            for table in (
                "TriviaScore",
                "TriviaSettings",
                "GuildSettings",
                "FreeOcrLink",
                "PlayerAlias",
                "NameSuggestion",
                "NameBackfill",
                "AllianceCapture",
                "PlayerDetail",
                "DetailedAlias",
                "StateDate",
                "KnownGuild",
            ):
                await self.conn.execute(
                    f"DELETE FROM {table} WHERE GuildId = ?", (guild_id,)
                )
            await self.conn.execute(
                "DELETE FROM PendingPurge WHERE GuildId = ?", (guild_id,)
            )
            await self.conn.commit()
        return cursor.rowcount

    async def usage_total(self, guild_id: str, since_day: str, kind: str) -> float:
        """One server's total for one usage measure from ``since_day`` (inclusive)."""
        async with self.conn.execute(
            "SELECT COALESCE(SUM(Amount), 0) AS total FROM UsageLedger "
            "WHERE GuildId = ? AND Day >= ? AND Kind = ?",
            (guild_id, since_day, kind),
        ) as cursor:
            row = await cursor.fetchone()
        return float(row["total"])

    # --- Abuse control: people using OCR in Free servers ---------------------

    async def free_ocr_links(
        self, since: str, *, user_ids: Sequence[str] | None = None
    ) -> list[dict[str, Any]]:
        """FreeOcrLink rows used since ``since``, optionally for some users only."""
        sql = "SELECT * FROM FreeOcrLink WHERE LastAt >= ?"
        params: list[Any] = [since]
        if user_ids is not None:
            if not user_ids:
                return []
            sql += f" AND UserId IN ({', '.join('?' for _ in user_ids)})"
            params.extend(user_ids)
        async with self.conn.execute(sql + " ORDER BY FirstAt, GuildId", params) as cursor:
            return [dict(r) for r in await cursor.fetchall()]

    async def record_free_ocr_links(
        self, guild_id: str, links: Sequence[tuple[str, str]], now: str, *, expire_before: str
    ) -> None:
        """Note that these (user ID, role) pairs used OCR in a Free server at ``now``.

        Rows last used before ``expire_before`` are deleted first, so an
        expired link starts over rather than keeping its old FirstAt.
        """
        async with self._write_lock:
            await self.conn.execute(
                "DELETE FROM FreeOcrLink WHERE LastAt < ?", (expire_before,)
            )
            await self.conn.executemany(
                """
                INSERT INTO FreeOcrLink (UserId, GuildId, Role, FirstAt, LastAt)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(UserId, GuildId, Role) DO UPDATE SET LastAt = excluded.LastAt
                """,
                [(user_id, guild_id, role, now, now) for user_id, role in links],
            )
            await self.conn.commit()

    # --- Entitlements (subscriptions, gifts, trials) ------------------------

    _ACTIVE_SQL = (
        "RevokedAt IS NULL AND StartsAt <= :now AND (EndsAt IS NULL OR EndsAt > :now)"
    )

    async def active_entitlements(self, guild_id: str, now: str) -> list[dict[str, Any]]:
        async with self.conn.execute(
            f"SELECT * FROM GuildEntitlement WHERE GuildId = :guild AND {self._ACTIVE_SQL} "
            "ORDER BY Id",
            {"guild": guild_id, "now": now},
        ) as cursor:
            return [dict(r) for r in await cursor.fetchall()]

    async def entitlements_for(self, guild_id: str) -> list[dict[str, Any]]:
        """Every entitlement a server has had, newest first."""
        async with self.conn.execute(
            "SELECT * FROM GuildEntitlement WHERE GuildId = ? ORDER BY Id DESC",
            (guild_id,),
        ) as cursor:
            return [dict(r) for r in await cursor.fetchall()]

    async def all_active_entitlements(self, now: str) -> list[dict[str, Any]]:
        """Active entitlements across all servers, soonest-ending first."""
        async with self.conn.execute(
            f"SELECT * FROM GuildEntitlement WHERE {self._ACTIVE_SQL} "
            "ORDER BY EndsAt IS NULL, EndsAt, GuildId",
            {"now": now},
        ) as cursor:
            return [dict(r) for r in await cursor.fetchall()]

    async def get_entitlement(self, entitlement_id: int) -> dict[str, Any] | None:
        async with self.conn.execute(
            "SELECT * FROM GuildEntitlement WHERE Id = ?", (entitlement_id,)
        ) as cursor:
            row = await cursor.fetchone()
        return dict(row) if row else None

    async def add_entitlement(
        self,
        guild_id: str,
        tier: str,
        source: str,
        *,
        starts_at: str,
        ends_at: str | None,
        granted_by: str | None,
        reason: str | None,
        external_id: str | None = None,
    ) -> int:
        """Insert an entitlement and its audit entry; return its Id."""
        async with self._write_lock:
            cursor = await self.conn.execute(
                """
                INSERT INTO GuildEntitlement
                    (GuildId, Tier, Source, ExternalId, StartsAt, EndsAt, GrantedBy, Reason)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (guild_id, tier, source, external_id, starts_at, ends_at, granted_by, reason),
            )
            new_id = int(cursor.lastrowid)
            await self._audit(
                granted_by, "grant", guild_id,
                f"#{new_id} {tier} {source} until {ends_at or 'no end'}: {reason or ''}".strip(),
            )
            await self.conn.commit()
        return new_id

    async def revoke_entitlement(
        self, entitlement_id: int, *, at: str, actor_id: str | None, reason: str | None
    ) -> bool:
        """Mark an entitlement revoked (never deleted); False if already revoked."""
        async with self._write_lock:
            cursor = await self.conn.execute(
                "UPDATE GuildEntitlement SET RevokedAt = ? WHERE Id = ? AND RevokedAt IS NULL",
                (at, entitlement_id),
            )
            if cursor.rowcount == 0:
                return False
            guild_id = await self._entitlement_guild(entitlement_id)
            await self._audit(actor_id, "revoke", guild_id, f"#{entitlement_id}: {reason or ''}".strip())
            await self.conn.commit()
        return True

    async def set_entitlement_end(
        self, entitlement_id: int, ends_at: str | None, *, actor_id: str | None
    ) -> bool:
        """Change when an entitlement ends (None: no end); False if not found."""
        async with self._write_lock:
            cursor = await self.conn.execute(
                "UPDATE GuildEntitlement SET EndsAt = ? WHERE Id = ?",
                (ends_at, entitlement_id),
            )
            if cursor.rowcount == 0:
                return False
            guild_id = await self._entitlement_guild(entitlement_id)
            await self._audit(
                actor_id, "extend", guild_id, f"#{entitlement_id} until {ends_at or 'no end'}"
            )
            await self.conn.commit()
        return True

    async def entitlement_audit(self, guild_id: str, limit: int = 10) -> list[dict[str, Any]]:
        async with self.conn.execute(
            "SELECT * FROM EntitlementAudit WHERE GuildId = ? ORDER BY Id DESC LIMIT ?",
            (guild_id, limit),
        ) as cursor:
            return [dict(r) for r in await cursor.fetchall()]

    async def _entitlement_guild(self, entitlement_id: int) -> str:
        async with self.conn.execute(
            "SELECT GuildId FROM GuildEntitlement WHERE Id = ?", (entitlement_id,)
        ) as cursor:
            row = await cursor.fetchone()
        return str(row["GuildId"]) if row else ""

    async def _audit(self, actor_id: str | None, action: str, guild_id: str, detail: str) -> None:
        # Caller holds the write lock and commits.
        await self.conn.execute(
            "INSERT INTO EntitlementAudit (ActorId, Action, GuildId, Detail) VALUES (?, ?, ?, ?)",
            (actor_id, action, guild_id, detail),
        )

    # --- Discord subscriptions (bot/utils/billing.py) -----------------------

    async def sync_discord_entitlement(
        self,
        external_id: str,
        guild_id: str,
        tier: str,
        *,
        starts_at: str,
        ends_at: str | None,
        reason: str,
    ) -> tuple[str, int]:
        """Record a Discord entitlement as a Source='discord' row.

        Returns (outcome, entitlement Id): 'added', 'updated' (tier or dates
        changed) or 'unchanged'. A row that was revoked (refunded, or by an
        operator) stays revoked.
        """
        async with self._write_lock:
            async with self.conn.execute(
                "SELECT * FROM GuildEntitlement WHERE Source = 'discord' AND ExternalId = ?",
                (external_id,),
            ) as cursor:
                row = await cursor.fetchone()
            if row is None:
                cursor = await self.conn.execute(
                    """
                    INSERT INTO GuildEntitlement
                        (GuildId, Tier, Source, ExternalId, StartsAt, EndsAt, Reason)
                    VALUES (?, ?, 'discord', ?, ?, ?, ?)
                    """,
                    (guild_id, tier, external_id, starts_at, ends_at, reason),
                )
                new_id = int(cursor.lastrowid)
                await self._audit(
                    None, "discord_add", guild_id,
                    f"#{new_id} {tier} Discord entitlement {external_id} "
                    f"until {ends_at or 'no end'}",
                )
                await self.conn.commit()
                return "added", new_id
            if (row["Tier"], row["StartsAt"], row["EndsAt"]) == (tier, starts_at, ends_at):
                return "unchanged", int(row["Id"])
            await self.conn.execute(
                "UPDATE GuildEntitlement SET Tier = ?, StartsAt = ?, EndsAt = ?, Reason = ? "
                "WHERE Id = ?",
                (tier, starts_at, ends_at, reason, row["Id"]),
            )
            await self._audit(
                None, "discord_update", row["GuildId"],
                f"#{row['Id']} {tier} until {ends_at or 'no end'} (was {row['Tier']} "
                f"until {row['EndsAt'] or 'no end'})",
            )
            await self.conn.commit()
        return "updated", int(row["Id"])

    async def revoke_discord_entitlement(
        self, external_id: str, *, at: str, reason: str
    ) -> dict[str, Any] | None:
        """Revoke the row for a Discord entitlement that was deleted (refunded,
        or a test entitlement removed). Returns the row, or None if there is
        no such row or it was already revoked."""
        async with self._write_lock:
            async with self.conn.execute(
                "SELECT * FROM GuildEntitlement WHERE Source = 'discord' AND ExternalId = ? "
                "AND RevokedAt IS NULL",
                (external_id,),
            ) as cursor:
                row = await cursor.fetchone()
            if row is None:
                return None
            await self.conn.execute(
                "UPDATE GuildEntitlement SET RevokedAt = ? WHERE Id = ?", (at, row["Id"])
            )
            await self._audit(None, "discord_revoke", row["GuildId"], f"#{row['Id']}: {reason}")
            await self.conn.commit()
        return dict(row)

    async def discord_entitlement(self, external_id: str) -> dict[str, Any] | None:
        """The Source='discord' row for a Discord entitlement ID, revoked or not."""
        async with self.conn.execute(
            "SELECT * FROM GuildEntitlement WHERE Source = 'discord' AND ExternalId = ?",
            (external_id,),
        ) as cursor:
            row = await cursor.fetchone()
        return dict(row) if row else None

    async def unrevoked_discord_entitlements(self) -> list[dict[str, Any]]:
        """Source='discord' rows not revoked, ended or not (for reconciling)."""
        async with self.conn.execute(
            "SELECT * FROM GuildEntitlement WHERE Source = 'discord' AND RevokedAt IS NULL "
            "ORDER BY Id"
        ) as cursor:
            return [dict(r) for r in await cursor.fetchall()]

    # --- Free trials (/premium, /ops trial-reset) ---------------------------

    async def trial_claimed_at(self, guild_id: str) -> str | None:
        """When this server started its free trial; None if it hasn't."""
        async with self.conn.execute(
            "SELECT ClaimedAt FROM TrialClaim WHERE GuildId = ?", (guild_id,)
        ) as cursor:
            row = await cursor.fetchone()
        return row["ClaimedAt"] if row else None

    async def start_trial(
        self,
        guild_id: str,
        user_id: str | None,
        *,
        tier: str,
        days: int,
        now: datetime,
        owner_id: str | None = None,
    ) -> tuple[str, dict[str, Any]]:
        """Start a server's one free trial: a Source='trial' entitlement.

        ``user_id`` is who started it (None: the bot, on joining the server).
        With ``owner_id``, the trial is also once per server owner: refused
        if any server this person owned when its trial started has had one.

        Returns (outcome, details). Outcome is 'ok' (details: entitlement_id,
        ends_at), 'claimed' (the server already had its trial; details:
        claimed_at), 'owner_claimed' (the owner already had a trial on
        another server; details: guild_id, claimed_at) or 'covered' (an
        active entitlement already gives ``tier``; details: the entitlement
        row, and the trial stays unused).

        Race-safe like redeem_gift_code: the write lock serializes starts in
        this process, and TrialClaim's key stops a second claim from another
        connection.
        """
        now_s = now.strftime(_TS)
        async with self._write_lock:
            async with self.conn.execute(
                "SELECT ClaimedAt FROM TrialClaim WHERE GuildId = ?", (guild_id,)
            ) as cursor:
                claim = await cursor.fetchone()
            if claim is not None:
                return "claimed", {"claimed_at": claim["ClaimedAt"]}
            if owner_id is not None:
                async with self.conn.execute(
                    "SELECT GuildId, ClaimedAt FROM TrialClaim WHERE OwnerId = ? "
                    "ORDER BY ClaimedAt LIMIT 1",
                    (owner_id,),
                ) as cursor:
                    earlier = await cursor.fetchone()
                if earlier is not None:
                    return "owner_claimed", {
                        "guild_id": earlier["GuildId"], "claimed_at": earlier["ClaimedAt"]
                    }
            async with self.conn.execute(
                f"SELECT * FROM GuildEntitlement WHERE GuildId = :guild AND Tier = :tier "
                f"AND {self._ACTIVE_SQL} ORDER BY EndsAt IS NULL DESC, EndsAt DESC LIMIT 1",
                {"guild": guild_id, "tier": tier, "now": now_s},
            ) as cursor:
                covering = await cursor.fetchone()
            if covering is not None:
                return "covered", {"entitlement": dict(covering)}
            ends_at = (now + timedelta(days=days)).strftime(_TS)
            try:
                await self.conn.execute(
                    "INSERT INTO TrialClaim (GuildId, ClaimedAt, OwnerId) VALUES (?, ?, ?)",
                    (guild_id, now_s, owner_id),
                )
                cursor = await self.conn.execute(
                    """
                    INSERT INTO GuildEntitlement
                        (GuildId, Tier, Source, StartsAt, EndsAt, GrantedBy, Reason)
                    VALUES (?, ?, 'trial', ?, ?, ?, ?)
                    """,
                    (guild_id, tier, now_s, ends_at, user_id,
                     f"{days}-day free trial" + ("" if user_id else " (on joining)")),
                )
                entitlement_id = int(cursor.lastrowid)
                await self._audit(
                    user_id, "trial", guild_id,
                    f"#{entitlement_id} {tier} trial until {ends_at}",
                )
                await self.conn.commit()
            except aiosqlite.IntegrityError:
                await self.conn.rollback()
                return "claimed", {"claimed_at": await self.trial_claimed_at(guild_id)}
            except BaseException:
                await self.conn.rollback()
                raise
        return "ok", {"entitlement_id": entitlement_id, "ends_at": ends_at}

    async def reset_trial(
        self, guild_id: str, *, actor_id: str | None, reason: str | None
    ) -> str | None:
        """Let a server start a free trial again; return when its last one
        started, or None if it never had one (nothing changes then).

        Any trial still running is left alone (revoke it separately).
        """
        async with self._write_lock:
            async with self.conn.execute(
                "SELECT ClaimedAt FROM TrialClaim WHERE GuildId = ?", (guild_id,)
            ) as cursor:
                row = await cursor.fetchone()
            if row is None:
                return None
            await self.conn.execute("DELETE FROM TrialClaim WHERE GuildId = ?", (guild_id,))
            await self._audit(
                actor_id, "trial_reset", guild_id,
                f"trial started {row['ClaimedAt']}: {reason or ''}".strip(),
            )
            await self.conn.commit()
        return row["ClaimedAt"]

    # --- Gift codes (/ops code, /redeem) ------------------------------------

    async def create_gift_code(
        self,
        code_hash: str,
        hint: str,
        tier: str,
        *,
        duration_days: int | None,
        max_uses: int,
        expires_at: str | None,
        created_by: str | None,
        note: str | None,
    ) -> int:
        """Store a new code (its hash only) and audit it; return its Id."""
        async with self._write_lock:
            cursor = await self.conn.execute(
                """
                INSERT INTO GiftCode
                    (CodeHash, Hint, Tier, DurationDays, MaxUses, ExpiresAt, CreatedBy, Note)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (code_hash, hint, tier, duration_days, max_uses, expires_at, created_by, note),
            )
            code_id = int(cursor.lastrowid)
            lasts = f"{duration_days}d" if duration_days is not None else "permanent"
            await self._audit(
                created_by, "code_create", "",
                f"code #{code_id} (…{hint}) {tier} {lasts}, {max_uses} use(s), "
                f"redeemable until {expires_at or 'no end'}: {note or ''}".strip(),
            )
            await self.conn.commit()
        return code_id

    async def get_gift_code(self, code_id: int) -> dict[str, Any] | None:
        async with self.conn.execute("SELECT * FROM GiftCode WHERE Id = ?", (code_id,)) as cursor:
            row = await cursor.fetchone()
        return dict(row) if row else None

    async def gift_codes(self, now: str, *, include_inactive: bool = False) -> list[dict[str, Any]]:
        """Codes, newest first; by default only ones that can still be redeemed."""
        where = (
            "" if include_inactive else
            "WHERE RevokedAt IS NULL AND Uses < MaxUses AND (ExpiresAt IS NULL OR ExpiresAt > :now)"
        )
        async with self.conn.execute(
            f"SELECT * FROM GiftCode {where} ORDER BY Id DESC", {"now": now}
        ) as cursor:
            return [dict(r) for r in await cursor.fetchall()]

    async def gift_code_redemptions(self, code_id: int) -> list[dict[str, Any]]:
        async with self.conn.execute(
            "SELECT * FROM GiftCodeRedemption WHERE CodeId = ? ORDER BY RedeemedAt",
            (code_id,),
        ) as cursor:
            return [dict(r) for r in await cursor.fetchall()]

    async def revoke_gift_code(
        self,
        code_id: int,
        *,
        at: str,
        actor_id: str | None,
        reason: str | None,
        revoke_redeemed: bool = False,
    ) -> tuple[bool, list[tuple[int, str]]] | None:
        """Stop a code being redeemed; None if there's no such code.

        Returns (code newly revoked, [(entitlement id, guild id) revoked]).
        With ``revoke_redeemed``, the plans servers already got from the code
        are revoked too (never deleted), each with its own audit entry.
        """
        async with self._write_lock:
            async with self.conn.execute(
                "SELECT CodeHash, Hint FROM GiftCode WHERE Id = ?", (code_id,)
            ) as cursor:
                code = await cursor.fetchone()
            if code is None:
                return None
            cursor = await self.conn.execute(
                "UPDATE GiftCode SET RevokedAt = ? WHERE Id = ? AND RevokedAt IS NULL",
                (at, code_id),
            )
            newly = cursor.rowcount > 0
            if newly:
                await self._audit(
                    actor_id, "code_revoke", "",
                    f"code #{code_id} (…{code['Hint']}): {reason or ''}".strip(),
                )
            revoked: list[tuple[int, str]] = []
            if revoke_redeemed:
                async with self.conn.execute(
                    "SELECT Id, GuildId FROM GuildEntitlement "
                    "WHERE Source = 'code' AND ExternalId = ? AND RevokedAt IS NULL",
                    (code["CodeHash"],),
                ) as cursor:
                    revoked = [(int(r["Id"]), str(r["GuildId"])) for r in await cursor.fetchall()]
                for ent_id, guild_id in revoked:
                    await self.conn.execute(
                        "UPDATE GuildEntitlement SET RevokedAt = ? WHERE Id = ?", (at, ent_id)
                    )
                    await self._audit(
                        actor_id, "revoke", guild_id,
                        f"#{ent_id} with code #{code_id}: {reason or ''}".strip(),
                    )
            await self.conn.commit()
        return newly, revoked

    async def redeem_gift_code(
        self, code_hash: str, guild_id: str, user_id: str, *, now: datetime
    ) -> tuple[str, dict[str, Any]]:
        """Claim a code for a server, creating a Source='code' entitlement.

        Returns (outcome, details). Outcome is 'ok' (details: entitlement_id,
        tier, ends_at, code_id) or one of 'invalid', 'revoked', 'expired',
        'already' (this server already redeemed it) and 'used_up'.

        Race-safe: the write lock serializes redemptions in this process, and
        the conditional use-count update plus the (CodeId, GuildId) key keep
        the limits even if another connection writes at the same time.
        """
        now_s = now.strftime(_TS)
        async with self._write_lock:
            async with self.conn.execute(
                "SELECT * FROM GiftCode WHERE CodeHash = ?", (code_hash,)
            ) as cursor:
                code = await cursor.fetchone()
            if code is None:
                return "invalid", {}
            details: dict[str, Any] = {"code_id": int(code["Id"]), "tier": code["Tier"]}
            if code["RevokedAt"]:
                return "revoked", details
            if code["ExpiresAt"] and code["ExpiresAt"] <= now_s:
                return "expired", details
            async with self.conn.execute(
                "SELECT 1 FROM GiftCodeRedemption WHERE CodeId = ? AND GuildId = ?",
                (code["Id"], guild_id),
            ) as cursor:
                if await cursor.fetchone():
                    return "already", details
            if code["Uses"] >= code["MaxUses"]:
                return "used_up", details
            ends_at = (
                None if code["DurationDays"] is None
                else (now + timedelta(days=int(code["DurationDays"]))).strftime(_TS)
            )
            try:
                cursor = await self.conn.execute(
                    """
                    UPDATE GiftCode SET Uses = Uses + 1
                    WHERE Id = ? AND RevokedAt IS NULL AND Uses < MaxUses
                      AND (ExpiresAt IS NULL OR ExpiresAt > ?)
                    """,
                    (code["Id"], now_s),
                )
                if cursor.rowcount == 0:
                    await self.conn.rollback()
                    return "used_up", details
                cursor = await self.conn.execute(
                    """
                    INSERT INTO GuildEntitlement
                        (GuildId, Tier, Source, ExternalId, StartsAt, EndsAt, GrantedBy, Reason)
                    VALUES (?, ?, 'code', ?, ?, ?, ?, ?)
                    """,
                    (guild_id, code["Tier"], code_hash, now_s, ends_at, user_id,
                     f"code #{code['Id']}"),
                )
                entitlement_id = int(cursor.lastrowid)
                await self.conn.execute(
                    """
                    INSERT INTO GiftCodeRedemption (CodeId, GuildId, UserId, EntitlementId, RedeemedAt)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (code["Id"], guild_id, user_id, entitlement_id, now_s),
                )
                await self._audit(
                    user_id, "redeem", guild_id,
                    f"#{entitlement_id} {code['Tier']} until {ends_at or 'no end'} "
                    f"from code #{code['Id']} (…{code['Hint']})",
                )
                await self.conn.commit()
            except aiosqlite.IntegrityError:
                await self.conn.rollback()
                return "already", details
            except BaseException:
                await self.conn.rollback()
                raise
        details.update(entitlement_id=entitlement_id, ends_at=ends_at)
        return "ok", details

    async def reminder_sent(self, entitlement_id: int, stage: str, ends_at: str) -> bool:
        async with self.conn.execute(
            "SELECT 1 FROM EntitlementReminder WHERE EntitlementId = ? AND Stage = ? AND EndsAt = ?",
            (entitlement_id, stage, ends_at),
        ) as cursor:
            return await cursor.fetchone() is not None

    async def mark_reminder_sent(
        self, entitlement_id: int, stage: str, ends_at: str, *, sent_at: str
    ) -> None:
        async with self._write_lock:
            await self.conn.execute(
                "INSERT OR IGNORE INTO EntitlementReminder (EntitlementId, Stage, EndsAt, SentAt) "
                "VALUES (?, ?, ?, ?)",
                (entitlement_id, stage, ends_at, sent_at),
            )
            await self.conn.commit()

    # --- Server settings (/setup) -------------------------------------------

    async def guild_settings(self, guild_id: str) -> dict[str, Any]:
        """This server's /setup options, None where unset:
        {"trivia_channel_id", "report_channel_id", "default_week", "season", "season_start",
        "state", "report_visibility"}, plus "notices_off": True once an admin
        has cleared the report channel (see clear_report_channel)."""
        async with self.conn.execute(
            """
            SELECT TriviaChannelId, ReportChannelId, DefaultWeek, Season, SeasonStart, State,
                   ReportVisibility
            FROM GuildSettings WHERE GuildId = ?
            """,
            (guild_id,),
        ) as cursor:
            row = await cursor.fetchone()
        return {
            "trivia_channel_id": (row["TriviaChannelId"] or None) if row else None,
            "report_channel_id": (row["ReportChannelId"] or None) if row else None,
            "default_week": (row["DefaultWeek"] or None) if row else None,
            "season": (row["Season"] or None) if row else None,
            "season_start": (row["SeasonStart"] or None) if row else None,
            "state": (row["State"] or None) if row else None,
            "report_visibility": (row["ReportVisibility"] or None) if row else None,
            "notices_off": bool(row) and row["ReportChannelId"] == "",
        }

    async def report_channel_id(self, guild_id: str) -> str | None:
        """The channel the bot posts this server's notices in; None if unset.

        To post there, use bot.utils.report_channel.send_to_report_channel,
        which also checks the channel still exists and the bot can post.
        """
        async with self.conn.execute(
            "SELECT ReportChannelId FROM GuildSettings WHERE GuildId = ?", (guild_id,)
        ) as cursor:
            row = await cursor.fetchone()
        return (row["ReportChannelId"] or None) if row else None

    async def _set_guild_setting(self, guild_id: str, column: str, value: str | None) -> None:
        # column comes from the setters below, never from user input.
        assert column in ("TriviaChannelId", *GUILD_SETTINGS_ADDED_COLUMNS), column
        async with self._write_lock:
            await self.conn.execute(
                f"""
                INSERT INTO GuildSettings (GuildId, {column}, UpdatedAt)
                VALUES (?, ?, datetime('now'))
                ON CONFLICT(GuildId) DO UPDATE SET
                    {column} = excluded.{column},
                    UpdatedAt = datetime('now')
                """,
                (guild_id, value),
            )
            await self.conn.commit()

    async def set_trivia_channel(self, guild_id: str, channel_id: str | None) -> None:
        await self._set_guild_setting(guild_id, "TriviaChannelId", channel_id)

    async def set_report_channel(self, guild_id: str, channel_id: str | None) -> None:
        await self._set_guild_setting(guild_id, "ReportChannelId", channel_id)

    async def clear_report_channel(self, guild_id: str) -> None:
        """Remove the report channel and opt out of the bot's own posts.
        Stored as '', which reads as unset but differs from never set (NULL),
        where important notices fall back to the welcome channel."""
        await self._set_guild_setting(guild_id, "ReportChannelId", "")

    async def set_default_week(self, guild_id: str, default_week: str | None) -> None:
        """'current', 'last', or None for the bot's default."""
        if default_week is not None and default_week not in DEFAULT_WEEK_CHOICES:
            raise ValueError(f"default_week must be one of {DEFAULT_WEEK_CHOICES} or None")
        await self._set_guild_setting(guild_id, "DefaultWeek", default_week)

    async def set_season(self, guild_id: str, season: str | None) -> None:
        """A playbook key (bot.roadmap.playbook.seasons), or None."""
        await self._set_guild_setting(guild_id, "Season", season)

    async def set_season_start(self, guild_id: str, day: str | None) -> None:
        """YYYY-MM-DD, or None."""
        await self._set_guild_setting(guild_id, "SeasonStart", day)

    async def set_state(self, guild_id: str, state: str | None) -> None:
        """The server's game state number, or None."""
        await self._set_guild_setting(guild_id, "State", state)

    async def set_report_visibility(self, guild_id: str, visibility: str | None) -> None:
        """'public', or None for private (the default)."""
        if visibility not in (None, "public"):
            raise ValueError("visibility must be 'public' or None")
        await self._set_guild_setting(guild_id, "ReportVisibility", visibility)

    async def state_dates(self) -> list[dict[str, Any]]:
        """Every StateDate row, for bot.roadmap.states.Reference."""
        async with self.conn.execute(
            "SELECT State, Kind, GuildId, Day FROM StateDate ORDER BY Kind, State, GuildId"
        ) as cursor:
            return [dict(row) for row in await cursor.fetchall()]

    async def set_state_date(self, state: int, kind: str, guild_id: str, day: str | None) -> bool:
        """Save (or with ``day=None`` remove) one date. False if there was none to remove."""
        async with self._write_lock:
            if day is None:
                cursor = await self.conn.execute(
                    "DELETE FROM StateDate WHERE State = ? AND Kind = ? AND GuildId = ?",
                    (state, kind, guild_id),
                )
            else:
                cursor = await self.conn.execute(
                    """
                    INSERT INTO StateDate (State, Kind, GuildId, Day) VALUES (?, ?, ?, ?)
                    ON CONFLICT(State, Kind, GuildId) DO UPDATE SET
                        Day = excluded.Day, UpdatedAt = datetime('now')
                    """,
                    (state, kind, guild_id, day),
                )
            await self.conn.commit()
        return cursor.rowcount > 0

    # --- Trivia --------------------------------------------------------------

    async def trivia_settings(self, guild_id: str) -> dict[str, Any]:
        """{"allow_global": bool} (default if unset)."""
        async with self.conn.execute(
            "SELECT AllowGlobal FROM TriviaSettings WHERE GuildId = ?", (guild_id,)
        ) as cursor:
            row = await cursor.fetchone()
        return {"allow_global": bool(row["AllowGlobal"]) if row else True}

    async def set_trivia_settings(self, guild_id: str, *, allow_global: bool) -> None:
        async with self._write_lock:
            await self.conn.execute(
                """
                INSERT INTO TriviaSettings (GuildId, AllowGlobal) VALUES (?, ?)
                ON CONFLICT(GuildId) DO UPDATE SET AllowGlobal = excluded.AllowGlobal
                """,
                (guild_id, int(allow_global)),
            )
            await self.conn.commit()

    async def trivia_announce_channels(self) -> list[tuple[str, str]]:
        """(guild_id, trivia channel) of servers that get cross-server match invitations."""
        async with self.conn.execute(
            """
            SELECT g.GuildId, g.TriviaChannelId FROM GuildSettings g
            LEFT JOIN TriviaSettings t ON t.GuildId = g.GuildId
            WHERE COALESCE(g.TriviaChannelId, '') != '' AND COALESCE(t.AllowGlobal, 1) = 1
            """
        ) as cursor:
            return [(str(r["GuildId"]), str(r["TriviaChannelId"])) async for r in cursor]

    async def record_trivia_match(self, mode: str, players: Sequence[dict[str, Any]]) -> None:
        """Add one finished match to each player's totals.

        Each entry: guild_id, user_id, name, guild_name, points, correct,
        answered, won (bool).
        """
        if mode not in {"server", "global"}:
            raise ValueError(f"Invalid trivia mode: {mode}")
        payload = [
            (
                str(p["guild_id"]), str(p["user_id"]), mode, p["name"], p["guild_name"],
                int(p["points"]), int(p["correct"]), int(p["answered"]), int(bool(p["won"])),
            )
            for p in players
        ]
        if not payload:
            return
        async with self._write_lock:
            await self.conn.executemany(
                """
                INSERT INTO TriviaScore
                    (GuildId, UserId, Mode, DisplayName, GuildName,
                     Points, Correct, Answered, Games, Wins, UpdatedAt)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, datetime('now'))
                ON CONFLICT(GuildId, UserId, Mode) DO UPDATE SET
                    DisplayName = excluded.DisplayName,
                    GuildName = excluded.GuildName,
                    Points = Points + excluded.Points,
                    Correct = Correct + excluded.Correct,
                    Answered = Answered + excluded.Answered,
                    Games = Games + 1,
                    Wins = Wins + excluded.Wins,
                    UpdatedAt = datetime('now')
                """,
                payload,
            )
            await self.conn.commit()

    async def trivia_leaderboard(
        self, *, guild_id: str | None, limit: int = 10
    ) -> list[dict[str, Any]]:
        """Top players: one server's (all modes), or cross-server (``guild_id=None``).

        The cross-server board ranks points from cross-server matches, one row
        per player per server, and leaves out servers that turned cross-server
        play off.
        """
        if guild_id is not None:
            sql = """
                SELECT s.UserId,
                       (SELECT x.DisplayName FROM TriviaScore x
                        WHERE x.GuildId = s.GuildId AND x.UserId = s.UserId
                        ORDER BY x.UpdatedAt DESC LIMIT 1) AS DisplayName,
                       '' AS GuildName,
                       sum(Points) AS Points, sum(Correct) AS Correct,
                       sum(Answered) AS Answered, sum(Games) AS Games, sum(Wins) AS Wins
                FROM TriviaScore s WHERE s.GuildId = ?
                GROUP BY s.GuildId, s.UserId
                ORDER BY Points DESC, Correct DESC LIMIT ?
            """
            params: tuple[Any, ...] = (guild_id, limit)
        else:
            sql = """
                SELECT s.UserId, s.DisplayName, s.GuildName, s.Points, s.Correct,
                       s.Answered, s.Games, s.Wins
                FROM TriviaScore s
                LEFT JOIN TriviaSettings t ON t.GuildId = s.GuildId
                WHERE s.Mode = 'global' AND COALESCE(t.AllowGlobal, 1) = 1
                ORDER BY s.Points DESC, s.Correct DESC LIMIT ?
            """
            params = (limit,)
        async with self.conn.execute(sql, params) as cursor:
            return [dict(r) for r in await cursor.fetchall()]

    async def delete_trivia_scores(self, guild_id: str) -> int:
        """Delete a server's trivia scores (settings are kept); return rows removed."""
        async with self._write_lock:
            cursor = await self.conn.execute(
                "DELETE FROM TriviaScore WHERE GuildId = ?", (guild_id,)
            )
            await self.conn.commit()
        return cursor.rowcount
