"""
database.py
------------
Async local-storage data-access layer for AMRK Bot.

This module used to talk to a shared PostgreSQL database (for the AMRK
Dashboard). Since the bot now runs standalone, it stores everything in
a single local SQLite file instead - no external database service, no
DATABASE_URL, nothing to host or pay for. The file is created
automatically on first run at the path given by config.SQLITE_DB_PATH
(default: "amrkbot.db" next to the bot).

Every public function below has the exact same name and signature it
had in the Postgres version, so amrkbot.py, antispam.py, autorole.py,
and welcomecard.py did not need any changes.
"""

import json
import uuid
from typing import Any, Optional

import aiosqlite

from config import SQLITE_DB_PATH, DEFAULT_WELCOME_MESSAGE, DEFAULT_LEAVE_MESSAGE, logger

_db: Optional[aiosqlite.Connection] = None

# Columns that are conceptually boolean but stored as INTEGER 0/1 in
# SQLite (which has no native boolean type). Listed here so get_*
# functions can convert them back to real bool before handing rows
# back to the rest of the bot.
_BOOL_COLUMNS = {
    "enabled", "useEmbed", "dmOnJoin", "autoDelete", "pingUser",
    "pingEveryone", "embedTimestamp", "ignoreAdmins",
}

_JSON_COLUMNS = {"embedFields"}

# ---------------------------------------------------------------------------
# Schema - same shape as the old Postgres/Prisma schema, translated to
# SQLite types (TEXT/INTEGER instead of TIMESTAMPTZ/BOOLEAN/JSONB).
# ---------------------------------------------------------------------------
_CREATE_TABLES_SQL = """
CREATE TABLE IF NOT EXISTS guilds (
    id            TEXT PRIMARY KEY,
    name          TEXT NOT NULL DEFAULT 'Unknown Server',
    icon          TEXT,
    ownerId       TEXT,
    memberCount   INTEGER NOT NULL DEFAULT 0,
    botJoinedAt   TEXT NOT NULL DEFAULT (datetime('now')),
    createdAt     TEXT NOT NULL DEFAULT (datetime('now')),
    updatedAt     TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS welcome_settings (
    guildId           TEXT PRIMARY KEY REFERENCES guilds(id) ON DELETE CASCADE,
    enabled             INTEGER NOT NULL DEFAULT 0,
    channelId         TEXT,
    useEmbed          INTEGER NOT NULL DEFAULT 0,
    message             TEXT NOT NULL DEFAULT '',
    joinDelaySeconds  INTEGER NOT NULL DEFAULT 0,
    dmOnJoin          INTEGER NOT NULL DEFAULT 0,
    autoDelete        INTEGER NOT NULL DEFAULT 0,
    autoDeleteSeconds INTEGER NOT NULL DEFAULT 0,
    pingUser          INTEGER NOT NULL DEFAULT 1,
    pingRoleId        TEXT,
    pingEveryone      INTEGER NOT NULL DEFAULT 0,
    embedColor        TEXT NOT NULL DEFAULT '#2ECC71',
    embedTitle        TEXT,
    embedAuthorName   TEXT,
    embedAuthorIcon   TEXT,
    embedFooterText   TEXT,
    embedFooterIcon   TEXT,
    embedThumbnail    TEXT,
    embedImage        TEXT,
    embedTimestamp    INTEGER NOT NULL DEFAULT 0,
    embedFields       TEXT,
    messagesSent      INTEGER NOT NULL DEFAULT 0,
    createdAt         TEXT NOT NULL DEFAULT (datetime('now')),
    updatedAt         TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS leave_settings (
    guildId           TEXT PRIMARY KEY REFERENCES guilds(id) ON DELETE CASCADE,
    enabled             INTEGER NOT NULL DEFAULT 0,
    channelId         TEXT,
    useEmbed          INTEGER NOT NULL DEFAULT 0,
    message             TEXT NOT NULL DEFAULT '',
    autoDelete        INTEGER NOT NULL DEFAULT 0,
    autoDeleteSeconds INTEGER NOT NULL DEFAULT 0,
    pingEveryone      INTEGER NOT NULL DEFAULT 0,
    embedColor        TEXT NOT NULL DEFAULT '#E74C3C',
    embedTitle        TEXT,
    embedAuthorName   TEXT,
    embedAuthorIcon   TEXT,
    embedFooterText   TEXT,
    embedFooterIcon   TEXT,
    embedThumbnail    TEXT,
    embedImage        TEXT,
    embedTimestamp    INTEGER NOT NULL DEFAULT 0,
    embedFields       TEXT,
    messagesSent      INTEGER NOT NULL DEFAULT 0,
    createdAt         TEXT NOT NULL DEFAULT (datetime('now')),
    updatedAt         TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS activity_logs (
    id          TEXT PRIMARY KEY,
    guildId   TEXT NOT NULL REFERENCES guilds(id) ON DELETE CASCADE,
    userId    TEXT,
    action      TEXT NOT NULL,
    field       TEXT,
    oldValue  TEXT,
    newValue  TEXT,
    createdAt TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS autorole_settings (
    guildId   TEXT PRIMARY KEY REFERENCES guilds(id) ON DELETE CASCADE,
    enabled     INTEGER NOT NULL DEFAULT 0,
    createdAt TEXT NOT NULL DEFAULT (datetime('now')),
    updatedAt TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS auto_roles (
    id          TEXT PRIMARY KEY,
    guildId   TEXT NOT NULL REFERENCES guilds(id) ON DELETE CASCADE,
    roleId    TEXT NOT NULL,
    appliesTo TEXT NOT NULL DEFAULT 'human',
    createdAt TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (guildId, roleId, appliesTo)
);

CREATE TABLE IF NOT EXISTS welcome_card_settings (
    guildId        TEXT PRIMARY KEY REFERENCES guilds(id) ON DELETE CASCADE,
    enabled          INTEGER NOT NULL DEFAULT 0,
    backgroundUrl  TEXT,
    textColor      TEXT NOT NULL DEFAULT '#FFFFFF',
    fontSize       INTEGER NOT NULL DEFAULT 36,
    avatarPosition TEXT NOT NULL DEFAULT 'center',
    textPosition   TEXT NOT NULL DEFAULT 'bottom',
    avatarX        INTEGER,
    avatarY        INTEGER,
    textX          INTEGER,
    textY          INTEGER,
    createdAt      TEXT NOT NULL DEFAULT (datetime('now')),
    updatedAt      TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS antispam_settings (
    guildId           TEXT PRIMARY KEY REFERENCES guilds(id) ON DELETE CASCADE,
    enabled             INTEGER NOT NULL DEFAULT 0,
    repeatLimit       INTEGER NOT NULL DEFAULT 2,
    timeWindowSeconds INTEGER NOT NULL DEFAULT 120,
    timeoutSeconds    INTEGER NOT NULL DEFAULT 600,
    modLogChannelId   TEXT,
    ignoreAdmins      INTEGER NOT NULL DEFAULT 1,
    timeoutsIssued    INTEGER NOT NULL DEFAULT 0,
    createdAt         TEXT NOT NULL DEFAULT (datetime('now')),
    updatedAt         TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS antispam_ignored_channels (
    id          TEXT PRIMARY KEY,
    guildId   TEXT NOT NULL REFERENCES guilds(id) ON DELETE CASCADE,
    channelId TEXT NOT NULL,
    createdAt TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (guildId, channelId)
);

CREATE TABLE IF NOT EXISTS antispam_ignored_roles (
    id          TEXT PRIMARY KEY,
    guildId   TEXT NOT NULL REFERENCES guilds(id) ON DELETE CASCADE,
    roleId    TEXT NOT NULL,
    createdAt TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (guildId, roleId)
);

CREATE TABLE IF NOT EXISTS antispam_ignored_users (
    id          TEXT PRIMARY KEY,
    guildId   TEXT NOT NULL REFERENCES guilds(id) ON DELETE CASCADE,
    userId    TEXT NOT NULL,
    createdAt TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (guildId, userId)
);
"""


def _row_to_dict(row: Optional[aiosqlite.Row]) -> Optional[dict[str, Any]]:
    """Convert a Row to a plain dict, casting known bool/json columns back."""
    if row is None:
        return None
    result = dict(row)
    for col in _BOOL_COLUMNS:
        if col in result and result[col] is not None:
            result[col] = bool(result[col])
    for col in _JSON_COLUMNS:
        if col in result and result[col]:
            try:
                result[col] = json.loads(result[col])
            except (TypeError, ValueError):
                result[col] = None
    return result


async def init_db() -> None:
    """
    Open the SQLite connection and ensure required tables exist.
    Must be called once at startup before any other function here.
    """
    global _db
    _db = await aiosqlite.connect(SQLITE_DB_PATH)
    _db.row_factory = aiosqlite.Row
    await _db.execute("PRAGMA foreign_keys = ON;")
    await _db.execute("PRAGMA journal_mode = WAL;")
    await _db.executescript(_CREATE_TABLES_SQL)
    await _db.commit()
    logger.info("Connected to local SQLite database at '%s' and verified schema.", SQLITE_DB_PATH)


async def close_db() -> None:
    """Cleanly close the database connection on shutdown."""
    if _db is not None:
        await _db.close()
        logger.info("Database connection closed.")


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex}"


# ---------------------------------------------------------------------------
# Guild bookkeeping
# ---------------------------------------------------------------------------
async def ensure_guild(
    guild_id: int,
    name: Optional[str] = None,
    icon: Optional[str] = None,
    owner_id: Optional[int] = None,
    member_count: Optional[int] = None,
) -> None:
    guild_id_str = str(guild_id)
    await _db.execute(
        """
        INSERT INTO guilds (id, name, icon, ownerId, memberCount)
        VALUES (?, COALESCE(?, 'Unknown Server'), ?, ?, COALESCE(?, 0))
        ON CONFLICT(id) DO UPDATE SET
            name = COALESCE(excluded.name, guilds.name),
            icon = COALESCE(excluded.icon, guilds.icon),
            ownerId = COALESCE(excluded.ownerId, guilds.ownerId),
            memberCount = COALESCE(excluded.memberCount, guilds.memberCount),
            updatedAt = datetime('now');
        """,
        (guild_id_str, name, icon, str(owner_id) if owner_id else None, member_count),
    )
    await _db.execute(
        """
        INSERT INTO welcome_settings (guildId, message)
        VALUES (?, ?)
        ON CONFLICT(guildId) DO NOTHING;
        """,
        (guild_id_str, DEFAULT_WELCOME_MESSAGE),
    )
    await _db.execute(
        """
        INSERT INTO leave_settings (guildId, message)
        VALUES (?, ?)
        ON CONFLICT(guildId) DO NOTHING;
        """,
        (guild_id_str, DEFAULT_LEAVE_MESSAGE),
    )
    await _db.commit()


# ---------------------------------------------------------------------------
# Welcome settings
# ---------------------------------------------------------------------------
async def get_welcome_settings(guild_id: int) -> dict[str, Any]:
    await ensure_guild(guild_id)
    async with _db.execute(
        "SELECT * FROM welcome_settings WHERE guildId = ?;", (str(guild_id),)
    ) as cur:
        row = await cur.fetchone()
    return _row_to_dict(row)


async def set_welcome_channel(guild_id: int, channel_id: int) -> None:
    await ensure_guild(guild_id)
    await _db.execute(
        "UPDATE welcome_settings SET channelId = ?, updatedAt = datetime('now') WHERE guildId = ?;",
        (str(channel_id), str(guild_id)),
    )
    await _db.commit()


async def set_welcome_message(guild_id: int, message: str) -> None:
    await ensure_guild(guild_id)
    await _db.execute(
        "UPDATE welcome_settings SET message = ?, updatedAt = datetime('now') WHERE guildId = ?;",
        (message, str(guild_id)),
    )
    await _db.commit()


async def set_welcome_embed(guild_id: int, enabled: bool) -> None:
    await ensure_guild(guild_id)
    await _db.execute(
        "UPDATE welcome_settings SET useEmbed = ?, updatedAt = datetime('now') WHERE guildId = ?;",
        (int(enabled), str(guild_id)),
    )
    await _db.commit()


async def toggle_welcome(guild_id: int) -> bool:
    settings = await get_welcome_settings(guild_id)
    new_value = not settings["enabled"]
    await _db.execute(
        "UPDATE welcome_settings SET enabled = ?, updatedAt = datetime('now') WHERE guildId = ?;",
        (int(new_value), str(guild_id)),
    )
    await _db.commit()
    return new_value


async def reset_welcome_message(guild_id: int) -> None:
    await ensure_guild(guild_id)
    await _db.execute(
        "UPDATE welcome_settings SET message = ?, updatedAt = datetime('now') WHERE guildId = ?;",
        (DEFAULT_WELCOME_MESSAGE, str(guild_id)),
    )
    await _db.commit()


async def increment_welcome_sent(guild_id: int) -> None:
    await _db.execute(
        "UPDATE welcome_settings SET messagesSent = messagesSent + 1 WHERE guildId = ?;",
        (str(guild_id),),
    )
    await _db.commit()


# ---------------------------------------------------------------------------
# Leave settings
# ---------------------------------------------------------------------------
async def get_leave_settings(guild_id: int) -> dict[str, Any]:
    await ensure_guild(guild_id)
    async with _db.execute(
        "SELECT * FROM leave_settings WHERE guildId = ?;", (str(guild_id),)
    ) as cur:
        row = await cur.fetchone()
    return _row_to_dict(row)


async def set_leave_channel(guild_id: int, channel_id: int) -> None:
    await ensure_guild(guild_id)
    await _db.execute(
        "UPDATE leave_settings SET channelId = ?, updatedAt = datetime('now') WHERE guildId = ?;",
        (str(channel_id), str(guild_id)),
    )
    await _db.commit()


async def set_leave_message(guild_id: int, message: str) -> None:
    await ensure_guild(guild_id)
    await _db.execute(
        "UPDATE leave_settings SET message = ?, updatedAt = datetime('now') WHERE guildId = ?;",
        (message, str(guild_id)),
    )
    await _db.commit()


async def set_leave_embed(guild_id: int, enabled: bool) -> None:
    await ensure_guild(guild_id)
    await _db.execute(
        "UPDATE leave_settings SET useEmbed = ?, updatedAt = datetime('now') WHERE guildId = ?;",
        (int(enabled), str(guild_id)),
    )
    await _db.commit()


async def toggle_leave(guild_id: int) -> bool:
    settings = await get_leave_settings(guild_id)
    new_value = not settings["enabled"]
    await _db.execute(
        "UPDATE leave_settings SET enabled = ?, updatedAt = datetime('now') WHERE guildId = ?;",
        (int(new_value), str(guild_id)),
    )
    await _db.commit()
    return new_value


async def reset_leave_message(guild_id: int) -> None:
    await ensure_guild(guild_id)
    await _db.execute(
        "UPDATE leave_settings SET message = ?, updatedAt = datetime('now') WHERE guildId = ?;",
        (DEFAULT_LEAVE_MESSAGE, str(guild_id)),
    )
    await _db.commit()


async def increment_leave_sent(guild_id: int) -> None:
    await _db.execute(
        "UPDATE leave_settings SET messagesSent = messagesSent + 1 WHERE guildId = ?;",
        (str(guild_id),),
    )
    await _db.commit()


# ---------------------------------------------------------------------------
# Activity logging
# ---------------------------------------------------------------------------
async def log_activity(
    guild_id: int,
    user_id: Optional[int],
    action: str,
    field: Optional[str] = None,
    old_value: Optional[str] = None,
    new_value: Optional[str] = None,
) -> None:
    try:
        await _db.execute(
            """
            INSERT INTO activity_logs (id, guildId, userId, action, field, oldValue, newValue)
            VALUES (?, ?, ?, ?, ?, ?, ?);
            """,
            (
                _new_id("log"),
                str(guild_id),
                str(user_id) if user_id else None,
                action,
                field,
                old_value,
                new_value,
            ),
        )
        await _db.commit()
    except Exception as error:  # noqa: BLE001 - logging must never crash the bot
        logger.warning("Failed to write activity log: %s", error)


# ---------------------------------------------------------------------------
# Auto-Role system
# ---------------------------------------------------------------------------
async def get_autorole_settings(guild_id: int) -> dict[str, Any]:
    await ensure_guild(guild_id)
    guild_id_str = str(guild_id)
    await _db.execute(
        "INSERT INTO autorole_settings (guildId) VALUES (?) ON CONFLICT(guildId) DO NOTHING;",
        (guild_id_str,),
    )
    await _db.commit()
    async with _db.execute(
        "SELECT * FROM autorole_settings WHERE guildId = ?;", (guild_id_str,)
    ) as cur:
        settings_row = await cur.fetchone()
    async with _db.execute(
        "SELECT * FROM auto_roles WHERE guildId = ? ORDER BY createdAt ASC;",
        (guild_id_str,),
    ) as cur:
        roles = await cur.fetchall()
    return {"enabled": bool(settings_row["enabled"]), "roles": [dict(r) for r in roles]}


async def add_autorole(guild_id: int, role_id: int, applies_to: str = "human") -> None:
    await ensure_guild(guild_id)
    await _db.execute(
        "INSERT INTO autorole_settings (guildId) VALUES (?) ON CONFLICT(guildId) DO NOTHING;",
        (str(guild_id),),
    )
    await _db.execute(
        """
        INSERT INTO auto_roles (id, guildId, roleId, appliesTo)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(guildId, roleId, appliesTo) DO NOTHING;
        """,
        (_new_id("autorole"), str(guild_id), str(role_id), applies_to),
    )
    await _db.commit()


async def remove_autorole(guild_id: int, role_id: int, applies_to: Optional[str] = None) -> int:
    if applies_to is None:
        cur = await _db.execute(
            "DELETE FROM auto_roles WHERE guildId = ? AND roleId = ?;",
            (str(guild_id), str(role_id)),
        )
    else:
        cur = await _db.execute(
            "DELETE FROM auto_roles WHERE guildId = ? AND roleId = ? AND appliesTo = ?;",
            (str(guild_id), str(role_id), applies_to),
        )
    await _db.commit()
    return cur.rowcount if cur.rowcount is not None else 0


async def toggle_autorole(guild_id: int) -> bool:
    settings = await get_autorole_settings(guild_id)
    new_value = not settings["enabled"]
    await _db.execute(
        "UPDATE autorole_settings SET enabled = ?, updatedAt = datetime('now') WHERE guildId = ?;",
        (int(new_value), str(guild_id)),
    )
    await _db.commit()
    return new_value


# ---------------------------------------------------------------------------
# Welcome Card Generator settings
# ---------------------------------------------------------------------------
async def get_welcome_card_settings(guild_id: int) -> dict[str, Any]:
    await ensure_guild(guild_id)
    guild_id_str = str(guild_id)
    await _db.execute(
        "INSERT INTO welcome_card_settings (guildId) VALUES (?) ON CONFLICT(guildId) DO NOTHING;",
        (guild_id_str,),
    )
    await _db.commit()
    async with _db.execute(
        "SELECT * FROM welcome_card_settings WHERE guildId = ?;", (guild_id_str,)
    ) as cur:
        row = await cur.fetchone()
    return _row_to_dict(row)


async def toggle_welcome_card(guild_id: int) -> bool:
    settings = await get_welcome_card_settings(guild_id)
    new_value = not settings["enabled"]
    await _db.execute(
        "UPDATE welcome_card_settings SET enabled = ?, updatedAt = datetime('now') WHERE guildId = ?;",
        (int(new_value), str(guild_id)),
    )
    await _db.commit()
    return new_value


async def reset_welcome_card(guild_id: int) -> None:
    await ensure_guild(guild_id)
    await _db.execute(
        """
        UPDATE welcome_card_settings SET
            backgroundUrl = NULL,
            textColor = '#FFFFFF',
            fontSize = 36,
            avatarPosition = 'center',
            textPosition = 'bottom',
            avatarX = NULL,
            avatarY = NULL,
            textX = NULL,
            textY = NULL,
            updatedAt = datetime('now')
        WHERE guildId = ?;
        """,
        (str(guild_id),),
    )
    await _db.commit()


# ---------------------------------------------------------------------------
# Anti-Spam system
# ---------------------------------------------------------------------------
async def get_antispam_settings(guild_id: int) -> dict[str, Any]:
    await ensure_guild(guild_id)
    guild_id_str = str(guild_id)
    await _db.execute(
        "INSERT INTO antispam_settings (guildId) VALUES (?) ON CONFLICT(guildId) DO NOTHING;",
        (guild_id_str,),
    )
    await _db.commit()
    async with _db.execute(
        "SELECT * FROM antispam_settings WHERE guildId = ?;", (guild_id_str,)
    ) as cur:
        settings_row = await cur.fetchone()
    async with _db.execute(
        "SELECT channelId FROM antispam_ignored_channels WHERE guildId = ?;", (guild_id_str,)
    ) as cur:
        ignored_channels = await cur.fetchall()
    async with _db.execute(
        "SELECT roleId FROM antispam_ignored_roles WHERE guildId = ?;", (guild_id_str,)
    ) as cur:
        ignored_roles = await cur.fetchall()
    async with _db.execute(
        "SELECT userId FROM antispam_ignored_users WHERE guildId = ?;", (guild_id_str,)
    ) as cur:
        ignored_users = await cur.fetchall()

    result = _row_to_dict(settings_row)
    result["ignoredChannelIds"] = [r["channelId"] for r in ignored_channels]
    result["ignoredRoleIds"] = [r["roleId"] for r in ignored_roles]
    result["ignoredUserIds"] = [r["userId"] for r in ignored_users]
    return result


async def toggle_antispam(guild_id: int) -> bool:
    settings = await get_antispam_settings(guild_id)
    new_value = not settings["enabled"]
    await _db.execute(
        "UPDATE antispam_settings SET enabled = ?, updatedAt = datetime('now') WHERE guildId = ?;",
        (int(new_value), str(guild_id)),
    )
    await _db.commit()
    return new_value


async def set_antispam_limit(guild_id: int, limit: int) -> None:
    await ensure_guild(guild_id)
    await _db.execute(
        "INSERT INTO antispam_settings (guildId) VALUES (?) ON CONFLICT(guildId) DO NOTHING;",
        (str(guild_id),),
    )
    await _db.execute(
        "UPDATE antispam_settings SET repeatLimit = ?, updatedAt = datetime('now') WHERE guildId = ?;",
        (limit, str(guild_id)),
    )
    await _db.commit()


async def set_antispam_time_window(guild_id: int, seconds: int) -> None:
    await ensure_guild(guild_id)
    await _db.execute(
        "INSERT INTO antispam_settings (guildId) VALUES (?) ON CONFLICT(guildId) DO NOTHING;",
        (str(guild_id),),
    )
    await _db.execute(
        "UPDATE antispam_settings SET timeWindowSeconds = ?, updatedAt = datetime('now') WHERE guildId = ?;",
        (seconds, str(guild_id)),
    )
    await _db.commit()


async def set_antispam_timeout(guild_id: int, seconds: int) -> None:
    await ensure_guild(guild_id)
    await _db.execute(
        "INSERT INTO antispam_settings (guildId) VALUES (?) ON CONFLICT(guildId) DO NOTHING;",
        (str(guild_id),),
    )
    await _db.execute(
        "UPDATE antispam_settings SET timeoutSeconds = ?, updatedAt = datetime('now') WHERE guildId = ?;",
        (seconds, str(guild_id)),
    )
    await _db.commit()


async def set_antispam_modlog(guild_id: int, channel_id: int) -> None:
    await ensure_guild(guild_id)
    await _db.execute(
        "INSERT INTO antispam_settings (guildId) VALUES (?) ON CONFLICT(guildId) DO NOTHING;",
        (str(guild_id),),
    )
    await _db.execute(
        "UPDATE antispam_settings SET modLogChannelId = ?, updatedAt = datetime('now') WHERE guildId = ?;",
        (str(channel_id), str(guild_id)),
    )
    await _db.commit()


async def increment_antispam_timeouts(guild_id: int) -> None:
    await _db.execute(
        "UPDATE antispam_settings SET timeoutsIssued = timeoutsIssued + 1 WHERE guildId = ?;",
        (str(guild_id),),
    )
    await _db.commit()


async def add_antispam_ignored_channel(guild_id: int, channel_id: int) -> None:
    await ensure_guild(guild_id)
    await _db.execute(
        """
        INSERT INTO antispam_ignored_channels (id, guildId, channelId)
        VALUES (?, ?, ?) ON CONFLICT(guildId, channelId) DO NOTHING;
        """,
        (_new_id("ignch"), str(guild_id), str(channel_id)),
    )
    await _db.commit()


async def remove_antispam_ignored_channel(guild_id: int, channel_id: int) -> None:
    await _db.execute(
        "DELETE FROM antispam_ignored_channels WHERE guildId = ? AND channelId = ?;",
        (str(guild_id), str(channel_id)),
    )
    await _db.commit()


async def add_antispam_ignored_role(guild_id: int, role_id: int) -> None:
    await ensure_guild(guild_id)
    await _db.execute(
        """
        INSERT INTO antispam_ignored_roles (id, guildId, roleId)
        VALUES (?, ?, ?) ON CONFLICT(guildId, roleId) DO NOTHING;
        """,
        (_new_id("ignrole"), str(guild_id), str(role_id)),
    )
    await _db.commit()


async def remove_antispam_ignored_role(guild_id: int, role_id: int) -> None:
    await _db.execute(
        "DELETE FROM antispam_ignored_roles WHERE guildId = ? AND roleId = ?;",
        (str(guild_id), str(role_id)),
    )
    await _db.commit()


async def add_antispam_ignored_user(guild_id: int, user_id: int) -> None:
    await ensure_guild(guild_id)
    await _db.execute(
        """
        INSERT INTO antispam_ignored_users (id, guildId, userId)
        VALUES (?, ?, ?) ON CONFLICT(guildId, userId) DO NOTHING;
        """,
        (_new_id("ignuser"), str(guild_id), str(user_id)),
    )
    await _db.commit()


async def remove_antispam_ignored_user(guild_id: int, user_id: int) -> None:
    await _db.execute(
        "DELETE FROM antispam_ignored_users WHERE guildId = ? AND userId = ?;",
        (str(guild_id), str(user_id)),
    )
    await _db.commit()
