"""Tests for the desktop dialogs (offscreen Qt, no display needed).

The metadata dialog crashed on open when the file had no subject
(IndexError: No item with that key — sqlite3.Row's way of saying the
column is missing). These tests would have caught it.
"""
from pathlib import Path
from types import SimpleNamespace

import pytest
from PySide6.QtWidgets import QPushButton

from darspack.core.importer import import_file
from darspack.core.library import Library

# anchored to the repo root, so the suite runs from any working directory
REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture()
def lib_with_file(tmp_path):
    with Library(tmp_path / "lib") as lib:
        src = tmp_path / "نمونه سوال ریاضی فصل 3.pdf"
        src.write_bytes(b"demo")
        import_file(lib, src)
        file_id = lib.conn.execute("SELECT id FROM files").fetchone()["id"]
        yield lib, file_id, tmp_path


def test_metadata_dialog_opens_with_suggestion(lib_with_file, qapp):
    from darspack.ui.dialogs import MetadataDialog
    lib, file_id, _ = lib_with_file
    dlg = MetadataDialog(None, lib, file_id)          # used to crash here
    # The importer no longer auto-applies the SUBJECT (the user classifies
    # in the ClassifyDialog); it shows the stored one — empty here.
    # Filename guesses (chapter/kind) are not stored either, so this
    # edit dialog starts blank for them; only a confirmed classify
    # save writes values.
    assert dlg.subject.currentText() == ""
    assert dlg.chapter.value() == 0
    assert dlg.kind.currentText() == ""


def test_metadata_dialog_save_updates_catalog(lib_with_file, qapp):
    from darspack.ui.dialogs import MetadataDialog
    lib, file_id, _ = lib_with_file
    dlg = MetadataDialog(None, lib, file_id)
    dlg.subject.setCurrentText("فیزیک")
    dlg.chapter.setValue(4)
    dlg.kind.setCurrentText("جزوه")
    dlg.tags.setText("امتحان، فصل اول")
    dlg.note.setText("تست")
    dlg._save()

    row = lib.conn.execute(
        """SELECT f.chapter, f.kind, f.note, s.name AS subject_name
           FROM files f LEFT JOIN subjects s ON s.id = f.subject_id
           WHERE f.id=?""", (file_id,)).fetchone()
    assert row["subject_name"] == "فیزیک"             # new subject created
    assert row["chapter"] == 4 and row["kind"] == "جزوه"
    tags = [t["name"] for t in lib.conn.execute(
        """SELECT t.name FROM tags t JOIN file_tags ft ON ft.tag_id=t.id
           WHERE ft.file_id=? ORDER BY t.id""", (file_id,))]
    assert tags == ["امتحان", "فصل اول"]


def test_metadata_dialog_opens_for_unclassified_file(tmp_path, qapp):
    """A file with no suggestions at all must still open the dialog."""
    from darspack.ui.dialogs import MetadataDialog
    with Library(tmp_path / "lib") as lib:
        src = tmp_path / "IMG_20260101_1234.pdf"
        src.write_bytes(b"camera-dump")
        import_file(lib, src)
        file_id = lib.conn.execute("SELECT id FROM files").fetchone()["id"]
        dlg = MetadataDialog(None, lib, file_id)
        assert dlg.subject.currentText() == ""


def test_metadata_spinboxes_show_persian_digits(lib_with_file, qapp):
    """Chapter/lesson spinboxes showed Latin 3/0 in the Persian
    UI; a Persian QLocale makes the widget render ۰-۹."""
    from darspack.ui.dialogs import MetadataDialog
    lib, file_id, _ = lib_with_file
    dlg = MetadataDialog(None, lib, file_id)
    dlg.chapter.setValue(3)
    dlg.lesson.setValue(12)
    assert dlg.chapter.text() == "۳"
    assert dlg.lesson.text() == "۱۲"
    assert dlg.chapter.value() == 3               # parsing stays numeric


def test_metadata_dialog_shows_the_file_and_offers_cancel(lib_with_file, qapp):
    """The dialog must say which file is being edited, and Cancel must be
    available (it previously had only the save button)."""
    from PySide6.QtWidgets import QLabel, QPushButton

    from darspack.i18n import tr
    from darspack.ui.dialogs import MetadataDialog
    lib, file_id, _ = lib_with_file
    dlg = MetadataDialog(None, lib, file_id)
    assert any(dlg.row["original_name"] in label.text()
               for label in dlg.findChildren(QLabel))
    assert tr("cancel") in {b.text() for b in dlg.findChildren(QPushButton)}


def test_settings_advanced_fields_are_collapsed(tmp_path, qapp):
    """Feedback endpoints are developer-facing; they live under an
    «پیشرفته» toggle instead of the first screen."""
    from darspack.ui.dialogs import SettingsDialog
    path = tmp_path / "settings.json"
    dlg = SettingsDialog(None, {"language": "fa", "font_size": 10,
                                "library": ""}, path)
    assert dlg.advanced_fields.isHidden()
    dlg.advanced.setChecked(True)
    assert not dlg.advanced_fields.isHidden()


def test_feedback_dialog_offers_cancel(qapp):
    from PySide6.QtWidgets import QPushButton

    from darspack.i18n import tr
    from darspack.ui.dialogs import FeedbackDialog
    dlg = FeedbackDialog(None, {})
    assert tr("cancel") in {b.text() for b in dlg.findChildren(QPushButton)}


def test_metadata_dialog_saves_year_and_lesson_without_a_teacher_field(
        lib_with_file, qapp):
    """A3/A3b: year and lesson persist; the teacher input was removed
    (it confused the flow), and saving must preserve an existing teacher
    rather than wiping it."""
    from darspack.core import db
    from darspack.ui.dialogs import MetadataDialog
    lib, file_id, _ = lib_with_file
    with lib.conn:
        teacher_id = db.get_or_create(lib.conn, "teachers", "آقای رضایی")
        lib.conn.execute("UPDATE files SET teacher_id=? WHERE id=?",
                         (teacher_id, file_id))
    dlg = MetadataDialog(None, lib, file_id)
    assert not hasattr(dlg, "teacher")            # the confusing field is gone
    dlg.subject.setCurrentText("ریاضی")
    dlg.lesson.setValue(7)
    dlg.year.setCurrentText("1403-1404")
    dlg._save()
    row = lib.conn.execute(
        """SELECT f.lesson, f.school_year, f.chapter,
                  t.name AS teacher_name
           FROM files f LEFT JOIN teachers t ON t.id=f.teacher_id
           WHERE f.id=?""", (file_id,)).fetchone()
    assert row["lesson"] == 7
    assert row["school_year"] == "1403-1404"
    assert row["teacher_name"] == "آقای رضایی"   # stored data preserved
    # reopening shows the stored values back
    dlg2 = MetadataDialog(None, lib, file_id)
    from darspack.core.normalize import latin_digits
    # displayed in Persian digits, stored/read back as Latin
    assert latin_digits(dlg2.year.currentText()) == "1403-1404"
    assert dlg2.lesson.value() == 7


def test_save_feedback_writes_jsonl(lib_with_file, qapp, monkeypatch):
    """The feedback form's save path: one JSON line per entry (the full
    payload from build_feedback_payload — same shape as the POST), in
    the per-user app-data folder, never in the library root."""
    import json

    from darspack import feedback_config
    from darspack.ui.dialogs import build_feedback_payload, save_feedback
    lib, _, tmp_path = lib_with_file
    storage = tmp_path / "app-data" / "feedback"
    monkeypatch.setattr(feedback_config, "feedback_storage_dir",
                        lambda: storage)

    class Parent:                       # minimal stand-in for MainWindow
        pass
    Parent.lib = lib
    payload = build_feedback_payload(5, "fb_cat_praise",
                                     "سؤال: می‌شود فصل را حذف کرد؟", "")
    save_feedback(Parent(), payload)

    lines = (storage / "feedback.jsonl").read_text(
        encoding="utf-8").strip().splitlines()
    assert len(lines) == 1
    assert json.loads(lines[0])["message"].startswith("سؤال")
    assert not (tmp_path / "lib" / "feedback.jsonl").exists()


def test_feedback_files_migrate_from_library_root(lib_with_file, qapp,
                                                  monkeypatch):
    """Queue, draft and mirror left in an old library root move to the
    app-data folder on first use, and a local-only entry is never
    offered for sending later."""
    import json

    from darspack import feedback_config
    from darspack.ui.dialogs import load_pending, queue_pending
    lib, _, tmp_path = lib_with_file
    storage = tmp_path / "app-data" / "feedback"
    monkeypatch.setattr(feedback_config, "feedback_storage_dir",
                        lambda: storage)
    lib_root = tmp_path / "lib"
    payload = {"message": "queued", "contact": ""}
    (lib_root / "feedback_pending.json").write_text(
        json.dumps([{"payload": payload, "mirrored": False}]),
        encoding="utf-8")
    (lib_root / "feedback_draft.json").write_text(
        json.dumps({"message": "draft"}), encoding="utf-8")
    (lib_root / "feedback.jsonl").write_text(
        json.dumps(payload) + "\n", encoding="utf-8")

    class Parent:
        pass
    Parent.lib = lib

    pending = load_pending(Parent())
    assert [e["payload"] for e in pending] == [payload]
    assert (storage / "feedback_draft.json").is_file()
    assert (storage / "feedback.jsonl").is_file()
    assert not (lib_root / "feedback_pending.json").exists()

    assert queue_pending(Parent(), {"message": "local", "contact": ""},
                         never_send=True)
    assert [e["payload"] for e in load_pending(Parent())] == [payload]


def test_bulk_edit_diacritic_only_subject_changes_nothing(lib_with_file,
                                                          qapp,
                                                          monkeypatch):
    """A subject name with no searchable text must never blank the
    subject of every selected file."""
    from darspack.core import db
    from darspack.ui import dialogs

    lib, file_id, _ = lib_with_file
    with lib.conn:
        sid = db.get_or_create(lib.conn, "subjects", "ریاضی")
        lib.conn.execute("UPDATE files SET subject_id=? WHERE id=?",
                         (sid, file_id))
    dlg = dialogs.BulkEditDialog(None, lib, [file_id])
    dlg.subject.setEditText("ًٌ")          # diacritics only
    warnings = []
    monkeypatch.setattr(dialogs.QMessageBox, "warning",
                        lambda *a, **k: warnings.append(a))
    dlg._apply()
    row = lib.conn.execute("SELECT subject_id FROM files WHERE id=?",
                           (file_id,)).fetchone()
    assert row["subject_id"] == sid
    assert warnings


def test_metadata_save_refuses_concurrent_tag_edit(lib_with_file, qapp,
                                                   monkeypatch):
    """Tags ride in the same drift guard as the other fields: a tag
    edit landing after the dialog opened is never overwritten."""
    from darspack.core import db
    from darspack.ui import dialogs

    lib, file_id, _ = lib_with_file
    dlg = dialogs.MetadataDialog(None, lib, file_id)
    dlg.note.setText("edited note")
    with lib.conn:
        tid = db.get_or_create(lib.conn, "tags", "concurrent")
        lib.conn.execute(
            "INSERT OR IGNORE INTO file_tags(file_id, tag_id) "
            "VALUES (?,?)", (file_id, tid))
    warnings = []
    monkeypatch.setattr(dialogs.QMessageBox, "warning",
                        lambda *a, **k: warnings.append(a))
    dlg._save()
    row = lib.conn.execute("SELECT note FROM files WHERE id=?",
                           (file_id,)).fetchone()
    assert (row["note"] or "") != "edited note"
    tags = [t["name"] for t in lib.conn.execute(
        """SELECT t.name FROM tags t JOIN file_tags ft
           ON ft.tag_id=t.id WHERE ft.file_id=?""", (file_id,))]
    assert tags == ["concurrent"]
    assert warnings


def test_every_dialog_constructs_offscreen(tmp_path, qapp):
    """Construction sweep: every dialog's __init__ runs without crashing.

    exec()/file dialogs can't run in tests, but the metadata-dialog bug
    lived entirely in __init__ — constructing all dialogs catches that
    whole class before a user ever clicks.
    """
    from types import SimpleNamespace

    from PySide6.QtWidgets import QWidget

    from darspack.ui.dialogs import (
        ActivityDialog, ClassifyDialog, DuplicatesDialog, ExportDialog,
        FeedbackDialog, MetadataDialog, SettingsDialog, ShareDialog,
        StatsDialog, StatsProgressDialog, VerifyReportDialog,
    )

    with Library(tmp_path / "lib") as lib:
        src = tmp_path / "نمونه سوال ریاضی فصل 3.pdf"
        src.write_bytes(b"demo")
        import_file(lib, src)
        file_id = lib.conn.execute("SELECT id FROM files").fetchone()["id"]

        # a real widget parent (dialogs require QWidget | None) carrying
        # the attributes the dialogs read from the MainWindow
        parent = QWidget()
        parent.lib = lib
        parent.last_rows = []
        group = SimpleNamespace(label_fa="تکراری کامل", rows=[],
                                detail_fa="test")

        dialogs_to_build = [
            lambda: MetadataDialog(parent, lib, file_id),
            lambda: ClassifyDialog(parent, lib, [file_id]),
            lambda: DuplicatesDialog(parent, {"tab": [group]}),
            lambda: ExportDialog(parent, [file_id]),
            lambda: SettingsDialog(parent, {"language": "fa", "font_size": 10,
                                            "library": str(tmp_path)},
                                   tmp_path / "settings.json"),
            lambda: ShareDialog(parent, SimpleNamespace(pin="۱۲۳۴۵۶"),
                                ["http://192.168.1.5:8000/"], on_close=None),
            lambda: VerifyReportDialog(parent, "x.zip",
                                       SimpleNamespace(ok=True, problems=[]),
                                       library=lib, offer_import=False),
            lambda: ActivityDialog(parent, lib),
            lambda: StatsDialog(parent, {"file_count": 0,
                                         "dedup_bytes": 0}),
            lambda: StatsProgressDialog(parent),
            lambda: FeedbackDialog(parent, {"feedback_endpoint": "",
                                            "feedback_form_url": ""}),
        ]
        built = []
        for build in dialogs_to_build:
            dlg = build()          # any crash here = a user-facing bug
            built.append(dlg)
            dlg.deleteLater()
        # Flush the queued deletions INSIDE this test. If they stay pending,
        # a later test's event-loop wait (QTest.qWait) processes them after
        # the parent widget's Python wrapper is gone — an access-violation
        # crash class hit when the debounce tests added qWait to the suite.
        from PySide6.QtCore import QCoreApplication, QEvent
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)


# --- interaction edges of the save paths ---------------------------------

def test_metadata_tag_parsing_tolerates_messy_input(lib_with_file, qapp):
    """Mixed commas, doubles, blanks and a repeated tag → exactly a, b, c."""
    from darspack.ui.dialogs import MetadataDialog
    lib, file_id, _ = lib_with_file
    dlg = MetadataDialog(None, lib, file_id)
    dlg.tags.setText("a, b ، ، c ، b")        # Latin + Persian commas, dup
    dlg._save()
    tags = [t["name"] for t in lib.conn.execute(
        """SELECT t.name FROM tags t JOIN file_tags ft ON ft.tag_id=t.id
           WHERE ft.file_id=? ORDER BY t.name""", (file_id,))]
    assert tags == ["a", "b", "c"]            # INSERT OR IGNORE: no dup row


def test_metadata_clearing_tags_removes_links(lib_with_file, qapp):
    from darspack.ui.dialogs import MetadataDialog
    lib, file_id, _ = lib_with_file
    dlg = MetadataDialog(None, lib, file_id)
    dlg.tags.setText("قدیمی")
    dlg._save()
    dlg2 = MetadataDialog(None, lib, file_id)
    dlg2.tags.setText("   ")                  # user wiped the field
    dlg2._save()
    count = lib.conn.execute(
        "SELECT COUNT(*) c FROM file_tags WHERE file_id=?",
        (file_id,)).fetchone()["c"]
    assert count == 0


def test_metadata_subject_reuse_across_spellings(lib_with_file, qapp):
    """«رياضي» (Arabic ي) after «ریاضی» must reuse the same subjects row."""
    from darspack.ui.dialogs import MetadataDialog
    lib, file_id, _ = lib_with_file
    dlg = MetadataDialog(None, lib, file_id)
    dlg.subject.setCurrentText("ریاضی")
    dlg._save()
    first = lib.conn.execute(
        "SELECT subject_id FROM files WHERE id=?", (file_id,)).fetchone()["subject_id"]
    dlg2 = MetadataDialog(None, lib, file_id)
    dlg2.subject.setCurrentText("رياضي")      # same subject, other keyboard
    dlg2._save()
    second = lib.conn.execute(
        "SELECT subject_id FROM files WHERE id=?", (file_id,)).fetchone()["subject_id"]
    # both spellings land on ONE subjects row («ریاضی» is among the A1
    # seeded defaults, so nothing new is created at all)
    count = lib.conn.execute("SELECT COUNT(*) c FROM subjects").fetchone()["c"]
    assert second == first
    assert count == 1      # presets are not seeded: only the saved subject exists


def test_settings_dialog_writes_json(tmp_path, qapp):
    import json

    from darspack.ui.dialogs import SettingsDialog
    path = tmp_path / "settings.json"
    settings = {"language": "fa", "font_size": 10, "library": ""}
    dlg = SettingsDialog(None, settings, path)
    dlg.lang.setCurrentIndex(1)               # English
    dlg.font_size.setValue(14)
    dlg.library.setText(str(tmp_path))
    dlg.fb_endpoint.setText("https://example.test/fb")
    dlg._save()
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved == {"language": "en", "font_size": 14,
                     "theme_family": "classic", "theme_mode": "dark",
                     "follow_system": False,
                     "detect_from_content": False,
                     "library": str(tmp_path),
                     "feedback_enabled": False,
                     "feedback_endpoint": "https://example.test/fb",
                     "feedback_form_url": ""}


def test_duplicates_dialog_jump_searches_first_name(qapp):
    """_jump parses '[label] name1 ، name2' — the first name must land in
    the main window's search box. The text is built exactly as the dialog
    builds its list items."""
    from types import SimpleNamespace

    from PySide6.QtWidgets import QListWidgetItem, QLineEdit, QWidget

    from darspack.ui.dialogs import DuplicatesDialog
    parent = QWidget()
    parent.search_box = QLineEdit()
    group = SimpleNamespace(
        label_fa="تکراری کامل",
        rows=[{"id": 1, "original_name": "نخست.pdf"},
              {"id": 2, "original_name": "دوم.pdf"}],
        detail_fa="۲ نسخه‌ی یکسان")
    dlg = DuplicatesDialog(parent, {"tab": [group]})
    text = (f"[{group.label_fa}] "
            f"{' ، '.join(r['original_name'] for r in group.rows)}\n"
            f"    {group.detail_fa}")
    dlg._jump(QListWidgetItem(text))
    assert parent.search_box.text() == "نخست.pdf"


def test_verify_report_dialog_button_only_when_ok(lib_with_file, qapp):
    """ok=True + offer_import → the import button exists; a broken package
    gets no import button. Both variants log to the activity log."""
    from types import SimpleNamespace

    from PySide6.QtWidgets import QPushButton

    from darspack.i18n import tr
    from darspack.ui.dialogs import VerifyReportDialog
    lib, _, _ = lib_with_file
    ok_dlg = VerifyReportDialog(None, "x.zip",
                                SimpleNamespace(ok=True, problems=[]),
                                library=lib, offer_import=True)
    ok_texts = [b.text() for b in ok_dlg.findChildren(QPushButton)]
    assert tr("pkg_import_btn") in ok_texts       # the import button
    bad_dlg = VerifyReportDialog(None, "x.zip",
                                 SimpleNamespace(ok=False,
                                                 problems=["گم‌شده: a.pdf"]),
                                 library=lib, offer_import=True)
    bad_texts = [b.text() for b in bad_dlg.findChildren(QPushButton)]
    assert tr("pkg_import_btn") not in bad_texts   # nothing to import
    actions = [r["action"] for r in lib.conn.execute(
        "SELECT action FROM activity_log ORDER BY id")]
    assert actions.count("verify") == 2       # both dialogs logged


# --- D3: QR code in the share dialog ---------------------------------------

def test_qr_svg_contains_the_url():
    """The QR's SVG embeds the URL as its <title> — the QR modules are
    pure path data, so this is how the content stays pinnable."""
    from darspack.ui.dialogs import qr_svg_bytes
    svg = qr_svg_bytes("http://192.168.1.5:8000/")
    assert svg.startswith(b"<?xml")
    assert b"http://192.168.1.5:8000/" in svg
    assert b"<path" in svg                    # actual QR modules present


def test_pick_lan_url_skips_loopback():
    """N urls → the QR uses the first LAN one; loopback-only → None."""
    from darspack.ui.dialogs import pick_lan_url
    assert pick_lan_url(["http://127.0.0.1:8000/",
                         "http://192.168.1.5:8000/",
                         "http://192.168.1.6:8000/"]) == \
        "http://192.168.1.5:8000/"
    assert pick_lan_url(["http://localhost:8000/"]) is None


def test_share_dialog_renders_qr_for_lan_url(qapp):
    """The share dialog renders an SVG QR widget when a LAN URL exists —
    the construction sweep covers the loopback-only case implicitly."""
    from types import SimpleNamespace

    from PySide6.QtSvgWidgets import QSvgWidget

    from darspack.ui.dialogs import ShareDialog
    dlg = ShareDialog(None, SimpleNamespace(pin="۱۲۳۴۵۶"),
                      ["http://127.0.0.1:8000/", "http://192.168.1.5:8000/"],
                      on_close=None)
    qrs = dlg.findChildren(QSvgWidget)
    assert len(qrs) == 1
    assert qrs[0].size().width() == 180
    dlg.deleteLater()


def test_share_dialog_puts_the_qr_on_a_white_card(qapp):
    """A bare white square on the dark dialog looked unfinished;
    the QR gets a padded white card, the PIN gets a caption line, and
    both PIN and URL are copyable."""
    from types import SimpleNamespace

    from PySide6.QtWidgets import QFrame, QLabel, QPushButton

    from darspack.i18n import tr
    from darspack.ui.dialogs import ShareDialog

    dlg = ShareDialog(None, SimpleNamespace(pin="123456"),
                      ["http://192.168.1.5:8000/"], on_close=None)
    card = dlg.findChild(QFrame, "QrCard")
    assert card is not None
    assert "ffffff" in card.styleSheet().lower()
    assert any(label.text() == tr("share_pin")
               for label in dlg.findChildren(QLabel))
    texts = {button.text() for button in dlg.findChildren(QPushButton)}
    assert tr("copy_pin") in texts and tr("copy_url") in texts
    dlg.deleteLater()


# --- feedback: a real star rating -----------------------------------------

def test_feedback_stars_are_flat_toggles(qapp):
    """The rating rendered as five blue buttons. Stars must be
    flat toggles, and the first N must be checked (gold) after a click."""
    from darspack.ui.dialogs import FeedbackDialog

    dlg = FeedbackDialog(None, {})
    assert len(dlg.star_buttons) == 5
    assert all(button.objectName() == "Star" for button in dlg.star_buttons)
    dlg.star_buttons[3].click()              # 4th star
    assert dlg.rating == 4
    assert [b.isChecked() for b in dlg.star_buttons] == \
        [True, True, True, True, False]
    assert [b.text() for b in dlg.star_buttons] == ["★"] * 4 + ["☆"]
    dlg.deleteLater()


# --- E1/E5/D4: history, stats, live share refresh ---------------------------

def test_activity_dialog_renders_events(lib_with_file, qapp):
    """E1: log rows render with a Jalali date and a Persian action name."""
    from darspack.core import db

    from darspack.ui.dialogs import ActivityDialog
    lib, _, _ = lib_with_file
    db.log(lib.conn, "import", "جزوه فیزیک.pdf → 000001.pdf")
    dlg = ActivityDialog(None, lib)
    table = dlg.event_table
    assert table.rowCount() >= 1
    headers = []
    for col in range(table.columnCount()):
        item = table.item(0, col)
        headers.append(item.text() if item else "")
    assert headers[1] == "وارد کردن"          # action translated
    assert "جزوه فیزیک" in headers[2]         # detail shown
    dlg.deleteLater()


def test_activity_dialog_empty_log_message(tmp_path, qapp):
    """E1: an empty log gets a friendly sentence, not a blank table."""
    from darspack.core.library import Library
    from PySide6.QtWidgets import QLabel, QTableWidget

    from darspack.ui.dialogs import ActivityDialog
    with Library(tmp_path / "lib") as lib:
        lib.conn.execute("DELETE FROM activity_log")   # drop seed_subjects row
        lib.conn.commit()
        dlg = ActivityDialog(None, lib)
        texts = [lbl.text() for lbl in dlg.findChildren(QLabel)]
        assert any("هنوز فعالیتی ثبت نشده" in t for t in texts)
        # no table is populated from the empty log
        assert all(tbl.rowCount() == 0
                   for tbl in dlg.findChildren(QTableWidget))


def test_activity_dialog_forgets_selected_rule(tmp_path, qapp):
    """E1/A4 transparency: the «فراموش کن» button deletes the selected
    hint rule — the app's memory is user-controllable."""
    from darspack.core.suggest import learn_hint, load_hints

    from darspack.ui.dialogs import ActivityDialog
    with Library(tmp_path / "lib") as lib:
        learn_hint(lib.conn, "رضایی", "ریاضی")
        learn_hint(lib.conn, "احمدی", "فیزیک")
        lib.conn.commit()
        dlg = ActivityDialog(None, lib)
        dlg.rule_table.selectRow(0)
        token = dlg.rule_table.item(0, 0).text()
        dlg._forget_selected_rule()
        remaining = load_hints(lib.conn)
        assert token not in remaining
        assert len(remaining) == 1
        assert dlg.rule_table.rowCount() == 1


def test_library_stats_matches_a_planted_fixture(lib_with_file, qapp):
    """E5: the stats match a planted fixture."""
    from darspack.ui.dialogs import library_stats

    lib, fid, _ = lib_with_file
    from darspack.core import db
    with lib.conn:
        sid = db.get_or_create(lib.conn, "subjects", "ریاضی")
        lib.conn.execute("UPDATE files SET subject_id=? WHERE id=?", (sid, fid))
    stats = library_stats(lib.conn)
    assert stats["file_count"] == 1
    assert stats["per_subject"] == [("ریاضی", 1)]
    assert stats["dedup_bytes"] == 0
    assert stats["unclassified"] == 0


def test_stats_dialog_draws_real_progress_bars(lib_with_file, qapp):
    """The Unicode ▓/░ bars rendered as gray tiles in Segoe UI —
    the dialog must use QProgressBar and Persian units instead."""
    from PySide6.QtWidgets import QLabel, QProgressBar

    from darspack.core import db
    from darspack.ui.dialogs import StatsDialog, library_stats

    lib, fid, _ = lib_with_file
    with lib.conn:
        sid = db.get_or_create(lib.conn, "subjects", "ریاضی")
        lib.conn.execute("UPDATE files SET subject_id=? WHERE id=?", (sid, fid))
    dlg = StatsDialog(None, library_stats(lib.conn))
    bars = dlg.findChildren(QProgressBar)
    assert bars and max(b.value() for b in bars) == 1
    texts = " ".join(label.text() for label in dlg.findChildren(QLabel))
    assert "بایت" in texts                    # Persian size unit, no «B»
    dlg.deleteLater()


def test_stats_dialog_dedup_bytes(tmp_path, qapp):
    """E5: a skipped duplicate is space the library never stored; a
    duplicate the user explicitly kept is NOT counted as saved."""
    from darspack.ui.dialogs import library_stats
    with Library(tmp_path / "lib") as lib:
        src = tmp_path / "a.pdf"
        src.write_bytes(b"same content")
        import_file(lib, src)
        skipped = import_file(lib, src)          # rejected at import
        assert skipped.status == "duplicate"
        stats = library_stats(lib.conn)
        assert stats["file_count"] == 1
        assert stats["dedup_bytes"] == len(b"same content")

        import_file(lib, src, keep_duplicate=True)   # user chose to keep it
        stats = library_stats(lib.conn)
        assert stats["file_count"] == 2
        assert stats["dedup_bytes"] == len(b"same content")   # unchanged


def test_bulk_edit_dialog_writes_only_chosen_fields(tmp_path, qapp):
    """Bulk reclassify: only the fields the user set are written; fields
    left at «بدون تغییر» keep every row's existing value."""
    from darspack.ui.dialogs import BulkEditDialog
    with Library(tmp_path / "lib") as lib:
        ids = []
        for name in ("a.pdf", "b.pdf"):
            src = tmp_path / name
            src.write_bytes(name.encode())
            ids.append(import_file(lib, src).file_id)
        with lib.conn:
            lib.conn.execute(
                "UPDATE files SET chapter=3, school_year='1404-1405'")

        untouched = BulkEditDialog(None, lib, ids)
        untouched._apply()          # nothing chosen → no write, dialog rejects
        rows = lib.conn.execute("SELECT * FROM files ORDER BY id").fetchall()
        assert [r["kind"] for r in rows] == [None, None]

        dlg = BulkEditDialog(None, lib, ids)
        dlg.kind.setCurrentText("کاربرگ")
        dlg._apply()
        rows = lib.conn.execute("SELECT * FROM files ORDER BY id").fetchall()
        assert [r["kind"] for r in rows] == ["کاربرگ", "کاربرگ"]
        assert all(r["chapter"] == 3 for r in rows)          # untouched
        assert all(r["school_year"] == "1404-1405" for r in rows)
        assert all(r["subject_id"] is None for r in rows)    # untouched
        dlg.deleteLater()
        untouched.deleteLater()


def test_share_dialog_live_refresh(tmp_path, qapp):
    """D4: a phone upload (a new file row) while the share dialog is open
    triggers the owner window's refresh and the new-files label."""
    from types import SimpleNamespace

    from PySide6.QtWidgets import QLabel, QWidget

    from darspack.core.importer import import_file
    from darspack.core.library import Library

    from darspack.ui.dialogs import ShareDialog
    with Library(tmp_path / "lib") as lib:
        parent = QWidget()
        parent.lib = lib
        refreshes = []
        parent.refresh = lambda: refreshes.append(1)
        dlg = ShareDialog(parent, SimpleNamespace(pin="۱۲۳۴۵۶",
                                                  is_running=lambda: True),
                          ["http://192.168.1.5:8000/"], on_close=None)
        assert dlg._upload_label.isHidden()     # no uploads yet → no label
        src = tmp_path / "از گوشی.pdf"
        src.write_bytes(b"phone upload")
        import_file(lib, src)
        dlg._check_files()
        assert refreshes == [1]
        label = [lbl for lbl in dlg.findChildren(QLabel)
                 if "فایل جدید" in lbl.text()]
        assert label                                # «۱ فایل جدید…» shown
        dlg._poll_timer.stop()
        dlg.deleteLater()


def test_metadata_dialog_missing_file_raises(lib_with_file, qapp):
    """M22: a vanished row fails fast with a clear error instead of
    crashing on self.row[...] — callers check first and show a
    status message."""
    from darspack.ui.dialogs import MetadataDialog
    lib, _, _ = lib_with_file
    with pytest.raises(ValueError, match="not found in catalog"):
        MetadataDialog(None, lib, 999999)


def test_share_dialog_shows_latin_pin(lib_with_file, qapp):
    """M23: the PIN on screen must be exactly what the phone accepts —
    Latin digits. Persian digits read off the screen used to fail the
    phone login with a bare 'wrong PIN'."""
    import types

    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QLabel

    from darspack.ui.dialogs import ShareDialog

    lib, _, _ = lib_with_file
    server = types.SimpleNamespace(pin="123456", port=8765)
    dlg = ShareDialog(None, server,
                      ["http://192.168.1.5:8765/?pin=123456"],
                      on_close=lambda: None)
    pin_label = dlg.findChild(QLabel, "PinDigits")
    assert pin_label is not None
    assert pin_label.text() == "123456"
    assert "۱۲۳۴۵۶" not in pin_label.text()
    assert pin_label.layoutDirection() == Qt.LeftToRight


def test_text_dialog_shows_message_and_confirm_button(qapp, monkeypatch):
    from darspack.ui import dialogs
    created = []
    monkeypatch.setattr(
        dialogs.QMessageBox, "exec",
        lambda self: (created.append(self), 0)[1])
    dialogs.text_dialog(None, "about-title", "about-body")
    assert created[0].windowTitle() == "about-title"
    assert created[0].text() == "about-body"
    # the OK button is relabelled to the app's confirm wording
    from PySide6.QtWidgets import QMessageBox
    from darspack.i18n import tr
    ok = created[0].button(QMessageBox.Ok)
    assert ok is not None and ok.text() == tr("btn_confirm")


def test_share_dialog_rotate_pin_keeps_latin_digits(lib_with_file, qapp):
    from PySide6.QtWidgets import QLabel, QPushButton
    from darspack.i18n import tr
    from darspack.ui.dialogs import ShareDialog

    class _Server:
        def __init__(self):
            self.pin = "123456"
            self.port = 8765

        def rotate_pin(self):
            self.pin = "654321"

    server = _Server()
    dlg = ShareDialog(None, server, ["http://192.168.1.5:8765/?pin=123456"],
                      on_close=lambda: None)
    btn = next(b for b in dlg.findChildren(QPushButton) if b.text() == tr("new_pin"))
    btn.click()
    pin_label = dlg.findChild(QLabel, "PinDigits")
    assert pin_label.text() == "654321"
    assert "۶۵۴۳۲۱" not in pin_label.text()


def test_share_dialog_pin_is_fully_visible_when_viewport_is_squeezed(qapp):
    """On a short screen (or after adjustSize shrinks the card), the
    pinned QR + exit rows squeeze the scroll viewport. The six-digit PIN
    must still be scrolled fully into view on first render, not clipped
    in half by the viewport edge."""
    import types
    from PySide6.QtWidgets import QLabel, QScrollArea
    from darspack.ui.dialogs import ShareDialog

    server = types.SimpleNamespace(
        pin="481920", port=8765, is_running=lambda: True)
    dlg = ShareDialog(None, server,
                      ["http://192.168.1.5:8765/?pin=481920"],
                      on_close=lambda: None)
    try:
        dlg.show()
        qapp.processEvents()
        dlg.adjustSize()        # what the capture harness does
        dlg._ensure_pin_visible()
        qapp.processEvents()
        scroll = dlg.findChild(QScrollArea)
        pin = dlg.findChild(QLabel, "PinDigits")
        assert scroll is not None and pin is not None
        # content.y() is negative the scroll offset; add it to the
        # PIN's content-relative y to get its viewport position.
        top = pin.geometry().y() + scroll.widget().geometry().y()
        bottom = top + pin.geometry().height()
        assert 0 <= top and bottom <= scroll.viewport().height(), (
            f"PIN y={top}..{bottom} clipped by viewport "
            f"height={scroll.viewport().height()}")
    finally:
        dlg.close()


def test_bulk_edit_subject_db_locked_shows_warning_not_crash(lib_with_file, qapp, monkeypatch):
    import sqlite3
    from darspack.core import db
    from darspack.ui import dialogs

    lib, file_id, _ = lib_with_file
    dlg = dialogs.BulkEditDialog(None, lib, [file_id])
    dlg.subject.setEditText("فیزیک")
    monkeypatch.setattr(
        db, "get_or_create",
        lambda *a, **k: (_ for _ in ()).throw(sqlite3.OperationalError("database is locked")),
    )
    warnings = []
    monkeypatch.setattr(dialogs.QMessageBox, "warning", lambda *a, **k: warnings.append(a))
    dlg._apply()
    assert len(warnings) == 1


def test_settings_save_write_error_shows_warning(tmp_path, qapp, monkeypatch):
    from darspack.ui import dialogs

    lib_dir = tmp_path / "lib"
    lib_dir.mkdir()
    settings_path = tmp_path / "settings.json"
    settings = {"language": "fa", "font_size": 10, "library": str(lib_dir)}
    dlg = dialogs.SettingsDialog(None, settings, settings_path)
    monkeypatch.setattr(dialogs, "atomic_write_text",
                        lambda *a, **k: (_ for _ in ()).throw(PermissionError("denied")))
    warnings = []
    monkeypatch.setattr(dialogs.QMessageBox, "warning", lambda *a, **k: warnings.append(a))
    dlg._save()
    assert len(warnings) == 1


def test_verify_report_import_handles_empty_package_without_crashing(lib_with_file, qapp, monkeypatch):
    from darspack.core.manifest import export_package, verify_package
    from darspack.ui import dialogs
    from darspack.ui.main_window import MainWindow

    lib, _, tmp_path = lib_with_file
    empty_pkg = tmp_path / "empty.darspack.zip"
    export_package(lib.conn, lib.files_dir, [], empty_pkg)
    report = verify_package(empty_pkg)

    win = MainWindow(lib.root, {"language": "fa", "font_size": 10, "library": str(lib.root)},
                     tmp_path / "settings.json")
    try:
        dlg = dialogs.VerifyReportDialog(win, empty_pkg, report, library=win.lib, offer_import=True)
        infos = []
        monkeypatch.setattr(dialogs.QMessageBox, "information", lambda *a, **k: infos.append(a))
        dlg._import_contents()
        assert len(infos) == 1
        assert not getattr(win, "_import_busy", False)
    finally:
        win.lib.close()

def test_subject_combo_is_tidy_when_empty(qapp):
    from darspack.ui.dialogs import make_subject_combo
    empty = make_subject_combo([], blank=True)
    assert empty.count() == 0                  # no stray blank entry on first run
    assert empty.property("emptyList") is True
    assert empty.lineEdit().placeholderText() != ""
    empty.showPopup()                          # suppressed: no empty sliver
    assert not empty.view().isVisible()

    one = make_subject_combo(["math"], blank=True)
    assert [one.itemText(i) for i in range(one.count())] == ["", "math"]
    assert one.property("emptyList") is False


# --- crash-audit regressions (2026-11-28) -----------------------------------

def test_share_dialog_survives_qr_failure(qapp, monkeypatch):
    """A build without the qrcode dependency (or a QR that cannot encode
    the URL) must fall back to the plain-URL card, not crash."""
    from types import SimpleNamespace

    import darspack.ui.dialogs as dialogs_module
    from darspack.ui.dialogs import ShareDialog

    from PySide6.QtWidgets import QFrame

    def broken_qr(url):
        raise ModuleNotFoundError("qrcode missing from this build")

    monkeypatch.setattr(dialogs_module, "qr_svg_bytes", broken_qr)
    dlg = ShareDialog(None, SimpleNamespace(pin="123456"),
                      ["http://192.168.1.5:8000/"], on_close=None)
    from PySide6.QtSvgWidgets import QSvgWidget
    assert dlg.findChildren(QSvgWidget) == []
    assert dlg.findChild(QFrame, "QrCard") is None
    dlg.deleteLater()


def test_feedback_dialog_rating_draft_survives_garbage(tmp_path, qapp,
                                                       monkeypatch):
    """A corrupt feedback_draft.json (rating: list) must not crash
    the dialog on open; a valid rating is restored onto the stars."""
    import json as _json

    import darspack.ui.dialogs as dialogs_module
    from darspack.ui.dialogs import FeedbackDialog

    monkeypatch.setattr(dialogs_module, "_feedback_dir", lambda parent: tmp_path)
    (tmp_path / "feedback_draft.json").write_text(
        _json.dumps({"rating": [1, 2], "message": "hi", "contact": "me"}),
        encoding="utf-8")
    dlg = FeedbackDialog(None, {})
    # a rating int() cannot read falls back to zero: no star selected
    assert dlg.rating == 0
    assert not any(star.isChecked() for star in dlg.star_buttons)
    dlg.deleteLater()

    # a valid rating is restored: three stars, and only three
    (tmp_path / "feedback_draft.json").write_text(
        _json.dumps({"rating": 3}), encoding="utf-8")
    dlg = FeedbackDialog(None, {})
    assert dlg.rating == 3
    assert [star.isChecked() for star in dlg.star_buttons] == \
        [True, True, True, False, False]
    dlg.deleteLater()


def test_load_pending_drops_non_dict_entries(tmp_path, monkeypatch):
    """A hand-edited feedback_pending.json with a bare string element
    used to crash _send_next_pending (entries[0]["payload"] on a str)."""
    import json as _json

    import darspack.ui.dialogs as dialogs_module

    monkeypatch.setattr(dialogs_module, "_feedback_dir", lambda parent: tmp_path)
    (tmp_path / "feedback_pending.json").write_text(
        _json.dumps(["oops", 42,
                     {"payload": {"message": "real"}, "mirrored": False}]),
        encoding="utf-8")
    entries = dialogs_module.load_pending(None)
    assert len(entries) == 1
    assert entries[0]["payload"]["message"] == "real"


def test_empty_trash_reports_busy_database_instead_of_crashing(
        lib_with_file, qapp, monkeypatch):
    """empty_trash is the last UI-triggered DB write without a lock
    guard: a phone upload's transaction can outlast the busy timeout."""
    import sqlite3 as _sq
    from PySide6.QtWidgets import QMessageBox

    import darspack.ui.dialogs as dialogs_module
    from darspack.ui.dialogs import TrashDialog

    lib, _file_id, _tmp = lib_with_file

    def busy():
        raise _sq.OperationalError("database is locked")

    monkeypatch.setattr(type(lib), "empty_trash", lambda self: busy())
    monkeypatch.setattr(dialogs_module.QMessageBox, "question",
                        staticmethod(lambda *a, **kw: QMessageBox.Yes))
    shown = []
    monkeypatch.setattr(dialogs_module.QMessageBox, "warning",
                        staticmethod(
                            lambda *a, **kw: shown.append(a[2] if len(a) > 2 else "")))
    dlg = TrashDialog(None, lib)
    dlg._empty_trash()
    from darspack.i18n import tr
    assert shown == [tr("trash_empty_failed")]
    dlg.deleteLater()


def test_edit_metadata_degrades_when_row_vanishes(tmp_path, qapp,
                                                  monkeypatch):
    """The row can vanish between MainWindow's pre-check and
    MetadataDialog's own re-query; the slot must show the «فایل دیگر
    نیست» nudge instead of letting ValueError reach the crash dialog."""
    import darspack.ui.dialogs as dialogs_module
    from darspack.core.importer import import_file
    from darspack.core.library import Library
    import darspack.ui.main_window as mw_module

    with Library(tmp_path / "lib") as lib:
        src = tmp_path / "gone.pdf"
        src.write_bytes(b"gone-soon")
        res = import_file(lib, src)
        win = mw_module.MainWindow(tmp_path / "lib",
                                   {"language": "fa", "font_size": 10,
                                    "library": str(tmp_path / "lib")},
                                   tmp_path / "settings.json")
        try:
            # put the row into the selection the slot reads
            win._selected_rows = lambda: [{"id": res.file_id}]
            win.selected_file_id = lambda: res.file_id
            # delete the row BEHIND the pre-check: the pre-check reads
            # lib.conn live, so instead make the dialog constructor
            # raise like a vanished row does
            def vanished_init(self, *a, **kw):
                raise ValueError("File id 999 not found in catalog")

            monkeypatch.setattr(dialogs_module.MetadataDialog, "__init__",
                                vanished_init)
            win.edit_metadata()      # must not raise
            assert win.statusBar().currentMessage() != ""
        finally:
            win.lib.close()
            win.deleteLater()


# --- _format_activity_detail: the whole localization table -------------------
# Every action branch of the activity log renderer, fa and en, plus the
# passthrough fallback. Pure function — the cheapest high-value test in the file.

from darspack.ui.dialogs import _format_activity_detail  # noqa: E402
from darspack import i18n  # noqa: E402


@pytest.fixture()
def fa_lang():
    i18n.set_language("fa")
    yield
    i18n.set_language("fa")


def test_format_activity_detail_table(fa_lang):
    cases = [
        # (action, detail, expected_text, is_filename_row)
        ("import", "جزوه ریاضی.pdf → 000001.pdf", "جزوه ریاضی.pdf", True),
        ("restore", "جزوه ریاضی.pdf (id=7)", "جزوه ریاضی.pdf", True),
        ("delete", "کاربرگ علوم.pdf", "کاربرگ علوم.pdf", True),
        ("web_upload", "آپلود تلفن.pdf", "آپلود تلفن.pdf", True),
        ("classify", "3 files", "۳ فایل", False),
        ("bulk_edit", "12 files", "۱۲ فایل", False),
        ("export", "5 files → pkg.zip", "۵ فایل ← pkg.zip", False),
        ("exam_pack", "2 files → exam.zip", "۲ فایل ← exam.zip", False),
        ("verify", "ok problems — pkg.zip", "تأیید شده — pkg.zip", False),
        ("verify", "3 problems — pkg.zip", "۳ اشکال — pkg.zip", False),
        ("edit_meta", "id=9", "پرونده شماره ۹", False),
        ("share_start", "2 URLs", "۲ نشانی شبکه", False),
        ("healthcheck", "40 ok, 2 missing", "۴۰ سالم، ۲ گم‌شده", False),
    ]
    for action, detail, expected, is_file in cases:
        text, flag = _format_activity_detail(action, detail)
        assert text == expected, (action, detail)
        assert flag == is_file, (action, detail)


def test_format_activity_detail_english_variants(fa_lang):
    i18n.set_language("en")
    try:
        assert _format_activity_detail("classify", "3 files") == ("3 files", False)
        assert _format_activity_detail("export", "5 files → pkg.zip") == \
            ("5 files → pkg.zip", False)
        assert _format_activity_detail("verify", "ok problems — p.zip") == \
            ("Verified — p.zip", False)
        assert _format_activity_detail("verify", "3 problems — p.zip") == \
            ("3 problems — p.zip", False)
        # en leaves edit_meta/share_start/healthcheck details as stored
        assert _format_activity_detail("healthcheck", "40 ok, 2 missing") == \
            ("40 ok, 2 missing", False)
    finally:
        i18n.set_language("fa")


def test_format_activity_detail_fallback_passthrough(fa_lang):
    # unknown shapes and unknown actions come back digit-translated,
    # never crash the activity table
    text, flag = _format_activity_detail("import", "no arrow here")
    assert text == "no arrow here" and flag is False
    text, flag = _format_activity_detail("future_action", "40 files")
    assert text == "۴۰ files" and flag is False
    text, flag = _format_activity_detail("verify", "weird")
    assert text == "weird" and flag is False


# --- small dialog helpers ------------------------------------------------------

def test_persian_spinbox_parses_persian_digit_input(lib_with_file, qapp):
    from darspack.ui.dialogs import MetadataDialog
    lib, file_id, _ = lib_with_file
    dlg = MetadataDialog(None, lib, file_id)
    try:
        spin = dlg.chapter                      # a _PersianSpinBox
        spin.lineEdit().setText("۱۲")
        spin.interpretText()
        assert spin.value() == 12               # the user typed Persian digits
        spin.lineEdit().setText("5")
        spin.interpretText()
        assert spin.value() == 5                # Latin digits still parse
    finally:
        dlg.deleteLater()


def test_make_year_combo_invalid_current_falls_back(qapp):
    from darspack.ui.dialogs import make_year_combo
    from darspack.core.normalize import latin_digits
    from darspack.core.schoolyear import current_school_year
    # the column is free text — any numeric year is accepted as-is, even a
    # future or past one. NON-numeric text is kept verbatim in the line
    # edit (the user typed it), but the neighbor year ITEMS are then built
    # around today's school year instead of crashing on int(...)
    junk = make_year_combo(current="garbage")
    assert junk.currentText() == "garbage"
    cy = int(current_school_year()[:4])
    assert latin_digits(junk.itemText(0)) == f"{cy - 1}-{cy}"
    assert latin_digits(junk.itemText(2)) == f"{cy + 1}-{cy + 2}"
    combo = make_year_combo(current="1400-1401")
    assert latin_digits(combo.currentText()) == "1400-1401"
    assert latin_digits(combo.itemText(0)) == "1399-1400"


def test_make_spinbox_special_value_suppressed_when_minimum_positive(qapp):
    from darspack.ui.dialogs import make_spinbox
    # special_value («بدون فصل») only makes sense when 0 means "unset";
    # with minimum 1 there is no unset value to label
    spin = make_spinbox(0, 40, special_value="بدون فصل")
    assert spin.specialValueText() == "بدون فصل"
    spin2 = make_spinbox(1, 40, special_value="بدون فصل")
    assert spin2.specialValueText() == ""


# --- dialog guard rails ---------------------------------------------------------

def test_share_dialog_loopback_only_shows_warning_not_qr(qapp):
    """No LAN URL (the machine has only loopback — a locked-down Wi-Fi):
    the QR and the copy-URL button are pointless; a warning callout
    explains it instead."""
    from types import SimpleNamespace

    from PySide6.QtSvgWidgets import QSvgWidget
    from PySide6.QtWidgets import QFrame

    from darspack.ui.dialogs import ShareDialog
    dlg = ShareDialog(None, SimpleNamespace(pin="۱۲۳۴۵۶", port=8000),
                      ["http://127.0.0.1:8000/"], on_close=None)
    try:
        assert dlg.findChild(QFrame, "InfoCallout") is not None
        assert dlg.findChildren(QSvgWidget) == []       # no QR to scan
    finally:
        dlg.deleteLater()


def test_share_dialog_plain_close_does_not_stop_sharing(qapp):
    """Closing the card (X/Esc/close button) only dismisses it: on_close
    — the owner's stop-share callback — must not fire, so the session
    (and the owner's InfoBar reminder) carries on without this dialog."""
    from types import SimpleNamespace

    from PySide6.QtWidgets import QPushButton

    from darspack.i18n import tr
    from darspack.ui.dialogs import ShareDialog

    closed = []
    server = SimpleNamespace(pin="123456", port=8000,
                             is_running=lambda: True)
    dlg = ShareDialog(None, server, ["http://127.0.0.1:8000/"],
                      on_close=lambda: closed.append(1))
    try:
        dlg.close()                     # title-bar X path
        assert closed == []
        # the explicit close button takes the same harmless path
        btn = next(b for b in dlg.findChildren(QPushButton)
                   if b.text() == tr("close"))
        btn.click()
        assert closed == []
    finally:
        dlg._poll_timer.stop()
        dlg.deleteLater()


def test_share_dialog_stop_button_fires_on_close_once(qapp):
    """The stop button is the one way this dialog ends the session: it
    fires on_close (exactly once, even though accept also runs the
    close path) so the owner stops the server."""
    from types import SimpleNamespace

    from PySide6.QtWidgets import QPushButton

    from darspack.i18n import tr
    from darspack.ui.dialogs import ShareDialog

    closed = []
    server = SimpleNamespace(pin="123456", port=8000,
                             is_running=lambda: True)
    dlg = ShareDialog(None, server, ["http://127.0.0.1:8000/"],
                      on_close=lambda: closed.append(1))
    try:
        btn = next(b for b in dlg.findChildren(QPushButton)
                   if b.text() == tr("btn_stop_share"))
        btn.click()
        assert closed == [1]
    finally:
        dlg._poll_timer.stop()
        dlg.deleteLater()


def test_share_dialog_closes_itself_when_the_server_stopped(qapp):
    """The TTL auto-stop ended sharing while the dialog was open: the next
    poll must close the dialog (accept) and fire on_close exactly once."""
    from types import SimpleNamespace

    from PySide6.QtWidgets import QDialog

    from darspack.ui.dialogs import ShareDialog
    closed = []
    server = SimpleNamespace(pin="123456", port=8000,
                             is_running=lambda: False)
    dlg = ShareDialog(None, server, ["http://127.0.0.1:8000/"],
                      on_close=lambda: closed.append(1))
    try:
        dlg._check_files()
        assert dlg.result() == QDialog.Accepted
        assert closed == [1]
    finally:
        dlg.deleteLater()


def test_share_dialog_fits_the_screen_and_scrolls(qapp):
    """The share card (PIN + URLs + QR) is taller than short windows:
    the dialog must cap itself to the screen and scroll its content
    instead of overflowing with the stop buttons unreachable."""
    from types import SimpleNamespace

    from PySide6.QtWidgets import QPushButton, QScrollArea

    from darspack.i18n import tr
    from darspack.ui.dialogs import ShareDialog
    server = SimpleNamespace(pin="123456", port=65014,
                             is_running=lambda: True)
    dlg = ShareDialog(None, server, ["http://192.168.100.11:65014/"],
                      on_close=lambda: None)
    try:
        dlg.show()
        qapp.processEvents()
        avail = dlg.screen().availableGeometry()
        assert dlg.maximumHeight() == max(240, int(avail.height() * 0.92))
        assert dlg.maximumWidth() == max(280, int(avail.width() * 0.95))
        assert dlg.height() <= dlg.maximumHeight()
        assert dlg.width() <= dlg.maximumWidth()
        scroll = dlg.findChild(QScrollArea)
        assert scroll is not None
        # the stop button is inside the scrollable content, reachable
        assert any(b.text() == tr("btn_stop_share")
                   for b in dlg.findChildren(QPushButton))
    finally:
        dlg._poll_timer.stop()
        dlg.deleteLater()


def test_feedback_dialog_empty_message_never_starts_a_post(qapp, monkeypatch):
    from PySide6.QtWidgets import QMessageBox

    from darspack.ui.dialogs import FeedbackDialog
    boxes = []
    monkeypatch.setattr(QMessageBox, "information",
                        lambda *a, **kw: boxes.append("info"))
    dlg = FeedbackDialog(None, {})
    try:
        dlg.message.setPlainText("   ")               # whitespace only
        dlg._submit()
        assert boxes == ["info"]                      # told why, nothing sent
        assert dlg._posting is False
        assert dlg._submitted is False
    finally:
        dlg.deleteLater()


def test_verify_report_dialog_busy_guard(lib_with_file, qapp, monkeypatch):
    """Import is already running in the parent window: a second import
    request must be politely refused, not started on top of it."""
    from PySide6.QtWidgets import QMessageBox, QWidget

    from darspack.core.manifest import VerifyReport
    from darspack.ui.dialogs import VerifyReportDialog
    lib, _file_id, tmp_path = lib_with_file
    boxes = []
    monkeypatch.setattr(QMessageBox, "information",
                        lambda *a, **kw: boxes.append("info"))
    parent = QWidget()                      # real widget; the busy flags ride on it
    parent._import_busy = True
    parent._worker_thread = None
    pkg = tmp_path / "pkg.zip"
    pkg.write_bytes(b"not really a zip")
    dlg = VerifyReportDialog(parent, pkg, VerifyReport(True, []),
                             lib, offer_import=True)
    try:
        dlg._import_contents()
        assert boxes == ["info"]
        assert not hasattr(parent, "_worker_started")
    finally:
        dlg.deleteLater()
        parent.deleteLater()


def test_stats_progress_dialog_reject_cancels_the_worker(qapp):
    """Esc on the progress dialog must also cancel the background worker —
    the cancel goes through the parent's worker attribute."""
    from PySide6.QtWidgets import QWidget

    from darspack.ui.dialogs import StatsProgressDialog

    class FakeWorker:
        cancelled = 0

        def cancel(self):
            self.cancelled += 1

    worker = FakeWorker()
    parent = QWidget()                      # the worker attr rides on the window
    parent._stats_worker = worker
    dlg = StatsProgressDialog(parent, worker_attr="_stats_worker")
    try:
        dlg.reject()
        assert worker.cancelled == 1
    finally:
        dlg.deleteLater()


def test_classify_dialog_save_on_a_locked_db_warns_and_stays(
        lib_with_file, qapp, monkeypatch):
    """A locked catalog (another process holds the write lock) surfaces as
    OperationalError on the save's UPDATE: the user gets a warning and the
    dialog STAYS OPEN with its values — nothing is lost."""
    import sqlite3 as _sq

    from PySide6.QtWidgets import QDialog, QMessageBox

    from darspack.ui.dialogs import ClassifyDialog
    lib, file_id, _ = lib_with_file

    class LockedConn:
        """Everything forwards; the save's UPDATE hits the lock."""

        def __init__(self, real):
            self._real = real

        def execute(self, sql, *a, **kw):
            if sql.lstrip().upper().startswith("UPDATE"):
                raise _sq.OperationalError("database is locked")
            return self._real.execute(sql, *a, **kw)

        def __getattr__(self, name):
            return getattr(self._real, name)

        def __enter__(self):
            return self._real.__enter__()

        def __exit__(self, *exc):
            return self._real.__exit__(*exc)

    real_conn = lib.conn
    monkeypatch.setattr(lib, "conn", LockedConn(real_conn))
    dlg = ClassifyDialog(None, lib, [file_id])
    try:
        row_widget = dlg.rows[0]
        row_widget[1].setCurrentText("فیزیک")
        boxes = []
        monkeypatch.setattr(QMessageBox, "warning",
                            lambda *a, **kw: boxes.append("warn"))
        dlg._save_all()
        assert boxes == ["warn"]
        assert dlg.result() != QDialog.Accepted       # still open, values kept
        assert row_widget[1].currentText() == "فیزیک"
    finally:
        dlg.deleteLater()


def test_metadata_dialog_save_on_a_locked_db_warns_and_stays(
        lib_with_file, qapp, monkeypatch):
    import sqlite3 as _sq

    from PySide6.QtWidgets import QDialog, QMessageBox

    from darspack.ui.dialogs import MetadataDialog
    lib, file_id, _ = lib_with_file

    class LockedConn:
        def __init__(self, real):
            self._real = real

        def execute(self, sql, *a, **kw):
            if sql.lstrip().upper().startswith("UPDATE"):
                raise _sq.OperationalError("database is locked")
            return self._real.execute(sql, *a, **kw)

        def __getattr__(self, name):
            return getattr(self._real, name)

        def __enter__(self):
            return self._real.__enter__()

        def __exit__(self, *exc):
            return self._real.__exit__(*exc)

    real_conn = lib.conn
    monkeypatch.setattr(lib, "conn", LockedConn(real_conn))
    dlg = MetadataDialog(None, lib, file_id)
    try:
        boxes = []
        monkeypatch.setattr(QMessageBox, "warning",
                            lambda *a, **kw: boxes.append("warn"))
        dlg.chapter.setValue(dlg.chapter.value() + 1)   # an actual edit
        dlg._save()
        assert boxes == ["warn"]
        assert dlg.result() != QDialog.Accepted
    finally:
        dlg.deleteLater()


def test_share_dialog_qr_stays_fully_visible_on_short_screen(qapp):
    """The QR is the quickest way onto the phone; a clipped QR is
    unscannable. It lives outside the scroll area, above the exit row."""
    from PySide6.QtWidgets import QFrame

    from darspack.ui.dialogs import ShareDialog

    server = SimpleNamespace(pin="123456", port=8765,
                             is_running=lambda: True)
    dlg = ShareDialog(None, server, ["http://192.168.1.5:8765/"],
                      on_close=lambda: None)
    try:
        dlg.show()
        qapp.processEvents()
        card = dlg.findChild(QFrame, "QrCard")
        assert card is not None
        bottom = dlg.mapFromGlobal(card.mapToGlobal(card.rect().bottomRight()))
        top = dlg.mapFromGlobal(card.mapToGlobal(card.rect().topLeft()))
        assert dlg.rect().contains(top)
        assert dlg.rect().contains(bottom)
    finally:
        dlg._poll_timer.stop()
        dlg.deleteLater()
        qapp.processEvents()


def test_dialogs_survive_out_of_range_chapter_and_lesson(lib_with_file, qapp):
    """A corrupted catalog with chapter/lesson beyond Qt's int range must
    not raise OverflowError when the edit or classify dialog opens."""
    from darspack.ui.dialogs import ClassifyDialog, MetadataDialog

    lib, file_id, _ = lib_with_file
    with lib.conn:
        lib.conn.execute(
            "UPDATE files SET chapter=?, lesson=? WHERE id=?",
            (10 ** 18, 10 ** 18, file_id))
    meta = MetadataDialog(None, lib, file_id)
    try:
        assert meta.chapter.value() == 999
        assert meta.lesson.value() == 999
    finally:
        meta.deleteLater()
    classify = ClassifyDialog(None, lib, [file_id])
    try:
        assert classify.rows[0][2].value() == 999
        assert classify.rows[0][4].value() == 999
    finally:
        classify.deleteLater()


def test_safe_trash_item_survives_infinite_size(qapp):
    from darspack.ui.dialogs import _safe_trash_item

    row = _safe_trash_item({"trash_name": "a.pdf", "size": 1e400})
    assert row["size"] == 0


def test_classify_kind_combo_and_bulk_help_in_english(lib_with_file, qapp):
    from darspack import i18n
    from darspack.ui.dialogs import ClassifyDialog

    lib, file_id, tmp = lib_with_file
    src = tmp / "second.pdf"
    src.write_bytes(b"second")
    second_id = import_file(lib, src).file_id
    i18n.set_language("en")
    try:
        dlg = ClassifyDialog(None, lib, [file_id, second_id])
        try:
            fm = dlg.table.fontMetrics()
            assert dlg.table.columnWidth(3) >= fm.horizontalAdvance(
                i18n.tr("kind_exam")) + 20
            bullets = dlg.findChildren(QPushButton, "BulkBtn")
            assert bullets and all(b.toolTip() == b.text() for b in bullets)
        finally:
            dlg.deleteLater()
    finally:
        i18n.set_language("fa")


def test_settings_dialog_rejects_nul_library_path_without_crashing(qapp):
    from darspack.ui.dialogs import SettingsDialog

    settings = {"language": "fa", "font_size": 10}
    settings_path = Path("unused-settings.json")
    dlg = SettingsDialog(None, settings, settings_path)
    try:
        dlg.library.setText("C:\\temp\\bad\x00library")
        dlg._save()
        assert settings.get("library") is None
    finally:
        dlg.deleteLater()
