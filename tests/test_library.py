"""Tests for the Library object: subject seeding (A1) and the health check (B1)."""
import json
import os
import sqlite3
import time
from pathlib import Path

import pytest

from darspack.core import db
from darspack.core.hashing import sha256_file
from darspack.core.importer import import_file
from darspack.core.library import Library
from darspack.core.search import search


# --- subjects are never pre-seeded; only used ones are listed --------------

def test_fresh_library_has_no_preset_subjects(tmp_path):
    with Library(tmp_path / "lib") as lib:
        count = lib.conn.execute("SELECT COUNT(*) c FROM subjects").fetchone()["c"]
        assert count == 0
        assert lib.used_subjects() == []
        assert lib.conn.execute(
            "SELECT COUNT(*) c FROM activity_log WHERE action='seed_subjects'"
        ).fetchone()["c"] == 0


def test_used_subjects_lists_only_subjects_with_files(tmp_path):
    with Library(tmp_path / "lib") as lib:
        used = db.get_or_create(lib.conn, "subjects", "ریاضی")
        db.get_or_create(lib.conn, "subjects", "unused-subject")   # no file
        with lib.conn:
            lib.conn.execute(
                """INSERT INTO files(stored_name, original_name, name_norm,
                   size_bytes, sha256, imported_at, subject_id, available)
                   VALUES ('a','a.pdf','a',1,'sha-x','2026-10-24T12:00:00',?,1)""",
                (used,))
        rows = lib.used_subjects()
        assert [r["name"] for r in rows] == ["ریاضی"]
        assert rows[0]["id"] == used


def test_existing_library_is_never_reseeded(tmp_path):
    with Library(tmp_path / "lib") as lib:
        # a user's own subjects exist → seeding must not touch anything
        lib.conn.execute("DELETE FROM subjects")
        lib.conn.execute(
            "INSERT INTO subjects(name, normalized) VALUES ('ستاره‌شناسی','ستاره شناسی')")
        lib.conn.commit()
    with Library(tmp_path / "lib") as lib:
        names = [r["name"] for r in lib.conn.execute("SELECT name FROM subjects")]
        assert names == ["ستاره‌شناسی"]


# --- B1: the startup health check makes `available` real -------------------

def test_missing_file_is_flagged_at_open(tmp_path):
    root = tmp_path / "lib"
    src = tmp_path / "جزوه ریاضی.pdf"
    src.write_bytes(b"precious")
    with Library(root) as lib:
        import_file(lib, src)
    stored = next((root / "files").iterdir())
    stored.unlink()                      # deleted behind the catalog's back
    with Library(root) as lib:
        row = lib.conn.execute("SELECT available FROM files").fetchone()
        assert row["available"] == 0


def test_size_mismatch_is_flagged_too(tmp_path):
    root = tmp_path / "lib"
    src = tmp_path / "کاربرگ.pdf"
    src.write_bytes(b"original bytes")
    with Library(root) as lib:
        import_file(lib, src)
    stored = next((root / "files").iterdir())
    stored.write_bytes(b"short")         # same name, different size
    with Library(root) as lib:
        assert lib.conn.execute(
            "SELECT available FROM files").fetchone()["available"] == 0


def test_restored_file_clears_the_flag(tmp_path):
    root = tmp_path / "lib"
    src = tmp_path / "جزوه.pdf"
    src.write_bytes(b"data")
    with Library(root) as lib:
        import_file(lib, src)
    stored = next((root / "files").iterdir())
    saved = stored.read_bytes()
    stored.unlink()
    with Library(root):
        pass                             # open #1: flags the missing file
    stored.write_bytes(saved)            # the user restores it
    with Library(root) as lib:           # open #2: heals the flag
        assert lib.conn.execute(
            "SELECT available FROM files").fetchone()["available"] == 1


def test_healthy_library_stays_available_and_search_exposes_flag(tmp_path):
    root = tmp_path / "lib"
    src = tmp_path / "سالم.pdf"
    src.write_bytes(b"ok")
    with Library(root) as lib:
        import_file(lib, src)
    with Library(root) as lib:
        assert lib.conn.execute(
            "SELECT COUNT(*) c FROM files WHERE available=0").fetchone()["c"] == 0
        rows = search(lib.conn, "سالم")
        assert rows and rows[0]["available"] == 1


def test_search_still_lists_flagged_rows(tmp_path):
    # a missing file must not vanish from the catalog: the user needs to
    # SEE the loss to re-obtain the file — the flag is a marker, not a filter
    root = tmp_path / "lib"
    src = tmp_path / "گم‌شده.pdf"
    src.write_bytes(b"x")
    with Library(root) as lib:
        import_file(lib, src)
    next((root / "files").iterdir()).unlink()
    with Library(root) as lib:
        rows = search(lib.conn, "گم")
        assert len(rows) == 1 and rows[0]["available"] == 0

def test_library_maintain_false_skips_maintenance(tmp_path):
    root = tmp_path / "lib"
    root.mkdir()
    with Library(root, maintain=False) as lib:
        assert lib.conn is not None
        with pytest.raises(sqlite3.OperationalError, match="no such table"):
            lib.conn.execute("SELECT COUNT(*) FROM subjects")


def test_for_background_skips_the_startup_passes(tmp_path):
    # B9: workers open the library the window already prepared — seeding,
    # the orphan sweep and the health check must not run again per batch.
    root = tmp_path / "lib"
    with Library(root) as lib:
        before = lib.conn.execute(
            "SELECT COUNT(*) c FROM activity_log").fetchone()["c"]
    with Library.for_background(root) as lib:
        after = lib.conn.execute(
            "SELECT COUNT(*) c FROM activity_log").fetchone()["c"]
        assert after == before                     # no new startup log rows
        assert lib.conn.execute(
            "SELECT COUNT(*) c FROM subjects").fetchone()["c"] == 0
    # a folder with no catalog yet still gets a usable schema
    with Library.for_background(tmp_path / "fresh") as lib:
        assert lib.conn.execute(
            "SELECT COUNT(*) c FROM subjects").fetchone()["c"] == 0


def test_list_trash_with_corrupted_metadata_json(tmp_path):
    with Library(tmp_path / "lib") as lib:
        # Create trash and trash_meta directories
        lib.trash_dir.mkdir(parents=True, exist_ok=True)
        lib.trash_meta_dir.mkdir(parents=True, exist_ok=True)
        # Put a file in trash
        (lib.trash_dir / "sample.pdf").write_bytes(b"trash-content")
        # Write corrupted JSON in trash_meta
        (lib.trash_meta_dir / "sample.pdf.json").write_text("{corrupt-json", encoding="utf-8")
        items = lib.list_trash()
        assert len(items) == 1
        assert items[0]["original_name"] == "sample.pdf"
        assert items[0]["subject_name"] == "?"


def test_restore_nonexistent_trash_file_raises_not_found(tmp_path):
    with Library(tmp_path / "lib") as lib:
        with pytest.raises(FileNotFoundError):
            lib.restore_trash_file("ghost.pdf")


# --- H4 / M5 / M6 / M7: startup robustness -----------------------------------

def test_sweep_skips_fresh_tmp_but_removes_stale_one(tmp_path):
    """H4: a tmp_* copy younger than a few minutes may be an in-flight
    import from another process — the sweep leaves it alone; a stale
    one is still removed."""
    root = tmp_path / "lib"
    with Library(root):
        pass
    fresh = root / "files" / "tmp_fresh.pdf"
    stale = root / "files" / "tmp_stale.pdf"
    fresh.write_bytes(b"fresh")
    stale.write_bytes(b"stale")
    old = time.time() - 3600
    os.utime(stale, (old, old))
    with Library(root):
        pass
    assert fresh.exists()
    assert not stale.exists()


def test_sweep_skips_locked_files_and_app_still_opens(tmp_path, monkeypatch):
    """H4: one locked stray file (or locked tmp copy) must not stop the
    app from starting — it is skipped and logged."""
    root = tmp_path / "lib"
    with Library(root):
        pass
    stray = root / "files" / "stray.pdf"
    stray.write_bytes(b"stray")
    tmp = root / "files" / "tmp_locked.pdf"
    tmp.write_bytes(b"tmp")
    old = time.time() - 3600
    os.utime(tmp, (old, old))
    real_unlink = Path.unlink
    real_replace = os.replace

    def fake_unlink(self, missing_ok=False):
        if self in (stray, tmp):
            raise PermissionError("locked by another program")
        return real_unlink(self, missing_ok=missing_ok)

    def fake_replace(src, dst):
        if Path(src) in (stray, tmp):
            raise PermissionError("locked by another program")
        return real_replace(src, dst)

    monkeypatch.setattr(Path, "unlink", fake_unlink)
    monkeypatch.setattr(os, "replace", fake_replace)
    with Library(root) as lib:  # must not raise
        assert stray.exists()
        assert tmp.exists()
        skipped = lib.conn.execute(
            "SELECT COUNT(*) c FROM activity_log WHERE action='sweep_skip'"
        ).fetchone()["c"]
        assert skipped >= 2


def test_sweep_moves_user_file_to_trash_and_logs_it(tmp_path):
    """M5: a file dropped into files/ by hand is moved to .trash — with
    a log record (name, size, SHA) — instead of being deleted silently."""
    root = tmp_path / "lib"
    with Library(root):
        pass
    dropped = root / "files" / "handout.pdf"
    dropped.write_bytes(b"handout")
    digest = sha256_file(dropped)
    with Library(root) as lib:
        assert not dropped.exists()
        trashed = lib.trash_dir / "handout.pdf"
        assert trashed.exists()
        assert trashed.read_bytes() == b"handout"
        entry = lib.conn.execute(
            "SELECT detail FROM activity_log WHERE action='sweep'"
        ).fetchone()
        assert entry is not None
        assert "handout.pdf" in entry["detail"]
        assert digest in entry["detail"]
        assert "7 bytes" in entry["detail"]


def test_empty_trash_reports_locked_file(tmp_path, monkeypatch):
    """M6: emptying the trash skips a file that is open elsewhere and
    reports how many went and how many stayed, instead of dying."""
    root = tmp_path / "lib"
    with Library(root) as lib:
        src1 = tmp_path / "a.pdf"
        src2 = tmp_path / "b.pdf"
        src1.write_bytes(b"a")
        src2.write_bytes(b"b")
        import_file(lib, src1)
        import_file(lib, src2)
        names = [r["stored_name"] for r in lib.conn.execute(
            "SELECT stored_name FROM files ORDER BY id")]
        ids = [r["id"] for r in lib.conn.execute("SELECT id FROM files")]
        for fid in ids:
            lib.move_to_trash(fid)
        assert len(lib.list_trash()) == 2
        locked = lib.trash_dir / names[1]
        real_unlink = Path.unlink

        def fake_unlink(self, missing_ok=False):
            if self == locked:
                raise PermissionError("open in another program")
            return real_unlink(self, missing_ok=missing_ok)

        monkeypatch.setattr(Path, "unlink", fake_unlink)
        result = lib.empty_trash()
        assert result["deleted"] == 1
        assert result["failed"] == 1
        assert result["failed_names"] == [locked.name]
        assert locked.exists()                    # still there
        assert not (lib.trash_dir / names[0]).exists()
        # the failed file keeps its metadata, so it stays listed
        assert [i["trash_name"] for i in lib.list_trash()] == [locked.name]


def test_restore_rehashes_tampered_file(tmp_path):
    """M7: restoring always re-hashes the actual file — a trashed file
    altered while in trash is restored with its real hash, not the
    saved one."""
    root = tmp_path / "lib"
    with Library(root) as lib:
        src = tmp_path / "doc.pdf"
        src.write_bytes(b"original")
        import_file(lib, src)
        fid = lib.conn.execute("SELECT id FROM files").fetchone()["id"]
        lib.move_to_trash(fid)
        trashed = lib.trash_dir / "000001.pdf"
        trashed.write_bytes(b"tampered while in trash")
        expected = sha256_file(trashed)
        res = lib.restore_trash_file("000001.pdf")
        row = lib.conn.execute(
            "SELECT * FROM files WHERE id=?", (res["id"],)).fetchone()
        assert row["sha256"] == expected
        assert row["size_bytes"] == len(b"tampered while in trash")


def test_restore_recreates_missing_subject(tmp_path):
    """M7: the subject a trashed file belonged to may have been deleted
    since — restore looks it up by normalized name and recreates it
    instead of leaving the file as «بدون درس»."""
    root = tmp_path / "lib"
    with Library(root) as lib:
        src = tmp_path / "doc.pdf"
        src.write_bytes(b"doc")
        import_file(lib, src)
        fid = lib.conn.execute("SELECT id FROM files").fetchone()["id"]
        subject_id = db.get_or_create(lib.conn, "subjects", "ریاضی")
        lib.conn.execute(
            "UPDATE files SET subject_id=? WHERE id=?", (subject_id, fid))
        lib.conn.commit()
        lib.move_to_trash(fid)
        lib.conn.execute("DELETE FROM subjects WHERE id=?", (subject_id,))
        lib.conn.commit()
        res = lib.restore_trash_file("000001.pdf")
        row = lib.conn.execute(
            "SELECT * FROM files WHERE id=?", (res["id"],)).fetchone()
        sub = lib.conn.execute(
            "SELECT name FROM subjects WHERE id=?",
            (row["subject_id"],)).fetchone()
        assert sub is not None and sub["name"] == "ریاضی"


def test_restore_duplicate_sha_is_flagged(tmp_path):
    """M7: a file whose content is already back in the library
    (re-imported while it sat in trash) is not restored as a duplicate
    row — the restore is refused and the file stays in trash."""
    root = tmp_path / "lib"
    with Library(root) as lib:
        src = tmp_path / "doc.pdf"
        src.write_bytes(b"doc")
        import_file(lib, src)
        fid = lib.conn.execute("SELECT id FROM files").fetchone()["id"]
        lib.move_to_trash(fid)
        lib.conn.execute(
            "INSERT INTO files (original_name, stored_name, name_norm,"
            " size_bytes, sha256, imported_at) VALUES (?,?,?,?,?,?)",
            ("doc.pdf", "000002.pdf", "doc", 3,
             sha256_file(src), "2026-11-19T00:00:00"))
        lib.conn.commit()
        (lib.files_dir / "000002.pdf").write_bytes(b"doc")
        with pytest.raises(ValueError, match="already in the library"):
            lib.restore_trash_file("000001.pdf")
        assert (lib.trash_dir / "000001.pdf").exists()  # still in trash


# --- trash lifecycle edges ----------------------------------------------------

def test_move_to_trash_unknown_id_raises_keyerror(tmp_path):
    # the UI only passes ids from the current table, but a stale row id
    # (e.g. from a refresh race) must fail loudly, not delete a stranger
    with Library(tmp_path / "lib") as lib:
        with pytest.raises(KeyError):
            lib.move_to_trash(999999)


def test_move_to_trash_when_disk_file_already_gone(tmp_path):
    """A row whose disk file was already deleted behind the catalog's
    back (health check would flag it): the trash move must still remove
    the ROW — the FileNotFoundError from os.replace is not a failure."""
    root = tmp_path / "lib"
    with Library(root) as lib:
        src = tmp_path / "vanished.pdf"
        src.write_bytes(b"gone")
        import_file(lib, src)
        fid = lib.conn.execute("SELECT id FROM files").fetchone()["id"]
        stored = lib.conn.execute(
            "SELECT stored_name FROM files").fetchone()["stored_name"]
        (lib.files_dir / stored).unlink()
        res = lib.move_to_trash(fid)
        assert res["trash_name"] == stored       # the planned name, though no move happened
        assert lib.conn.execute(
            "SELECT COUNT(*) c FROM files").fetchone()["c"] == 0
        assert list(lib.conn.execute(
            "SELECT action FROM activity_log WHERE action='delete'"))
        # nothing actually landed in the trash — there was nothing to move
        assert not (lib.trash_dir / stored).exists()


def test_move_to_trash_name_collision_gets_suffix(tmp_path):
    """The ~1 suffix loop in move_to_trash: trashing a file whose stored
    name already sits in .trash (a fresh import can reuse the name of an
    earlier trashed file) must keep BOTH copies, never overwrite."""
    root = tmp_path / "lib"
    with Library(root) as lib:
        src1 = tmp_path / "a.pdf"
        src1.write_bytes(b"first")
        import_file(lib, src1)
        src2 = tmp_path / "b.pdf"
        src2.write_bytes(b"second")
        import_file(lib, src2)
        row1, row2 = lib.conn.execute(
            "SELECT id, stored_name FROM files ORDER BY id").fetchall()
        # trash the first: .trash/000001.pdf now holds its copy
        r1 = lib.move_to_trash(row1["id"])
        assert r1["trash_name"] == row1["stored_name"]
        # the second import reuses the same stored name as the trashed one —
        # give row2 that name (the state the collision loop defends against)
        lib.conn.execute(
            "UPDATE files SET stored_name=? WHERE id=?",
            (row1["stored_name"], row2["id"]))
        (lib.files_dir / row2["stored_name"]).unlink(missing_ok=True)
        (lib.files_dir / row1["stored_name"]).write_bytes(b"second")
        r2 = lib.move_to_trash(row2["id"])
        assert r2["trash_name"] != r1["trash_name"]
        assert r2["trash_name"].startswith(
            row1["stored_name"].rsplit(".", 1)[0])
        assert (lib.trash_dir / r1["trash_name"]).read_bytes() == b"first"
        assert (lib.trash_dir / r2["trash_name"]).read_bytes() == b"second"
        # each trashed copy keeps its own metadata sidecar
        assert (lib.trash_meta_dir / f"{r1['trash_name']}.json").is_file()
        assert (lib.trash_meta_dir / f"{r2['trash_name']}.json").is_file()
        assert lib.conn.execute(
            "SELECT COUNT(*) c FROM files").fetchone()["c"] == 0


def test_restore_trash_file_without_meta_uses_defaults(tmp_path):
    """A file in .trash with no sidecar (hand-copied there, or the meta
    file lost): restore falls back to the trash filename and stays
    unclassified instead of crashing."""
    root = tmp_path / "lib"
    with Library(root) as lib:
        lib.trash_dir.mkdir(exist_ok=True)
        (lib.trash_dir / "manual.pdf").write_bytes(b"manual")
        items = lib.list_trash()               # no-meta listing fallbacks too
        assert items[0]["original_name"] == "manual.pdf"
        assert items[0]["subject_name"] == "?"
        res = lib.restore_trash_file("manual.pdf")
        row = lib.conn.execute(
            "SELECT * FROM files WHERE id=?", (res["id"],)).fetchone()
        assert row["original_name"] == "manual.pdf"
        assert row["stored_name"] == "manual.pdf"
        assert row["subject_id"] is None and row["kind"] is None
        assert row["size_bytes"] == len(b"manual")
        assert (lib.files_dir / "manual.pdf").is_file()


def test_restore_trash_file_neutralizes_path_traversal(tmp_path):
    # «../escape.pdf» must look for «escape.pdf» INSIDE .trash, never
    # outside the library; «.» and «..» are not files at all
    root = tmp_path / "lib"
    with Library(root) as lib:
        lib.trash_dir.mkdir(exist_ok=True)
        (root / "escape.pdf").write_bytes(b"outside")   # the traversal target
        for bad in ("../escape.pdf", "..", ".", "sub/../x.pdf"):
            with pytest.raises(FileNotFoundError):
                lib.restore_trash_file(bad)
        assert (root / "escape.pdf").is_file()          # nothing moved


def test_restore_trash_meta_not_a_dict_is_ignored(tmp_path):
    # a sidecar that parses to a list (corruption) must behave like a
    # missing sidecar: defaults, no crash
    root = tmp_path / "lib"
    with Library(root) as lib:
        lib.trash_dir.mkdir(exist_ok=True)
        lib.trash_meta_dir.mkdir(exist_ok=True)
        (lib.trash_dir / "odd.pdf").write_bytes(b"odd")
        (lib.trash_meta_dir / "odd.pdf.json").write_text(
            '["not", "a", "dict"]', encoding="utf-8")
        res = lib.restore_trash_file("odd.pdf")
        row = lib.conn.execute(
            "SELECT original_name, subject_id FROM files WHERE id=?",
            (res["id"],)).fetchone()
        assert row["original_name"] == "odd.pdf" and row["subject_id"] is None


def test_restore_trash_tags_not_a_list_is_ignored(tmp_path):
    # tags: "امتحان" (a string, not a list) must not crash the restore and
    # must not create tag rows
    root = tmp_path / "lib"
    with Library(root) as lib:
        lib.trash_dir.mkdir(exist_ok=True)
        lib.trash_meta_dir.mkdir(exist_ok=True)
        (lib.trash_dir / "tagged.pdf").write_bytes(b"tagged")
        (lib.trash_meta_dir / "tagged.pdf.json").write_text(
            json.dumps({"tags": "امتحان", "subject_name": "ریاضی"}),
            encoding="utf-8")
        res = lib.restore_trash_file("tagged.pdf")
        n = lib.conn.execute(
            "SELECT COUNT(*) c FROM file_tags WHERE file_id=?",
            (res["id"],)).fetchone()["c"]
        assert n == 0
        assert res["id"] is not None


def test_sweep_orphans_on_unopened_library(tmp_path):
    """sweep_orphans() is also called directly (the MCP server's rescue
    path); without a connection it must still clear stale tmp files."""
    root = tmp_path / "lib"
    root.mkdir()
    (root / "files").mkdir()
    fresh = root / "files" / "tmp_fresh.bin"
    stale = root / "files" / "tmp_stale.bin"
    fresh.write_bytes(b"f")
    stale.write_bytes(b"s")
    old = time.time() - 3600
    os.utime(stale, (old, old))
    lib = Library(root)                    # never opened → conn is None
    lib.sweep_orphans()
    assert fresh.exists()
    assert not stale.exists()


def test_empty_trash_skips_directories_and_stray_meta(tmp_path):
    """A directory inside .trash is not deletable content (skipped, not
    counted) and a stray non-.json file in .trash_meta belongs to nothing
    alive — both must not crash the empty pass."""
    root = tmp_path / "lib"
    with Library(root) as lib:
        lib.trash_dir.mkdir(exist_ok=True)
        lib.trash_meta_dir.mkdir(exist_ok=True)
        subdir = lib.trash_dir / "folder"
        subdir.mkdir()
        (lib.trash_meta_dir / "notes.txt").write_text("stray", encoding="utf-8")
        res = lib.empty_trash()
        assert res["deleted"] == 0 and res["failed"] == 0
        assert subdir.is_dir()                      # directories are left alone
        assert not (lib.trash_meta_dir / "notes.txt").exists()


def test_empty_trash_meta_matching_is_json_aware(tmp_path, monkeypatch):
    """Regression (2026-11-28): the meta-keep check sliced m.name[:-5]
    blindly, so a stray 5-char name sliced to "" and matched the trash
    DIRECTORY itself — the stray was kept forever. Only real *.json
    names may protect metadata now; the sidecar of a file that survives
    the empty pass (locked) must still be kept."""
    root = tmp_path / "lib"
    with Library(root) as lib:
        lib.trash_dir.mkdir(exist_ok=True)
        lib.trash_meta_dir.mkdir(exist_ok=True)
        (lib.trash_meta_dir / "12345").write_text("stray", encoding="utf-8")
        (lib.trash_dir / "kept.pdf").write_bytes(b"kept")
        (lib.trash_meta_dir / "kept.pdf.json").write_text(
            json.dumps({"original_name": "kept.pdf"}), encoding="utf-8")
        locked = lib.trash_dir / "kept.pdf"
        real_unlink = Path.unlink

        def fake_unlink(self, missing_ok=False):
            if self == locked:
                raise PermissionError("open in another program")
            return real_unlink(self, missing_ok=missing_ok)

        monkeypatch.setattr(Path, "unlink", fake_unlink)
        res = lib.empty_trash()
        assert res["failed"] == 1 and res["failed_names"] == ["kept.pdf"]
        assert not (lib.trash_meta_dir / "12345").exists()  # stray gone
        assert (lib.trash_meta_dir / "kept.pdf.json").is_file()  # meta kept


def test_health_check_returns_count_and_logs(tmp_path):
    """health_check's return value is the UI's «n فایل مشکل دارد» number,
    and the healthcheck log row is the audit trail — both pinned here.
    Healing a cleared flag does not count as a missing file."""
    root = tmp_path / "lib"
    src1 = tmp_path / "doc1.pdf"
    src1.write_bytes(b"data1")
    src2 = tmp_path / "doc2.pdf"
    src2.write_bytes(b"data2")
    with Library(root) as lib:
        import_file(lib, src1)
        import_file(lib, src2)
        stored = lib.conn.execute(
            "SELECT stored_name FROM files ORDER BY id").fetchone()[0]
        (lib.files_dir / stored).unlink()
        changed = lib.health_check()
        assert changed == 1
        detail = lib.conn.execute(
            "SELECT detail FROM activity_log WHERE action='healthcheck'"
            " ORDER BY id DESC").fetchone()["detail"]
        assert "missing=1" in detail
        # restore the file: healing the flag is not a missing file
        (lib.files_dir / stored).write_bytes(b"data1")
        assert lib.health_check() == 0
        assert lib.conn.execute(
            "SELECT available FROM files WHERE stored_name=?",
            (stored,)).fetchone()["available"] == 1


def test_health_check_treats_unreadable_stat_as_missing(tmp_path, monkeypatch):
    # antivirus can hold a file so stat() fails for a moment — the check
    # must count it as missing (flag it), not crash the open
    root = tmp_path / "lib"
    src = tmp_path / "locked.pdf"
    src.write_bytes(b"locked")
    with Library(root) as lib:
        import_file(lib, src)
        stored = lib.conn.execute(
            "SELECT stored_name FROM files").fetchone()["stored_name"]
        target = lib.files_dir / stored
        real_stat = Path.stat

        def fake_stat(self, *a, **kw):
            if self == target:
                raise PermissionError("held by antivirus")
            return real_stat(self, *a, **kw)

        monkeypatch.setattr(Path, "stat", fake_stat)
        assert lib.health_check() == 1
    with Library(root) as lib:               # reopened: flag persisted
        assert lib.conn.execute(
            "SELECT available FROM files").fetchone()["available"] == 0


def test_used_subjects_ordered_by_name(tmp_path):
    with Library(tmp_path / "lib") as lib:
        for name in ("ریاضی", "آمار"):
            sid = db.get_or_create(lib.conn, "subjects", name)
            lib.conn.execute(
                """INSERT INTO files(stored_name, original_name, name_norm,
                   size_bytes, sha256, imported_at, subject_id)
                   VALUES ('', ?, ?, 1, ?, 't', ?)""",
                (f"{name}.pdf", f"{name}.pdf", f"sha-{name}", sid))
        lib.conn.commit()
        assert [r["name"] for r in lib.used_subjects()] == ["آمار", "ریاضی"]


def test_list_trash_skips_directories(tmp_path):
    # a subdirectory can appear inside .trash (a user dropping a folder);
    # the listing is files-only and must not crash on it
    with Library(tmp_path / "lib") as lib:
        lib.trash_dir.mkdir(exist_ok=True)
        (lib.trash_dir / "some-folder").mkdir()
        (lib.trash_dir / "real.pdf").write_bytes(b"real")
        items = lib.list_trash()
        assert [i["trash_name"] for i in items] == ["real.pdf"]


def _plant_note_row(lib, note="original"):
    lib.conn.execute(
        """INSERT INTO files(stored_name, original_name, name_norm,
           size_bytes, sha256, imported_at, note)
           VALUES ('000001.pdf', 'a.pdf', 'a', 1, 'sha-note', 't', ?)""",
        (note,))
    lib.conn.commit()
    return lib.conn.execute("SELECT id FROM files").fetchone()["id"]


def test_metadata_drift_check_holds_the_write_lock(tmp_path, monkeypatch):
    # The drift check reads the row before the UPDATE. Without a write
    # transaction started first, a second connection can commit a new
    # value between those two statements and the UPDATE overwrites it
    # silently, defeating the optimistic concurrency guard.
    with Library(tmp_path / "lib") as lib:
        fid = _plant_note_row(lib)
        other = sqlite3.connect(str(lib.db_path), timeout=0.05)
        blocked = []
        real_check = lib._check_drift

        def racing_check(row, cleaned, expected):
            real_check(row, cleaned, expected)
            try:
                with other:
                    other.execute("UPDATE files SET note=? WHERE id=?",
                                  ("concurrent", fid))
            except sqlite3.OperationalError:
                blocked.append(True)

        monkeypatch.setattr(lib, "_check_drift", racing_check)
        lib.update_file_metadata(fid, expected={"note": "original"},
                                 note="mine")
        assert blocked == [True]
        assert lib.file_metadata(fid)["note"] == "mine"
        other.close()


def test_atomic_metadata_batch_checks_drift_under_the_write_lock(
        tmp_path, monkeypatch):
    with Library(tmp_path / "lib") as lib:
        fid = _plant_note_row(lib)
        other = sqlite3.connect(str(lib.db_path), timeout=0.05)
        blocked = []
        real_check = lib._check_drift

        def racing_check(row, cleaned, expected):
            real_check(row, cleaned, expected)
            try:
                with other:
                    other.execute("UPDATE files SET note=? WHERE id=?",
                                  ("concurrent", fid))
            except sqlite3.OperationalError:
                blocked.append(True)

        monkeypatch.setattr(lib, "_check_drift", racing_check)
        rows = lib.update_files_metadata_atomic(
            [{"file_id": fid, "values": {"note": "mine"},
              "expected": {"note": "original"}}])
        # Phase 1 (preflight drift check) and phase 2 (per-entry check in
        # _apply_metadata_entry) both run while the write lock is held.
        assert blocked == [True, True]
        assert rows[0]["note"] == "mine"
        other.close()
