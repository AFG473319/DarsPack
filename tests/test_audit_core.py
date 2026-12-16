"""Regression tests for the core audit findings: tmp freshness, healing
re-import, move serialization, partial-copy cleanup, bounded PDF scan,
optimistic metadata updates, library-folder exclusion, safe stored
paths, ingress sanitization, sidecar coercion and strict integers."""
import json
import os
import threading
import time
import zlib
from pathlib import Path

import pytest

from darspack.core import db, importer
from darspack.core.dedup import duplicate_groups
from darspack.core.importer import import_file, import_paths
from darspack.core.library import Library, safe_member_path
from darspack.core.normalize import clean_int_value, sanitize_text
from darspack.core.pdftext import stream_text


@pytest.fixture()
def lib(tmp_path):
    with Library(tmp_path / "lib") as library:
        yield library


def _write(tmp_path, name, data=b"content"):
    p = tmp_path / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)
    return p


# --- M1/L7: tmp copy carries copy-completion time, and is fsynced ---------

def test_tmp_copy_mtime_is_fresh_not_source_time(lib, tmp_path, monkeypatch):
    src = _write(tmp_path, "old.pdf", b"old-source")
    old = time.time() - 86400
    os.utime(src, (old, old))
    seen = {}
    real_replace = os.replace

    def capture_replace(s, d):
        seen["age"] = time.time() - Path(s).stat().st_mtime
        return real_replace(s, d)

    monkeypatch.setattr(importer.os, "replace", capture_replace)
    assert import_file(lib, src).status == "imported"
    assert seen["age"] < 60


def test_import_fsyncs_tmp_copy_before_rename(lib, tmp_path, monkeypatch):
    src = _write(tmp_path, "sync.pdf", b"sync-me")
    calls = []
    monkeypatch.setattr(importer.os, "fsync", lambda fd: calls.append(fd))
    assert import_file(lib, src).status == "imported"
    assert calls


# --- M4: a failed copy leaves no partial tmp behind ------------------------

def test_failed_partial_copy_is_cleaned_up(lib, tmp_path, monkeypatch):
    src = _write(tmp_path, "fail.pdf", b"data")

    def partial_copy(s, d):
        Path(d).write_bytes(b"partial")
        raise OSError("disk full")

    monkeypatch.setattr(importer.shutil, "copy2", partial_copy)
    result = import_file(lib, src)
    assert result.status == "error"
    assert list(lib.files_dir.glob("tmp_*")) == []
    assert lib.conn.execute("SELECT COUNT(*) c FROM files").fetchone()["c"] == 0


# --- M2: missing-file rows heal on re-import; dedup ignores them -----------

def test_reimport_heals_missing_file_in_place(lib, tmp_path):
    src = _write(tmp_path, "precious.pdf", b"precious-bytes")
    first = import_file(lib, src)
    stored = lib.conn.execute(
        "SELECT stored_name FROM files").fetchone()["stored_name"]
    (lib.files_dir / stored).unlink()
    assert lib.health_check() == 1        # flag now says missing
    healed = import_file(lib, src)
    assert healed.status == "imported"
    assert healed.file_id == first.file_id
    row = lib.conn.execute("SELECT * FROM files").fetchone()
    assert row["available"] == 1
    assert (lib.files_dir / stored).read_bytes() == b"precious-bytes"
    assert lib.conn.execute(
        "SELECT COUNT(*) c FROM files").fetchone()["c"] == 1


def test_present_twin_still_reports_duplicate(lib, tmp_path):
    src = _write(tmp_path, "here.pdf", b"here-bytes")
    first = import_file(lib, src)
    again = import_file(lib, _write(tmp_path, "copy.pdf", b"here-bytes"))
    assert again.status == "duplicate"
    assert again.existing_id == first.file_id


def test_dedup_groups_ignore_missing_rows(lib, tmp_path):
    for name in ("one.pdf", "two.pdf"):
        import_file(lib, _write(tmp_path, name, b"same-bytes"),
                    keep_duplicate=True)
    assert len(duplicate_groups(lib.conn)) == 1
    first_id = lib.conn.execute(
        "SELECT id FROM files ORDER BY id").fetchone()["id"]
    lib.conn.execute("UPDATE files SET available=0 WHERE id=?", (first_id,))
    lib.conn.commit()
    assert duplicate_groups(lib.conn) == []


# --- M8: package metadata fills blanks on a present twin -------------------

def test_duplicate_fills_blank_metadata_only(lib, tmp_path):
    src = _write(tmp_path, "plain.pdf", b"pkg-bytes")
    first = import_file(lib, src)
    dup = import_file(
        lib, _write(tmp_path, "renamed.pdf", b"pkg-bytes"),
        meta={"chapter": 7, "kind": "جزوه", "school_year": "1404-1405"})
    assert dup.status == "duplicate"
    row = lib.conn.execute("SELECT * FROM files WHERE id=?",
                           (first.file_id,)).fetchone()
    assert row["chapter"] == 7 and row["kind"] == "جزوه"
    assert row["original_name"] == "plain.pdf"      # names never merge
    # school_year is auto-stamped at import, so it is not blank and a
    # package value must not overwrite it; a truly blank one fills.
    assert row["school_year"] != "1404-1405"
    lib.conn.execute("UPDATE files SET school_year=NULL WHERE id=?",
                     (first.file_id,))
    lib.conn.commit()
    import_file(lib, _write(tmp_path, "year.pdf", b"pkg-bytes"),
                meta={"school_year": "1404-1405"})
    row = lib.conn.execute("SELECT school_year FROM files WHERE id=?",
                           (first.file_id,)).fetchone()
    assert row["school_year"] == "1404-1405"
    # a second package import must not overwrite the filled values
    import_file(lib, _write(tmp_path, "again.pdf", b"pkg-bytes"),
                meta={"chapter": 9})
    row = lib.conn.execute("SELECT chapter FROM files WHERE id=?",
                           (first.file_id,)).fetchone()
    assert row["chapter"] == 7


# --- M3: concurrent moves on one Library are serialized --------------------

def test_concurrent_move_to_trash_one_wins(lib, tmp_path):
    src = _write(tmp_path, "race.pdf", b"race-bytes")
    fid = import_file(lib, src).file_id
    outcomes = []

    def worker():
        try:
            lib.move_to_trash(fid)
            outcomes.append("moved")
        except KeyError:
            outcomes.append("gone")

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    assert sorted(outcomes) == ["gone", "moved"]
    assert len(lib.list_trash()) == 1


def test_concurrent_restore_one_wins(lib, tmp_path):
    src = _write(tmp_path, "back.pdf", b"back-bytes")
    fid = import_file(lib, src).file_id
    trash_name = lib.move_to_trash(fid)["trash_name"]
    outcomes = []

    def worker():
        try:
            lib.restore_trash_file(trash_name)
            outcomes.append("restored")
        except FileNotFoundError:
            outcomes.append("gone")

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    assert sorted(outcomes) == ["gone", "restored"]
    assert lib.conn.execute(
        "SELECT COUNT(*) c FROM files").fetchone()["c"] == 1


# --- M5: crafted PDF streams finish fast -----------------------------------

def _pdf_stream(body: bytes) -> bytes:
    return b"%PDF-1.4\nstream\n" + zlib.compress(body) + b"\nendstream"


def test_pdftext_unclosed_bracket_run_is_fast():
    body = b"BT [" + b"(x) 10 " * 20000 + b" no closing bracket"
    start = time.perf_counter()
    out = stream_text(_pdf_stream(body))
    assert time.perf_counter() - start < 2
    assert isinstance(out, str)


def test_pdftext_paren_bomb_is_capped_and_fast():
    body = b"BT " + b"(" * 3_000_000 + b" end"
    start = time.perf_counter()
    out = stream_text(_pdf_stream(body))
    assert time.perf_counter() - start < 2
    assert out == ""


def test_pdftext_many_stream_keywords_without_endstream_is_fast():
    data = b"%PDF\n" + b"stream\n" * 20000 + b"x" * 1000
    start = time.perf_counter()
    assert stream_text(data) == ""
    assert time.perf_counter() - start < 2


# --- M6: optimistic concurrency on metadata updates ------------------------

def test_update_metadata_expected_mismatch_raises(lib, tmp_path):
    fid = import_file(lib, _write(tmp_path, "n.pdf", b"n-bytes"),
                      meta={"chapter": 2}).file_id
    snapshot = lib.file_metadata(fid)
    # a concurrent edit lands after the snapshot was read
    lib.conn.execute("UPDATE files SET chapter=9 WHERE id=?", (fid,))
    lib.conn.commit()
    with pytest.raises(ValueError, match="تغییر کرده"):
        lib.update_file_metadata(fid, expected={"chapter": snapshot["chapter"]},
                                 chapter=5)
    row = lib.file_metadata(fid)
    assert row["chapter"] == 9          # the concurrent edit survives


def test_update_metadata_happy_path_and_strict_values(lib, tmp_path):
    fid = import_file(lib, _write(tmp_path, "ok.pdf", b"ok-bytes")).file_id
    snapshot = lib.file_metadata(fid)
    updated = lib.update_file_metadata(
        fid, expected={"chapter": snapshot["chapter"]}, chapter="۴",
        note="یادداشت\u202e")
    assert updated["chapter"] == 4
    assert "\u202e" not in updated["note"]     # bidi control stripped
    with pytest.raises(ValueError):
        lib.update_file_metadata(fid, chapter=3.9)      # float junk rejected
    with pytest.raises(ValueError):
        lib.update_file_metadata(fid, bogus_field=1)
    with pytest.raises(KeyError):
        lib.update_file_metadata(999999, chapter=1)


# --- M9: the library folder itself is never import material ----------------

def test_importing_library_root_skips_internals(lib, tmp_path):
    import_file(lib, _write(tmp_path, "seed.pdf", b"seed-bytes"))
    results = import_paths(lib, [lib.root])
    names = {Path(r.path).name for r in results if r.path}
    assert "catalog.db" not in names
    assert "catalog.db-wal" not in names
    assert "catalog.db-shm" not in names
    assert "000001.pdf" not in names
    assert results == []


def test_direct_import_from_files_dir_is_rejected(lib, tmp_path):
    import_file(lib, _write(tmp_path, "seed2.pdf", b"seed2"))
    stored = lib.conn.execute(
        "SELECT stored_name FROM files").fetchone()["stored_name"]
    result = import_file(lib, lib.files_dir / stored)
    assert result.status == "error"
    assert "کتابخانه" in result.message_fa


def test_import_parent_folder_prunes_library_store(lib, tmp_path):
    import_file(lib, _write(tmp_path, "inside.pdf", b"inside-bytes"))
    _write(tmp_path, "outside.pdf", b"outside-bytes")
    results = import_paths(lib, [tmp_path])
    imported = {r.path.name for r in results if r.status == "imported"}
    assert imported == {"outside.pdf"}


# --- N1: stored_name is never trusted as a path ----------------------------

@pytest.mark.parametrize("bad", ["../../escape.pdf", "..\\escape.pdf",
                                 "C:\\escape.pdf", "/abs.pdf", "a/b.pdf",
                                 "a\\b.pdf", "..", ".", "", "x\x00y",
                                 None, 42])
def test_safe_member_path_rejects_traversal(tmp_path, bad):
    with pytest.raises(ValueError):
        safe_member_path(tmp_path / "files", bad)


def test_safe_member_path_accepts_plain_names(tmp_path):
    assert safe_member_path(tmp_path / "files", "000001.pdf") == (
        tmp_path / "files" / "000001.pdf")


def test_stored_path_and_health_never_escape_files(tmp_path):
    root = tmp_path / "lib"
    escape = tmp_path / "escape.pdf"
    escape.write_bytes(b"outside")
    with Library(root) as lib:
        lib.conn.execute(
            """INSERT INTO files(stored_name, original_name, name_norm,
               size_bytes, sha256, imported_at, available)
               VALUES ('../../escape.pdf', 'e.pdf', 'e', 7, 's', 't', 1)""")
        lib.conn.commit()
        row = lib.conn.execute("SELECT * FROM files").fetchone()
        with pytest.raises(ValueError):
            lib.stored_path(row)
        assert lib.health_check() == 1      # crafted row counts missing
        assert escape.read_bytes() == b"outside"    # never touched


# --- N18/L9: ingress sanitization and strict integers ----------------------

def test_sanitize_text_strips_controls_and_bidi():
    cleaned = sanitize_text("ریاضی\u202e\u0007\ufeff", 120)
    assert cleaned == "ریاضی"
    with pytest.raises(ValueError):
        sanitize_text("x" * 121, 120)


def test_get_or_create_stores_sanitized_subject_name(lib):
    sid = db.get_or_create(lib.conn, "subjects", "ریاضی\u202e\u200f")
    name = lib.conn.execute(
        "SELECT name FROM subjects WHERE id=?", (sid,)).fetchone()["name"]
    assert name == "ریاضی"
    with pytest.raises(ValueError):
        db.get_or_create(lib.conn, "subjects", "موضوع" * 100)


@pytest.mark.parametrize("value,expected", [
    (3, 3), ("۳", 3), (" 4 ", 4), (0, 0), ("", None), (None, None),
    (True, None), (3.9, None), (3.0, None), ("3x", None), ("-1", None),
    (41, None), ({"a": 1}, None), ([1], None), (float("inf"), None),
])
def test_clean_int_value_is_strict(value, expected):
    assert clean_int_value(value) == expected


def test_import_rejects_float_chapter_instead_of_truncating(lib, tmp_path):
    import_file(lib, _write(tmp_path, "plain.pdf", b"p-bytes"),
                meta={"chapter": 3.9, "lesson": "۳"})
    row = lib.conn.execute("SELECT chapter, lesson FROM files").fetchone()
    assert row["chapter"] is None
    assert row["lesson"] == 3


# --- L3: untyped trash sidecars restore as plain, never crash --------------

def test_restore_with_hostile_sidecar_fields(lib, tmp_path):
    src = _write(tmp_path, "side.pdf", b"side-bytes")
    fid = import_file(lib, src).file_id
    trash_name = lib.move_to_trash(fid)["trash_name"]
    meta_path = lib.trash_meta_dir / f"{trash_name}.json"
    meta_path.write_text(json.dumps({
        "original_name": {"x": 1},
        "stored_name": ["000001.pdf"],
        "subject_id": {"x": 1},
        "subject_name": 42,
        "chapter": 3.9,
        "lesson": "not-a-number",
        "school_year": 1405,
        "note": [1, 2],
        "imported_at": [2026],
        "kind": {"k": 1},
        "tags": [{"a": 1}, "معتبر", 7],
    }), encoding="utf-8")
    restored = lib.restore_trash_file(trash_name)
    row = lib.conn.execute("SELECT * FROM files WHERE id=?",
                           (restored["id"],)).fetchone()
    assert row["original_name"] == trash_name     # plain-name fallback
    assert row["subject_id"] is None
    assert row["chapter"] is None and row["lesson"] is None
    assert row["school_year"] is None and row["note"] == ""
    tags = [r[0] for r in lib.conn.execute(
        "SELECT t.name FROM tags t JOIN file_tags ft ON ft.tag_id=t.id"
        " WHERE ft.file_id=?", (restored["id"],))]
    assert tags == ["معتبر"]


# --- L4: healed rows are not counted as missing ----------------------------

def test_health_check_counts_only_really_missing(lib, tmp_path):
    import_file(lib, _write(tmp_path, "h.pdf", b"h-bytes"))
    stored = lib.conn.execute(
        "SELECT stored_name FROM files").fetchone()["stored_name"]
    data = (lib.files_dir / stored).read_bytes()
    (lib.files_dir / stored).unlink()
    assert lib.health_check() == 1
    (lib.files_dir / stored).write_bytes(data)
    assert lib.health_check() == 0
    detail = lib.conn.execute(
        "SELECT detail FROM activity_log WHERE action='healthcheck'"
        " ORDER BY id DESC").fetchone()["detail"]
    assert detail == "missing=0 healed=1"


# --- L5: stored extension follows the display name --------------------------

def test_stored_extension_follows_display_name(lib, tmp_path):
    upload = _write(tmp_path, "upload-a1b2", b"phone-bytes")
    result = import_file(lib, upload, display_name="جزوه.pdf")
    assert result.status == "imported"
    stored = lib.conn.execute(
        "SELECT stored_name FROM files").fetchone()["stored_name"]
    assert stored.endswith(".pdf")


# --- L6/L10: indexes, bounded log, concurrent first-open --------------------

def test_schema_has_audit_indexes(lib):
    names = {r["name"] for r in lib.conn.execute(
        "SELECT name FROM sqlite_master WHERE type='index'")}
    assert {"idx_files_subject", "idx_files_available", "idx_log_ts"} <= names


def test_activity_log_is_trimmed_to_bound(tmp_path):
    conn = db.connect(tmp_path / "catalog.db")
    try:
        db.init_schema(conn)
        conn.executemany(
            "INSERT INTO activity_log(ts, action, detail) VALUES ('t','x','')",
            [()] * (db.MAX_ACTIVITY_LOG_ROWS + 5))
        conn.commit()
        db.log(conn, "trim-test", "one more")
        count = conn.execute(
            "SELECT COUNT(*) c FROM activity_log").fetchone()["c"]
        assert count == db.MAX_ACTIVITY_LOG_ROWS
    finally:
        conn.close()


def test_concurrent_first_open_on_old_schema(tmp_path):
    path = tmp_path / "old.db"
    c = db.connect(path)
    c.executescript(db.SCHEMA.replace(
        "lesson       INTEGER,", "-- lesson added by migration"))
    c.commit()
    c.close()
    barrier = threading.Barrier(2)
    errors = []

    def worker():
        conn = db.connect(path)
        try:
            barrier.wait(timeout=10)
            db.init_schema(conn)
        except Exception as exc:  # collected, asserted below
            errors.append(exc)
        finally:
            conn.close()

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15)
    assert errors == []
    c = db.connect(path)
    try:
        assert db._has_column(c, "files", "lesson")
        assert c.execute("PRAGMA user_version").fetchone()[0] == (
            db.SCHEMA_VERSION)
    finally:
        c.close()


# --- L8: batch cancel + subjects queried once -------------------------------

def test_import_paths_cancel_stops_batch(lib, tmp_path):
    files = [_write(tmp_path, f"f{i}.pdf", f"bytes-{i}".encode())
             for i in range(3)]
    calls = {"n": 0}

    def cancel():
        calls["n"] += 1
        return calls["n"] > 2

    results = import_paths(lib, files, cancel=cancel)
    assert [r.status for r in results] == ["imported", "imported"]


def test_import_paths_queries_subjects_once(lib, tmp_path, monkeypatch):
    files = [_write(tmp_path, f"s{i}.pdf", f"subj-{i}".encode())
             for i in range(3)]
    calls = {"n": 0}
    original = importer._subject_names

    def counting(conn):
        calls["n"] += 1
        return original(conn)

    monkeypatch.setattr(importer, "_subject_names", counting)
    results = import_paths(lib, files)
    assert [r.status for r in results] == ["imported"] * 3
    assert calls["n"] == 1
