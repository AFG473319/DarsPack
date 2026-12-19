"""Regression: in grid view the subject/kind chips must stay small chips.

Bug (2026-11-27): with one or two files the QGridLayout gave all spare
height to the only row, so the card stretched to the viewport height and
the chip labels grew into two tall vertical bars.
"""
import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QFrame, QLabel, QWidget

from darspack.core.importer import import_file
from darspack.core.library import Library
from darspack.ui import main_window as mw_module


@pytest.mark.parametrize("meta", [
    {"subject": "ریاضی", "kind": "جزوه"},   # subject + kind chips
    {},                                       # unclassified file
], ids=["with_subject_and_kind", "no_subject"])
def test_grid_card_chips_stay_small(tmp_path, qapp, meta):
    with Library(tmp_path / "lib") as lib:
        src = tmp_path / "جزوه ریاضی فصل 1.pdf"
        src.write_bytes(b"grid card content")
        import_file(lib, src, meta=meta)
        win = mw_module.MainWindow(lib.root,
                                   {"language": "fa", "font_size": 10,
                                    "library": str(lib.root)},
                                   tmp_path / "settings.json")
        try:
            win.resize(1100, 800)
            win.show()
            win._set_view_mode("cards")
            qapp.processEvents()

            cards = [w for w in win.card_container.findChildren(QFrame)
                     if w.objectName() == "FileCard"]
            chips = [w for w in win.card_container.findChildren(QLabel)
                     if w.objectName() in ("CardSubjChip", "CardKindChip")]
            assert len(cards) == 1
            assert chips, "the kind chip is always shown"
            for chip in chips:
                # one line of 8pt text plus padding, never a tall bar
                assert chip.height() <= chip.sizeHint().height() + 2
                assert chip.height() < 40
            # the card keeps its natural height instead of filling the view
            assert cards[0].height() < win.card_scroll.viewport().height() / 2
            # hover belongs to the card: labels covering most of it must
            # not swallow the cursor (they made :hover dead over the text)
            for child in cards[0].findChildren(QWidget):
                assert child.testAttribute(Qt.WA_TransparentForMouseEvents)
        finally:
            win.close()
            win.lib.close()


def _cards_window(tmp_path, names):
    srcs = []
    for name in names:
        src = tmp_path / name
        src.write_bytes(name.encode())
        srcs.append(src)
    lib = Library(tmp_path / "lib").open()
    for src in srcs:
        import_file(lib, src)
    win = mw_module.MainWindow(lib.root,
                               {"language": "fa", "font_size": 10,
                                "library": str(lib.root)},
                               tmp_path / "settings.json")
    return lib, win


def test_card_menu_acts_on_card_file_when_table_sorted(tmp_path, qapp, monkeypatch):
    """The table may be sorted differently from the card order: a card
    menu action must still reach the card's own file, resolved by id."""
    from PySide6.QtCore import QPoint
    from PySide6.QtWidgets import QMessageBox as _Box

    lib, win = _cards_window(tmp_path, ("b.pdf", "a.pdf"))
    try:
        win.refresh()
        win.table.sortItems(0, Qt.DescendingOrder)   # b.pdf above a.pdf
        assert win.table.item(0, 0).text() == "b.pdf"
        win._set_view_mode("cards")
        row_a = next(r for r in win.last_rows
                     if r["original_name"] == "a.pdf")

        class FakeMenu:
            def __init__(self, parent=None):
                self.actions = []

            def addAction(self, text):
                action = object()
                self.actions.append((text, action))
                return action

            def addSeparator(self):
                pass

            def exec(self, *_args):
                return self.actions[-1][1]        # the delete entry

        monkeypatch.setattr(mw_module, "QMenu", FakeMenu)
        monkeypatch.setattr(
            _Box, "question",
            staticmethod(lambda *a, **k: _Box.Yes))
        win._show_card_menu(row_a, QPoint(10, 10))
        remaining = {r["original_name"] for r in
                     lib.conn.execute("SELECT original_name FROM files")}
        assert remaining == {"b.pdf"}             # a.pdf went, b.pdf stayed
    finally:
        win.close()
        win.lib.close()


def test_card_focus_syncs_table_selection_by_id(tmp_path, qapp, monkeypatch):
    """Focusing a card selects the same file in the hidden table, so the
    edit shortcut and the action buttons act on the focused card."""
    lib, win = _cards_window(tmp_path, ("a.pdf", "b.pdf"))
    try:
        win.resize(1100, 800)
        win.show()
        win._set_view_mode("cards")
        qapp.processEvents()
        cards = win._card_widgets
        assert len(cards) == 2
        cards[1].setFocus()
        qapp.processEvents()
        assert win.selected_file_id() == cards[1].property("file_id")
        assert win.edit_action.isEnabled()
        edited = []
        monkeypatch.setattr(win, "edit_metadata",
                            lambda: edited.append(1))
        win._on_shortcut_edit()
        assert edited == [1]                      # Ctrl+E hit the focused card
    finally:
        win.close()
        win.lib.close()


def test_delete_key_in_card_view_targets_focused_card(tmp_path, qapp,
                                                      monkeypatch):
    from PySide6.QtCore import QEvent
    from PySide6.QtGui import QKeyEvent
    from PySide6.QtWidgets import QMessageBox

    monkeypatch.setattr(QMessageBox, "question",
                        staticmethod(lambda *a, **k: QMessageBox.Yes))
    lib, win = _cards_window(tmp_path, ("a.pdf", "b.pdf"))
    try:
        win.resize(1100, 800)
        win.show()
        win._set_view_mode("cards")
        qapp.processEvents()
        cards = win._card_widgets
        cards[0].setFocus()
        qapp.processEvents()
        target_id = cards[0].property("file_id")
        ev = QKeyEvent(QEvent.Type.KeyPress, Qt.Key_Delete, Qt.NoModifier)
        win._card_key_pressed(0, ev)
        assert lib.conn.execute(
            "SELECT COUNT(*) c FROM files WHERE id=?", (target_id,)
        ).fetchone()["c"] == 0
        assert lib.conn.execute(
            "SELECT COUNT(*) c FROM files").fetchone()["c"] == 1
    finally:
        win.close()
        win.lib.close()


def test_card_arrow_keys_mirror_in_rtl(tmp_path, qapp):
    """In an RTL layout the Right arrow moves focus visually right, which
    is the PREVIOUS card; Left moves to the next."""
    from PySide6.QtCore import QEvent
    from PySide6.QtGui import QKeyEvent

    lib, win = _cards_window(tmp_path, ("a.pdf", "b.pdf", "c.pdf"))
    try:
        win.resize(1100, 800)
        win.show()
        win._set_view_mode("cards")
        qapp.processEvents()
        cards = win._card_widgets
        assert len(cards) == 3
        win.setLayoutDirection(Qt.RightToLeft)
        cards[1].setFocus()
        qapp.processEvents()
        ev = QKeyEvent(QEvent.Type.KeyPress, Qt.Key_Right, Qt.NoModifier)
        win._card_key_pressed(1, ev)
        qapp.processEvents()
        assert win.focusWidget() is cards[0]
        ev_left = QKeyEvent(QEvent.Type.KeyPress, Qt.Key_Left, Qt.NoModifier)
        win._card_key_pressed(0, ev_left)
        qapp.processEvents()
        assert win.focusWidget() is cards[1]
    finally:
        win.close()
        win.lib.close()


def test_card_container_carries_the_name_tooltip(tmp_path, qapp):
    lib, win = _cards_window(tmp_path, ("a.pdf",))
    try:
        win.resize(1100, 800)
        win.show()
        win._set_view_mode("cards")
        qapp.processEvents()
        card = win._card_widgets[0]
        assert card.toolTip() == "a.pdf"
        # children stay mouse-transparent (hover/double-click belong to
        # the card), so the tooltip must live on the card itself
        for child in card.findChildren(QWidget):
            assert child.testAttribute(Qt.WA_TransparentForMouseEvents)
    finally:
        win.close()
        win.lib.close()


def test_card_empty_state_offers_import_and_clear(tmp_path, qapp, monkeypatch):
    from darspack.i18n import tr
    from PySide6.QtWidgets import QPushButton

    lib, win = _cards_window(tmp_path, ())
    try:
        win.resize(1100, 800)
        win.show()
        imported = []
        monkeypatch.setattr(win, "open_import_dialog",
                            lambda: imported.append(1))
        win._set_view_mode("cards")
        qapp.processEvents()
        buttons = {b.text(): b for b in
                   win.card_container.findChildren(QPushButton)}
        assert tr("btn_import") in buttons
        assert tr("empty_clear_filters") in buttons
        buttons[tr("btn_import")].click()
        assert imported == [1]
        win.search_box.setText("nothing-matches")
        buttons[tr("empty_clear_filters")].click()
        qapp.processEvents()
        assert win.search_box.text() == ""
    finally:
        win.close()
        win.lib.close()
