import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QMessageBox, QTableWidget
from darspack import i18n
from darspack.core.library import Library
from darspack.core.importer import import_file
from darspack.core import db
from darspack.ui import dialogs, main_window as mw_module


def test_trash_empty_library(tmp_path):
    with Library(tmp_path / "lib") as lib:
        assert lib.list_trash() == []
        assert lib.empty_trash() == {"deleted": 0, "failed": 0,
                                     "failed_names": []}


def test_trash_restore_and_empty(tmp_path, qapp, monkeypatch):
    monkeypatch.setattr(mw_module.QMessageBox, "question", lambda *args, **kw: QMessageBox.Yes)
    win = mw_module.MainWindow(tmp_path / "lib",
                               {"language": "fa", "font_size": 10,
                                "library": str(tmp_path / "lib")},
                               tmp_path / "settings.json")
    try:
        f1 = tmp_path / "sample_math.pdf"
        f1.write_bytes(b"%PDF-math")
        import_file(win.lib, f1)

        row = win.lib.conn.execute("SELECT id, stored_name, imported_at FROM files").fetchone()
        assert row is not None
        file_id = row["id"]
        original_imported_at = row["imported_at"]

        # Add tags to the file
        t1 = db.get_or_create(win.lib.conn, "tags", "امتحان")
        t2 = db.get_or_create(win.lib.conn, "tags", "مهم")
        with win.lib.conn:
            win.lib.conn.execute("INSERT INTO file_tags (file_id, tag_id) VALUES (?, ?)", (file_id, t1))
            win.lib.conn.execute("INSERT INTO file_tags (file_id, tag_id) VALUES (?, ?)", (file_id, t2))

        # 1. Delete file using delete_file / delete_selected_files
        win.delete_file(file_id)

        # File is gone from catalog and file_tags cascaded
        assert win.lib.conn.execute("SELECT COUNT(*) c FROM files").fetchone()["c"] == 0
        assert win.lib.conn.execute("SELECT COUNT(*) c FROM file_tags").fetchone()["c"] == 0

        # Trash contains file and sidecar with tags and imported_at
        trash_items = win.lib.list_trash()
        assert len(trash_items) == 1
        assert trash_items[0]["original_name"] == "sample_math.pdf"
        assert set(trash_items[0]["meta"].get("tags", [])) == {"امتحان", "مهم"}
        assert trash_items[0]["meta"].get("imported_at") == original_imported_at

        # 2. Restore file
        trash_name = trash_items[0]["trash_name"]
        res = win.lib.restore_trash_file(trash_name)
        assert res["original_name"] == "sample_math.pdf"

        # Catalog has restored file with original imported_at and tags restored!
        restored_row = win.lib.conn.execute("SELECT * FROM files WHERE id=?", (res["id"],)).fetchone()
        assert restored_row is not None
        assert restored_row["imported_at"] == original_imported_at

        restored_tags = [
            r[0] for r in win.lib.conn.execute(
                "SELECT t.name FROM tags t JOIN file_tags ft ON ft.tag_id=t.id WHERE ft.file_id=?",
                (res["id"],)
            ).fetchall()
        ]
        assert set(restored_tags) == {"امتحان", "مهم"}
        assert len(win.lib.list_trash()) == 0

        # 3. Test empty_trash
        new_row = win.lib.conn.execute("SELECT id FROM files").fetchone()
        win.delete_file(new_row["id"])
        assert len(win.lib.list_trash()) == 1

        cleared = win.lib.empty_trash()
        assert cleared["deleted"] == 1 and cleared["failed"] == 0
        assert len(win.lib.list_trash()) == 0
    finally:
        win.lib.close()
        win.close()
        win.deleteLater()
        QApplication.processEvents()


def test_trash_restore_name_collision(tmp_path, qapp, monkeypatch):
    monkeypatch.setattr(mw_module.QMessageBox, "question", lambda *args, **kw: QMessageBox.Yes)
    win = mw_module.MainWindow(tmp_path / "lib",
                               {"language": "fa", "font_size": 10,
                                "library": str(tmp_path / "lib")},
                               tmp_path / "settings.json")
    try:
        f1 = tmp_path / "sample.pdf"
        f1.write_bytes(b"%PDF-1")
        import_file(win.lib, f1)

        row = win.lib.conn.execute("SELECT id, stored_name FROM files").fetchone()
        stored_name = row["stored_name"]
        win.delete_file(row["id"])

        # Re-create a file in files/ with the same stored_name
        collision_file = win.lib.files_dir / stored_name
        collision_file.write_bytes(b"%PDF-collision")

        # Restore from trash
        trash_item = win.lib.list_trash()[0]
        res = win.lib.restore_trash_file(trash_item["trash_name"])

        # Restored file is renamed with ~1
        assert res["stored_name"] != stored_name
        assert "~1" in res["stored_name"]
        assert (win.lib.files_dir / res["stored_name"]).exists()
        assert collision_file.exists()  # existing file was preserved!
    finally:
        win.lib.close()
        win.close()
        win.deleteLater()
        QApplication.processEvents()


def test_trash_dialog_ui(tmp_path, qapp, monkeypatch):
    monkeypatch.setattr(mw_module.QMessageBox, "question", lambda *args, **kw: QMessageBox.Yes)
    win = mw_module.MainWindow(tmp_path / "lib",
                               {"language": "fa", "font_size": 10,
                                "library": str(tmp_path / "lib")},
                               tmp_path / "settings.json")
    try:
        # 1. TrashDialog when empty
        dlg = dialogs.TrashDialog(win, win.lib)
        assert dlg.table.editTriggers() == QTableWidget.NoEditTriggers
        assert not dlg.empty_label.isHidden()
        assert not dlg.btn_restore.isEnabled()

        # No selection test
        info_called = []
        monkeypatch.setattr(dialogs.QMessageBox, "information", lambda *args, **kw: info_called.append(True))
        dlg._restore_selected()
        assert len(info_called) == 1
        dlg.close()

        # 2. Add file and delete to populate trash
        f1 = tmp_path / "exam1.pdf"
        f1.write_bytes(b"%PDF-exam")
        import_file(win.lib, f1)
        fid = win.lib.conn.execute("SELECT id FROM files").fetchone()["id"]
        win.delete_file(fid)

        dlg2 = dialogs.TrashDialog(win, win.lib)
        assert dlg2.empty_label.isHidden()
        assert dlg2.table.rowCount() == 1
        assert dlg2.btn_restore.isEnabled()

        # Select row and restore
        dlg2.table.selectAll()
        dlg2._restore_selected()
        assert dlg2.restored_any is True
        assert dlg2.table.rowCount() == 0
        dlg2.close()

        # Verify back in catalog
        assert win.lib.conn.execute("SELECT COUNT(*) c FROM files").fetchone()["c"] == 1
    finally:
        win.lib.close()
        win.close()
        win.deleteLater()
        QApplication.processEvents()


def test_empty_trash_commits_log_and_allows_immediate_backup(tmp_path):
    """empty_trash() must commit its activity log row so subsequent
    backup_library(lib, ...) does not deadlock on an open transaction."""
    import json
    from darspack.core.backup import backup_library

    with Library(tmp_path / "lib") as lib:
        keep = tmp_path / "keep.pdf"
        keep.write_bytes(b"keep-bytes")
        import_file(lib, keep)
        victim = tmp_path / "victim.pdf"
        victim.write_bytes(b"victim-bytes")
        res = import_file(lib, victim)
        lib.move_to_trash(res.file_id)

        out = lib.empty_trash()
        assert out["deleted"] == 1
        assert not lib.conn.in_transaction

        backup_zip = tmp_path / "after-empty.zip"
        info = backup_library(lib, backup_zip)
        assert info["count"] == 1

        # Restore should also ignore invalid kind and empty-normalized tags
        gone = tmp_path / "badmeta.pdf"
        gone.write_bytes(b"badmeta-bytes")
        r2 = import_file(lib, gone)
        tr = lib.move_to_trash(r2.file_id)
        meta_p = lib.trash_meta_dir / f"{tr['trash_name']}.json"
        meta = json.loads(meta_p.read_text(encoding="utf-8"))
        meta["kind"] = "nonexistent-kind"
        meta["tags"] = ["---", "جزوه", "   "]
        meta_p.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")

        restored = lib.restore_trash_file(tr["trash_name"])
        row = lib.conn.execute("SELECT kind FROM files WHERE id=?", (restored["id"],)).fetchone()
        assert row["kind"] is None
        null_tags = lib.conn.execute("SELECT COUNT(*) c FROM file_tags WHERE tag_id IS NULL").fetchone()["c"]
        assert null_tags == 0


# --- crash-audit regressions (2026-11-28) -----------------------------------

def test_hostile_trash_sidecar_cannot_crash_restore(tmp_path):
    """A hand-edited/truncated .trash_meta sidecar can hold values whose
    mere SQLite binding used to raise (dict into an INTEGER column,
    int beyond 64 bits, non-str subject name)."""
    with Library(tmp_path / "lib") as lib:
        src = tmp_path / "sidecar.pdf"
        src.write_bytes(b"sidecar-content")
        r = import_file(lib, src)
        trash = lib.move_to_trash(r.file_id)["trash_name"]
        # rewrite the sidecar with hostile values
        meta_path = lib.trash_meta_dir / f"{trash}.json"
        meta_path.write_text(
            '{"original_name": "ok.pdf", "stored_name": "000001.pdf",'
            ' "subject_name": 5, "chapter": {"a": 1}, "lesson": 1e400,'
            ' "school_year": 1405, "note": {"x": 1}, "tags": ["تست"]}',
            encoding="utf-8")
        out = lib.restore_trash_file(trash)
        row = lib.conn.execute(
            "SELECT chapter, lesson, school_year, note, subject_id FROM files"
            " WHERE id=?", (out["id"],)).fetchone()
        assert row["chapter"] is None and row["lesson"] is None
        assert row["school_year"] is None
        assert row["note"] == ""
        # subject_name was a non-str → no subject was created from it
        assert row["subject_id"] is None


def test_list_trash_survives_non_dict_and_non_string_meta(tmp_path):
    """A sidecar holding a JSON array crashed list_trash on .get, and a
    numeric deleted_at crashed the sort (mixed types)."""
    with Library(tmp_path / "lib") as lib:
        lib.trash_dir.mkdir(parents=True)
        lib.trash_meta_dir.mkdir(parents=True)
        (lib.trash_dir / "a.pdf").write_bytes(b"a")
        (lib.trash_meta_dir / "a.pdf.json").write_text("[1, 2, 3]",
                                                        encoding="utf-8")
        (lib.trash_dir / "b.pdf").write_bytes(b"b")
        (lib.trash_meta_dir / "b.pdf.json").write_text(
            '{"original_name": "b.pdf", "deleted_at": 5}',
            encoding="utf-8")
        items = lib.list_trash()
        assert {i["trash_name"] for i in items} == {"a.pdf", "b.pdf"}
        assert items[0]["deleted_at"] == "5"


def test_move_to_trash_keeps_row_when_move_fails(tmp_path, monkeypatch):
    """A file locked by another program (open PDF viewer) must fail the
    delete cleanly: the row stays, no sidecar is left behind."""
    import os
    with Library(tmp_path / "lib") as lib:
        src = tmp_path / "locked.pdf"
        src.write_bytes(b"locked-content")
        r = import_file(lib, src)
        stored = lib.stored_path(
            lib.conn.execute(
                "SELECT * FROM files WHERE id=?", (r.file_id,)).fetchone())

        real_replace = os.replace

        def locked_replace(src_path, dst_path, *a, **kw):
            if str(src_path) == str(stored):
                raise PermissionError("open in another program")
            return real_replace(src_path, dst_path, *a, **kw)

        monkeypatch.setattr("darspack.core.library.os.replace", locked_replace)
        import pytest as _pytest
        with _pytest.raises(PermissionError):
            lib.move_to_trash(r.file_id)
        # catalog row untouched, no stray sidecar in .trash_meta
        assert lib.conn.execute(
            "SELECT COUNT(*) c FROM files").fetchone()["c"] == 1
        assert list(lib.trash_meta_dir.glob("*.json")) == []
        assert list(lib.trash_dir.iterdir()) == []


def test_move_to_trash_restores_bytes_when_catalog_delete_fails(
        tmp_path, monkeypatch):
    """A busy database during the catalog DELETE must not strand a
    catalogued file in .trash/: the file goes back to files/ and its
    sidecar is removed so the row and its bytes agree again."""
    import sqlite3

    with Library(tmp_path / "lib") as lib:
        src = tmp_path / "doc.pdf"
        src.write_bytes(b"precious")
        r = import_file(lib, src)
        stored = lib.stored_path(
            lib.conn.execute(
                "SELECT * FROM files WHERE id=?", (r.file_id,)).fetchone())

        class LockedConn:
            """Fail only the catalog DELETE; forward everything else."""

            def __init__(self, real):
                self._real = real

            def execute(self, sql, *a, **kw):
                if isinstance(sql, str) and sql.startswith("DELETE FROM files"):
                    raise sqlite3.OperationalError("database is locked")
                return self._real.execute(sql, *a, **kw)

            def __getattr__(self, name):
                return getattr(self._real, name)

            def __enter__(self):
                return self._real.__enter__()

            def __exit__(self, *exc):
                return self._real.__exit__(*exc)

        monkeypatch.setattr(lib, "conn", LockedConn(lib.conn))
        with pytest.raises(sqlite3.OperationalError):
            lib.move_to_trash(r.file_id)
        assert lib.conn.execute(
            "SELECT COUNT(*) c FROM files").fetchone()["c"] == 1
        assert stored.is_file() and stored.read_bytes() == b"precious"
        assert list(lib.trash_dir.iterdir()) == []
        assert list(lib.trash_meta_dir.iterdir()) == []


def _trash_three(lib, tmp_path):
    """Import three files and trash them all; return their trash names."""
    names = []
    for i in (1, 2, 3):
        src = tmp_path / f"doc{i}.pdf"
        src.write_bytes(f"doc-{i}".encode())
        r = import_file(lib, src)
        names.append(lib.move_to_trash(r.file_id)["trash_name"])
    return names


def test_delete_trash_files_removes_only_selected(tmp_path):
    with Library(tmp_path / "lib") as lib:
        names = _trash_three(lib, tmp_path)
        # duplicates in the selection are purged (and counted) once
        out = lib.delete_trash_files([names[0], names[0], names[2]])
        assert out == {"deleted": 2, "failed": 0, "failed_names": []}
        assert [i["trash_name"] for i in lib.list_trash()] == [names[1]]
        assert not (lib.trash_dir / names[0]).exists()
        assert not (lib.trash_dir / names[2]).exists()
        assert (lib.trash_dir / names[1]).is_file()
        for gone in (names[0], names[2]):
            assert not (lib.trash_meta_dir / f"{gone}.json").exists()
        assert (lib.trash_meta_dir / f"{names[1]}.json").is_file()
        # logged once, committed — a backup right after must not deadlock
        assert not lib.conn.in_transaction
        rows = list(lib.conn.execute(
            "SELECT detail FROM activity_log WHERE action='delete_trash'"))
        assert len(rows) == 1 and rows[0]["detail"].startswith("2 files")


def test_delete_trash_files_empty_and_unknown_selection_is_noop(tmp_path):
    with Library(tmp_path / "lib") as lib:
        names = _trash_three(lib, tmp_path)
        for selection in ([], None, ["ghost.pdf", "..", ".", ""]):
            assert lib.delete_trash_files(selection) == {
                "deleted": 0, "failed": 0, "failed_names": []}
        assert {i["trash_name"] for i in lib.list_trash()} == set(names)
        assert lib.conn.execute(
            "SELECT COUNT(*) c FROM activity_log"
            " WHERE action='delete_trash'").fetchone()["c"] == 0


def test_delete_trash_files_neutralizes_path_traversal(tmp_path):
    with Library(tmp_path / "lib") as lib:
        names = _trash_three(lib, tmp_path)
        outside = tmp_path / "escape.pdf"
        outside.write_bytes(b"outside")
        out = lib.delete_trash_files([f"../{outside.name}"])
        # the basename inside .trash does not exist: nothing counted,
        # and the file outside the library is untouched
        assert out == {"deleted": 0, "failed": 0, "failed_names": []}
        assert outside.is_file()
        assert {i["trash_name"] for i in lib.list_trash()} == set(names)


def test_delete_trash_files_reports_locked_file_and_keeps_rest(tmp_path, monkeypatch):
    from pathlib import Path as _Path
    with Library(tmp_path / "lib") as lib:
        names = _trash_three(lib, tmp_path)
        locked = lib.trash_dir / names[1]
        real_unlink = _Path.unlink

        def fake_unlink(self, missing_ok=False):
            if self == locked:
                raise PermissionError("open in another program")
            return real_unlink(self, missing_ok=missing_ok)

        monkeypatch.setattr(_Path, "unlink", fake_unlink)
        out = lib.delete_trash_files(names[:2])
        assert out["deleted"] == 1 and out["failed"] == 1
        assert out["failed_names"] == [names[1]]
        # locked file and its sidecar stay listed; the unselected third
        # file is untouched either way
        assert {i["trash_name"] for i in lib.list_trash()} == {names[1], names[2]}
        assert (lib.trash_meta_dir / f"{names[1]}.json").is_file()
        assert not lib.conn.in_transaction


def test_trash_dialog_deletes_only_selected_files(tmp_path, qapp, monkeypatch):
    with Library(tmp_path / "lib") as lib:
        # empty dialog: the permanent-delete button starts disabled
        dlg = dialogs.TrashDialog(None, lib)
        assert not dlg.btn_delete_selected.isEnabled()
        dlg.close()

        names = _trash_three(lib, tmp_path)
        dlg = dialogs.TrashDialog(None, lib)
        assert dlg.btn_delete_selected.isEnabled()

        info_shown = []
        monkeypatch.setattr(
            dialogs.QMessageBox, "information",
            lambda *a, **kw: info_shown.append(a[2] if len(a) > 2 else ""))
        answers = iter([QMessageBox.No, QMessageBox.Yes])
        monkeypatch.setattr(
            dialogs.QMessageBox, "question",
            lambda *a, **kw: next(answers))

        # nothing selected: told so, nothing deleted, no confirmation asked
        dlg._delete_selected_permanently()
        from darspack.i18n import tr
        assert info_shown == [tr("trash_delete_no_selection")]
        assert len(lib.list_trash()) == 3

        # confirm says No: the selection survives untouched
        dlg.table.selectRow(0)
        dlg._delete_selected_permanently()
        assert len(lib.list_trash()) == 3
        dlg.table.clearSelection()

        # select only the first row, confirm Yes: only it is purged
        dlg.table.selectRow(0)
        first_name = dlg.table.item(0, 0).data(Qt.UserRole)
        assert first_name in names
        dlg._delete_selected_permanently()
        remaining = {i["trash_name"] for i in lib.list_trash()}
        assert remaining == set(names) - {first_name}
        assert dlg.table.rowCount() == 2
        assert info_shown[-1] == tr("trash_delete_done").format(i18n.num(1))
        dlg.close()


def test_trash_dialog_delete_selected_reports_busy_database(tmp_path, qapp, monkeypatch):
    """Same lock guard as _empty_trash: a busy database must warn with
    the delete-specific message instead of reaching the crash dialog."""
    import sqlite3 as _sq
    with Library(tmp_path / "lib") as lib:
        _trash_three(lib, tmp_path)

        def busy(self, trash_names):
            raise _sq.OperationalError("database is locked")

        monkeypatch.setattr(type(lib), "delete_trash_files", busy)
        monkeypatch.setattr(dialogs.QMessageBox, "question",
                            staticmethod(lambda *a, **kw: QMessageBox.Yes))
        shown = []
        monkeypatch.setattr(dialogs.QMessageBox, "warning",
                            staticmethod(
                                lambda *a, **kw: shown.append(a[2] if len(a) > 2 else "")))
        dlg = dialogs.TrashDialog(None, lib)
        dlg.table.selectRow(0)
        dlg._delete_selected_permanently()
        from darspack.i18n import tr
        assert shown == [tr("trash_delete_failed")]
        assert len(lib.list_trash()) == 3
        dlg.close()
