"""Audit regressions for the UI: error text, caps, guards, restart
sequencing, feedback wiring, accessibility, and dialog safeguards."""
import json
import sqlite3
import zipfile
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from darspack import i18n
from darspack.core.importer import import_file
from darspack.core.library import Library
from darspack.i18n import tr


def _wait_signal(signal, timeout=30):
    from PySide6.QtCore import QEventLoop, QTimer
    loop = QEventLoop()
    timer = QTimer()
    timer.setSingleShot(True)
    timer.timeout.connect(loop.quit)
    signal.connect(loop.quit)
    timer.start(timeout * 1000)
    loop.exec()


def _run_worker(worker, timeout=30):
    from PySide6.QtTest import QSignalSpy

    from darspack.ui.workers import start_worker
    spy = QSignalSpy(worker.done)
    thread = start_worker(worker)
    _wait_signal(worker.done, timeout)
    assert spy.count() > 0, "done never emitted"
    thread.wait(5000)
    return [list(spy.at(i)) for i in range(spy.count())]


@contextmanager
def _window(tmp_path, qapp, files=()):
    """A MainWindow over a fresh library prefilled with `files`."""
    lib = Library(tmp_path / "lib").open()
    for name in files:
        src = tmp_path / name
        src.write_bytes(b"content-" + name.encode("utf-8"))
        import_file(lib, src)
    from darspack.ui import main_window as mw
    win = mw.MainWindow(lib.root,
                        {"language": "fa", "font_size": 10,
                         "library": str(lib.root)},
                        tmp_path / "settings.json")
    try:
        yield win, lib
    finally:
        win.close()
        win.lib.close()
        win.deleteLater()
        qapp.processEvents()


# --- user-facing error text ---------------------------------------------------

def test_user_error_text_maps_types_without_leaking():
    from darspack.ui.user_errors import user_error_text
    assert user_error_text(PermissionError("denied")) == tr("err_permission")
    assert user_error_text(FileNotFoundError("x")) == tr("err_file_not_found")
    assert user_error_text(
        sqlite3.OperationalError("database is locked")) == tr("err_db_busy")
    assert user_error_text(zipfile.BadZipFile("bad")) == tr("err_bad_package")
    text = user_error_text(RuntimeError("secret-detail"))
    assert text == tr("err_unexpected")
    assert "secret" not in text and "RuntimeError" not in text
    assert user_error_text("some worker string") == tr("err_unexpected")


def test_executable_suffix_detection():
    from darspack.ui.user_errors import needs_open_confirmation
    for name in ("a.exe", "b.MSI", "c.bat", "d.cmd", "e.ps1", "f.com",
                 "g.scr", "h.jar", "i.hta", "j.lnk"):
        assert needs_open_confirmation(name), name
    for name in ("a.pdf", "b.png", "c.zip", "noext"):
        assert not needs_open_confirmation(name), name


def test_atomic_write_replaces_and_cleans_up_on_failure(tmp_path, monkeypatch):
    import os

    from darspack.ui.user_errors import atomic_write_text
    target = tmp_path / "settings.json"
    atomic_write_text(target, "one")
    atomic_write_text(target, "two")
    assert target.read_text(encoding="utf-8") == "two"
    assert [p.name for p in tmp_path.iterdir()] == ["settings.json"]

    def boom(*a, **k):
        raise OSError("disk gone")
    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError):
        atomic_write_text(target, "three")
    assert target.read_text(encoding="utf-8") == "two"     # old file intact
    assert [p.name for p in tmp_path.iterdir()] == ["settings.json"]


def test_package_space_guard_refuses_oversized(tmp_path, monkeypatch):
    import shutil
    from darspack.ui.user_errors import (
        check_package_space, NotEnoughSpaceError)
    pkg = tmp_path / "pkg.zip"
    with zipfile.ZipFile(pkg, "w") as zf:
        zf.writestr("files/a.pdf", b"x" * 5000)
    monkeypatch.setattr(
        shutil, "disk_usage",
        lambda p: SimpleNamespace(total=10**9, used=0, free=100))
    with pytest.raises(NotEnoughSpaceError) as caught:
        check_package_space(pkg, tmp_path)
    assert caught.value.needed >= 5000 and caught.value.free == 100
    monkeypatch.setattr(
        shutil, "disk_usage",
        lambda p: SimpleNamespace(total=10**9, used=0, free=10**9))
    assert check_package_space(pkg, tmp_path) >= 5000


def test_strip_package_prefix_and_zip_suffix():
    from darspack.ui.user_errors import ensure_zip_suffix, strip_package_prefix
    assert strip_package_prefix("001 - جزوه.pdf") == "جزوه.pdf"
    assert strip_package_prefix("12-file.pdf") == "file.pdf"
    assert strip_package_prefix("plain.pdf") == "plain.pdf"
    assert strip_package_prefix("123.pdf") == "123.pdf"
    assert ensure_zip_suffix("a") == "a.zip"
    assert ensure_zip_suffix("a.zip") == "a.zip"
    assert ensure_zip_suffix("a.ZIP") == "a.ZIP"
    assert ensure_zip_suffix("a.tar") == "a.tar.zip"


def test_cap_size_to_screen_math():
    from darspack.ui.user_errors import cap_size_to_screen
    w, h, mw_, mh = cap_size_to_screen(4000, 3000, 2000, 1500, 1000, 800)
    assert (w, h, mw_, mh) == (950, 736, 950, 736)
    assert cap_size_to_screen(500, 400, 300, 200, 1920, 1080) == (500, 400, 300, 200)


# --- workers ------------------------------------------------------------------

def test_package_extract_worker_strips_prefix_and_remaps(tmp_path, qapp):
    import shutil

    from darspack.ui.workers import PackageExtractWorker
    pkg = tmp_path / "pkg.zip"
    with zipfile.ZipFile(pkg, "w") as zf:
        zf.writestr("manifest.json", "{}")
        zf.writestr("files/001 - a.pdf", b"aaa")
        zf.writestr("files/002 - b.pdf", b"bbb")
    metas = {"001 - a.pdf": {"kind": "جزوه"}, "002 - b.pdf": {"kind": "کاربرگ"}}
    worker = PackageExtractWorker(pkg, metas)
    received = _run_worker(worker)
    result = received[0][0]
    try:
        assert "tmp" in result
        files_dir = Path(result["tmp"]) / "files"
        assert sorted(p.name for p in files_dir.iterdir()) == ["a.pdf", "b.pdf"]
        assert result["metas"] == {"a.pdf": {"kind": "جزوه"},
                                   "b.pdf": {"kind": "کاربرگ"}}
    finally:
        shutil.rmtree(result["tmp"], ignore_errors=True)


def test_package_extract_worker_refuses_oversized(tmp_path, qapp, monkeypatch):
    import shutil

    from darspack.ui.workers import PackageExtractWorker
    pkg = tmp_path / "pkg.zip"
    with zipfile.ZipFile(pkg, "w") as zf:
        zf.writestr("files/big.pdf", b"x" * 5000)
    monkeypatch.setattr(
        shutil, "disk_usage",
        lambda p: SimpleNamespace(total=10**9, used=0, free=10))
    worker = PackageExtractWorker(pkg, {})
    result = _run_worker(worker)[0][0]
    assert "error" in result and result["error"]


def test_search_worker_returns_rows_total_and_generation(tmp_path, qapp):
    from darspack.ui.workers import SearchWorker
    with Library(tmp_path / "lib") as lib:
        for i in range(3):
            src = tmp_path / f"f{i}.pdf"
            src.write_bytes(b"data-%d" % i)
            import_file(lib, src)
    worker = SearchWorker(str(tmp_path / "lib"), 7, query="", limit=2000)
    rows, total, generation = _run_worker(worker)[0]
    assert generation == 7 and total == 3 and len(rows) == 3
    assert isinstance(rows[0], dict)


def test_stats_and_duplicates_workers_distinguish_error_from_cancel(
        tmp_path, qapp, monkeypatch):
    import darspack.ui.workers as workers_mod

    from darspack.ui.workers import DuplicatesWorker, StatsWorker

    def boom(root):
        raise RuntimeError("catalog gone")
    monkeypatch.setattr(workers_mod.Library, "for_background",
                        staticmethod(boom))
    for cls in (StatsWorker, DuplicatesWorker):
        payloads = []
        worker = cls(str(tmp_path / "lib"))
        worker.done.connect(lambda v: payloads.append(v))
        worker.run()
        assert payloads == [{"error": tr("err_unexpected")}], cls.__name__
        cancelled = []
        worker2 = cls(str(tmp_path / "lib"))
        worker2.done.connect(lambda v: cancelled.append(v))
        worker2.cancel()
        worker2.run()
        assert cancelled == [None], cls.__name__


# --- restart sequencing ---------------------------------------------------------

def test_restart_application_order_release_quit_spawn():
    from darspack.ui.app import restart_application
    order = []
    result = restart_application(
        spawn=lambda: order.append("spawn") or True,
        release=lambda: order.append("release"),
        quit_app=lambda: order.append("quit"))
    assert result is True
    assert order == ["release", "quit", "spawn"]


def test_restart_application_spawn_failure_is_false():
    from darspack.ui.app import restart_application
    order = []

    def bad_spawn():
        order.append("spawn")
        raise RuntimeError("no process")
    result = restart_application(
        spawn=bad_spawn, release=lambda: order.append("release"),
        quit_app=lambda: order.append("quit"))
    assert result is False
    assert order == ["release", "quit", "spawn"]


# --- theme contrast -------------------------------------------------------------

def test_faint_and_placeholder_pass_contrast_everywhere():
    from darspack.ui import theme

    def lum(h):
        v = h.lstrip("#")
        c = [int(v[i:i + 2], 16) / 255 for i in (0, 2, 4)]
        c = [x / 12.92 if x <= 0.03928 else ((x + 0.055) / 1.055) ** 2.4
             for x in c]
        return 0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2]

    def ratio(a, b):
        hi, lo = sorted((lum(a), lum(b)), reverse=True)
        return (hi + 0.05) / (lo + 0.05)

    for name, palette in theme.THEMES.items():
        for fg in ("faint", "placeholder"):
            for bg in ("bg", "surface"):
                assert ratio(palette[fg], palette[bg]) >= 4.5, (
                    name, fg, bg, palette[fg])


def test_reduced_motion_predicate(monkeypatch):
    from darspack.ui import motion
    monkeypatch.setattr(motion, "_win32_reduced_motion", lambda: True)
    assert motion.reduced_motion() is True
    assert motion.animations_enabled() is False
    monkeypatch.setattr(motion, "_win32_reduced_motion", lambda: False)
    monkeypatch.setenv("DARSPACK_NO_MOTION", "1")
    assert motion.reduced_motion() is True


# --- settings atomicity -----------------------------------------------------------

def test_settings_failed_write_leaves_live_settings_unchanged(
        tmp_path, qapp, monkeypatch):
    from PySide6.QtWidgets import QDialog, QMessageBox

    from darspack.ui import dialogs
    lib_dir = tmp_path / "lib"
    lib_dir.mkdir()
    settings = {"language": "fa", "font_size": 10, "library": str(lib_dir)}
    original = dict(settings)
    path = tmp_path / "settings.json"
    dlg = dialogs.SettingsDialog(None, settings, path)
    dlg.lang.setCurrentIndex(1)                 # would switch to English
    warned = []
    monkeypatch.setattr(QMessageBox, "warning",
                        lambda *a, **k: warned.append(a))

    def boom(*a, **k):
        raise OSError("read-only")
    monkeypatch.setattr(dialogs, "atomic_write_text", boom)
    dlg._save()
    assert warned                                # told, not silently accepted
    assert settings == original                  # live dict untouched
    assert not path.exists()
    assert dlg.result() != QDialog.DialogCode.Accepted
    dlg.deleteLater()


# --- feedback wiring --------------------------------------------------------------

def _feedback_parent(lib):
    from PySide6.QtWidgets import QWidget
    parent = QWidget()
    parent.lib = lib
    return parent


def _flush_widget(widget, qapp):
    """deleteLater + flush deferred deletions inside the test (the
    suite's documented guard against pending deletions firing later
    with Python wrappers gone)."""
    from PySide6.QtCore import QCoreApplication, QEvent
    widget.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    qapp.processEvents()


def test_feedback_destination_and_disabled_endpoint(tmp_path, qapp):
    from darspack.ui.dialogs import FeedbackDialog
    lib = Library(tmp_path / "lib").open()
    parent = _feedback_parent(lib)
    try:
        dlg = FeedbackDialog(parent, {
            "feedback_enabled": True,
            "feedback_endpoint": "https://formspree.io/f/abc"})
        assert "formspree.io" in dlg.destination_label.text()
        assert dlg._endpoint() == "https://formspree.io/f/abc"
        _flush_widget(dlg, qapp)

        off = FeedbackDialog(parent, {
            "feedback_enabled": False,
            "feedback_endpoint": "https://example.test/fb"})
        assert off._endpoint() == ""
        assert off.destination_label.text() == tr("fb_local_only")
        _flush_widget(off, qapp)
    finally:
        lib.close()


def test_feedback_resubmit_of_same_entry_does_not_requeue(
        tmp_path, qapp, monkeypatch):
    from darspack.ui import dialogs
    from darspack.ui.dialogs import FeedbackDialog, build_feedback_payload
    lib = Library(tmp_path / "lib").open()
    parent = _feedback_parent(lib)
    try:
        dlg = FeedbackDialog(parent, {
            "feedback_enabled": True,
            "feedback_endpoint": "https://example.test/fb"})
        dlg.message.setPlainText("پیام آزمایشی")
        payload = build_feedback_payload(0, dlg.category.currentData(),
                                         "پیام آزمایشی", "")
        dlg._submitted = True
        dlg._last_payload = payload
        saved, posted = [], []
        monkeypatch.setattr(dialogs, "save_feedback",
                            lambda *a, **k: saved.append(a))
        monkeypatch.setattr(dlg, "_start_post",
                            lambda p, from_chain=False: posted.append(p))
        dlg._submit()
        assert posted == [payload]               # retry of the same entry
        assert saved == []                       # not saved/queued twice
        _flush_widget(dlg, qapp)
    finally:
        lib.close()


def test_drop_pending_removes_only_first_match(tmp_path):
    from darspack.ui.dialogs import (
        _feedback_dir, build_feedback_payload, drop_pending, load_pending,
        queue_pending,
    )
    lib = Library(tmp_path / "lib").open()
    parent = SimpleNamespace(lib=lib)
    try:
        payload = build_feedback_payload(5, "fb_cat_bug", "همان پیام", "")
        assert queue_pending(parent, payload, mirrored=True)
        assert queue_pending(parent, payload, mirrored=False)
        removed = drop_pending(parent, payload)
        assert len(removed) == 1 and removed[0]["mirrored"] is True
        remaining = load_pending(parent)
        assert len(remaining) == 1 and remaining[0]["mirrored"] is False
        # Storage is the per-user app-data folder, outside the library.
        from darspack.feedback_config import feedback_storage_dir
        assert _feedback_dir(parent) == feedback_storage_dir()
        assert lib.root not in _feedback_dir(parent).parents
    finally:
        lib.close()


# --- classify / metadata ------------------------------------------------------------

def test_make_kind_combo_preserves_out_of_vocab_value():
    from darspack.ui.dialogs import (
        KIND_VALUES, make_kind_combo, validated_kind)
    combo = make_kind_combo("نوع قدیمی")
    assert combo.currentText() == "نوع قدیمی"
    assert "نوع قدیمی" in [combo.itemText(i) for i in range(combo.count())]
    assert validated_kind("نوع قدیمی", "نوع قدیمی") == "نوع قدیمی"
    assert validated_kind("اختراع من", "جزوه") is None
    assert validated_kind("نمونه سوال", "جزوه") == "نمونه‌سوال"
    assert KIND_VALUES[0] == "جزوه"


def test_metadata_spinboxes_do_not_clamp_at_40(tmp_path, qapp):
    from darspack.ui.dialogs import MetadataDialog
    with Library(tmp_path / "lib") as lib:
        src = tmp_path / "a.pdf"
        src.write_bytes(b"x")
        result = import_file(lib, src)
        dlg = MetadataDialog(None, lib, result.file_id)
        try:
            assert dlg.chapter.maximum() >= 999
            assert dlg.lesson.maximum() >= 999
            dlg.chapter.setValue(55)
            assert dlg.chapter.value() == 55     # typed value not clamped
        finally:
            dlg.deleteLater()


def test_classify_paging_caps_rendered_rows(tmp_path, qapp):
    from darspack.ui.dialogs import ClassifyDialog
    with Library(tmp_path / "lib") as lib:
        ids = []
        for i in range(105):
            src = tmp_path / f"f{i:03d}.pdf"
            src.write_bytes(b"content-%d" % i)
            ids.append(import_file(lib, src).file_id)
        dlg = ClassifyDialog(None, lib, ids)
        try:
            assert dlg.table.rowCount() == 100
            assert len(dlg.rows) == 100
            dlg._goto_page(1)
            assert dlg.table.rowCount() == 5
            assert len(dlg.rows) == 5
            assert i18n.num(2) in dlg._page_label.text()
        finally:
            dlg.deleteLater()


def test_classify_dirty_confirm_on_reject(tmp_path, qapp, monkeypatch):
    from PySide6.QtTest import QSignalSpy
    from PySide6.QtWidgets import QMessageBox

    from darspack.ui.dialogs import ClassifyDialog
    with Library(tmp_path / "lib") as lib:
        src = tmp_path / "a.pdf"
        src.write_bytes(b"x")
        fid = import_file(lib, src).file_id
        dlg = ClassifyDialog(None, lib, [fid])
        try:
            assert not dlg._is_dirty()
            dlg.rows[0][1].setCurrentText("فیزیک")
            assert dlg._is_dirty()
            finished = QSignalSpy(dlg.finished)
            monkeypatch.setattr(QMessageBox, "question",
                                lambda *a, **k: QMessageBox.No)
            dlg.reject()
            assert finished.count() == 0         # kept open on «خیر»
            monkeypatch.setattr(QMessageBox, "question",
                                lambda *a, **k: QMessageBox.Yes)
            dlg.reject()
            assert finished.count() == 1
        finally:
            dlg.deleteLater()


def test_classify_cancel_import_counts_partial_failure(
        tmp_path, qapp, monkeypatch):
    from PySide6.QtWidgets import QMessageBox

    from darspack.ui.dialogs import ClassifyDialog
    with Library(tmp_path / "lib") as lib:
        ids = []
        for i in range(3):
            src = tmp_path / f"f{i}.pdf"
            src.write_bytes(b"unique-%d" % i)
            ids.append(import_file(lib, src).file_id)
        real_trash = lib.move_to_trash

        def flaky_trash(file_id):
            if file_id == ids[1]:
                raise OSError("locked")
            return real_trash(file_id)
        # Patch at class level: instance attribute patching is not
        # reliable for bound methods across builds.
        monkeypatch.setattr(Library, "move_to_trash",
                            lambda self, fid: flaky_trash(fid))
        monkeypatch.setattr(QMessageBox, "question",
                            lambda *a, **k: QMessageBox.Yes)
        warned = []
        monkeypatch.setattr(QMessageBox, "warning",
                            lambda *a, **k: warned.append(a))
        dlg = ClassifyDialog(None, lib, ids)
        try:
            dlg._cancel_import()
            assert dlg.import_cancelled is True
            assert dlg.cancelled_count == 2
            assert dlg.cancel_failed_count == 1
            assert warned                        # partial failure is reported
        finally:
            dlg.deleteLater()


def test_core_metadata_update_path_uses_expected(tmp_path, qapp, monkeypatch):
    """When the library offers update_file_metadata, the metadata
    dialog sends only changed fields with the open-time snapshot as
    `expected`; a drift ValueError becomes the reopen message."""
    from PySide6.QtWidgets import QMessageBox

    from darspack.ui.dialogs import MetadataDialog
    with Library(tmp_path / "lib") as lib:
        src = tmp_path / "a.pdf"
        src.write_bytes(b"x")
        fid = import_file(lib, src).file_id
        before = dict(lib.conn.execute(
            "SELECT * FROM files WHERE id=?", (fid,)).fetchone())
        calls = []

        def fake_update(file_id, expected=None, tags=None,
                        expected_tags=None, subject_name=None, **fields):
            calls.append((file_id, expected, fields, tags,
                          expected_tags, subject_name))
            raise ValueError("این رکورد از وقتی خوانده شد تغییر کرده است")
        monkeypatch.setattr(lib, "update_file_metadata", fake_update,
                            raising=False)
        dlg = MetadataDialog(None, lib, fid)
        try:
            dlg.chapter.setValue(3)
            warned = []
            monkeypatch.setattr(QMessageBox, "warning",
                                lambda *a, **k: warned.append(a))
            dlg._save()
            # only the changed field rides along (blank kind is
            # unchanged), expected carries its open-time value, and
            # tags+their snapshot travel in the same core call
            assert calls and calls[0][2] == {"chapter": 3}
            assert calls[0][1] == {"chapter": before["chapter"]}
            assert calls[0][3] == [] and calls[0][4] == []
            assert warned and tr("err_changed_elsewhere") in warned[0][2]
        finally:
            dlg.deleteLater()


# --- main window -------------------------------------------------------------------

def test_card_grid_caps_widgets_and_supports_keyboard(tmp_path, qapp):
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QFrame, QPushButton

    from darspack.ui import main_window as mw
    names = [f"f{i:03d}.pdf" for i in range(205)]
    with _window(tmp_path, qapp, names) as (win, _lib):
        win.show()
        win._set_view_mode("cards")
        qapp.processEvents()
        cards = [w for w in win.card_container.findChildren(QFrame)
                 if w.objectName() == "FileCard"]
        assert len(cards) == mw.CARD_CAP == 200
        more = [b for b in win.card_container.findChildren(QPushButton)
                if b.text().startswith(tr("cards_show_more").split(" (")[0])]
        assert more
        more[0].click()
        qapp.processEvents()
        qapp.processEvents()
        assert len(win._card_widgets) == 205

        opened = []
        orig_open = mw.QDesktopServices.openUrl
        mw.QDesktopServices.openUrl = lambda url: opened.append(url) or True
        try:
            win._card_widgets[0].setFocus()
            ev = SimpleNamespace(key=lambda: Qt.Key_Return,
                                 accept=lambda: None)
            win._card_key_pressed(0, ev)
            assert opened
            ev2 = SimpleNamespace(key=lambda: Qt.Key_Right,
                                  accept=lambda: None)
            win._card_key_pressed(0, ev2)
            qapp.processEvents()
            assert qapp.focusWidget() is win._card_widgets[1]
        finally:
            mw.QDesktopServices.openUrl = orig_open


def test_card_grid_empty_state(tmp_path, qapp):
    from PySide6.QtWidgets import QFrame, QLabel
    with _window(tmp_path, qapp) as (win, _lib):
        win.show()
        win._set_view_mode("cards")
        qapp.processEvents()
        cards = [w for w in win.card_container.findChildren(QFrame)
                 if w.objectName() == "FileCard"]
        labels = [w for w in win.card_container.findChildren(QLabel)
                  if w.objectName() == "CardEmptyState"]
        assert cards == []
        assert labels and labels[0].text() == tr("empty_library")


def test_executable_open_needs_confirmation(tmp_path, qapp, monkeypatch):
    from PySide6.QtWidgets import QMessageBox

    from darspack.ui import main_window as mw
    with _window(tmp_path, qapp, ["a.pdf"]) as (win, _lib):
        opened = []
        monkeypatch.setattr(mw.QDesktopServices, "openUrl",
                            lambda url: opened.append(url) or True)
        target = tmp_path / "setup.exe"
        target.write_bytes(b"MZ")
        monkeypatch.setattr(QMessageBox, "question",
                            lambda *a, **k: QMessageBox.No)
        assert win._open_stored_path(target, "setup.exe") is False
        assert opened == []
        monkeypatch.setattr(QMessageBox, "question",
                            lambda *a, **k: QMessageBox.Yes)
        assert win._open_stored_path(target, "setup.exe") is True
        assert len(opened) == 1
        # A failed openUrl surfaces instead of failing silently.
        monkeypatch.setattr(mw.QDesktopServices, "openUrl", lambda url: False)
        assert win._open_stored_path(tmp_path / "a.pdf", "a.pdf") is False
        assert tr("err_open_failed") in win.statusBar().currentMessage()


def test_backup_button_exists_and_writes_zip(tmp_path, qapp, monkeypatch):
    from PySide6.QtCore import QEventLoop, QTimer
    from PySide6.QtWidgets import QMessageBox

    from darspack.ui import main_window as mw
    monkeypatch.setattr(QMessageBox, "information", lambda *a, **k: None)
    with _window(tmp_path, qapp, ["a.pdf"]) as (win, _lib):
        texts = [a.text() for a in win.packages_menu.actions()]
        assert tr("btn_backup") in texts
        out = tmp_path / "backups" / "my-backup"
        monkeypatch.setattr(
            mw.QFileDialog, "getSaveFileName",
            staticmethod(lambda *a, **k: (str(out), "ZIP")))
        win.create_backup()
        expected_zip = Path(str(out) + ".zip")
        loop = QEventLoop()
        timer = QTimer()
        timer.setInterval(10)
        timer.timeout.connect(
            lambda: loop.quit() if (expected_zip.exists()
                                    and getattr(win, "_backup_thread", None) is None)
            else None)
        deadline = QTimer()
        deadline.setSingleShot(True)
        deadline.timeout.connect(loop.quit)
        timer.start()
        deadline.start(30000)
        loop.exec()
        timer.stop()
        deadline.stop()
        assert expected_zip.exists()
        with zipfile.ZipFile(expected_zip) as zf:
            assert "manifest.json" in zf.namelist()


def test_stats_finished_error_is_not_cancel(tmp_path, qapp, monkeypatch):
    from PySide6.QtWidgets import QMessageBox

    from darspack.ui import dialogs
    with _window(tmp_path, qapp) as (win, _lib):
        win._stats_progress = None
        win._dups_progress = None
        critical = []
        monkeypatch.setattr(QMessageBox, "critical",
                            lambda *a, **k: critical.append(a))
        opened = []
        monkeypatch.setattr(dialogs, "StatsDialog",
                            lambda *a, **k: opened.append(a))
        win._stats_finished({"error": tr("err_unexpected")})
        assert critical and not opened
        win._stats_finished(None)                # cancel: silent
        assert len(critical) == 1 and not opened
        win._duplicates_finished({"error": tr("err_unexpected")})
        assert len(critical) == 2
        win._duplicates_finished(None)
        assert len(critical) == 2


def test_refresh_coalesces_while_search_running(tmp_path, qapp):
    with _window(tmp_path, qapp, ["a.pdf"]) as (win, _lib):
        class Running:
            def isRunning(self):
                return True
        win._search_thread = Running()
        win._search_worker = object()
        win._refresh_pending = None
        before = getattr(win, "_refresh_gen", 0)
        win.refresh()
        assert win._refresh_gen == before + 1
        assert win._refresh_pending == win._filter_snapshot()
        started = []
        win._start_search = lambda snap: started.append(snap)
        win._search_finished([], 0, win._refresh_gen)
        assert len(started) == 1
        assert started[0]["query"] == ""


def test_table_cap_indicator_and_full_filtered_export(
        tmp_path, qapp, monkeypatch):
    from darspack.ui import dialogs
    from darspack.ui import main_window as mw
    with _window(tmp_path, qapp, ["alpha.pdf", "beta.pdf", "gamma.pdf"]) as (
            win, _lib):
        monkeypatch.setattr(mw, "TABLE_CAP", 2)
        win.refresh()
        assert win.count_label.text() == tr("status_files_capped").format(
            shown=i18n.num(2), total=i18n.num(3))
        # Opening Export must not search: it counts only the loaded
        # rows, and the FULL filtered set is resolved at export time.
        win.last_rows = win.last_rows[:1]
        dlg = dialogs.ExportDialog(win, [])
        try:
            assert len(dlg._filtered_ids) == 1     # loaded rows only
            assert sorted(dialogs._parent_filtered_ids(win)) == \
                sorted(win.filtered_file_ids())
            assert len(dialogs._parent_filtered_ids(win)) == 3
        finally:
            dlg.deleteLater()


def test_share_button_text_swaps_and_pin_is_latin(tmp_path, qapp):
    from darspack.ui.dialogs import latin_pin_text
    assert latin_pin_text(123456) == "123456"
    with _window(tmp_path, qapp) as (win, _lib):
        win.share_server = None
        win._update_share_button()
        assert win.share_button.text() == tr("btn_share")
        win.share_server = SimpleNamespace(pin=123456)
        win._update_share_button()
        assert win.share_button.text() == tr("btn_stop_share")
        win.share_server = None                  # clean shutdown below


def test_share_dialog_poll_stops_when_hidden(tmp_path, qapp):
    from PySide6.QtWidgets import QWidget

    from darspack.ui.dialogs import ShareDialog

    class FakeServer:
        pin = "123456"
        port = 8000

        def is_running(self):
            return True

    with Library(tmp_path / "lib") as lib:
        parent = QWidget()
        parent.lib = lib
        parent.refresh = lambda: None
        dlg = ShareDialog(parent, FakeServer(),
                          ["http://192.168.1.5:8000/"], on_close=None)
        try:
            dlg.show()
            qapp.processEvents()
            assert dlg._poll_timer.isActive()
            dlg.hide()
            qapp.processEvents()
            assert not dlg._poll_timer.isActive()
            dlg.show()
            qapp.processEvents()
            assert dlg._poll_timer.isActive()
        finally:
            timer = dlg._poll_timer
            dlg.close()
            parent.deleteLater()
            qapp.processEvents()
            try:
                stopped = not timer.isActive()
            except RuntimeError:
                stopped = True       # timer destroyed with the dialog
            assert stopped


def test_share_dialog_upload_advances_baseline(tmp_path, qapp):
    from PySide6.QtWidgets import QWidget

    from darspack.ui.dialogs import ShareDialog

    class FakeServer:
        pin = "123456"
        port = 8000

        def is_running(self):
            return True

    with Library(tmp_path / "lib") as lib:
        src = tmp_path / "a.pdf"
        src.write_bytes(b"x")
        import_file(lib, src)
        parent = QWidget()
        parent.lib = lib
        refreshed = []
        parent.refresh = lambda: refreshed.append(1)
        dlg = ShareDialog(parent, FakeServer(),
                          ["http://192.168.1.5:8000/"], on_close=None)
        try:
            assert dlg._file_count_at_start == 1
            src2 = tmp_path / "b.pdf"
            src2.write_bytes(b"y")
            import_file(lib, src2)
            dlg._check_files()
            assert refreshed == [1]
            assert dlg._file_count_at_start == 2
            dlg._check_files()                   # no second refresh storm
            assert refreshed == [1]
        finally:
            dlg.hide()
            parent.deleteLater()
            dlg.deleteLater()
            qapp.processEvents()


def test_language_change_offers_restart(tmp_path, qapp, monkeypatch):
    from PySide6.QtWidgets import QMessageBox

    from darspack.ui import dialogs as dialogs_mod
    with _window(tmp_path, qapp) as (win, _lib):
        asked = []

        class FakeSettings:
            def __init__(self, *a, **k):
                pass

            def exec(self):
                win.settings["language"] = (
                    "en" if i18n.language() == "fa" else "fa")
                return True

        monkeypatch.setattr(dialogs_mod, "SettingsDialog", FakeSettings)
        monkeypatch.setattr(
            QMessageBox, "question",
            lambda parent, title, text, *a, **k: asked.append(text)
            or QMessageBox.No)
        win.open_settings()
        assert asked and asked[0] == tr("lang_restart_prompt")
        assert win.statusBar().currentMessage() == tr("lang_restart_later")


def test_chapter_lesson_display_follows_language():
    from darspack.ui.main_window import chapter_lesson_display
    previous = i18n.language()
    try:
        i18n.set_language("fa")
        assert chapter_lesson_display(3, 5) == "فصل ۳ / درس ۵"
        i18n.set_language("en")
        text = chapter_lesson_display(3, 5)
        assert "Chapter" in text and "Lesson" in text
        assert not any("؀" <= ch <= "ۿ" for ch in text)
    finally:
        i18n.set_language(previous)


def test_accessible_names_on_main_controls(tmp_path, qapp):
    from darspack.ui.dialogs import MetadataDialog
    with _window(tmp_path, qapp, ["a.pdf"]) as (win, lib):
        assert win.search_box.accessibleName() == tr("search_placeholder")
        assert win.import_button.accessibleName() == tr("btn_import")
        assert win.share_button.accessibleName() == tr("btn_share")
        fid = lib.conn.execute("SELECT id FROM files").fetchone()["id"]
        dlg = MetadataDialog(None, lib, fid)
        try:
            assert dlg.subject.accessibleName() == tr("meta_subject")
            assert dlg.kind.accessibleName() == tr("meta_kind")
            from PySide6.QtWidgets import QLabel
            buddies = [lab for lab in dlg.findChildren(QLabel)
                       if lab.buddy() is not None]
            assert any(lab.buddy() is dlg.subject for lab in buddies)
        finally:
            dlg.deleteLater()


# --- duplicates / trash / welcome / exam pack --------------------------------------

def test_duplicates_jump_uses_stored_file_id(tmp_path, qapp):
    from PySide6.QtWidgets import QLineEdit, QListWidget, QWidget

    from darspack.ui.dialogs import DuplicatesDialog
    parent = QWidget()
    parent.search_box = QLineEdit()
    parent.last_rows = [{"id": 7, "original_name": "real-name.pdf"}]
    group = SimpleNamespace(
        label_fa="تکراری", detail_fa="جزئیات",
        rows=[{"id": 7, "original_name": "display-text.pdf"}])
    dlg = DuplicatesDialog(parent, {"tab": [group]})
    try:
        listing = dlg.findChild(QListWidget)
        item = listing.item(0)
        assert item.data(0x0100) == 7            # Qt.UserRole
        dlg._jump(item)
        assert parent.search_box.text() == "real-name.pdf"
    finally:
        dlg.deleteLater()
        parent.deleteLater()


def test_trash_dialog_survives_corrupt_sidecar(tmp_path, qapp):
    from darspack.ui.dialogs import TrashDialog, _safe_trash_item
    assert _safe_trash_item({"trash_name": "x.pdf"})["original_name"] == "x.pdf"
    assert _safe_trash_item(None)["trash_name"] == ""
    with Library(tmp_path / "lib") as lib:
        trash = lib.trash_dir
        meta = lib.trash_meta_dir
        trash.mkdir(parents=True, exist_ok=True)
        meta.mkdir(parents=True, exist_ok=True)
        (trash / "bad.pdf").write_bytes(b"x")
        (meta / "bad.pdf.json").write_text(json.dumps(
            {"original_name": 123, "size": "huge", "subject_name": 5}),
            encoding="utf-8")
        dlg = TrashDialog(None, lib)
        try:
            assert dlg.table.rowCount() == 1
            assert dlg.table.item(0, 0).text() == "bad.pdf"
        finally:
            dlg.deleteLater()


def test_welcome_tour_marks_seen_on_reject(tmp_path, qapp):
    from darspack.ui.dialogs import WelcomeDialog
    settings = {"language": "fa"}
    path = tmp_path / "settings.json"
    dlg = WelcomeDialog(None, settings=settings, settings_path=path)
    dlg.reject()
    assert settings.get("show_welcome") is False
    assert json.loads(path.read_text(encoding="utf-8"))["show_welcome"] is False
    dlg.deleteLater()


def test_exam_pack_finished_keeps_dialog_open(tmp_path, qapp, monkeypatch):
    from PySide6.QtWidgets import QDialog, QMessageBox

    from darspack.ui import dialogs
    with _window(tmp_path, qapp, ["نمونه سوال ریاضی.pdf"]) as (win, _lib):
        monkeypatch.setattr(QMessageBox, "information", lambda *a, **k: None)
        dlg = dialogs.ExamPackDialog(win, win.lib)
        try:
            dlg._pkg_progress = None
            dlg._pkg_path = str(tmp_path / "pack.zip")
            dlg._create_finished({"info": {"count": 1}})
            assert dlg.result() != QDialog.DialogCode.Accepted
        finally:
            dlg.deleteLater()
