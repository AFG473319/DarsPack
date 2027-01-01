"""SQLite schema and connection helpers (پایگاه داده).

One connection per thread, WAL mode, foreign keys ON. The schema is
normalized (درس‌نامه‌ی نرمال): subjects, teachers and tags live in their
own tables and files reference them, so a rename never touches file
rows. `name_norm` stores the normalized original filename — search and
name-conflict checks never depend on typing style.
"""
from __future__ import annotations

import datetime as _dt
import sqlite3
import threading
import time
from contextlib import contextmanager

# Keep in lockstep with SCHEMA's CHECK constraint on files.kind.
ALLOWED_KINDS = ("جزوه", "نمونه‌سوال", "کاربرگ", "تکلیف", "سایر")

#: SQLite's database-file ownership stamp (ASCII "DSPK"). Set once when
#: DarsPack initialises a catalog and checked BEFORE any pragma that writes
#: to the file (notably journal_mode=WAL), so pointing the app at another
#: program's ``catalog.db`` can never mutate that database.
CATALOG_APP_ID = 0x4453504B


class ForeignCatalogError(ValueError):
    """The existing catalog.db does not belong to DarsPack."""


class CatalogNotInitialisedError(ValueError):
    """A catalog.db exists but carries no DarsPack schema yet."""


def _owns_catalog(conn: sqlite3.Connection) -> bool:
    """True when `conn` is a fresh or DarsPack-owned catalog.

    Legacy catalogs created before ``application_id`` was introduced have
    app_id 0 but carry DarsPack's tables; they are adopted (and stamped by
    ``init_schema``). Any other non-zero application_id, or any existing
    database with tables that are not ours, is foreign and must be left
    untouched.
    """
    app_id = conn.execute("PRAGMA application_id").fetchone()[0]
    if app_id == CATALOG_APP_ID:
        return True
    if app_id != 0:
        return False
    tables = {row[0] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    if not tables:                       # brand-new empty database file
        return True
    return ({"files", "subjects"} <= tables
            and _has_column(conn, "files", "sha256"))


def resolve_kind(kind: object) -> str | None:
    """Map user/import kind text to a canonical ALLOWED_KINDS value, or None.

    Accepts Arabic letters / space vs ZWNJ (e.g. «نمونه سوال» -> «نمونه‌سوال»)
    so imports and API inputs never crash SQLite's CHECK constraint.
    """
    if not isinstance(kind, str):
        return None
    text = kind.strip()
    if not text:
        return None
    if text in ALLOWED_KINDS:
        return text
    from .normalize import match_key
    key = match_key(text)
    for allowed in ALLOWED_KINDS:
        if match_key(allowed) == key:
            return allowed
    return None


SCHEMA = """
CREATE TABLE IF NOT EXISTS subjects (
  id          INTEGER PRIMARY KEY,
  name        TEXT NOT NULL UNIQUE,          -- display name, e.g. «ریاضی»
  normalized  TEXT NOT NULL UNIQUE           -- match key
);
CREATE TABLE IF NOT EXISTS teachers (
  id          INTEGER PRIMARY KEY,
  name        TEXT NOT NULL,
  normalized  TEXT NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS files (
  id           INTEGER PRIMARY KEY,
  stored_name  TEXT NOT NULL DEFAULT '',     -- real name in files/, e.g. 000123.pdf
  original_name TEXT NOT NULL,               -- as imported, never altered
  name_norm    TEXT NOT NULL,                -- match key of original_name
  size_bytes   INTEGER NOT NULL,
  sha256       TEXT NOT NULL,                -- content hash; the dedup key
  imported_at  TEXT NOT NULL,                -- ISO datetime
  subject_id   INTEGER REFERENCES subjects(id),
  teacher_id   INTEGER REFERENCES teachers(id),
  chapter      INTEGER,                      -- فصل (1..12), nullable
  lesson       INTEGER,                      -- درس, nullable — separate from
                                             -- فصل: a file may have either,
                                             -- both, or neither (design
                                             -- decision 2026-10-24; INF-1
                                             -- adds it to older catalogs)
  school_year  TEXT,                         -- «1405-1406»
  kind         TEXT CHECK (kind IN ('جزوه','نمونه‌سوال','کاربرگ','تکلیف','سایر')),
  note         TEXT DEFAULT '',
  available    INTEGER NOT NULL DEFAULT 1    -- 1 = present in files/
);
CREATE INDEX IF NOT EXISTS idx_files_sha       ON files(sha256);
CREATE INDEX IF NOT EXISTS idx_files_name_norm ON files(name_norm);
CREATE INDEX IF NOT EXISTS idx_files_subject   ON files(subject_id);
CREATE INDEX IF NOT EXISTS idx_files_available ON files(available);
CREATE TABLE IF NOT EXISTS tags (
  id         INTEGER PRIMARY KEY,
  name       TEXT NOT NULL,
  normalized TEXT NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS file_tags (
  file_id INTEGER REFERENCES files(id) ON DELETE CASCADE,
  tag_id  INTEGER REFERENCES tags(id)  ON DELETE CASCADE,
  PRIMARY KEY (file_id, tag_id)
);
CREATE TABLE IF NOT EXISTS activity_log (
  id     INTEGER PRIMARY KEY,
  ts     TEXT NOT NULL,
  action TEXT NOT NULL,                      -- import / export / verify / share …
  detail TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_log_ts ON activity_log(ts);
CREATE TABLE IF NOT EXISTS hint_rules (
  token      TEXT PRIMARY KEY,               -- one normalized token from a filename stem
  subject_id INTEGER REFERENCES subjects(id),
  hits       INTEGER NOT NULL DEFAULT 0,     -- fires only at hits >= 2
  last_used  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS hint_votes (       -- v2: one vote count per token+subject
  token      TEXT NOT NULL,
  subject_id INTEGER NOT NULL REFERENCES subjects(id) ON DELETE CASCADE,
  hits       INTEGER NOT NULL DEFAULT 0,
  last_used  TEXT NOT NULL,
  PRIMARY KEY (token, subject_id)
);
CREATE TABLE IF NOT EXISTS import_skips (
  id            INTEGER PRIMARY KEY,
  ts            TEXT NOT NULL,
  sha256        TEXT NOT NULL,               -- content already present in the library
  size_bytes    INTEGER NOT NULL,            -- bytes the library never had to copy
  original_name TEXT NOT NULL                -- the name the user tried to import
);
"""


def connect(db_path) -> sqlite3.Connection:
    """Open the catalog with sensible, explainable pragmas.

    check_same_thread=False is deliberate: the discipline is ONE
    connection per thread (UI thread, import worker, each HTTP worker);
    the only cross-thread use is closing a thread's connection after
    that thread is gone (server stop). SQLite serializes concurrent
    writers with the busy timeout below.
    """
    conn = sqlite3.connect(db_path, timeout=5.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    # Ownership BEFORE journal_mode: switching a foreign database to WAL
    # would mutate its header even if we closed without writing a table.
    if not _owns_catalog(conn):
        conn.close()
        raise ForeignCatalogError(
            "this catalog.db belongs to another application, not DarsPack")
    conn.execute("PRAGMA journal_mode=WAL")   # readers never block the writer
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


# Serializes first-open schema setup between threads of this process;
# cross-process races rely on IF NOT EXISTS / guarded ALTERs below and
# SQLite's busy timeout.
_SCHEMA_LOCK = threading.Lock()


def init_schema(conn: sqlite3.Connection) -> None:
    """Create all tables if missing, then migrate; safe to call on every open."""
    # On Windows a WAL checkpoint restarting -shm can make a DDL write
    # transiently report SQLITE_READONLY even though the catalog is
    # writable. Bound the retry around the whole idempotent setup;
    # ownership errors are ValueError and propagate immediately.
    for attempt in range(6):
        try:
            with _SCHEMA_LOCK:
                if not _owns_catalog(conn):
                    raise ForeignCatalogError(
                        "this catalog.db belongs to another application, "
                        "not DarsPack")
                # executescript commits implicitly before running, so DDL
                # and the migrations below cannot share one transaction;
                # the lock keeps threads of this process from racing DDL.
                conn.executescript(SCHEMA)
                conn.commit()
            migrate(conn)
            return
        except sqlite3.OperationalError as exc:
            if "readonly" not in str(exc).lower() or attempt == 5:
                raise
            time.sleep(0.01)


@contextmanager
def immediate_tx(conn: sqlite3.Connection):
    """Serialize a short write transaction; join an existing one.

    Callers whose correctness depends on reading a consistent snapshot
    immediately before writing (migrations, optimistic drift checks)
    enter here instead of using ``with conn:``, which opens a deferred
    read transaction and allows another writer to commit between the
    read and the write. Additive cleanup: callers that already own a
    transaction keep it, so nested use is safe.
    """
    if conn.in_transaction:
        yield
        return
    # On Windows a WAL checkpoint restarting the -shm file can make
    # BEGIN IMMEDIATE transiently return SQLITE_READONLY ("attempt to
    # write a readonly database") even though the catalog is writable.
    # A short bounded retry rides out the checkpoint without widening
    # the write lock.
    for attempt in range(6):
        try:
            conn.execute("BEGIN IMMEDIATE")
            break
        except sqlite3.OperationalError as exc:
            if "readonly" not in str(exc).lower() or attempt == 5:
                raise
            time.sleep(0.01)
    try:
        yield
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


# --- schema migrations (INF-1) ---------------------------------------------
# The catalog outlives releases: a library created by an older DarsPack must
# keep opening. Each migration is one ordered step guarded by PRAGMA
# user_version — SQLite's built-in schema-version counter. Steps run once,
# each inside a transaction, and the version is bumped only after success,
# so an interrupted migration simply re-runs on the next open.

SCHEMA_VERSION = 4

#: activity_log rows kept; the oldest are trimmed past this bound.
MAX_ACTIVITY_LOG_ROWS = 10000


def _has_column(conn: sqlite3.Connection, table: str, column: str) -> bool:
    """True if `table` already has `column` (PRAGMA table_info, col name = idx 1)."""
    names = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
    return column in names


def migrate(conn: sqlite3.Connection) -> None:
    """Bring an existing catalog up to SCHEMA_VERSION, one step at a time.

    A step's ALTER statements are guarded by column checks so the step is
    safe on BOTH kinds of database: fresh installs (whose SCHEMA already
    has every column) and old v0 catalogs (which need the actual ALTER).
    """
    # BEGIN IMMEDIATE takes the write lock BEFORE user_version is read, so
    # two processes or threads opening the same old catalog serialize here:
    # the second sees the version the first committed and skips its steps.
    # A deferred transaction would read a stale version (and a stale WAL
    # snapshot), then fail on the first write with "attempt to write a
    # readonly database" or a duplicate ALTER.
    with _SCHEMA_LOCK:
        # Fast path: a read-only version check needs no write lock. Most
        # opens are already current, so they never touch the WAL writer.
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        app_id = conn.execute("PRAGMA application_id").fetchone()[0]
        if version == SCHEMA_VERSION and app_id == CATALOG_APP_ID:
            return
        if version > SCHEMA_VERSION:
            raise ValueError(
                f"catalog schema v{version} is newer than this app "
                f"understands (v{SCHEMA_VERSION}); update the app")
        with immediate_tx(conn):
            # Stamp ownership under the write lock so a legacy catalog
            # (or a fresh one whose schema was just created) is marked
            # without racing another opener's header write.
            if conn.execute("PRAGMA application_id").fetchone()[0] != CATALOG_APP_ID:
                _stamp_application_id(conn)
            # Re-read under the write lock: another process or thread may
            # have finished migrating while we waited for it.
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version == SCHEMA_VERSION:
                return
            if version > SCHEMA_VERSION:
                raise ValueError(
                    f"catalog schema v{version} is newer than this app "
                    f"understands (v{SCHEMA_VERSION}); update the app")
            for target in range(version + 1, SCHEMA_VERSION + 1):
                if target == 1 and not _has_column(conn, "files", "lesson"):
                    conn.execute("ALTER TABLE files ADD COLUMN lesson INTEGER")
                if target == 3:
                    # Indexes also live in SCHEMA (created on every open);
                    # repeating them here keeps an old catalog that skipped
                    # straight to migrate() covered, and trims the log.
                    conn.execute(
                        "CREATE INDEX IF NOT EXISTS idx_files_subject"
                        " ON files(subject_id)")
                    conn.execute(
                        "CREATE INDEX IF NOT EXISTS idx_files_available"
                        " ON files(available)")
                    conn.execute(
                        "CREATE INDEX IF NOT EXISTS idx_log_ts"
                        " ON activity_log(ts)")
                    _trim_activity_log(conn)
                if target == 2:
                    # Carry the old single-winner rules over as votes; the
                    # hint_votes table itself comes from SCHEMA above.
                    conn.execute(
                        """INSERT OR IGNORE INTO hint_votes(token, subject_id, hits, last_used)
                           SELECT token, subject_id, hits, last_used FROM hint_rules
                           WHERE subject_id IS NOT NULL AND hits > 0""")
                if target == 4:
                    # One stored name must never be shared by two rows:
                    # trashing one would move the file the other still
                    # points at. A partial index allows the legacy empty
                    # stored_name default. If an existing catalog already
                    # has duplicates, refuse to break startup and log it
                    # instead — the index is skipped until repaired.
                    dup = conn.execute(
                        """SELECT stored_name FROM files
                           WHERE stored_name <> ''
                           GROUP BY stored_name HAVING COUNT(*) > 1
                           LIMIT 1""").fetchone()
                    if dup is None:
                        conn.execute(
                            "CREATE UNIQUE INDEX IF NOT EXISTS"
                            " idx_files_stored_name ON files(stored_name)"
                            " WHERE stored_name <> ''")
                    else:
                        log(conn, "migrate",
                            "skipped stored_name unique index (duplicates)")
                conn.execute(f"PRAGMA user_version = {target}")
                log(conn, "migrate", f"schema v{target}")


def _stamp_application_id(conn: sqlite3.Connection) -> None:
    """Write the ownership stamp, riding out a Windows WAL checkpoint restart.

    A WAL checkpoint restarting -shm can transiently report SQLITE_READONLY
    on a header write even though the catalog is writable (the same reason
    ``immediate_tx`` retries BEGIN IMMEDIATE).
    """
    for attempt in range(6):
        try:
            conn.execute(f"PRAGMA application_id = {CATALOG_APP_ID}")
            return
        except sqlite3.OperationalError as exc:
            if "readonly" not in str(exc).lower() or attempt == 5:
                raise
            time.sleep(0.01)


def check_compatibility(conn: sqlite3.Connection) -> None:
    """Verify a catalog opened without maintenance is ours and current.

    Background servers (LAN, MCP) open the existing catalog with
    ``maintain=False`` so they never run schema init or the orphan sweep.
    Without this check they would happily query a foreign or older
    catalog, producing missing-column errors or stale writes.
    """
    if not _owns_catalog(conn):
        raise ForeignCatalogError(
            "this catalog.db belongs to another application, not DarsPack")
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    tables = {row[0] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    if version == 0 and not tables:
        raise CatalogNotInitialisedError("empty catalog file")
    if not {"files", "subjects"} <= tables:
        raise CatalogNotInitialisedError("catalog is missing DarsPack tables")
    if version > SCHEMA_VERSION:
        raise ValueError(
            f"catalog schema v{version} is newer than this app "
            f"understands (v{SCHEMA_VERSION}); update the app")
    if version < SCHEMA_VERSION:
        raise ValueError(
            f"catalog schema v{version} is older than v{SCHEMA_VERSION}; "
            "open the library in the desktop app first")


def _trim_activity_log(conn: sqlite3.Connection) -> None:
    """Drop the oldest activity rows beyond MAX_ACTIVITY_LOG_ROWS."""
    count = conn.execute("SELECT COUNT(*) c FROM activity_log").fetchone()["c"]
    excess = count - MAX_ACTIVITY_LOG_ROWS
    if excess > 0:
        conn.execute(
            """DELETE FROM activity_log WHERE id IN
                 (SELECT id FROM activity_log ORDER BY id LIMIT ?)""",
            (excess,))


def log(conn: sqlite3.Connection, action: str, detail: str = "") -> None:
    """Append one row to the user-activity log (bounded, oldest trimmed)."""
    now = _dt.datetime.now().isoformat(timespec="seconds")
    conn.execute("INSERT INTO activity_log(ts, action, detail) VALUES (?,?,?)",
                 (now, action, detail))
    _trim_activity_log(conn)


def get_or_create(conn: sqlite3.Connection, table: str, name: str) -> int | None:
    """Return the id of subjects/teachers/tags row `name`, creating it if new.

    Matching uses the normalized key, so «رياضي» (Arabic ي) finds «ریاضی».
    The table name is whitelisted: callers only ever pass internal
    constants, but an assert here closes the SQL-injection question forever.
    """
    assert table in {"subjects", "teachers", "tags"}, f"unknown table {table!r}"
    if not isinstance(name, str):
        return None
    # local import avoids a cycle at import time
    from .normalize import (MAX_SUBJECT_LEN, MAX_TAG_LEN, match_key,
                            sanitize_text)
    # Stored names pass through the ingress sanitizer: control/bidi
    # characters are stripped and overlong names fail loudly.
    cap = MAX_TAG_LEN if table == "tags" else MAX_SUBJECT_LEN
    name = sanitize_text(name, cap, field="name")
    key = match_key(name)
    if not key:
        return None
    # M2: the old SELECT-then-INSERT raced — two threads both passed the
    # SELECT and the second INSERT died on the UNIQUE backstop. This is
    # one atomic upsert: the conflict branch is a deliberate no-op (it
    # rewrites the value it already has, never the stored `name`) whose
    # only job is to make RETURNING hand back the existing row's id, so
    # the whole call is a single round trip either way.
    row = conn.execute(
        f"""INSERT INTO {table}(name, normalized) VALUES (?,?)
            ON CONFLICT DO UPDATE SET normalized = {table}.normalized
            RETURNING id""", (name.strip(), key)).fetchone()
    return row["id"] if row is not None else None
