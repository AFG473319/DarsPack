"""FlowLayout: the filter bar must wrap instead of clipping.

The user's font setting scales the fixed-width filter widgets; a plain
QHBoxLayout silently clipped the row's far end once the row outgrew the
window. FlowLayout wraps to further lines while reproducing the
QHBoxLayout it replaced on a single line (order, stretch gap, RTL).
"""
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QPushButton, QWidget

from darspack.ui.flow_layout import FlowLayout


def _button(text: str) -> QPushButton:
    return QPushButton(text)


def test_single_line_mimics_hbox_with_stretch(qapp):
    """While everything fits, the tail items are pushed to the far edge
    by the stretch gap — exactly the QHBoxLayout behaviour."""
    host = QWidget()
    host.resize(400, 40)
    lay = FlowLayout(host)
    first = _button("AAA")
    last = _button("BBB")
    lay.addWidget(first)
    lay.addStretch()
    lay.addWidget(last)
    host.show()
    qapp.processEvents()                       # let the layout settle
    assert first.geometry().left() == 0
    assert last.geometry().right() >= 395      # pushed to the far edge
    assert first.geometry().bottom() <= 40     # still one line


def test_wraps_instead_of_clipping(qapp):
    """Items that no longer fit move to the next line, none of them
    outside the layout's width."""
    host = QWidget()
    host.resize(250, 100)
    lay = FlowLayout(host)
    buttons = [_button("AAAAAAAAAA"), _button("BBBBBBBBBB"),
               _button("CCCCCCCCCC")]
    for btn in buttons:
        lay.addWidget(btn)
    host.show()
    qapp.processEvents()                       # let the layout settle
    assert lay.heightForWidth(250) > buttons[0].sizeHint().height()
    for btn in buttons:
        assert btn.x() >= 0
        assert btn.x() + btn.width() <= 251
        assert btn.y() >= 0


def test_rtl_flows_right_to_left(qapp):
    """In the RTL Persian UI the first-added item stays on the right."""
    host = QWidget()
    host.setLayoutDirection(Qt.RightToLeft)
    lay = FlowLayout(host)
    first = _button("AAA")
    second = _button("BBB")
    lay.addWidget(first)
    lay.addWidget(second)
    host.resize(400, 40)
    host.show()
    qapp.processEvents()                       # let the layout settle
    assert first.geometry().right() >= 395
    assert second.geometry().right() < first.geometry().left()


# --- bookkeeping and stretch-collapse edges ------------------------------------

def test_count_item_at_take_at_bookkeeping(qapp):
    host = QWidget()
    lay = FlowLayout(host)
    b1, b2, b3 = _button("A"), _button("B"), _button("C")
    lay.addWidget(b1)
    lay.addWidget(b2)
    lay.addWidget(b3)
    assert lay.count() == 3
    assert lay.itemAt(0) is not None
    assert lay.itemAt(9) is None            # out of range is a clean None
    taken = lay.takeAt(1)
    assert taken is not None
    assert lay.count() == 2
    assert lay.itemAt(2) is None            # indices shifted down, 2 is gone


def test_stretch_collapses_when_items_wrap(qapp):
    """A stretch between two items that no longer fit one line must not
    push the second item to a bogus far-right position on its own line:
    the stretch collapses, both items start near the origin."""
    host = QWidget()
    host.resize(150, 100)
    lay = FlowLayout(host)
    first = _button("AAAAAAAAAA")           # wider than 150 with the second
    last = _button("BBBBBBBBBB")
    lay.addWidget(first)
    lay.addStretch()
    lay.addWidget(last)
    host.show()
    qapp.processEvents()
    assert first.geometry().left() == 0
    assert last.y() > first.y()             # wrapped to line two
    assert last.x() < 40                    # NOT pushed to a far edge
