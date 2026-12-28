"""SQLite storage: schema, connections and the key/value settings table."""

import json
import sqlite3
import threading
import time
from contextlib import contextmanager

from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS users (
    id                   INTEGER PRIMARY KEY,
    username             TEXT NOT NULL UNIQUE COLLATE NOCASE,
    password_hash        TEXT NOT NULL,          -- scrypt; plain passwords are never stored
    role                 TEXT NOT NULL DEFAULT 'admin' CHECK (role IN ('admin', 'member', 'viewer')),
    disabled             INTEGER NOT NULL DEFAULT 0,
    must_change_password INTEGER NOT NULL DEFAULT 0,
    created_at           INTEGER NOT NULL DEFAULT 0,
    last_login_at        INTEGER NOT NULL DEFAULT 0,
    last_seen_version    TEXT NOT NULL DEFAULT '',   -- newest "What's new" this user has seen
    tour_done            INTEGER NOT NULL DEFAULT 0,
    title_lang           TEXT NOT NULL DEFAULT 'en', -- 'en' English titles, 'ja' Japanese (romaji)
    media_user_id        TEXT NOT NULL DEFAULT '',   -- their Jellyfin/Plex account, '-' = don't use, '' = match by name
    media_user_name      TEXT NOT NULL DEFAULT '',
    theme_mode           TEXT NOT NULL DEFAULT 'system', -- 'system' (follow the device), 'light' or 'dark'
    accent               TEXT NOT NULL DEFAULT '',       -- '#rrggbb' accent colour; '' = AniStash vermilion
    auth_source          TEXT NOT NULL DEFAULT 'local',  -- 'local' (AniStash password) or 'jellyfin' (Jellyfin sign-in)
    external_id          TEXT NOT NULL DEFAULT '',       -- the Jellyfin user Id for Jellyfin sign-in
    avatar_tag           TEXT NOT NULL DEFAULT '',       -- Jellyfin's picture version, '' = none
    look                 TEXT NOT NULL DEFAULT ''        -- their look as JSON (app/look.py); '' = the site default
);

-- Jellyfin users who signed in correctly but haven't been given access yet
CREATE TABLE IF NOT EXISTS jellyfin_requests (
    external_id  TEXT PRIMARY KEY,
    username     TEXT NOT NULL,
    requested_at INTEGER NOT NULL,
    dismissed    INTEGER NOT NULL DEFAULT 0
);

-- Only a SHA-256 of each session token is stored, so a copy of the database can't log anyone in
CREATE TABLE IF NOT EXISTS sessions (
    token_hash   TEXT PRIMARY KEY,
    user_id      INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at   INTEGER NOT NULL,
    last_seen_at INTEGER NOT NULL,
    expires_at   INTEGER NOT NULL,
    ip           TEXT NOT NULL DEFAULT '',
    user_agent   TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS login_attempts (
    key        TEXT NOT NULL,      -- 'user:<name>' or 'ip:<address>'
    at         INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS login_attempts_key ON login_attempts (key, at);

CREATE TABLE IF NOT EXISTS audit_log (
    id       INTEGER PRIMARY KEY,
    at       INTEGER NOT NULL,
    actor    TEXT NOT NULL,        -- username, or '-' when nobody is logged in
    action   TEXT NOT NULL,
    detail   TEXT NOT NULL DEFAULT '',
    ip       TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS locations (
    id            INTEGER PRIMARY KEY,
    name          TEXT NOT NULL,
    type          TEXT NOT NULL CHECK (type IN ('smb', 'nfs', 'local')),
    config        TEXT NOT NULL DEFAULT '{}',   -- type-specific fields, never the SMB password
    path          TEXT NOT NULL,                -- where files go inside the container
    server_path TEXT NOT NULL DEFAULT '',     -- the same folder as the media server sees it
    is_default    INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS batches (
    id             INTEGER PRIMARY KEY,
    series_name    TEXT NOT NULL,
    season         INTEGER NOT NULL,
    episode_offset INTEGER NOT NULL DEFAULT 0,  -- added to episode numbers (later parts of a season)
    query          TEXT NOT NULL,
    result_index   INTEGER NOT NULL,
    title          TEXT NOT NULL,
    mode           TEXT NOT NULL,
    quality        TEXT NOT NULL,
    location_id    INTEGER NOT NULL REFERENCES locations(id),
    position       REAL NOT NULL,
    warning        TEXT NOT NULL DEFAULT '',
    notified       INTEGER NOT NULL DEFAULT 0,
    created_by     INTEGER REFERENCES users(id) ON DELETE SET NULL,
    follow_id      INTEGER REFERENCES follows(id) ON DELETE SET NULL,
    scanned_at     INTEGER NOT NULL DEFAULT 0,   -- when the media server was asked to scan it
    scanned_with   TEXT NOT NULL DEFAULT '',     -- e.g. "Jellyfin (Anime library)"
    created_at     INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS items (
    id         INTEGER PRIMARY KEY,
    batch_id   INTEGER NOT NULL REFERENCES batches(id) ON DELETE CASCADE,
    episode    TEXT NOT NULL,
    status     TEXT NOT NULL DEFAULT 'queued',  -- queued, running, done, failed, cancelled, skipped
    progress   REAL NOT NULL DEFAULT 0,
    detail     TEXT NOT NULL DEFAULT '',
    error      TEXT NOT NULL DEFAULT '',
    log        TEXT NOT NULL DEFAULT '',
    dest       TEXT NOT NULL DEFAULT '',
    quality    TEXT NOT NULL DEFAULT '',          -- the quality actually downloaded
    position   REAL NOT NULL,
    updated_at INTEGER NOT NULL
);

-- Shows kept up to date automatically: new episodes are queued as they come out
CREATE TABLE IF NOT EXISTS follows (
    id                  INTEGER PRIMARY KEY,
    series_name         TEXT NOT NULL,
    season              INTEGER NOT NULL,
    episode_offset      INTEGER NOT NULL DEFAULT 0,
    query               TEXT NOT NULL,
    result_index        INTEGER NOT NULL,
    title               TEXT NOT NULL,
    mode                TEXT NOT NULL,
    quality             TEXT NOT NULL,
    location_id         INTEGER NOT NULL REFERENCES locations(id),
    created_by          INTEGER REFERENCES users(id) ON DELETE SET NULL,
    new_seasons         INTEGER NOT NULL DEFAULT 1,   -- also follow the next season when it appears
    status              TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'paused')),
    skip_episodes       TEXT NOT NULL DEFAULT '[]',   -- episodes that existed when "only new" was chosen
    anilist_id          INTEGER,
    airing_status       TEXT NOT NULL DEFAULT '',
    next_episode        INTEGER,
    next_airing_at      INTEGER,
    last_checked        INTEGER NOT NULL DEFAULT 0,
    next_check          INTEGER NOT NULL DEFAULT 0,
    last_new_at         INTEGER NOT NULL DEFAULT 0,
    last_seasons_check  INTEGER NOT NULL DEFAULT 0,
    last_result         TEXT NOT NULL DEFAULT '',
    created_at          INTEGER NOT NULL,
    UNIQUE (series_name, title, mode)
);

CREATE TABLE IF NOT EXISTS cache (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL,
    expires_at INTEGER NOT NULL
);
"""

DEFAULT_SETTINGS = {
    "setup_complete": False,
    "setup_step": 0,
    "mode": "sub",
    "both_default": "sub",   # with sub+dub files: which audio plays first
    "auto_update": False,
    "auto_update_tried": ["", 0],
    "quality": "best",
    "concurrency": "auto",   # or a fixed 1-5
    "auto_best": 3,          # where Auto starts: the number it found fastest last time
    "naming": "server",
    "skip_existing": True,
    "media_server": "none",
    "media_url": "",
    "media_token": "",
    "media_refresh": "season",
    "media_library_id": "",
    "media_library_name": "",
    "mal_client_id": "",     # optional MyAnimeList API Client ID (encrypted)
}


# One long-lived connection per thread: opening a connection (and setting its pragmas) for
# every statement cost more than most of the statements themselves.
_local = threading.local()


def _open() -> sqlite3.Connection:
    conn = sqlite3.connect(config.DB_PATH, timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")  # safe with WAL; a crash can only lose the last commit
    conn.execute("PRAGMA temp_store = MEMORY")
    conn.execute("PRAGMA cache_size = -8000")    # 8 MB
    conn.execute("PRAGMA mmap_size = 67108864")  # 64 MB
    return conn


def connect() -> sqlite3.Connection:
    """This thread's connection (reopened if the database path changed, as it does in tests)."""
    conn = getattr(_local, "conn", None)
    if conn is None or _local.path != config.DB_PATH:
        conn = _open()
        _local.conn, _local.path = conn, config.DB_PATH
    return conn


def close() -> None:
    conn = getattr(_local, "conn", None)
    if conn is not None:
        conn.close()
        _local.conn = None


@contextmanager
def tx():
    """This thread's connection inside a transaction that commits on success. A tx() inside
    another one joins the outer transaction."""
    conn = connect()
    if conn.in_transaction:
        yield conn
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


# Columns added after the first release: (table, column, definition)
MIGRATIONS = [
    ("users", "role", "TEXT NOT NULL DEFAULT 'admin'"),
    ("users", "disabled", "INTEGER NOT NULL DEFAULT 0"),
    ("users", "must_change_password", "INTEGER NOT NULL DEFAULT 0"),
    ("users", "created_at", "INTEGER NOT NULL DEFAULT 0"),
    ("users", "last_login_at", "INTEGER NOT NULL DEFAULT 0"),
    ("batches", "created_by", "INTEGER REFERENCES users(id) ON DELETE SET NULL"),
    ("batches", "follow_id", "INTEGER REFERENCES follows(id) ON DELETE SET NULL"),
    ("users", "last_seen_version", "TEXT NOT NULL DEFAULT ''"),
    ("batches", "scanned_at", "INTEGER NOT NULL DEFAULT 0"),
    ("users", "title_lang", "TEXT NOT NULL DEFAULT 'en'"),
    ("batches", "scanned_with", "TEXT NOT NULL DEFAULT ''"),
    # People who used AniStash before the tour existed don't need it pushed on them
    ("users", "tour_done", "INTEGER NOT NULL DEFAULT 1"),
    ("users", "media_user_id", "TEXT NOT NULL DEFAULT ''"),
    ("users", "media_user_name", "TEXT NOT NULL DEFAULT ''"),
    ("users", "theme_mode", "TEXT NOT NULL DEFAULT 'system'"),
    ("users", "accent", "TEXT NOT NULL DEFAULT ''"),
    ("users", "auth_source", "TEXT NOT NULL DEFAULT 'local'"),
    ("users", "external_id", "TEXT NOT NULL DEFAULT ''"),
    ("users", "avatar_tag", "TEXT NOT NULL DEFAULT ''"),
    ("users", "look", "TEXT NOT NULL DEFAULT ''"),
    ("locations", "mount_failures", "INTEGER NOT NULL DEFAULT 0"),
    ("locations", "mount_error", "TEXT NOT NULL DEFAULT ''"),
    ("locations", "mount_checked", "INTEGER NOT NULL DEFAULT 0"),
    ("items", "bytes", "INTEGER NOT NULL DEFAULT 0"),
    # Seasons of the show someone unfollowed, so looking for new seasons doesn't follow them again
    ("follows", "ignored_titles", "TEXT NOT NULL DEFAULT '[]'"),
]


# Created after the migrations, since some index columns were added by them
INDEXES = """
CREATE INDEX IF NOT EXISTS items_batch ON items (batch_id, position);
CREATE INDEX IF NOT EXISTS items_status ON items (status);
CREATE INDEX IF NOT EXISTS batches_position ON batches (position);
CREATE INDEX IF NOT EXISTS batches_follow ON batches (follow_id);
CREATE INDEX IF NOT EXISTS sessions_user ON sessions (user_id);
CREATE INDEX IF NOT EXISTS sessions_expiry ON sessions (expires_at);
CREATE INDEX IF NOT EXISTS follows_due ON follows (status, next_check);
CREATE INDEX IF NOT EXISTS cache_expiry ON cache (expires_at);
CREATE UNIQUE INDEX IF NOT EXISTS users_external ON users (external_id) WHERE external_id != '';
"""


def init() -> None:
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    config.TMP_DIR.mkdir(parents=True, exist_ok=True)
    config.DATA_DIR.chmod(0o700)
    close()  # the schema may have been changed underneath an open connection
    conn = _open()
    try:
        # Sessions from before token hashing stored raw tokens: drop them (everyone logs in again)
        columns = {r["name"] for r in conn.execute("PRAGMA table_info(sessions)")}
        if columns and "token_hash" not in columns:
            conn.execute("DROP TABLE sessions")
        conn.executescript(SCHEMA)
        for table, column, definition in MIGRATIONS:
            if column not in {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
        conn.executescript(INDEXES)
        conn.execute("PRAGMA optimize")
    finally:
        conn.close()
    for path in (config.DB_PATH, config.DB_PATH.with_name(config.DB_PATH.name + "-wal"),
                 config.DB_PATH.with_name(config.DB_PATH.name + "-shm")):
        if path.exists():
            path.chmod(0o600)  # password hashes and settings: readable by the service only


def query(sql: str, params=()) -> list[sqlite3.Row]:
    return connect().execute(sql, params).fetchall()


def query_one(sql: str, params=()) -> sqlite3.Row | None:
    rows = connect().execute(sql, params).fetchall()  # fetchall finishes the statement, so no read stays open
    return rows[0] if rows else None


def execute(sql: str, params=()) -> int:
    """Runs one statement and returns lastrowid."""
    return connect().execute(sql, params).lastrowid


def prune_cache() -> int:
    """Drops expired cache rows (AniList and ani-cli answers)."""
    return connect().execute("DELETE FROM cache WHERE expires_at < ?", (int(time.time()),)).rowcount


def get_setting(key: str):
    row = query_one("SELECT value FROM settings WHERE key = ?", (key,))
    return json.loads(row["value"]) if row else DEFAULT_SETTINGS.get(key)


def get_settings() -> dict:
    values = dict(DEFAULT_SETTINGS)
    for row in query("SELECT key, value FROM settings"):
        values[row["key"]] = json.loads(row["value"])
    return values


def set_settings(**values) -> None:
    with tx() as conn:
        for key, value in values.items():
            conn.execute(
                "INSERT INTO settings (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, json.dumps(value)),
            )
