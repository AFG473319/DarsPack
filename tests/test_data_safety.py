"""Regression tests for database-harm and data-loss hardening.

Each test pins one vector from the full-app data-safety audit:
ownership, empty-catalog recovery, swept-file sidecars, deep integrity
checks, backup honesty, background version checks, and library-location
warnings.
"""
import json
import os
import sqlite3
import time
import zipfile
from pathlib import Path

import pytest

from darspack.core import backup, db
from darspack.core.hashing import sha256_file
from darspack.core.importer import import_file
from darspack.core.library import Library
from darspack.paths import library_location_risk


def _import_one(root: Path, name: str = "note.txt", data: bytes = b"hello"):
    """Create a normal library with one imported file and close it."""
    with Library(root) as lib:
        src = root.parent / name
        src.write_bytes(data)
        result = import_file(lib, src)
        assert result.status == "imported"
        stored = result.file_id
    return stored


# --- ownership marker -------------------------------------------------------

def test_foreign_catalog_is_never_mutated(tmp_path):
    root = tmp_path / "otherapp"
    root.mkdir()
    c = sqlite3.connect(root / "catalog.db")
    c.execute("CREATE TABLE notes(id INTEGER PRIMARY KEY, body TEXT)")
    c.execute("INSERT INTO notes(body) VALUES ('important user data')")
    c.commit()
    assert c.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
    c.close()

    with pytest.raises(db.ForeignCatalogError):
        Library(root).open()

    c = sqlite3.connect(root / "catalog.db")
    try:
        assert c.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
        assert c.execute("PRAGMA user_version").fetchone()[0] == 0
        assert [r[0] for r in c.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")] == ["notes"]
        assert c.execute("SELECT body FROM notes").fetchall() == [
            ("important user data",)]
    finally:
        c.close()


def test_legacy_catalog_is_adopted_and_stamped(tmp_path):
    """A catalog created before application_id existed still opens."""
    root = tmp_path / "legacy"
    root.mkdir()
    c = db.connect(root / "catalog.db")
    c.executescript(db.SCHEMA.replace("lesson       INTEGER,",
                                      "-- lesson added by migration"))
    c.commit()
    c.close()
    with Library(root) as lib:
        assert lib.conn.execute("PRAGMA application_id").fetchone()[0] == (
            db.CATALOG_APP_ID)
        assert lib.conn.execute("PRAGMA user_version").fetchone()[0] == (
            db.SCHEMA_VERSION)
        assert lib.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index'"
            " AND name='idx_files_stored_name'").fetchone() is not None


def test_duplicate_stored_name_does_not_break_open(tmp_path):
    """A legacy catalog with duplicate stored names opens without crashing."""
    root = tmp_path / "dups"
    root.mkdir()
    c = db.connect(root / "catalog.db")
    c.executescript(db.SCHEMA)                # no unique index at v3
    c.execute("PRAGMA user_version = 3")
    c.execute(
        """INSERT INTO files(stored_name, original_name, name_norm,
           size_bytes, sha256, imported_at, available)
           VALUES ('000001.pdf','a.pdf','a',1,'aa','t',0),
                  ('000001.pdf','b.pdf','b',1,'bb','t',0)""")
    c.commit()
    c.close()
    with Library(root) as lib:
        assert lib.conn.execute("PRAGMA user_version").fetchone()[0] == (
            db.SCHEMA_VERSION)
        assert lib.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index'"
            " AND name='idx_files_stored_name'").fetchone() is None
        row = lib.conn.execute(
            "SELECT detail FROM activity_log WHERE action='migrate'"
            " AND detail LIKE '%duplicates%'").fetchone()
        assert row is not None


# --- empty-catalog recovery -------------------------------------------------

def test_zero_byte_catalog_preserves_files_and_sets_notice(tmp_path):
    """C1: a truncated catalog must never sweep its stored files to trash."""
    root = tmp_path / "lib"
    _import_one(root)
    stored = root / "files" / "000001.txt"
    old = time.time() - 3600
    os.utime(stored, (old, old))
    dbp = root / "catalog.db"
    for suffix in ("-wal", "-shm"):
        sidecar = Path(str(dbp) + suffix)
        if sidecar.exists():
            sidecar.unlink()
    dbp.write_bytes(b"")

    with Library(root) as lib:
        assert lib.catalog_empty_with_files is True
        assert lib.conn.execute("SELECT COUNT(*) c FROM files").fetchone()["c"] == 0
        assert stored.is_file() and stored.read_bytes() == b"hello"
        assert lib.trash_dir.exists() is False or list(lib.trash_dir.iterdir()) == []


# --- sweep sidecars ---------------------------------------------------------

def test_swept_file_gets_sidecar_with_original_name(tmp_path):
    root = tmp_path / "lib"
    with Library(root):
        pass
    dropped = root / "files" / "handout.pdf"
    dropped.write_bytes(b"handout")
    digest = sha256_file(dropped)
    with Library(root) as lib:
        trashed = lib.trash_dir / "handout.pdf"
        assert trashed.is_file()
        meta = lib._trash_meta_for("handout.pdf")
        assert meta["original_name"] == "handout.pdf"
        assert meta["sha256"] == digest
        item = next(t for t in lib.list_trash()
                    if t["trash_name"] == "handout.pdf")
        assert item["original_name"] == "handout.pdf"


# --- deep integrity check ---------------------------------------------------

def test_deep_health_check_catches_same_size_corruption(tmp_path):
    root = tmp_path / "lib"
    _import_one(root, data=b"hello")
    stored = root / "files" / "000001.txt"
    stored.write_bytes(b"HELLO")             # same size, different bytes
    with Library(root) as lib:
        assert lib.health_check() == 0       # size-only cannot see it
        assert lib.health_check(deep=True) == 1
        row = lib.conn.execute(
            "SELECT available FROM files").fetchone()
        assert row["available"] == 0


# --- backup honesty and symlink safety --------------------------------------

def test_backup_reports_missing_count(tmp_path):
    root = tmp_path / "lib"
    _import_one(root)
    (root / "files" / "000001.txt").unlink()
    with Library(root) as lib:
        info = backup.backup_library(lib, tmp_path / "out.zip")
    assert info["missing_count"] == 1
    with zipfile.ZipFile(tmp_path / "out.zip") as zf:
        assert "catalog.db" in zf.namelist()
        assert "RESTORE-راهنما.txt" in zf.namelist()
        assert "files/000001.txt" not in zf.namelist()


def test_backup_guide_warns_about_wal_and_settings_path():
    assert "catalog.db-wal" in backup._RESTORE_GUIDE
    assert "catalog.db-shm" in backup._RESTORE_GUIDE
    assert "settings.json" in backup._RESTORE_GUIDE


@pytest.mark.skipif(os.name != "nt" and not hasattr(os, "symlink"),
                    reason="symlinks unavailable")
def test_backup_does_not_follow_symlinks_in_trash(tmp_path):
    root = tmp_path / "lib"
    with Library(root) as lib:
        pass
    outside = tmp_path / "secret.txt"
    outside.write_bytes(b"private")
    trash = root / "files" / ".trash"
    trash.mkdir()
    try:
        (trash / "link.txt").symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable")
    with Library(root) as lib:
        backup.backup_library(lib, tmp_path / "out.zip")
    with zipfile.ZipFile(tmp_path / "out.zip") as zf:
        assert "trash/link.txt" not in zf.namelist()
        assert b"private" not in b"".join(zf.read(n) for n in zf.namelist()
                                          if n.endswith(".txt"))


# --- background opens -------------------------------------------------------

def test_check_compatibility_rejects_old_and_empty_catalogs(tmp_path):
    empty = tmp_path / "empty"
    empty.mkdir()
    c = db.connect(empty / "catalog.db")
    with pytest.raises(db.CatalogNotInitialisedError):
        db.check_compatibility(c)
    c.close()

    old = tmp_path / "old"
    with Library(old):
        pass
    c = db.connect(old / "catalog.db")
    c.execute(f"PRAGMA user_version = {db.SCHEMA_VERSION - 1}")
    with pytest.raises(ValueError, match="older"):
        db.check_compatibility(c)
    c.close()


def test_server_does_not_create_catalog_on_uninitialized_folder(tmp_path):
    from darspack.web.server import _open_server_library

    root = tmp_path / "uninitialized"
    root.mkdir()
    with pytest.raises(FileNotFoundError):
        _open_server_library(str(root))
    assert not (root / "catalog.db").exists()


# --- location warnings ------------------------------------------------------

def test_library_location_risk_detects_cloud_folder():
    assert library_location_risk(Path("C:/Users/me/OneDrive/DarsPackLibrary")) == "cloud"
    assert library_location_risk(Path("C:/Users/me/Documents/DarsPackLibrary")) is None


def test_load_settings_warns_on_missing_configured_path(tmp_path, monkeypatch):
    import darspack.ui.app as app_module

    default = tmp_path / "default"
    default.mkdir()
    monkeypatch.setattr(app_module, "DEFAULT_LIBRARY", default)
    (default / "settings.json").write_text(
        json.dumps({"library": str(tmp_path / "typo-folder")}),
        encoding="utf-8")
    warnings = []
    settings, _, damaged = app_module.load_settings(warnings=warnings)
    assert damaged is False
    assert "library_missing" in warnings
    assert (tmp_path / "typo-folder").is_dir()
