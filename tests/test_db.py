"""Tests for the database schema (پایگاه داده)."""
import sqlite3

import pytest

from darspack.core import db
from darspack.core.normalize import match_key


@pytest.fixture()
def conn(tmp_path):
    c = db.connect(tmp_path / "catalog.db")
    db.init_schema(c)
    yield c
    c.close()


def test_init_schema_is_idempotent(conn):
    db.init_schema(conn)   # second call must not fail
    tables = {r["name"] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"subjects", "teachers", "files", "tags", "file_tags",
            "activity_log"} <= tables


def test_foreign_keys_enforced(conn):
    conn.execute("INSERT INTO subjects(name, normalized) VALUES ('ریاضی','ریاضی')")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            """INSERT INTO files(original_name, name_norm, size_bytes, sha256,
               imported_at, subject_id) VALUES ('x','x',1,'ab','t',999)""")


def test_activity_log_appends(conn):
    db.log(conn, "import", "test")
    rows = conn.execute("SELECT action, detail FROM activity_log").fetchall()
    assert rows[-1]["action"] == "import"
    assert rows[-1]["detail"] == "test"


# --- get_or_create: the normalization workhorse behind every dialog save --

def test_get_or_create_creates_then_reuses(conn):
    first = db.get_or_create(conn, "subjects", "فیزیک")
    assert first is not None
    again = db.get_or_create(conn, "subjects", "فیزیک")
    assert again == first
    count = conn.execute("SELECT COUNT(*) c FROM subjects").fetchone()["c"]
    assert count == 1


def test_get_or_create_matches_across_spellings(conn):
    # the docstring's whole promise: «رياضي» (Arabic ي) finds «ریاضی»
    persian = db.get_or_create(conn, "subjects", "ریاضی")
    arabic = db.get_or_create(conn, "subjects", "رياضي")
    assert arabic == persian
    count = conn.execute("SELECT COUNT(*) c FROM subjects").fetchone()["c"]
    assert count == 1


def test_get_or_create_rejects_blank_names(conn):
    assert db.get_or_create(conn, "subjects", "   ") is None
    assert conn.execute("SELECT COUNT(*) c FROM subjects").fetchone()["c"] == 0


def test_get_or_create_is_safe_under_concurrency(tmp_path):
    """M2: two connections creating the same subject at once must not
    raise IntegrityError and must leave exactly one row behind. The
    pausing wrapper forces both threads through the SELECT before
    either inserts, so the old SELECT-then-INSERT code fails here
    deterministically instead of only when the scheduler feels like it
    (the window is microseconds wide — a plain barrier race passes on
    the old code almost every time)."""
    import threading
    import time

    class _PausingConn:
        """Pauses once after its first subjects SELECT, forcing the
        SELECT→INSERT race window open for both threads at once."""

        def __init__(self, real):
            self._real = real
            self._paused = False

        def execute(self, sql, *args, **kwargs):
            cur = self._real.execute(sql, *args, **kwargs)
            if (not self._paused and isinstance(sql, str)
                    and sql.strip().upper().startswith("SELECT")
                    and "FROM subjects" in sql):
                self._paused = True
                time.sleep(0.15)
            return cur

        def __enter__(self):
            self._real.__enter__()
            return self

        def __exit__(self, *exc):
            return self._real.__exit__(*exc)

        def __getattr__(self, name):
            return getattr(self._real, name)

    path = tmp_path / "race.db"
    c1 = db.connect(path)
    db.init_schema(c1)
    c2 = db.connect(path)
    barrier = threading.Barrier(2)
    results, errors = [], []

    def worker(conn):
        try:
            barrier.wait(timeout=10)
            # every real caller wraps get_or_create in `with conn:` (dialog
            # saves, MCP tools, seed) — the block commits promptly, so the
            # lock is only ever held for the one short save
            with conn:
                results.append(db.get_or_create(conn, "subjects", "ریاضی"))
        except Exception as exc:  # noqa: BLE001 — collected, asserted below
            errors.append(exc)

    t1 = threading.Thread(target=worker, args=(_PausingConn(c1),))
    t2 = threading.Thread(target=worker, args=(_PausingConn(c2),))
    try:
        t1.start()
        t2.start()
        t1.join(timeout=15)
        t2.join(timeout=15)
        assert not t1.is_alive() and not t2.is_alive()
    finally:
        c1.close()
        c2.close()
    assert errors == []
    assert len(results) == 2 and results[0] == results[1] is not None
    c3 = db.connect(path)
    try:
        count = c3.execute("SELECT COUNT(*) c FROM subjects").fetchone()["c"]
    finally:
        c3.close()
    assert count == 1


# --- schema contracts the rest of the app silently leans on --------------

def test_kind_column_only_accepts_known_kinds(conn):
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            """INSERT INTO files(original_name, name_norm, size_bytes, sha256,
               imported_at, kind) VALUES ('x','x',1,'ab','t','bogus')""")


def test_wal_mode_is_on(tmp_path):
    # readers never block the writer — the LAN server's story depends on
    # this pragma; assert it once so nobody "simplifies" it away
    c = db.connect(tmp_path / "wal.db")
    try:
        assert c.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    finally:
        c.close()


def test_tag_match_key_is_unique(conn):
    # get_or_create's SELECT-then-INSERT relies on the UNIQUE backstop:
    # two tags with the same match key must not both store
    key = match_key("امتحان")
    conn.execute("INSERT INTO tags(name, normalized) VALUES ('امتحان', ?)", (key,))
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO tags(name, normalized) VALUES ('امتحان', ?)", (key,))


# --- schema migrations (INF-1) ----------------------------------------------

def test_fresh_install_reaches_current_schema_version(conn):
    assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
    assert db._has_column(conn, "files", "lesson")


def test_v0_database_gains_lesson_column(tmp_path):
    # simulate an older install: schema WITHOUT the lesson column, at v0
    c = db.connect(tmp_path / "old.db")
    try:
        c.executescript(db.SCHEMA.replace(
            "lesson       INTEGER,", "-- lesson added by migration"))
        assert not db._has_column(c, "files", "lesson")
        assert c.execute("PRAGMA user_version").fetchone()[0] == 0
        db.migrate(c)
        assert db._has_column(c, "files", "lesson")
        assert c.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
        # and the new column actually stores (nullable — a file may have
        # درس, فصل, both, or neither)
        c.execute("""INSERT INTO files(original_name, name_norm, size_bytes,
                     sha256, imported_at, lesson)
                     VALUES ('x','x',1,'ab','t',3)""")
        assert c.execute("SELECT lesson FROM files").fetchone()["lesson"] == 3
    finally:
        c.close()


def test_migrate_is_idempotent(conn):
    before = conn.execute(
        "SELECT COUNT(*) c FROM activity_log WHERE action='migrate'").fetchone()["c"]
    db.migrate(conn)                      # second call: version already current
    after = conn.execute(
        "SELECT COUNT(*) c FROM activity_log WHERE action='migrate'").fetchone()["c"]
    assert before == after
    assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION


def test_migrate_refuses_newer_schema_version(conn):
    conn.execute(f"PRAGMA user_version = {db.SCHEMA_VERSION + 1}")
    with pytest.raises(ValueError, match="newer"):
        db.migrate(conn)


def test_migrated_library_reopens_through_init_schema(tmp_path):
    # the real path: Library.open() runs init_schema → migrate on every
    # open; an upgraded old db must keep opening without re-migrating
    c = db.connect(tmp_path / "old.db")
    c.executescript(db.SCHEMA.replace(
        "lesson       INTEGER,", "-- lesson added by migration"))
    c.commit()
    c.close()
    from darspack.core.library import Library
    with Library(tmp_path) as lib:
        assert db._has_column(lib.conn, "files", "lesson")
        assert lib.conn.execute(
            "PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION


# --- get_or_create safety ----------------------------------------------------

def test_get_or_create_rejects_unknown_tables(conn):
    with pytest.raises(AssertionError):
        db.get_or_create(conn, "files", "bogus")


def test_cascade_delete_removes_file_tags(conn):
    # Foreign key ON DELETE CASCADE verification
    cur = conn.execute(
        """INSERT INTO files(original_name, name_norm, size_bytes, sha256, imported_at)
           VALUES ('test.pdf', 'test.pdf', 10, 'sha-test', '2026-10-25T10:00:00')""")
    file_id = cur.lastrowid
    tag_id = db.get_or_create(conn, "tags", "مهم")
    conn.execute("INSERT INTO file_tags(file_id, tag_id) VALUES (?, ?)", (file_id, tag_id))
    conn.commit()

    assert conn.execute("SELECT COUNT(*) c FROM file_tags WHERE file_id=?", (file_id,)).fetchone()["c"] == 1
    # Delete file
    conn.execute("DELETE FROM files WHERE id=?", (file_id,))
    conn.commit()
    # file_tags row must be automatically removed by CASCADE
    assert conn.execute("SELECT COUNT(*) c FROM file_tags WHERE file_id=?", (file_id,)).fetchone()["c"] == 0
    # But the tag itself is preserved
    assert conn.execute("SELECT COUNT(*) c FROM tags WHERE id=?", (tag_id,)).fetchone()["c"] == 1


# --- resolve_kind: the CHECK-constraint shield ------------------------------
# Every external kind text (imports, manifests, the phone API, MCP) passes
# through resolve_kind before reaching SQLite; a regression here crashes the
# INSERT with IntegrityError instead of degrading gracefully.

def test_resolve_kind_maps_space_to_zwnj_kind():
    # the docstring's headline promise: «نمونه سوال» (with a space) lands on
    # the canonical stored kind «نمونه‌سوال» (with ZWNJ)
    assert db.resolve_kind("نمونه سوال") == "نمونه‌سوال"


def test_resolve_kind_accepts_every_canonical_kind():
    # a canonical value must pass through untouched — round-tripping a kind
    # already in ALLOWED_KINDS must not change it
    for kind in db.ALLOWED_KINDS:
        assert db.resolve_kind(kind) == kind, kind


def test_resolve_kind_accepts_arabic_letter_spellings():
    # Arabic ي/ك spellings of the Persian kinds still resolve
    assert db.resolve_kind("جزوه") == "جزوه"
    assert db.resolve_kind("كاربرگ") == "کاربرگ"          # Arabic ك
    assert db.resolve_kind("تکلیف ") == "تکلیف"            # surrounding space
    assert db.resolve_kind(" نҦمونه سوال ") is None        # unknown word


def test_resolve_kind_rejects_non_text_and_blank():
    # the L24 early return: the phone API and manifests can send anything
    assert db.resolve_kind(None) is None
    assert db.resolve_kind(123) is None
    assert db.resolve_kind(["جزوه"]) is None
    assert db.resolve_kind("") is None
    assert db.resolve_kind("   ") is None
    assert db.resolve_kind("کاملاً ناشناس") is None


def test_get_or_create_name_that_normalizes_to_empty(conn):
    # a name made only of diacritics strips to the empty match key → the
    # `if not key` branch returns None and stores nothing
    assert db.get_or_create(conn, "subjects", "َُِ") is None
    assert conn.execute("SELECT COUNT(*) c FROM subjects").fetchone()["c"] == 0


# (the old raw-SQL test_hint_rules_token_upsert was removed: it tested
# SQLite's ON CONFLICT, not DarsPack code — suggest.learn_hint is the real
# upsert path and is pinned by test_learn_hint_round_trip_through_the_table)


def test_concurrent_migration_on_old_catalog_never_races(tmp_path):
    """Four threads opening an old catalog at once must all succeed.

    A deferred transaction reads a stale user_version / WAL snapshot and
    then fails on the first write with «attempt to write a readonly
    database»; BEGIN IMMEDIATE serializes the version check and the writes.
    """
    import threading

    for round_no in range(10):
        path = tmp_path / f"old-{round_no}.db"
        c = db.connect(path)
        c.executescript(db.SCHEMA.replace(
            "lesson       INTEGER,", "-- lesson added by migration"))
        c.commit()
        c.close()
        barrier = threading.Barrier(4)
        errors = []

        def worker():
            conn = db.connect(path)
            try:
                barrier.wait(timeout=10)
                db.init_schema(conn)
            except Exception as exc:
                errors.append(exc)
            finally:
                conn.close()

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=15)
        assert errors == []
        check = db.connect(path)
        try:
            assert db._has_column(check, "files", "lesson")
            assert check.execute("PRAGMA user_version").fetchone()[0] == (
                db.SCHEMA_VERSION)
        finally:
            check.close()
