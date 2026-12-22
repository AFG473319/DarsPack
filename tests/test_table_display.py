"""The merged «فصل / درس» table cell and table display/sorting tests."""
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QLabel

from darspack.ui.main_window import (
    TableSortItem, chapter_lesson_display, MainWindow,
)
from darspack.core.library import Library
from darspack.core.importer import import_file


def test_chapter_only():
    assert chapter_lesson_display(3, None) == "فصل ۳"


def test_lesson_only():
    assert chapter_lesson_display(None, 5) == "درس ۵"


def test_both():
    assert chapter_lesson_display(2, 5) == "فصل ۲ / درس ۵"


def test_neither():
    assert chapter_lesson_display(None, None) == "—"


def test_two_digit_numbers_use_persian_digits():
    assert chapter_lesson_display(12, None) == "فصل ۱۲"


def test_table_sort_item_numeric_and_tuple_sorting():
    item1 = TableSortItem("10 KB")
    item1.setData(TableSortItem.SORT_KEY_ROLE, 10240)

    item2 = TableSortItem("2 KB")
    item2.setData(TableSortItem.SORT_KEY_ROLE, 2048)

    item3 = TableSortItem("1.5 MB")
    item3.setData(TableSortItem.SORT_KEY_ROLE, 1572864)

    # Lexicographically, "1.5 MB" < "10 KB" < "2 KB"
    # But with SORT_KEY_ROLE, 2048 < 10240 < 1572864
    assert item2 < item1
    assert item1 < item3
    assert not (item3 < item1)

    # Tuple sorting for chapter / lesson
    c2 = TableSortItem("فصل ۲")
    c2.setData(TableSortItem.SORT_KEY_ROLE, (2, 0))
    c10 = TableSortItem("فصل ۱۰")
    c10.setData(TableSortItem.SORT_KEY_ROLE, (10, 0))

    assert c2 < c10
    assert not (c10 < c2)


def test_file_type_icons(tmp_path, qapp):
    win = MainWindow(tmp_path / "lib",
                     {"language": "fa", "font_size": 10,
                      "library": str(tmp_path / "lib")},
                     tmp_path / "settings.json")
    try:
        icon_pdf = win._file_icon_for("test.pdf")
        icon_zip = win._file_icon_for("archive.zip")
        icon_pkg = win._file_icon_for("pack.darspack")
        icon_txt = win._file_icon_for("notes.txt")

        assert not icon_pdf.isNull()
        assert not icon_zip.isNull()
        assert not icon_pkg.isNull()
        assert not icon_txt.isNull()
    finally:
        win.lib.close()
        # destroy the window now: its application-wide event filter lives
        # until the window is gone and slows every later test
        win.close()
        win.deleteLater()
        QApplication.processEvents()


def test_copy_selected_names_and_paths(tmp_path, qapp):
    with Library(tmp_path / "lib") as lib:
        f1 = tmp_path / "f1.pdf"
        f1.write_bytes(b"data1")
        import_file(lib, f1)

        f2 = tmp_path / "f2.pdf"
        f2.write_bytes(b"data2")
        import_file(lib, f2)

    win = MainWindow(tmp_path / "lib",
                     {"language": "fa", "font_size": 10,
                      "library": str(tmp_path / "lib")},
                     tmp_path / "settings.json")
    try:
        win.table.selectAll()
        win.copy_selected_names()
        text = QApplication.clipboard().text()
        assert "f1.pdf" in text and "f2.pdf" in text

        win.copy_selected_paths()
        path_text = QApplication.clipboard().text()
        assert "files" in path_text
    finally:
        win.lib.close()
        win.close()
        win.deleteLater()
        QApplication.processEvents()


PERSIAN_DIGITS = "۰۱۲۳۴۵۶۷۸۹"


def test_english_mode_cells_have_no_persian_digits(tmp_path, qapp):
    """Date and year cells follow the active language: English mode shows
    Latin digits everywhere, including the year filter labels."""
    from darspack import i18n

    i18n.set_language("en")
    try:
        with Library(tmp_path / "lib") as lib:
            src = tmp_path / "notes.pdf"
            src.write_bytes(b"notes")
            import_file(lib, src, meta={"school_year": "1405-1406",
                                        "kind": "جزوه"})
            win = MainWindow(lib.root,
                             {"language": "en", "font_size": 10,
                              "library": str(lib.root)},
                             tmp_path / "settings.json")
            try:
                win.refresh()
                for col in (5, 6):                 # date, year
                    text = win.table.item(0, col).text()
                    assert not any(ch in PERSIAN_DIGITS for ch in text), text
                year_texts = [win.year_combo.itemText(i)
                              for i in range(win.year_combo.count())]
                assert "1405-1406" in year_texts
                assert not any(ch in PERSIAN_DIGITS
                               for t in year_texts for ch in t)
            finally:
                win.lib.close()
                win.close()
                win.deleteLater()
                QApplication.processEvents()
    finally:
        i18n.set_language("fa")


def test_english_year_column_and_card_chips_fit(tmp_path, qapp):
    """In English mode the Latin school year must not elide and the card
    kind chip must show the translated label with its stored-kind colour."""
    from darspack import i18n
    from darspack.ui.delegates import KIND_BADGES

    i18n.set_language("en")
    try:
        with Library(tmp_path / "lib") as lib:
            src = tmp_path / "notes.pdf"
            src.write_bytes(b"notes")
            import_file(lib, src, meta={"school_year": "1405-1406",
                                        "kind": "نمونه‌سوال"})
            win = MainWindow(lib.root,
                             {"language": "en", "font_size": 10,
                              "library": str(lib.root)},
                             tmp_path / "settings.json")
            try:
                win.refresh()
                fm = win.table.fontMetrics()
                assert win.table.columnWidth(6) >= fm.horizontalAdvance(
                    "1405-1406") + 8
                win._set_view_mode("cards")
                card_chips = win.findChildren(QLabel, "CardKindChip")
                assert [w.text() for w in card_chips] == [i18n.tr("kind_exam")]
                assert all(f"color: {KIND_BADGES['نمونه‌سوال']}" in w.styleSheet()
                           for w in card_chips)
            finally:
                win.lib.close()
                win.close()
                win.deleteLater()
                QApplication.processEvents()
    finally:
        i18n.set_language("fa")


def test_inline_kind_combo_labels_follow_active_language(tmp_path, qapp):
    """The kind filter shows the active language's labels while the stored
    filter value stays the catalogued kind."""
    from darspack import i18n

    i18n.set_language("en")
    try:
        win = MainWindow(tmp_path / "lib",
                         {"language": "en", "font_size": 10,
                          "library": str(tmp_path / "lib")},
                         tmp_path / "settings.json")
        try:
            labels = [win.kind_combo.itemText(i)
                      for i in range(win.kind_combo.count())]
            assert i18n.tr("kind_notes") in labels
            assert i18n.tr("kind_exam") in labels
            values = [win.kind_combo.itemData(i)
                      for i in range(win.kind_combo.count())]
            assert "جزوه" in values and "نمونه‌سوال" in values
        finally:
            win.lib.close()
            win.close()
            win.deleteLater()
            QApplication.processEvents()
    finally:
        i18n.set_language("fa")


def test_jalali_datetime_includes_time_of_day():
    """Activity stamps need a time of day, not only the date — and the
    digits follow the active language like every other number."""
    from darspack import i18n
    from darspack.ui.main_window import jalali_datetime

    i18n.set_language("fa")
    try:
        assert jalali_datetime("2026-10-24T13:05:00") == "۱۴۰۵/۰۸/۰۲ ۱۳:۰۵"
    finally:
        i18n.set_language("en")
    try:
        assert jalali_datetime("2026-10-24T13:05:00") == "1405/08/02 13:05"
    finally:
        i18n.set_language("fa")
