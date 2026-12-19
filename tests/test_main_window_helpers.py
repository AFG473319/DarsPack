"""Tests for the main window's pure helper functions.

jalali_date guards the «تاریخ ورود» column: imported_at is stored as a
GREGORIAN isoformat string, so the helper must parse with the stdlib and
convert to Jalali — parsing with jdatetime directly used to pass the
Gregorian digits through unchanged (۲۰۲۶/۱۰/۲۴ dressed up as a Jalali
date). These cases pin the correct conversion, the Nowruz year boundary
and the never-crash fallback. No Qt objects needed — but importing the
module pulls in PySide6, so conftest's offscreen env applies.
"""
import os
import threading
import time

from PySide6.QtCore import QObject, Signal, Slot

from darspack.ui.main_window import human_size, jalali_date, TableSortItem


def test_jalali_date_converts_gregorian_import_dates():
    assert jalali_date("2026-10-24T13:05:00") == "1405/08/02"


def test_jalali_date_nowruz_year_boundary():
    # 21 March 2027 is 1 Farvardin 1406 — the school-year turn of the year
    assert jalali_date("2027-03-21T00:00:00") == "1406/01/01"


def test_jalali_date_bad_input_passes_through():
    # never crash the catalog table: garbage comes back as-is
    assert jalali_date("garbage") == "garbage"


def test_human_size_table():
    # the sizes column: bytes stay integers, bigger units get a decimal
    # only when needed (no «660.0 KB» noise)
    assert human_size(0, "en") == "0 B"
    assert human_size(1023, "en") == "1023 B"
    assert human_size(1024, "en") == "1 KB"
    assert human_size(1536, "en") == "1.5 KB"
    assert human_size(5 * 1024 ** 3, "en") == "5 GB"
    # Persian UI: Persian digits, Persian units, Persian decimal separator
    assert human_size(0, "fa") == "۰ بایت"
    assert human_size(1023, "fa") == "۱۰۲۳ بایت"
    assert human_size(1024, "fa") == "۱ کیلوبایت"
    assert human_size(1536, "fa") == "۱٫۵ کیلوبایت"
    assert human_size(660 * 1024, "fa") == "۶۶۰ کیلوبایت"
    assert human_size(5 * 1024 ** 3, "fa") == "۵ گیگابایت"


def test_table_sort_item_string_fallback(qapp):
    # when no SORT_KEY_ROLE is set, plain string ordering is the fallback
    # (the numeric role ordering is covered by test_table_display)
    item3 = TableSortItem("apple")
    item4 = TableSortItem("banana")
    assert item3 < item4


# --- MainWindow-level behavior (offscreen) ---------------------------------

import pytest

import darspack.ui.main_window as mw_module
from darspack.core.importer import import_file
from darspack.core.library import Library


@pytest.fixture()
def window(tmp_path, qapp):
    """One MainWindow over a throwaway library, closed afterwards."""
    win = mw_module.MainWindow(tmp_path / "lib",
                               {"language": "fa", "font_size": 10,
                                "library": str(tmp_path / "lib")},
                               tmp_path / "settings.json")
    yield win
    win.lib.close()
    # Destroy the window NOW, not at session end: the outside-click
    # filter lives on the application, so a leaked window leaves its
    # filter installed — every later test's events then pay for all of
    # them, and the suite slows from ~8 minutes past the 20-minute job
    # timeout (CI #92/#94). Qt removes the filter when its window is
    # destroyed. close() also stops the share server and background
    # workers, which the bare lib.close() above never did.
    from PySide6.QtCore import QEvent
    from PySide6.QtWidgets import QApplication

    win.close()
    win.deleteLater()
    # processEvents() alone does NOT run DeferredDelete events, so the
    # window (and its app-wide filter) leaked and the file slowed to a
    # crawl. Deliver the deletes explicitly.
    QApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    QApplication.processEvents()


def test_fast_typing_triggers_exactly_one_refresh(window, monkeypatch):
    """C3: the debounced search box — three keystrokes in a row must run
    the catalog query once, after the 200 ms countdown settles."""
    from PySide6.QtTest import QTest

    calls = []
    real_search = mw_module.catalog_search

    def counting_search(*args, **kwargs):
        calls.append(1)
        return real_search(*args, **kwargs)
    monkeypatch.setattr(mw_module, "catalog_search", counting_search)

    calls.clear()
    window.search_box.setText("ریاضی")
    window.search_box.setText("ریاضی فصل")
    window.search_box.setText("ریاضی فصل ۳")
    assert calls == []                    # countdown still running
    QTest.qWait(350)
    assert len(calls) == 1                # one refresh for the whole burst


def test_filter_changes_stay_immediate(window, monkeypatch):
    """C3 scoping: only the search box is debounced — the kind filter
    refreshes the table the moment it changes."""
    calls = []
    real_search = mw_module.catalog_search

    def counting_search(*args, **kwargs):
        calls.append(1)
        return real_search(*args, **kwargs)
    monkeypatch.setattr(mw_module, "catalog_search", counting_search)

    calls.clear()
    window.kind_combo.setCurrentIndex(1)   # first real kind («جزوه»)
    assert len(calls) == 1                 # immediate, no timer wait


def test_display_strs_cache_hits_on_second_refresh(window):
    """F2.4: the Jalali/size strings are cached per file id — importing one
    file and refreshing twice formats the date/size only once."""
    src = window.lib.root.parent / "نمونه سوال ریاضی فصل 3.pdf"
    src.write_bytes(b"demo")
    import_file(window.lib, src)

    window.refresh()
    first = window._display_strs.copy()
    window.refresh()
    assert window._display_strs == first   # same dict entries, no re-format
    assert len(first) == 1                 # one cached id


def test_empty_library_shows_start_hint(window):
    """E2: a fresh library greets with a short line; the CTA below it
    carries the action, so the sentence no longer repeats the button."""
    window.refresh()
    assert not window.empty_label.isHidden()
    assert window.empty_label.text() == "هنوز فایلی اینجا نیست."


def test_empty_library_offers_the_import_cta(window):
    """The empty state must offer the action, not just describe
    it — one click on the welcome button starts the import dialog."""
    window.refresh()
    assert not window.empty_button.isHidden()
    calls = []
    window.open_import_dialog = lambda: calls.append(1)
    window.empty_button.click()
    assert calls == [1]


def test_empty_state_is_centered_on_first_show(window, qapp):
    """Bug report 2026-10-29: the welcome text sat left of center on the
    first show. The label is centered against the table viewport, whose
    final geometry arrives only after the window is laid out — the
    viewport resize must re-center it."""
    window.resize(1200, 700)
    window.show()
    qapp.processEvents()
    try:
        center = window.table.viewport().rect().center().x()
        assert abs(window.empty_label.geometry().center().x() - center) <= 4
        assert abs(window.empty_button.geometry().center().x() - center) <= 4
    finally:
        window.close()


def test_empty_search_hides_the_import_cta(window):
    src = window.lib.root.parent / "a.pdf"
    src.write_bytes(b"a")
    import_file(window.lib, src)
    window.search_box.setText("چیزی-که-نیست")
    window.refresh()
    assert not window.empty_label.isHidden()
    assert window.empty_button.isHidden()


def test_window_title_is_the_product_name(window):
    """The title bar used to expose the full library path."""
    assert window.windowTitle() == "درس‌پک"


def test_table_stretches_the_name_column_not_the_year(window):
    """setStretchLastSection(True) stretched «سال» (the last
    logical column in RTL), squeezing «درس» to «مطالعات ...» while the
    name stayed fixed."""
    from PySide6.QtWidgets import QHeaderView
    header = window.table.horizontalHeader()
    assert header.sectionResizeMode(0) == QHeaderView.Stretch
    assert header.stretchLastSection() is False
    assert window.table.columnWidth(1) >= 120     # «درس» no longer squeezed


def test_selection_dependent_buttons_are_disabled_without_a_row(window):
    """Edit/delete must be disabled until a row is selected, instead of
    popping «چیزی انتخاب نشده» after the click."""
    assert not window.edit_action.isEnabled()
    assert not window.delete_action.isEnabled()
    src = window.lib.root.parent / "b.pdf"
    src.write_bytes(b"b")
    import_file(window.lib, src)
    window.refresh()
    assert not window.edit_action.isEnabled()      # refresh clears selection
    window.table.selectRow(0)
    assert window.edit_action.isEnabled()
    assert window.delete_action.isEnabled()
    window.table.clearSelection()
    assert not window.edit_action.isEnabled()
    assert not window.delete_action.isEnabled()


def test_status_bar_count_uses_persian_digits(window):
    src = window.lib.root.parent / "c.pdf"
    src.write_bytes(b"c")
    import_file(window.lib, src)
    window.refresh()
    assert "۱ فایل در کتابخانه" in window.count_label.text()


def test_action_hierarchy_replaces_the_flat_button_row(window):
    """Wave 1: one primary action in the app bar, a compact secondary
    toolbar, and everything else in an overflow menu."""
    from darspack.i18n import tr
    from darspack.ui.delegates import KindBadgeDelegate

    assert window.import_button.objectName() == "Primary"
    assert window.packages_button.menu() is not None
    package_actions = [a.text() for a in window.packages_button.menu().actions()]
    for text in (tr("btn_export"), tr("btn_verify"), tr("btn_import_pkg")):
        assert text in package_actions
    menu_texts = [a.text() for a in window.more_menu.actions() if a.text()]
    for text in (tr("btn_edit_meta"), tr("btn_delete"), tr("btn_history"),
                 tr("btn_stats"), tr("btn_feedback"), tr("btn_help"),
                 tr("btn_about"), tr("btn_settings")):
        assert text in menu_texts
    assert window.table.verticalHeader().isHidden()
    assert window.table.alternatingRowColors()
    assert isinstance(window.table.itemDelegateForColumn(3),
                      KindBadgeDelegate)


def test_search_bar_has_a_leading_icon(window):
    """The magnifier lives inside the rounded search shell on the leading
    (right) side; QLineEdit actions sat on the physical left next to
    right-aligned Persian text."""
    from PySide6.QtWidgets import QFrame, QLabel

    shell = window.findChild(QFrame, "SearchShell")
    assert shell is not None
    assert window.search_box.parent() is shell
    assert any(not label.pixmap().isNull()
               for label in shell.findChildren(QLabel))


def test_search_clear_button_is_centered_and_clears(window, qapp):
    """The native clear button sat low; a shell button is vertically
    centered and only appears while there is text."""
    window.resize(1000, 640)
    window.show()
    qapp.processEvents()
    try:
        assert window.clear_search_button.isHidden()
        window.search_box.setText("ریاضی")
        assert not window.clear_search_button.isHidden()
        button_center = window.clear_search_button.mapTo(
            window.search_shell,
            window.clear_search_button.rect().center())
        assert abs(button_center.y()
                   - window.search_shell.rect().center().y()) <= 2
        window.clear_search_button.click()
        assert window.search_box.text() == ""
        assert window.clear_search_button.isHidden()
    finally:
        window.close()


def test_tooltips_are_reserved_for_elided_text_and_icon_buttons(window, qapp):
    """Text buttons show their label already; only icon-only buttons and
    genuinely truncated cells need a tooltip box."""
    assert window.packages_button.toolTip() == ""
    assert window.duplicates_button.toolTip() == ""
    assert window.share_button.toolTip() == ""
    assert window.more_button.toolTip() != ""
    assert window.more_button.text() == ""
    assert not window.more_button.icon().isNull()
    assert window.more_menu.minimumWidth() >= 220

    short = window.lib.root.parent / "a.pdf"
    short.write_bytes(b"a")
    long_name = "x" * 120 + ".pdf"
    long_path = window.lib.root.parent / long_name
    long_path.write_bytes(b"b")
    import_file(window.lib, short)
    import_file(window.lib, long_path)
    window.refresh()
    # Wide enough that the stretched name column gets real room: the six
    # fixed columns alone take ~668 px, so at 1000 px it shrank to ~100.
    window.resize(1400, 640)
    window.show()
    handle = window.windowHandle()
    for _ in range(20):    # bounded expose poll, as in _show()
        if handle is not None and handle.isExposed():
            break
        QTest.qWait(50)
    qapp.processEvents()   # flush the stretch layout before measuring
    try:
        model = window.table.model()
        indexes = {model.index(row, 0).data(): model.index(row, 0)
                   for row in range(model.rowCount())}
        assert window._cell_text_fits(indexes["a.pdf"])
        assert not window._cell_text_fits(indexes[long_name])
    finally:
        window.close()


def test_every_kind_has_a_badge_palette():
    from darspack.ui.delegates import KIND_BADGES
    from darspack.ui.main_window import KINDS
    assert set(KINDS) <= set(KIND_BADGES)


def test_chapter_and_lesson_are_both_shown(window):
    """A file can carry both a chapter and a lesson; the merged cell must
    show both («فصل ۳ / درس ۵»). The column is wide enough for the
    longest pair at larger font sizes — the move to Vazirmatn made the
    old 110 px column elide it."""
    src = window.lib.root.parent / "both.pdf"
    src.write_bytes(b"both")
    import_file(window.lib, src)
    with window.lib.conn:
        window.lib.conn.execute(
            "UPDATE files SET chapter=3, lesson=5")
    window.refresh()
    assert window.table.item(0, 2).text() == "فصل ۳ / درس ۵"
    assert window.table.columnWidth(2) >= 140


def test_search_no_result_shows_digit_hint(window):
    """E2: an empty search result gets the Persian/Latin digits hint."""
    src = window.lib.root.parent / "نمونه سوال ریاضی فصل 3.pdf"
    src.write_bytes(b"demo")
    import_file(window.lib, src)
    window.refresh()
    assert window.empty_label.isHidden()          # rows exist

    window.search_box.setText("چیزی-که-نیست")     # debounced — fire it
    window.refresh()
    assert not window.empty_label.isHidden()
    assert "اعداد فارسی" in window.empty_label.text()


def test_school_year_filter_isolates_years(tmp_path, qapp):
    """A3: the year filter combo shows only one school year's files, and
    the «سال» column carries each file's year."""
    from darspack.core.normalize import persian_digits

    with Library(tmp_path / "lib") as lib:
        for name, year in (("جزوه ریاضی فصل 1.pdf", "1404-1405"),
                           ("جزوه ریاضی فصل 2.pdf", "1405-1406"),
                           ("جزوه ریاضی فصل 3.pdf", "1405-1406")):
            src = tmp_path / name
            src.write_bytes(f"content {name}".encode("utf-8"))
            import_file(lib, src, meta={"school_year": year})
        win = mw_module.MainWindow(lib.root,
                                   {"language": "fa", "font_size": 10,
                                    "library": str(lib.root)},
                                   tmp_path / "settings.json")
        try:
            idx = win.year_combo.findData("1404-1405")
            assert idx > 0                       # listed after «همه‌ی سال‌ها»
            win.year_combo.setCurrentIndex(idx)  # fires refresh itself
            assert [r["original_name"] for r in win.last_rows] == \
                ["جزوه ریاضی فصل 1.pdf"]

            win.year_combo.setCurrentIndex(win.year_combo.findData("1405-1406"))
            assert len(win.last_rows) == 2

            win.year_combo.setCurrentIndex(0)    # «همه‌ی سال‌ها»
            assert len(win.last_rows) == 3
            # «سال» column (index 6) shows the Persian-digit year label
            shown = win.table.item(0, 6).text()
            assert shown == persian_digits("1404-1405") or \
                shown == persian_digits("1405-1406")
        finally:
            win.lib.close()
            win.close()
            win.deleteLater()
            QApplication.processEvents()


# --- E3: confirmed manual delete (design-approved 2026-10-24) -------------

from PySide6.QtWidgets import QMessageBox


def test_delete_moves_file_to_trash_and_removes_row(tmp_path, qapp, monkeypatch):
    """E3: the confirmed delete MOVES the stored file to files/.trash
    (never unlinked), deletes the row + its tag links, and logs the
    action. Re-importing the same content works afterwards."""
    with Library(tmp_path / "lib") as lib:
        src = tmp_path / "جزوه اشتباهی.pdf"
        src.write_bytes(b"wrong file")
        import_file(lib, src)
        fid = lib.conn.execute("SELECT id FROM files").fetchone()["id"]
        with lib.conn:      # explicit commit — an open transaction would
            #                # block the window's connection (WAL writer)
            lib.conn.execute(
                "INSERT INTO file_tags(file_id, tag_id) VALUES (?, ?)",
                (fid, lib.conn.execute(
                    "INSERT INTO tags(name, normalized) VALUES ('x', 'x')")
                 .lastrowid))

        win = mw_module.MainWindow(lib.root,
                                   {"language": "fa", "font_size": 10,
                                    "library": str(lib.root)},
                                   tmp_path / "settings.json")
        try:
            monkeypatch.setattr(
                QMessageBox, "question",
                staticmethod(lambda *a, **k: QMessageBox.Yes))
            win.delete_file(fid)

            assert lib.conn.execute(
                "SELECT COUNT(*) c FROM files").fetchone()["c"] == 0
            assert lib.conn.execute(
                "SELECT COUNT(*) c FROM file_tags").fetchone()["c"] == 0
            trash = lib.files_dir / ".trash"
            trashed = list(trash.iterdir())
            assert len(trashed) == 1          # the file MOVED, not erased
            assert trashed[0].read_bytes() == b"wrong file"
            action = lib.conn.execute(
                "SELECT action, detail FROM activity_log ORDER BY id DESC LIMIT 1"
            ).fetchone()
            assert action["action"] == "delete"
            assert "جزوه اشتباهی" in action["detail"]

            # re-importing the same content works — the row is gone
            result = import_file(lib, src)
            assert result.status == "imported"
        finally:
            win.lib.close()
            win.close()
            win.deleteLater()
            QApplication.processEvents()


def test_delete_declined_keeps_everything(tmp_path, qapp, monkeypatch):
    """E3: «No» in the confirmation changes nothing — flag-only rule."""
    with Library(tmp_path / "lib") as lib:
        src = tmp_path / "جزوه مهم.pdf"
        src.write_bytes(b"keep me")
        import_file(lib, src)
        fid = lib.conn.execute("SELECT id FROM files").fetchone()["id"]

        win = mw_module.MainWindow(lib.root,
                                   {"language": "fa", "font_size": 10,
                                    "library": str(lib.root)},
                                   tmp_path / "settings.json")
        try:
            monkeypatch.setattr(
                QMessageBox, "question",
                staticmethod(lambda *a, **k: QMessageBox.No))
            win.delete_file(fid)
            assert lib.conn.execute(
                "SELECT COUNT(*) c FROM files").fetchone()["c"] == 1
            assert src.exists()
            assert win.table.rowCount() == 1   # table still shows it
        finally:
            win.lib.close()
            win.close()
            win.deleteLater()
            QApplication.processEvents()


def test_bulk_delete_moves_every_selected_file_to_the_trash(
        tmp_path, qapp, monkeypatch):
    """Bulk delete (2026-10-29): one confirmation for the whole selection,
    every file moved to files/.trash, one activity row per file."""
    from PySide6.QtWidgets import QTableWidgetSelectionRange
    with Library(tmp_path / "lib") as lib:
        for name in ("a.pdf", "b.pdf"):
            src = tmp_path / name
            src.write_bytes(name.encode())
            import_file(lib, src)

        asked = {}

        def fake_question(parent, title, text, *args, **kwargs):
            asked["text"] = text
            return QMessageBox.Yes

        win = mw_module.MainWindow(lib.root,
                                   {"language": "fa", "font_size": 10,
                                    "library": str(lib.root)},
                                   tmp_path / "settings.json")
        try:
            monkeypatch.setattr(QMessageBox, "question", fake_question)
            win.table.setRangeSelected(
                QTableWidgetSelectionRange(0, 0, 1, win.table.columnCount() - 1),
                True)
            win.delete_selected_files()

            assert "۲" in asked["text"]              # the count is Persian
            assert lib.conn.execute(
                "SELECT COUNT(*) c FROM files").fetchone()["c"] == 0
            trashed = {p.read_bytes() for p in (lib.files_dir / ".trash").iterdir()}
            assert trashed == {b"a.pdf", b"b.pdf"}
            deletes = lib.conn.execute(
                "SELECT COUNT(*) c FROM activity_log WHERE action='delete'"
            ).fetchone()["c"]
            assert deletes == 2
        finally:
            win.lib.close()
            win.close()
            win.deleteLater()
            QApplication.processEvents()


def test_row_menu_opens_on_any_column(tmp_path, qapp, monkeypatch):
    """The file id lives only on the name cell (perf F2.2) — right-clicking
    the subject or size cell must still resolve the row (bug report
    2026-10-29: the menu only opened on the name column)."""
    with Library(tmp_path / "lib") as lib:
        src = tmp_path / "a.pdf"
        src.write_bytes(b"row menu")
        import_file(lib, src)

        class FakeMenu:
            """Stands in for QMenu; exec() picks the last action = delete."""
            def __init__(self, parent=None):
                self.actions = []

            def addAction(self, text):
                action = object()
                self.actions.append((text, action))
                return action

            def addSeparator(self):
                pass

            def exec(self, *_args):
                return self.actions[-1][1]

        win = mw_module.MainWindow(lib.root,
                                   {"language": "fa", "font_size": 10,
                                    "library": str(lib.root)},
                                   tmp_path / "settings.json")
        try:
            monkeypatch.setattr(mw_module, "QMenu", FakeMenu)
            monkeypatch.setattr(
                QMessageBox, "question",
                staticmethod(lambda *a, **k: QMessageBox.Yes))
            click = win.table.visualItemRect(win.table.item(0, 2)).center()
            win._show_row_menu(click)       # column 2 (فصل / درس) is not col 0

            assert lib.conn.execute(
                "SELECT COUNT(*) c FROM files").fetchone()["c"] == 0
            assert len(list((lib.files_dir / ".trash").iterdir())) == 1
        finally:
            win.lib.close()
            win.close()
            win.deleteLater()
            QApplication.processEvents()


def test_sweep_never_touches_the_trash(tmp_path):
    """E3 safety net: files/.trash is a subfolder of files/ and
    sweep_orphans only reconciles top-level files — a trashed file
    survives a library reopen with unknown leftovers around it."""
    with Library(tmp_path / "lib") as lib:
        src = tmp_path / "a.pdf"
        src.write_bytes(b"a")
        import_file(lib, src)
        fid = lib.conn.execute("SELECT id FROM files").fetchone()["id"]
        trash = lib.files_dir / ".trash"
        trash.mkdir(exist_ok=True)
        (lib.files_dir / "tmp_009.pdf").write_bytes(b"leftover")
        # the tmp copy must be stale for the sweep to touch it
        old = time.time() - 3600
        os.utime(lib.files_dir / "tmp_009.pdf", (old, old))
        import shutil
        shutil.move(str(lib.stored_path(
            lib.conn.execute("SELECT * FROM files").fetchone())),
            str(trash / "000001.pdf"))
        lib.conn.execute("DELETE FROM files WHERE id=?", (fid,))
        lib.conn.commit()

    with Library(tmp_path / "lib") as lib2:      # reopen → sweep runs
        assert (trash / "000001.pdf").exists()   # trash untouched
        assert not (lib2.files_dir / "tmp_009.pdf").exists()  # tmp swept


def test_delete_collision_preserves_extension(tmp_path, qapp, monkeypatch):
    """Regression test for trash collision naming: existing trash files
    must cause collision suffixes of the form stem~N.ext (preserving extension)."""
    from pathlib import Path
    from PySide6.QtWidgets import QMessageBox

    with Library(tmp_path / "lib") as lib:
        src = tmp_path / "document.pdf"
        src.write_bytes(b"content to trash")
        import_file(lib, src)
        fid = lib.conn.execute("SELECT id FROM files").fetchone()["id"]
        stored_name = lib.conn.execute(
            "SELECT stored_name FROM files WHERE id=?", (fid,)
        ).fetchone()["stored_name"]

        trash = lib.files_dir / ".trash"
        trash.mkdir(exist_ok=True)
        (trash / stored_name).write_bytes(b"existing trashed content")

        win = mw_module.MainWindow(lib.root,
                                   {"language": "fa", "font_size": 10,
                                    "library": str(lib.root)},
                                   tmp_path / "settings.json")
        try:
            monkeypatch.setattr(
                QMessageBox, "question",
                staticmethod(lambda *a, **k: QMessageBox.Yes))
            win.delete_file(fid)

            stored_p = Path(stored_name)
            expected_name = f"{stored_p.stem}~1{stored_p.suffix}"
            collided_file = trash / expected_name
            assert collided_file.exists()
            assert collided_file.read_bytes() == b"content to trash"
            assert collided_file.suffix == ".pdf"
        finally:
            win.lib.close()
            win.close()
            win.deleteLater()
            QApplication.processEvents()


def test_row_menu_dismiss_fires_no_actions(tmp_path, qapp, monkeypatch):
    """Dismissing the row context menu (Esc / click away) must return None
    and NEVER trigger any actions (e.g. bulk edit or open)."""
    with Library(tmp_path / "lib") as lib:
        src = tmp_path / "a.pdf"
        src.write_bytes(b"content")
        import_file(lib, src)

        class DismissMenu:
            def __init__(self, parent=None):
                self.actions = []
            def addAction(self, text):
                action = object()
                self.actions.append((text, action))
                return action
            def addSeparator(self):
                pass
            def exec(self, *_args):
                return None  # User dismissed the menu

        win = mw_module.MainWindow(lib.root,
                                   {"language": "fa", "font_size": 10,
                                    "library": str(lib.root)},
                                   tmp_path / "settings.json")
        try:
            called = []
            monkeypatch.setattr(mw_module, "QMenu", DismissMenu)
            monkeypatch.setattr(win, "bulk_edit_selected", lambda: called.append("bulk"))
            monkeypatch.setattr(win, "open_selected_file", lambda: called.append("open"))
            monkeypatch.setattr(win, "delete_selected_files", lambda: called.append("delete"))

            click = win.table.visualItemRect(win.table.item(0, 0)).center()
            win._show_row_menu(click)

            assert called == [], f"Expected no action on menu dismiss, got {called}"
        finally:
            win.lib.close()
            win.close()
            win.deleteLater()
            QApplication.processEvents()


def test_header_click_sorts_table(tmp_path, qapp):
    """Clicking column header sorts table by logical sort key."""
    with Library(tmp_path / "lib") as lib:
        f1 = tmp_path / "small.pdf"
        f1.write_bytes(b"small")
        import_file(lib, f1)

        f2 = tmp_path / "large.pdf"
        f2.write_bytes(b"large" * 100)
        import_file(lib, f2)

    win = mw_module.MainWindow(tmp_path / "lib",
                               {"language": "fa", "font_size": 10,
                                "library": str(tmp_path / "lib")},
                               tmp_path / "settings.json")
    try:
        # Column 4 is size
        win._on_header_clicked(4)
        row0_name = win.table.item(0, 0).text()
        assert row0_name == "small.pdf"

        win._on_header_clicked(4)
        row0_name = win.table.item(0, 0).text()
        assert row0_name == "large.pdf"
    finally:
        win.lib.close()
        win.close()
        win.deleteLater()
        QApplication.processEvents()


def test_drag_and_drop_import(tmp_path, qapp, monkeypatch):
    """Dragging and dropping local files onto MainWindow or table viewport triggers run_import_worker."""
    from PySide6.QtCore import QMimeData, QUrl, QPointF, Qt
    from PySide6.QtGui import QDragEnterEvent, QDropEvent

    win = mw_module.MainWindow(tmp_path / "lib",
                               {"language": "fa", "font_size": 10,
                                "library": str(tmp_path / "lib")},
                               tmp_path / "settings.json")
    try:
        sample = tmp_path / "dragged.pdf"
        sample.write_bytes(b"content")

        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile(str(sample))])
        enter_ev = QDragEnterEvent(QPointF(10, 10), Qt.CopyAction, mime, Qt.LeftButton, Qt.NoModifier)

        # 1. DragEnter directly on MainWindow and through eventFilter
        win.dragEnterEvent(enter_ev)
        assert enter_ev.isAccepted()

        enter_ev2 = QDragEnterEvent(QPointF(15, 15), Qt.CopyAction, mime, Qt.LeftButton, Qt.NoModifier)
        res_enter = win.eventFilter(win.table.viewport(), enter_ev2)
        assert res_enter is True
        assert enter_ev2.isAccepted()

        imported = []
        monkeypatch.setattr(win, "run_import_worker", lambda paths: imported.extend(paths))

        # 2. Drop directly on MainWindow
        event = QDropEvent(QPointF(10, 10), Qt.CopyAction, mime, Qt.LeftButton, Qt.NoModifier)
        win.dropEvent(event)
        assert len(imported) == 1
        assert imported[0] == sample

        # 3. Drop on table viewport through eventFilter
        imported.clear()
        event2 = QDropEvent(QPointF(20, 20), Qt.CopyAction, mime, Qt.LeftButton, Qt.NoModifier)
        res = win.eventFilter(win.table.viewport(), event2)
        assert res is True
        assert len(imported) == 1
        assert imported[0] == sample
    finally:
        win.lib.close()
        win.close()
        win.deleteLater()
        QApplication.processEvents()


def test_import_worker_reentrancy_guard(tmp_path, qapp):
    """Calling run_import_worker while busy or running is rejected."""
    from darspack.i18n import tr
    win = mw_module.MainWindow(tmp_path / "lib",
                               {"language": "fa", "font_size": 10,
                                "library": str(tmp_path / "lib")},
                               tmp_path / "settings.json")
    try:
        class FakeRunningWorker:
            def isRunning(self):
                return True

            def quit(self):
                pass

            def wait(self, timeout=None):
                return True

        # Case 1: the import thread isRunning
        win._worker_thread = FakeRunningWorker()
        win.run_import_worker([tmp_path / "foo.pdf"])
        assert tr("import_running_busy") in win.statusBar().currentMessage()

        # Case 2: _import_busy flag (e.g. during modal ClassifyDialog review)
        win._worker = None
        win._import_busy = True
        win.run_import_worker([tmp_path / "bar.pdf"])
        assert win._worker is None              # still None: nothing started
        assert tr("import_running_busy") in win.statusBar().currentMessage()
    finally:
        win.lib.close()
        win.close()
        win.deleteLater()
        QApplication.processEvents()


def test_import_finished_clears_progress_status(window, monkeypatch):
    """The «در حال وارد کردن 1/1» status must not outlive the import."""
    from darspack import i18n
    from darspack.i18n import tr

    monkeypatch.setattr(mw_module.QMessageBox, "information",
                        lambda *args, **kwargs: None)
    window._import_progress(1, 1, "foo.pdf")
    assert tr("import_running").format(i18n.num(1), i18n.num(1), "foo.pdf") in (
        window.statusBar().currentMessage())

    window._import_finished(1, 0, 0, [], [])

    message = window.statusBar().currentMessage()
    assert "در حال وارد کردن" not in message
    assert tr("import_done_status").format(i18n.num(1)) in message


def test_import_finished_clears_progress_before_review_dialog(window, monkeypatch):
    """The review dialog must not open over a stale progress message."""
    from types import SimpleNamespace

    monkeypatch.setattr(mw_module.QMessageBox, "information",
                        lambda *args, **kwargs: None)
    seen = []

    class FakeClassifyDialog:
        def __init__(self, parent, lib, new_ids, prefills=None):
            seen.append(window.statusBar().currentMessage())

        def exec(self):
            return False

    monkeypatch.setattr(mw_module.dialogs, "ClassifyDialog",
                        FakeClassifyDialog)
    window._worker = SimpleNamespace(result_prefills={})
    window._import_progress(1, 1, "foo.pdf")
    window._import_finished(1, 0, 0, [], [42])

    assert seen == [""]
    assert "در حال وارد کردن" not in window.statusBar().currentMessage()


def test_import_progress_dialog_cancel_reaches_worker(window, monkeypatch):
    """Starting an import shows a progress dialog whose Cancel button
    calls cancel() on the import worker — the worker always had the flag,
    but no UI could reach it. Finishing the import closes the dialog."""
    from PySide6.QtWidgets import QPushButton

    from darspack.i18n import tr

    monkeypatch.setattr(mw_module.QMessageBox, "information",
                        lambda *args, **kwargs: None)
    cancelled = []

    class _Signal:
        def connect(self, slot):
            pass

    class FakeWorker:
        def __init__(self, root, paths, keep, **kwargs):
            self.progress = _Signal()
            self.done = _Signal()
            self.result_prefills = {}

        def cancel(self):
            cancelled.append(True)

    monkeypatch.setattr(mw_module, "ImportWorker", FakeWorker)
    monkeypatch.setattr(mw_module, "start_worker",
                        lambda worker, parent=None: None)
    window.run_import_worker(["x.pdf"])
    dlg = window._import_progress_dlg
    assert dlg is not None
    buttons = dlg.findChildren(QPushButton)
    cancel_btn = next(b for b in buttons if b.text() == tr("cancel"))
    cancel_btn.click()
    assert cancelled == [True]
    window._import_finished(0, 0, 0, [], [])
    assert window._import_progress_dlg is None


def test_open_selected_file_empty_selection_nudge(tmp_path, qapp):
    """Enter / open_selected_file with empty selection shows status bar message, no modal."""
    from darspack.i18n import tr
    win = mw_module.MainWindow(tmp_path / "lib",
                               {"language": "fa", "font_size": 10,
                                "library": str(tmp_path / "lib")},
                               tmp_path / "settings.json")
    try:
        win.table.clearSelection()
        win.open_selected_file()
        assert tr("err_no_selection") in win.statusBar().currentMessage()
    finally:
        win.lib.close()
        win.close()
        win.deleteLater()
        QApplication.processEvents()


def test_keyboard_shortcuts_esc_and_edit(tmp_path, qapp, monkeypatch):
    """Esc clears search box or table selection; Ctrl+E opens edit dialog."""
    with Library(tmp_path / "lib") as lib:
        f1 = tmp_path / "f1.pdf"
        f1.write_bytes(b"1")
        import_file(lib, f1)
        f2 = tmp_path / "f2.pdf"
        f2.write_bytes(b"2")
        import_file(lib, f2)

    win = mw_module.MainWindow(tmp_path / "lib",
                               {"language": "fa", "font_size": 10,
                                "library": str(tmp_path / "lib")},
                               tmp_path / "settings.json")
    try:
        # 1. Esc clears search box text
        win.search_box.setText("test query")
        win._on_shortcut_esc()
        assert win.search_box.text() == ""

        # 2. Esc clears selection if search box is empty
        win.table.selectAll()
        assert len(win.table.selectedItems()) > 0
        win._on_shortcut_esc()
        assert len(win.table.selectedItems()) == 0

        # 3. Ctrl+E on 1 item calls edit_metadata
        actions = []
        monkeypatch.setattr(win, "edit_metadata", lambda: actions.append("single"))
        monkeypatch.setattr(win, "bulk_edit_selected", lambda: actions.append("bulk"))

        win.table.selectRow(0)
        win._on_shortcut_edit()
        assert actions == ["single"]

        # 4. Ctrl+E on 2 items calls bulk_edit_selected
        win.table.selectAll()
        win._on_shortcut_edit()
        assert actions == ["single", "bulk"]
    finally:
        win.lib.close()
        win.close()
        win.deleteLater()
        QApplication.processEvents()


def test_create_localized_line_edit_context_menu_fa(qapp):
    from PySide6.QtWidgets import QLineEdit
    from darspack.i18n import set_language, tr
    from darspack.ui.main_window import create_localized_line_edit_context_menu

    set_language("fa")
    edit = QLineEdit("سلام دنیا")
    menu = create_localized_line_edit_context_menu(edit, include_clear=True)
    actions = menu.actions()

    # Verify no submenus exist (e.g. Insert Unicode control character is removed)
    assert not any(a.menu() is not None for a in actions)

    # Verify standard actions are translated to Persian
    texts = [a.text() for a in actions if not a.isSeparator()]
    assert any("بازگردانی" in t for t in texts)
    assert any("کپی" in t for t in texts)
    assert any("چسباندن" in t for t in texts)
    assert any("انتخاب همه" in t for t in texts)
    assert any(tr("clear_search") in t for t in texts)

    # Verify last action is clear_search and works
    clear_act = [a for a in actions if tr("clear_search") in a.text()][0]
    clear_act.trigger()
    assert edit.text() == ""


def test_create_localized_line_edit_context_menu_en(qapp):
    from PySide6.QtWidgets import QLineEdit
    from darspack.i18n import set_language, tr
    from darspack.ui.main_window import create_localized_line_edit_context_menu

    set_language("en")
    try:
        edit = QLineEdit("hello world")
        menu = create_localized_line_edit_context_menu(edit, include_clear=True)
        actions = menu.actions()

        assert not any(a.menu() is not None for a in actions)
        texts = [a.text() for a in actions if not a.isSeparator()]
        assert any("Undo" in t for t in texts)
        assert any("Copy" in t for t in texts)
        assert any("Paste" in t for t in texts)
        assert any("Select All" in t for t in texts)
        assert any(tr("clear_search") in t for t in texts)
    finally:
        set_language("fa")


def test_search_box_has_custom_context_menu(window, monkeypatch):
    from PySide6.QtCore import QPoint

    calls = []
    monkeypatch.setattr(window, "_show_search_context_menu", lambda pos: calls.append(pos))
    window.search_box.customContextMenuRequested.emit(QPoint(10, 10))
    assert calls == [QPoint(10, 10)]


def test_persian_translator_preserves_unmapped_strings(qapp):
    from darspack.ui.app import PersianTranslator

    translator = PersianTranslator(qapp)
    assert translator.translate("QPlatformTheme", "&Yes") == "بله"
    assert translator.translate("QWidgetTextControl", "&Undo\tCtrl+Z") is None


def test_localized_search_context_menu_with_translator_is_popup_and_dismissible(qapp, window):
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QLineEdit
    from darspack.i18n import set_language, tr
    from darspack.ui.app import PersianTranslator
    from darspack.ui.main_window import create_localized_line_edit_context_menu

    set_language("fa")
    translator = PersianTranslator(qapp)
    qapp.installTranslator(translator)
    try:
        edit = QLineEdit("سلام دنیا")
        menu = create_localized_line_edit_context_menu(
            edit, parent=window, include_clear=True
        )
        texts = [act.text() for act in menu.actions() if not act.isSeparator()]
        assert "بازگردانی\tCtrl+Z" in texts
        assert "کپی\tCtrl+C" in texts
        assert "چسباندن\tCtrl+V" in texts
        assert "انتخاب همه\tCtrl+A" in texts
        assert tr("clear_search") in texts
        assert not any(t.startswith("\t") for t in texts)

        flags = menu.windowFlags()
        assert bool(flags & Qt.WindowType.Popup)
        assert bool(flags & Qt.WindowType.FramelessWindowHint)
        assert bool(flags & Qt.WindowType.NoDropShadowWindowHint)
        assert menu.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)

        menu.show()
        qapp.processEvents()
        assert menu.isVisible()
        QTest.keyClick(menu, Qt.Key.Key_Escape)
        qapp.processEvents()
        assert not menu.isVisible()
    finally:
        menu.close()
        qapp.removeTranslator(translator)





# --- M21/M22/M27: close mid-import, stale rows, partial bulk delete -------


def test_close_during_import_waits_for_worker(tmp_path, qapp, monkeypatch):
    """M21: closing the window mid-import waits for the worker instead
    of destroying a running QThread (Qt aborts the process) — and no
    import-finished popup appears on the closing window."""
    import time

    import darspack.ui.workers as workers_mod
    from PySide6.QtWidgets import QApplication

    with Library(tmp_path / "lib") as lib:
        folder = tmp_path / "from"
        folder.mkdir()
        (folder / "big.pdf").write_bytes(b"x")
        real_import = workers_mod.import_file

        def slow_import(lib_, path, **kwargs):
            time.sleep(1.5)
            return real_import(lib_, path, **kwargs)

        monkeypatch.setattr(workers_mod, "import_file", slow_import)

        win = mw_module.MainWindow(lib.root,
                                   {"language": "fa", "font_size": 10,
                                    "library": str(lib.root)},
                                   tmp_path / "settings.json")
        try:
            win.show()
            win.run_import_worker([folder])
            deadline = time.time() + 10
            while not win._worker_thread.isRunning() and time.time() < deadline:
                qapp.processEvents()
                time.sleep(0.02)
            assert win._worker_thread.isRunning()
            win.close()
            assert not win._worker_thread.isRunning()
            qapp.processEvents()
            assert QApplication.activeModalWidget() is None
        finally:
            win.lib.close()
            win.close()
            win.deleteLater()
            QApplication.processEvents()


def test_open_selected_file_missing_row_shows_message(tmp_path, qapp):
    """M22: opening a file whose row vanished (deleted by another
    instance while the table was showing it) shows a status message
    and refreshes instead of crashing on a None row."""
    with Library(tmp_path / "lib") as lib:
        src = tmp_path / "a.pdf"
        src.write_bytes(b"a")
        import_file(lib, src)
        fid = lib.conn.execute("SELECT id FROM files").fetchone()["id"]

        win = mw_module.MainWindow(lib.root,
                                   {"language": "fa", "font_size": 10,
                                    "library": str(lib.root)},
                                   tmp_path / "settings.json")
        try:
            win.refresh()
            win.table.setCurrentCell(0, 0)
            with lib.conn:
                lib.conn.execute("DELETE FROM files WHERE id=?", (fid,))
            win.open_selected_file()   # must not raise
            assert "دیگر در کتابخانه نیست" in win.statusBar().currentMessage()
        finally:
            win.lib.close()
            win.close()
            win.deleteLater()
            QApplication.processEvents()


def test_edit_metadata_missing_row_shows_message(tmp_path, qapp):
    """M22: editing a file whose row vanished shows a status message
    instead of crashing inside MetadataDialog."""
    with Library(tmp_path / "lib") as lib:
        src = tmp_path / "a.pdf"
        src.write_bytes(b"a")
        import_file(lib, src)
        fid = lib.conn.execute("SELECT id FROM files").fetchone()["id"]

        win = mw_module.MainWindow(lib.root,
                                   {"language": "fa", "font_size": 10,
                                    "library": str(lib.root)},
                                   tmp_path / "settings.json")
        try:
            win.refresh()
            win.table.selectRow(0)
            with lib.conn:
                lib.conn.execute("DELETE FROM files WHERE id=?", (fid,))
            win.edit_metadata()        # must not raise
            assert "دیگر در کتابخانه نیست" in win.statusBar().currentMessage()
        finally:
            win.lib.close()
            win.close()
            win.deleteLater()
            QApplication.processEvents()


def test_bulk_delete_partial_failure_reports_split(tmp_path, qapp, monkeypatch):
    """M27: one locked file must not abort the whole bulk delete — the
    rest still moves to trash and the status bar reports the split."""
    from PySide6.QtWidgets import QMessageBox

    with Library(tmp_path / "lib") as lib:
        for name in ("a.pdf", "b.pdf"):
            src = tmp_path / name
            src.write_bytes(name.encode())
            import_file(lib, src)
        ids = [r["id"] for r in lib.conn.execute(
            "SELECT id FROM files ORDER BY id")]

        win = mw_module.MainWindow(lib.root,
                                   {"language": "fa", "font_size": 10,
                                    "library": str(lib.root)},
                                   tmp_path / "settings.json")
        try:
            monkeypatch.setattr(
                QMessageBox, "question",
                staticmethod(lambda *a, **k: QMessageBox.Yes))
            real_move = win.lib.move_to_trash

            def flaky_move(fid):
                if fid == ids[1]:
                    raise PermissionError("file open in another program")
                return real_move(fid)

            monkeypatch.setattr(win.lib, "move_to_trash", flaky_move)
            win.delete_files(ids)

            assert lib.conn.execute(
                "SELECT COUNT(*) c FROM files").fetchone()["c"] == 1
            trash = lib.files_dir / ".trash"
            trashed = list(trash.iterdir())
            assert len(trashed) == 1
            assert trashed[0].read_bytes() == b"a.pdf"
            assert "منتقل نشد" in win.statusBar().currentMessage()
        finally:
            win.lib.close()
            win.close()
            win.deleteLater()
            QApplication.processEvents()


def test_open_card_file_reads_stored_name_and_handles_missing_disk_file(tmp_path, qapp, monkeypatch):
    from darspack.ui import main_window as mw_mod

    with Library(tmp_path / "lib") as lib:
        src = tmp_path / "کارت تست.pdf"
        src.write_bytes(b"card")
        import_file(lib, src)
        win = mw_mod.MainWindow(
            lib.root,
            {"language": "fa", "font_size": 10, "library": str(lib.root)},
            tmp_path / "settings.json",
        )
        try:
            win.refresh()
            row = win.last_rows[0]
            assert "stored_name" in row.keys()
            opened = []
            monkeypatch.setattr(mw_mod.QDesktopServices, "openUrl",
                                lambda url: opened.append(url) or True)
            win._open_card_file(row)
            assert len(opened) == 1

            # Remove stored file behind the catalog's back -> friendly status, no crash
            win.lib.stored_path(row).unlink()
            win._open_card_file(row)
            assert "دیگر در کتابخانه نیست" in win.statusBar().currentMessage()
        finally:
            win.lib.close()
            win.close()
            win.deleteLater()
            QApplication.processEvents()


def test_reload_filters_preserves_unclassified_and_nav_sync(tmp_path, qapp):
    with Library(tmp_path / "lib") as lib:
        win = mw_module.MainWindow(
            lib.root,
            {"language": "fa", "font_size": 10, "library": str(lib.root)},
            tmp_path / "settings.json",
        )
        try:
            win._select_nav_filter(-1, None)
            assert win.subject_combo.currentData() == -1
            assert win.nav_unclassified.property("active") is True

            win.reload_filters()
            assert win.subject_combo.currentData() == -1
            assert win.nav_unclassified.property("active") is True
        finally:
            win.lib.close()
            win.close()
            win.deleteLater()
            QApplication.processEvents()


def test_share_log_rows_commit_immediately(tmp_path, qapp):
    with Library(tmp_path / "lib") as lib:
        win = mw_module.MainWindow(
            lib.root,
            {"language": "fa", "font_size": 10, "library": str(lib.root)},
            tmp_path / "settings.json",
        )
        try:
            win.toggle_share()
            assert not win.lib.conn.in_transaction
        finally:
            win.stop_share(sync=True)
            win.lib.close()
            win.close()
            win.deleteLater()
            QApplication.processEvents()


def test_closing_share_dialog_keeps_sharing_until_stop_pressed(window, qapp):
    """The LAN card is dismissible without ending the session: closing it
    leaves the server running behind the persistent InfoBar, the bar's
    action reopens a fresh card, and only the card's stop button (here
    exercised via stop_share, as the toolbar button also does) ends it."""
    from PySide6.QtWidgets import QApplication, QPushButton

    from darspack.i18n import tr

    window.toggle_share()
    try:
        assert window.share_server is not None
        assert window.share_server.is_running()
        assert not window.info_bar.isHidden()
        first = window._share_dialog
        assert first is not None

        first.close()
        for _ in range(5):
            QApplication.processEvents()
            if window._share_dialog is None:
                break
        # Card gone, session untouched.
        assert window._share_dialog is None
        assert window.share_server is not None
        assert window.share_server.is_running()
        assert not window.info_bar.isHidden()

        # The InfoBar action reopens a fresh card; it must not stop us.
        window.info_bar_action.click()
        QApplication.processEvents()
        assert window._share_dialog is not None
        assert window._share_dialog is not first
        assert window.share_server is not None
        assert window.share_server.is_running()

        # The card's stop button ends the session through on_close.
        stop_btn = next(b for b in window._share_dialog.findChildren(QPushButton)
                        if b.text() == tr("btn_stop_share"))
        stop_btn.click()
        assert window.share_server is None
        assert not window._share_watch_timer.isActive()
        deadline = time.monotonic() + 5
        while not window.info_bar.isHidden() and time.monotonic() < deadline:
            QApplication.processEvents()
            time.sleep(0.02)
        assert window.info_bar.isHidden()
    finally:
        window.stop_share(sync=True)


def test_share_watcher_cleans_up_after_ttl_stop(window, qapp):
    """With the share dialog closed, the server's 30-minute TTL still
    ends the session cleanly: once the server is gone, the window's
    watcher poll runs the stop cleanup (session ref + dialog cleared,
    watcher stopped) instead of leaving a stale 'sharing' banner."""
    from PySide6.QtWidgets import QApplication

    window.toggle_share()
    try:
        window._share_dialog.close()
        QApplication.processEvents()
        server = window.share_server
        assert server is not None and server.is_running()
        server.stop()                   # what the TTL timer thread does
        window._check_share_session()
        assert window.share_server is None
        assert window._share_dialog is None
        assert not window._share_watch_timer.isActive()
        deadline = time.monotonic() + 5
        while not window.info_bar.isHidden() and time.monotonic() < deadline:
            QApplication.processEvents()
            time.sleep(0.02)
        assert window.info_bar.isHidden()
    finally:
        window.stop_share(sync=True)

def test_filter_lists_only_used_subjects_and_hides_empty_unclassified(tmp_path, qapp):
    from darspack.core import db
    with Library(tmp_path / "lib") as lib:
        win = mw_module.MainWindow(
            lib.root,
            {"language": "fa", "font_size": 10, "library": str(lib.root)},
            tmp_path / "settings.json",
        )
        try:
            # first run: only the "all subjects" entry, no presets, no empty chip
            assert win.subject_combo.count() == 1
            assert win.subject_combo.itemData(0) is None

            sid = db.get_or_create(lib.conn, "subjects", "math-only")
            db.get_or_create(lib.conn, "subjects", "unused")
            with lib.conn:
                lib.conn.execute(
                    "INSERT INTO files(stored_name, original_name, name_norm, "
                    "size_bytes, sha256, imported_at, subject_id, available) "
                    "VALUES ('a','a.pdf','a',1,'sha-a','2026-10-24T12:00:00',?,1)",
                    (sid,))
            win.reload_filters()
            names = [win.subject_combo.itemText(i)
                     for i in range(win.subject_combo.count())]
            assert names[1:] == ["math-only"]          # used only; no unclassified
        finally:
            win.lib.close()
            win.close()
            win.deleteLater()
            QApplication.processEvents()


# --- crash-audit regressions (2026-11-28) -----------------------------------

def test_stop_background_workers_parks_a_timed_out_thread(window, monkeypatch):
    """A worker that outlives the shutdown wait must be unparented and
    parked, never destroyed while running (Qt qFatal aborts the process
    on a destroyed running QThread — the old code ignored wait()'s
    return and let closeEvent destroy it)."""
    from PySide6.QtCore import QThread

    from darspack.ui.workers import LINGERING_THREADS

    started = threading.Event()
    release = threading.Event()

    class SlowWorker(QObject):
        done = Signal()

        @Slot()
        def run(self):
            started.set()
            release.wait(5)
            self.done.emit()

    slow = SlowWorker()
    thread = QThread(window)               # parented, like start_worker does
    slow.moveToThread(thread)
    thread.started.connect(slow.run)
    thread.finished.connect(slow.deleteLater)
    thread.start()
    assert started.wait(5)

    # fake the waits so the test stays fast: every wait() reports a
    # timeout, exactly like a worker stuck inside one big file
    monkeypatch.setattr(QThread, "wait", lambda self, m=0: False)

    try:
        window._stop_background_workers()
        assert thread.parent() is None          # unparented: the closing
        # window can no longer destroy it
        assert thread in LINGERING_THREADS      # reference parked
        assert thread.isRunning()
    finally:
        release.set()
        thread.quit()
        monkeypatch.undo()                 # the real wait() back for the join
        assert thread.wait(5000)


def test_stop_pkg_thread_parks_instead_of_freezing_forever(qapp, monkeypatch):
    """dialogs._stop_pkg_thread: a cancel only bites at the next progress
    callback, so one big file can outlast any wait — the old unbounded
    thread.wait() froze the GUI for the whole file. Now it parks the
    thread after a bounded wait instead."""
    from PySide6.QtCore import QThread

    import darspack.ui.dialogs as dialogs_module
    from darspack.ui.workers import LINGERING_THREADS

    started = threading.Event()
    release = threading.Event()

    class SlowWorker(QObject):
        done = Signal()

        @Slot()
        def run(self):
            started.set()
            release.wait(5)
            self.done.emit()

    holder = QObject()
    slow = SlowWorker()
    thread = QThread(holder)
    slow.moveToThread(thread)
    thread.started.connect(slow.run)
    thread.start()
    assert started.wait(5)

    class _Dialog:
        _pkg_worker = None
        _pkg_thread = thread

    monkeypatch.setattr(QThread, "wait", lambda self, m=0: False)
    try:
        dialogs_module._stop_pkg_thread(_Dialog())
        assert thread.parent() is None
        assert thread in LINGERING_THREADS
    finally:
        release.set()
        thread.quit()
        monkeypatch.undo()                 # the real wait() back for the join
        assert thread.wait(5000)


# --- theme mode following --------------------------------------

def test_live_system_scheme_follows_only_when_enabled(window, qapp, monkeypatch):
    """«پیروی از سیستم»: an OS light/dark flip repaints the app through the
    family+mode derivation; with the box off, the switch keeps control."""
    from darspack.ui import theme

    window.settings.update(theme_family="green", theme_mode="dark",
                           follow_system=False)
    theme.apply_theme(qapp, theme.settings_theme_name(window.settings, qapp))
    monkeypatch.setattr(theme, "system_is_dark", lambda *a, **k: False)
    window._on_system_color_scheme()
    assert theme.active_theme() == "green"
    window.settings["follow_system"] = True
    window._on_system_color_scheme()
    assert theme.active_theme() == "green_light"
    monkeypatch.setattr(theme, "system_is_dark", lambda *a, **k: True)
    window._on_system_color_scheme()
    assert theme.active_theme() == "green"
    theme.apply_theme(qapp, "dark")


# --- more helper guards and window branches -----------------------------------

def test_human_size_and_jalali_date_corrupt_values():
    """The guards exist for corrupt DB rows (NULL sizes, NULL dates) —
    the em-dash is the pinned fallback, never a crash."""
    assert human_size(None) == "—"
    assert human_size(-5) == "—"
    assert human_size("garbage") == "—"
    assert jalali_date(None) == "—"
    assert jalali_date("") == "—"


def test_table_sort_item_mixed_keys_fall_back_to_text(qapp):
    role = TableSortItem.SORT_KEY_ROLE
    # matching-key types: the logical key wins over the text
    by_key = TableSortItem("zzz")
    by_key.setData(role, 1)
    other_key = TableSortItem("aaa")
    other_key.setData(role, 2)
    assert (by_key < other_key) is True
    # a tuple key meeting an int key: TypeError → text comparison, no crash
    mixed = TableSortItem("alpha")
    mixed.setData(role, (1, 2))
    numeric = TableSortItem("beta")
    numeric.setData(role, 5)
    assert (mixed < numeric) is True            # "alpha" < "beta", not (1,2) < 5
    # and comparing against something that is not an item is just False
    assert (mixed < "beta") is False


def test_clear_all_filters_resets_every_control(window):
    """The big «پاک کردن» chip: search text, all three combos, the chip
    itself and the nav highlight reset together, then one refresh."""
    window.search_box.setText("ریاضی")
    window.refresh()
    idx = window.subject_combo.findText("ریاضی")
    if idx > 0:
        window.subject_combo.setCurrentIndex(idx)
    window.kind_combo.setCurrentIndex(1)
    window._clear_all_filters()
    assert window.search_box.text() == ""
    assert window.subject_combo.currentIndex() == 0
    assert window.kind_combo.currentIndex() == 0
    assert window.year_combo.currentIndex() == 0
    assert not window.empty_clear_button.isVisible()
    # the nav rail is back on «همه» (the active property drives the style)
    assert window.nav_all.property("active") is True
    assert not any(btn.property("active")
                   for key, btn in window._nav_items.items() if key != "all")


def test_filtered_status_line_shows_x_of_y(window):
    """With a filter active, the status bar says «x از y» instead of
    presenting the filtered count as the whole library."""
    from darspack.core.importer import import_file
    for name in ("نمونه سوال ریاضی.pdf", "جزوه علوم.pdf"):
        src = window.lib.root.parent / name
        src.write_bytes(b"content")
        import_file(window.lib, src)
    window.search_box.setText("نمونه")          # matches 1 of the 2
    window.refresh()
    text = window.count_label.text()
    assert "از" in text, text
    # clearing the filter returns the plain count line
    window.search_box.clear()
    window.refresh()
    assert "از" not in window.count_label.text()


def test_delete_files_all_failed_reports_none_moved(window, monkeypatch):
    """Every move_to_trash failing (all locked) must end in the honest
    «هیچ» message — not a partial-success text and not a crash."""
    import darspack.ui.main_window as mw
    from darspack.core.importer import import_file
    src = window.lib.root.parent / "locked.pdf"
    src.write_bytes(b"locked")
    r = import_file(window.lib, src)
    window.refresh()
    from PySide6.QtWidgets import QMessageBox
    messages = []
    # delete_files asks with question(); a real modal here would hang the
    # suite forever — it must be stubbed to an explicit Yes
    monkeypatch.setattr(mw.QMessageBox, "question",
                        lambda *a, **kw: (messages.append("confirm"),
                                          QMessageBox.Yes)[1])
    monkeypatch.setattr(window.lib, "move_to_trash",
                        lambda fid: (_ for _ in ()).throw(OSError("locked")))
    window.delete_files([r.file_id])
    assert messages == ["confirm"]
    # the row is still there (nothing moved)
    assert window.lib.conn.execute(
        "SELECT COUNT(*) c FROM files WHERE id=?", (r.file_id,)).fetchone()["c"] == 1


def test_row_menu_with_multi_selection_offers_bulk_edit(window):
    """Two selected rows → the menu carries the bulk-edit entry instead of
    the single-row one."""
    from darspack.core.importer import import_file
    for i in (3, 4):
        src = window.lib.root.parent / f"more{i}.pdf"
        src.write_bytes(f"bytes {i}".encode())
        import_file(window.lib, src)
    window.refresh()
    window.table.clearSelection()
    window.table.selectRow(0)
    from PySide6.QtCore import QItemSelectionModel
    window.table.selectionModel().select(
        window.table.model().index(1, 0),
        QItemSelectionModel.Select | QItemSelectionModel.Rows)
    rows = window._selected_rows()
    assert len(rows) == 2
    menu, actions = window.create_row_menu(rows)
    try:
        labels = {a.text() for a in actions.values()}
        assert any("گروهی" in t for t in labels), labels
    finally:
        menu.deleteLater()


def test_header_sort_by_name_then_chapter(window):
    """Column 0 sorts by TEXT, the chapter/lesson column sorts by its
    numeric TUPLE key — the two sort regimes of the catalog table."""
    from darspack.core.importer import import_file
    for i, name in enumerate(("آaa.pdf", "بب.pdf")):
        src = window.lib.root.parent / name
        src.write_bytes(f"content {i}".encode())   # distinct bytes, or dedup eats one
        import_file(window.lib, src, meta={"chapter": 2 if "آ" in name else 1})
    window.refresh()
    window._on_header_clicked(0)                # name column
    names = [window.table.item(r, 0).text()
             for r in range(window.table.rowCount())]
    assert names == sorted(names, key=lambda s: s.casefold())
    window._on_header_clicked(2)                # chapter/lesson column
    window._on_header_clicked(2)                # …and back
    assert window.table.rowCount() == 2         # never lost rows by sorting


def test_toggle_share_bind_failure_resets_state(window, monkeypatch):
    """A bind failure (port stolen, firewall) must show the error, reset
    share_server to None, and leave the window functional."""
    from PySide6.QtWidgets import QMessageBox

    boxes = []
    monkeypatch.setattr(QMessageBox, "critical",
                        lambda *a, **kw: boxes.append("crit"))

    class BusyServer:
        def __init__(self, root, **kwargs):
            pass

        def start(self):
            raise OSError("Only one usage of each socket address")

    # toggle_share imports ShareServer from the web module at call time,
    # so patching the source module reaches it
    monkeypatch.setattr(
        "darspack.web.server.ShareServer", BusyServer)
    window.toggle_share()
    assert boxes == ["crit"]
    assert window.share_server is None          # reset — can retry


# --- the feedback entry opens its dialog (real wiring) ---

def test_feedback_menu_action_opens_the_dialog(window, monkeypatch, qapp):
    """The feedback entry in the more-menu must EXEC a dialog — Qt passes
    `checked` to plain-function slots, and wiring feedback_dialog directly
    used to crash (QDialog(False)). The wiring is now exercised for real."""
    from darspack.ui import dialogs
    opened = []
    monkeypatch.setattr(
        dialogs, "FeedbackDialog",
        lambda parent, settings: opened.append((parent, settings)) or
        _FakeDialog(parent))

    class _FakeDialog:
        def __init__(self, parent):
            self._parent = parent

        def exec(self):
            opened.append("exec")
            return 0

    actions = window.more_menu.actions() if hasattr(window, "more_menu")         else [a for m in window.findChildren(type(__import__(
            "PySide6.QtWidgets", fromlist=["QMenu"]).QMenu()))
            for a in m.actions()]
    hit = [a for a in actions if "بازخورد" in a.text()]
    assert hit, [a.text() for a in actions]
    hit[0].trigger()
    assert "exec" in opened


# --- click outside the file list clears the selection -----------------------

from PySide6.QtCore import QPoint, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication


def _with_two_files(window):
    """Two imported rows so there is something to select. Distinct content:
    identical bytes dedup into ONE catalog row."""
    from darspack.core.importer import import_file
    for name, content in (("f1.pdf", b"one"), ("f2.pdf", b"two")):
        src = window.lib.root.parent / name
        src.write_bytes(content)
        import_file(window.lib, src)
    window.refresh()
    assert window.table.rowCount() == 2


def _show(window):
    """Show the window offscreen and settle the layout.

    The outside-click filter is an application filter installed at
    construction, so it is live as soon as the window exists — showing
    only matters because every simulated click below targets the
    windowHandle, the exact path real mouse input takes (Qt routes it
    to the child widget after the filter has seen it, so row clicks
    still select normally)."""
    window.resize(1000, 700)
    window.show()
    # qWaitForWindowExposed() waits up to 5 s when exposure is delayed on
    # offscreen; the window exposes synchronously on show there, so poll
    # briefly instead — a stuck expose must never eat the job timeout.
    handle = window.windowHandle()
    for _ in range(20):
        if handle is not None and handle.isExposed():
            break
        QTest.qWait(50)
    QApplication.processEvents()     # flush pending layout before geometry math


def _window_point(widget, local=QPoint(10, 15)):
    """A window-local point over `widget` (mapTo, never hardcoded x — the
    RTL layout mirrors the sidebar to the right)."""
    return widget.mapTo(widget.window(), local)


def _click(window, widget, local=QPoint(10, 15)):
    QTest.mouseClick(window.windowHandle(), Qt.LeftButton,
                     pos=_window_point(widget, local))


def test_click_outside_the_table_clears_the_selection(window):
    """A left-click outside the file list (sidebar, another panel) drops
    the selection: no stuck inactive «half-blue» row, the current cell
    goes too, and edit/delete disable exactly as with an empty selection
    (the clear flows through itemSelectionChanged)."""
    _with_two_files(window)
    _show(window)
    window.table.selectRow(0)
    assert window.edit_action.isEnabled()
    assert window.delete_action.isEnabled()

    _click(window, window.nav_rail)                    # the sidebar
    assert len(window.table.selectedItems()) == 0
    assert window.table.currentRow() == -1
    assert not window.edit_action.isEnabled()
    assert not window.delete_action.isEnabled()

    window.table.selectRow(0)
    cs = window.content_stack
    _click(window, cs, QPoint(3, cs.height() // 2))    # canvas margin
    assert len(window.table.selectedItems()) == 0

    window.hide()
    QApplication.processEvents()


def test_click_inside_the_table_still_selects_normally(window):
    """The outside-click rule must not eat the table's own clicks: a row
    selects on click and another row replaces the selection as before."""
    _with_two_files(window)
    _show(window)
    vp = window.table.viewport()

    rect0 = window.table.visualItemRect(window.table.item(0, 0))
    _click(window, vp, rect0.center())
    assert window.table.item(0, 0).isSelected()

    rect1 = window.table.visualItemRect(window.table.item(1, 0))
    _click(window, vp, rect1.center())
    assert window.table.item(1, 0).isSelected()
    assert not window.table.item(0, 0).isSelected()

    window.hide()
    QApplication.processEvents()


def test_ctrl_multiselect_clears_together_on_outside_click(window):
    """Ctrl/Shift multi-select still works inside the table, and one click
    outside clears all of it at once."""
    from PySide6.QtCore import QItemSelectionModel

    _with_two_files(window)
    _show(window)
    window.table.selectRow(0)
    window.table.selectionModel().select(
        window.table.model().index(1, 0),
        QItemSelectionModel.Select | QItemSelectionModel.Rows)
    assert len({i.row() for i in window.table.selectedItems()}) == 2

    _click(window, window.nav_rail)
    assert len(window.table.selectedItems()) == 0

    window.hide()
    QApplication.processEvents()


def test_menu_buttons_keep_the_selection(window):
    """«بسته‌ها»/«بیشتر» menus act on the selection (export scope,
    edit/delete) — their press must not discard it first. Ordinary
    buttons like «ورود فایل» do clear."""
    _with_two_files(window)
    window.table.selectRow(0)

    window._clear_selection_on_outside_click(window.more_button)
    assert len(window.table.selectedItems()) > 0
    window._clear_selection_on_outside_click(window.packages_button)
    assert len(window.table.selectedItems()) > 0

    window._clear_selection_on_outside_click(window.import_button)
    assert len(window.table.selectedItems()) == 0


def test_click_behind_an_open_modal_keeps_the_selection(window):
    """Clicks blocked behind an open modal (delete confirm, import dialog)
    must not silently drop the rows the modal is working on."""
    from PySide6.QtWidgets import QDialog

    _with_two_files(window)
    _show(window)
    window.table.selectRow(0)
    modal = QDialog(window)
    modal.setModal(True)
    modal.show()
    try:
        _click(window, window.nav_rail)
        assert len(window.table.selectedItems()) > 0
    finally:
        # hide + drain NOW: deleteLater alone would leave the dialog
        # registered as the session's active modal widget, blocking
        # input to every later test in the run.
        modal.hide()
        modal.deleteLater()
        QApplication.processEvents()

    window.hide()
    QApplication.processEvents()


def test_click_inside_a_dialog_never_touches_the_selection(window):
    """Dialogs and popups are their own window()/QWindow — clicking inside
    one is not a click outside the file list."""
    from PySide6.QtWidgets import QDialog, QLabel

    _with_two_files(window)
    window.table.selectRow(0)
    dlg = QDialog(window)
    label = QLabel(dlg)
    try:
        window._clear_selection_on_outside_click(label)
        assert len(window.table.selectedItems()) > 0
    finally:
        dlg.deleteLater()


# --- worker completion handlers ---------------------------------------------
# Each handler runs on the UI thread when a background worker finishes.
# They were entirely untested: a broken branch (a cancelled run popping a
# dialog, an error swallowed) would only show up as a user-visible glitch.

class _FakeProgress:
    """The only contract the finish handlers have with the dialog."""

    def __init__(self):
        self.accepted = 0

    def accept(self):
        self.accepted += 1


def test_stats_finished_opens_the_dialog_only_with_results(window, monkeypatch):
    import darspack.ui.dialogs as dialogs_module

    opened = []

    class _StatsDialog:
        def __init__(self, parent, stats):
            opened.append(stats)

        def exec(self):
            return 0

    monkeypatch.setattr(dialogs_module, "StatsDialog", _StatsDialog)
    progress = _FakeProgress()
    window._stats_progress = progress
    window._stats_worker = object()
    window._stats_thread = object()

    window._stats_finished(None)            # cancelled in the progress dialog
    assert progress.accepted == 1
    assert opened == []
    assert window._stats_worker is None and window._stats_thread is None
    assert window._stats_progress is None

    window._stats_progress = _FakeProgress()
    stats = {"file_count": 2, "total_bytes": 10, "dedup_bytes": 0,
             "unclassified": 1, "per_subject": [], "per_kind": []}
    window._stats_finished(stats)
    assert opened == [stats]


def test_duplicates_finished_maps_the_three_tabs(window, monkeypatch):
    import darspack.ui.dialogs as dialogs_module
    from darspack.i18n import tr

    shown = []

    class _DuplicatesDialog:
        def __init__(self, parent, tabs):
            shown.append(tabs)

        def exec(self):
            return 0

    monkeypatch.setattr(dialogs_module, "DuplicatesDialog", _DuplicatesDialog)
    window._dups_progress = _FakeProgress()
    window._duplicates_finished(None)       # cancelled
    assert shown == []
    assert window._dups_progress is None

    window._dups_progress = _FakeProgress()
    report = {"groups": ["g"], "conflicts": ["c"], "renames": ["r"]}
    window._duplicates_finished(report)
    assert shown == [{tr("dups_tab1"): ["g"], tr("dups_tab2"): ["c"],
                      tr("dups_tab3"): ["r"]}]


def test_package_finished_cancel_error_and_success(window, monkeypatch):
    import darspack.ui.main_window as mw
    from darspack.i18n import tr

    window._pkg_progress = _FakeProgress()
    done = []
    window._pkg_on_done = done.append

    window._package_finished({"cancelled": True})
    assert done == []                       # a cancelled run calls nothing
    assert window.statusBar().currentMessage() == tr("pkg_cancelled")
    assert window._pkg_worker is None and window._pkg_thread is None
    assert window._pkg_progress is None and window._pkg_on_done is None

    errors = []
    monkeypatch.setattr(mw.QMessageBox, "critical",
                        lambda *a, **kw: errors.append(a[2]))
    window._pkg_progress = _FakeProgress()
    window._package_finished({"error": "boom"})
    assert errors == ["boom"]
    assert done == []

    window._pkg_progress = _FakeProgress()
    window._pkg_on_done = done.append
    result = {"kind": "export", "info": {"count": 1}}
    window._package_finished(result)
    assert done == [result]                 # the caller's callback got it


def test_detect_setting_reaches_the_import_worker(window, monkeypatch):
    """The opt-in content detection is a setting; the import worker is
    what actually reads it."""
    import darspack.ui.main_window as mw

    captured = []

    class _Signal:
        def connect(self, slot):
            pass

    class _FakeWorker:
        def __init__(self, root, paths, keep, **kwargs):
            captured.append(kwargs)
            self.progress = _Signal()
            self.done = _Signal()

    monkeypatch.setattr(mw, "ImportWorker", _FakeWorker)
    monkeypatch.setattr(mw, "start_worker", lambda worker, parent=None: None)

    window.settings.pop("detect_from_content", None)
    window.run_import_worker(["x.pdf"])
    assert captured[-1]["detect"] is False

    window._import_busy = False
    window.settings["detect_from_content"] = True
    window.run_import_worker(["y.pdf"])
    assert captured[-1]["detect"] is True


# --- invalid stored names stay safe in the window ----------------------------

def _table_row_index(win, file_id):
    from PySide6.QtCore import Qt as _Qt
    for r in range(win.table.rowCount()):
        item = win.table.item(r, 0)
        if item is not None and item.data(_Qt.UserRole) == file_id:
            return r
    return -1


def _seed_invalid_stored_row(window):
    """One healthy file plus one whose catalog stored_name cannot be
    resolved inside files/ (a separator is not a plain file name)."""
    from darspack.core.importer import import_file
    good = window.lib.root.parent / "good.pdf"
    good.write_bytes(b"good")
    bad = window.lib.root.parent / "bad.pdf"
    bad.write_bytes(b"bad")
    import_file(window.lib, good)
    result = import_file(window.lib, bad)
    with window.lib.conn:
        window.lib.conn.execute(
            "UPDATE files SET stored_name='../evil.pdf' WHERE id=?",
            (result.file_id,))
    window.refresh()
    return result.file_id


def test_open_invalid_stored_name_shows_unavailable(window):
    from darspack.i18n import tr
    bad_id = _seed_invalid_stored_row(window)
    window.table.selectRow(_table_row_index(window, bad_id))
    window.open_selected_file()       # must not raise
    assert window.statusBar().currentMessage() == tr("err_file_unavailable")


def test_reveal_invalid_stored_name_shows_unavailable(window):
    from darspack.i18n import tr
    bad_id = _seed_invalid_stored_row(window)
    window.table.selectRow(_table_row_index(window, bad_id))
    window.reveal_selected_file()     # must not raise
    assert window.statusBar().currentMessage() == tr("err_file_unavailable")


def test_copy_paths_skips_invalid_stored_names(window):
    from PySide6.QtWidgets import QApplication
    _seed_invalid_stored_row(window)
    window.table.selectAll()
    window.copy_selected_paths()
    text = QApplication.clipboard().text()
    assert "evil" not in text
    assert ".." not in text
    assert text.strip()           # the healthy file's path is still copied


def test_delete_invalid_stored_name_removes_catalog_row(window, monkeypatch):
    from PySide6.QtWidgets import QMessageBox
    monkeypatch.setattr(QMessageBox, "question",
                        staticmethod(lambda *a, **k: QMessageBox.Yes))
    bad_id = _seed_invalid_stored_row(window)
    window.delete_file(bad_id)        # confirmation answered Yes here
    assert window.lib.conn.execute(
        "SELECT COUNT(*) c FROM files WHERE id=?", (bad_id,)
    ).fetchone()["c"] == 0
    assert window.table.rowCount() == 1      # the healthy file remains listed


# --- opening checks the stored suffix, not only the displayed name ----------

def test_open_warns_when_stored_suffix_is_executable(window, monkeypatch):
    from darspack.core.importer import import_file
    from darspack.i18n import tr
    src = window.lib.root.parent / "report.pdf"
    src.write_bytes(b"report")
    result = import_file(window.lib, src)
    with window.lib.conn:
        window.lib.conn.execute(
            "UPDATE files SET stored_name='000777.exe' WHERE id=?",
            (result.file_id,))
    (window.lib.files_dir / "000777.exe").write_bytes(b"MZ")
    window.refresh()
    window.table.selectRow(_table_row_index(window, result.file_id))

    asked = []
    opened = []
    monkeypatch.setattr(
        QMessageBox, "question",
        staticmethod(lambda *a, **k: asked.append(a) or QMessageBox.No))
    monkeypatch.setattr(mw_module.QDesktopServices, "openUrl",
                        lambda url: opened.append(url) or True)
    window.open_selected_file()
    assert len(asked) == 1                     # warned before opening
    assert asked[0][2] == tr("open_exec_confirm").format(name="report.pdf")
    assert opened == []                        # «No» kept it closed


def test_open_normal_pdf_does_not_warn(window, monkeypatch):
    from darspack.core.importer import import_file
    src = window.lib.root.parent / "notes.pdf"
    src.write_bytes(b"notes")
    result = import_file(window.lib, src)
    window.refresh()
    window.table.selectRow(_table_row_index(window, result.file_id))

    asked = []
    opened = []
    monkeypatch.setattr(
        QMessageBox, "question",
        staticmethod(lambda *a, **k: asked.append(a) or QMessageBox.Yes))
    monkeypatch.setattr(mw_module.QDesktopServices, "openUrl",
                        lambda url: opened.append(url) or True)
    window.open_selected_file()
    assert asked == []
    assert len(opened) == 1


# --- a failed background search keeps the last good rows ---------------------

def test_search_failure_keeps_rows_and_shows_error(window):
    from darspack.core.importer import import_file
    from darspack.i18n import tr
    for name in ("one.pdf", "two.pdf"):
        src = window.lib.root.parent / name
        src.write_bytes(name.encode())
        import_file(window.lib, src)
    window.refresh()
    shown_before = [r["id"] for r in window.last_rows]
    window._search_failed("database exploded")
    assert [r["id"] for r in window.last_rows] == shown_before
    assert window.table.rowCount() == len(shown_before)
    assert window.statusBar().currentMessage() == tr("search_failed")


def test_search_worker_failure_signal_is_connected(window, monkeypatch):
    """The worker may carry a `failed` signal; when it does, the window
    listens to it (looked up defensively, so a worker without the signal
    still works)."""
    from darspack.core.importer import import_file
    from darspack.i18n import tr
    import darspack.ui.workers as workers_module
    src = window.lib.root.parent / "one.pdf"
    src.write_bytes(b"one")
    import_file(window.lib, src)
    window.refresh()

    class FakeSearchWorker(QObject):
        done = Signal(object, int, int)
        failed = Signal(str)

        def __init__(self, root, generation, **kwargs):
            super().__init__()
            self.generation = generation

    class _FakeThread:
        def isRunning(self):
            return False

        def quit(self):
            pass

        def wait(self, timeout=None):
            return True

    monkeypatch.setattr(workers_module, "SearchWorker", FakeSearchWorker)
    monkeypatch.setattr(mw_module, "start_worker",
                        lambda worker, parent=None: _FakeThread())
    window._start_search(window._filter_snapshot())
    worker = window._search_worker
    worker.failed.emit("boom")
    assert window.statusBar().currentMessage() == tr("search_failed")
    assert window.table.rowCount() == 1         # last good rows stay


# --- applying search results stays bounded -----------------------------------

def _fake_row(fid):
    return {"id": fid, "original_name": f"f{fid}.pdf", "subject_name": None,
            "chapter": None, "lesson": None, "kind": None,
            "size_bytes": 10, "imported_at": "2026-10-24T12:00:00",
            "school_year": None, "stored_name": f"{fid:06d}.pdf",
            "available": 1}


def test_apply_search_rows_caps_itemised_rows(window):
    from darspack import i18n
    from darspack.i18n import tr
    snap = {"subject_data": None, "school_year": None, "query": "",
            "kind": None, "subject_id": None, "unclassified_only": False}
    rows = [_fake_row(i + 1) for i in range(2500)]
    window._apply_search_rows(rows, 2500, snap)
    assert window.table.rowCount() == mw_module.TABLE_CAP
    assert len(window.last_rows) == mw_module.TABLE_CAP
    assert window.count_label.text() == tr("status_files_capped").format(
        shown=i18n.num(mw_module.TABLE_CAP), total=i18n.num(2500))


def test_nav_subject_reload_is_coalesced(window, qapp):
    """Several applies in a row must schedule ONE shelf reload, not rerun
    it synchronously on every apply."""
    from darspack.core.importer import import_file
    src = window.lib.root.parent / "one.pdf"
    src.write_bytes(b"one")
    import_file(window.lib, src)
    window.refresh()
    snap = window._filter_snapshot()
    rows = list(window.last_rows)

    timer = getattr(window, "_nav_reload_timer", None)
    if timer is not None:
        timer.stop()
    calls = []
    window._reload_nav_subjects = lambda: calls.append(1)
    window._apply_search_rows(rows, len(rows), snap)
    window._apply_search_rows(rows, len(rows), snap)
    assert calls == []                          # nothing ran synchronously
    qapp.processEvents()
    assert calls == [1]                         # one coalesced reload


# --- restart: spawn checked, old writers waited out ---------------------------

def test_restart_failed_spawn_warns_and_does_not_quit(window, monkeypatch):
    from darspack.i18n import tr
    boxes = []
    monkeypatch.setattr(
        QMessageBox, "critical",
        staticmethod(lambda *a, **k: boxes.append(a) or QMessageBox.Ok))
    quit_calls = []
    result = window._restart_now(spawn=lambda: False,
                                 quit_app=lambda: quit_calls.append(1))
    assert result is False
    assert quit_calls == []                     # app path did not quit
    assert boxes and boxes[0][2] == tr("restart_failed")


def test_restart_waits_for_parked_thread_before_spawn(window, monkeypatch):
    order = []

    class FakeThread:
        def __init__(self):
            self.calls = 0
            self._running = True

        def isRunning(self):
            return self._running

        def quit(self):
            order.append("quit")

        def wait(self, timeout=None):
            self.calls += 1
            order.append("wait")
            if self.calls >= 2:
                self._running = False
            return not self._running

    fake = FakeThread()
    monkeypatch.setattr(mw_module, "LINGERING_THREADS", [fake])
    spawned_when_finished = []

    def spawn():
        order.append("spawn")
        spawned_when_finished.append(not fake.isRunning())
        return True

    quit_calls = []
    result = window._restart_now(spawn=spawn,
                                 quit_app=lambda: quit_calls.append(1))
    assert result is True
    assert quit_calls == [1]
    assert spawned_when_finished == [True]      # spawn saw a finished thread
    assert order[-1] == "spawn" and "wait" in order[:-1]


# --- sharing: mode choice reaches the server, count is cumulative ------------

class _FakeShareServer:
    captured: dict = {}

    def __init__(self, root, read_only=True, **kwargs):
        type(self).captured = {"read_only": read_only}
        self.pin = "123456"
        self.port = 9
        self.read_only = read_only
        self._running = False

    def start(self):
        self._running = True
        return ["http://127.0.0.1:9/"]

    def is_running(self):
        return self._running

    def stop(self):
        self._running = False


def test_share_passes_read_only_choice_and_names_the_mode(window, monkeypatch):
    from PySide6.QtCore import QObject as _QObject
    from darspack.i18n import tr

    class FakeShareDialog(_QObject):
        read_only = False                       # the other mode chosen

        def __init__(self, parent, server, urls, on_close=None):
            super().__init__(parent)
            self.server = server

        def show(self):
            pass

        def raise_(self):
            pass

        def activateWindow(self):
            pass

        def close(self):
            pass

    monkeypatch.setattr("darspack.web.server.ShareServer", _FakeShareServer)
    monkeypatch.setattr(mw_module.dialogs, "ShareDialog", FakeShareDialog)
    try:
        window.toggle_share()
        # the view-only default reaches the constructor …
        assert _FakeShareServer.captured["read_only"] is True
        # … and the dialog's own choice is applied to the live server
        assert window.share_server.read_only is False
        text = window.info_bar_label.text()
        assert tr("share_mode_sync") in text
        assert tr("share_clears_not_synced") in text
    finally:
        window.stop_share(sync=True)


def test_share_new_files_counter_is_session_cumulative(window):
    from darspack import i18n
    from darspack.core.importer import import_file
    from darspack.i18n import tr
    for name in ("a.pdf", "b.pdf", "c.pdf"):
        src = window.lib.root.parent / name
        src.write_bytes(name.encode())
        import_file(window.lib, src)
    server = _FakeShareServer(str(window.lib.root))
    server._running = True
    window.share_server = server
    window._share_file_count = 1                # baseline when sharing began
    window._share_new_count = 0
    try:
        window._check_share_session()
        assert window._share_new_count == 2
        src = window.lib.root.parent / "d.pdf"
        src.write_bytes(b"d")
        import_file(window.lib, src)
        window._check_share_session()
        assert window._share_new_count == 3     # batches add up, never reset
        assert window.statusBar().currentMessage() == \
            tr("share_new_files").format(i18n.num(3))
    finally:
        window.share_server = None


# --- accessible names and real checked state ---------------------------------

def test_toggle_controls_have_names_and_checked_state(window):
    for btn in (window.clear_search_button, window.more_button,
                window.btn_view_table, window.btn_view_cards,
                window.nav_all, window.nav_unclassified, window.nav_trash):
        assert btn.accessibleName(), btn.objectName()
    assert window.btn_view_table.isCheckable()
    assert window.btn_view_table.isChecked()
    assert window.btn_view_cards.isCheckable()
    assert not window.btn_view_cards.isChecked()

    window._set_view_mode("cards")
    assert window.btn_view_cards.isChecked()
    assert not window.btn_view_table.isChecked()
    window._set_view_mode("table")

    assert window.nav_all.isCheckable() and window.nav_all.isChecked()
    window._select_nav_filter(-1, None)
    assert window.nav_unclassified.isChecked()
    assert not window.nav_all.isChecked()


# --- small screens: the minimum size fits the available screen ----------------

def test_minimum_size_helper_caps_to_available_screen():
    from darspack.ui.main_window import capped_minimum_size
    assert capped_minimum_size(1920, 1080) == (1000, 600)
    assert capped_minimum_size(800, 480) == (768, 448)
    assert capped_minimum_size(320, 240) == (320, 240)
