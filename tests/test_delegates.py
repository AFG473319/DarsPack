"""Table cell/label/badge helpers (نقاش‌های جدول)."""
from PySide6.QtCore import QRectF, QSize, Qt
from PySide6.QtGui import QColor, QIcon, QImage, QPainter, QPixmap, qAlpha
from PySide6.QtWidgets import (
    QTableWidget, QTableWidgetItem, QStyleOptionViewItem,
)

from darspack.ui import theme
from darspack.ui.delegates import (
    FileNameDelegate, FileNameLabel, HoverRowDelegate, KindBadgeDelegate,
    KeycapDelegate, RowHover, paint_filename_badge, paint_row_hover,
    split_filename_ext,
)


def _alpha_pixels(image):
    return sum(1 for x in range(image.width()) for y in range(image.height())
               if qAlpha(image.pixel(x, y)) > 0)


def test_split_filename_ext_table():
    assert split_filename_ext("ریاضی فصل 3.pdf") == ("ریاضی فصل 3", "PDF")
    assert split_filename_ext("نمونه سوال.TAR") == ("نمونه سوال", "TAR")
    assert split_filename_ext("بدون-پسوند") == ("بدون-پسوند", "")
    assert split_filename_ext("a.b.c") == ("a.b", "C")
    assert split_filename_ext("name.") == ("name.", "")
    assert split_filename_ext(".hidden") == (".hidden", "")
    assert split_filename_ext("name.1234567") == ("name.1234567", "")
    assert split_filename_ext("name.1") == ("name", "1")


def test_file_name_label_size_hint_respects_the_floor(qapp):
    assert FileNameLabel("").sizeHint().width() == 120
    assert FileNameLabel("جزوه").sizeHint().width() >= 120
    assert FileNameLabel("جزوه").minimumSizeHint().width() == 120


def _badge_image(text):
    image = QImage(220, 40, QImage.Format_ARGB32)
    image.fill(QColor(0, 0, 0, 0))
    painter = QPainter(image)
    paint_filename_badge(painter, QRectF(0, 0, 220, 40), painter.font(), text,
                         text_color=QColor("#ffffff"), selected=False, rtl=False)
    painter.end()
    return image


def test_paint_filename_badge_draws_names_and_nothing_for_empty():
    assert _alpha_pixels(_badge_image("")) == 0
    assert _alpha_pixels(_badge_image("نمونه سوال.pdf")) > 0


def _table_render(delegate, text):
    """Paint one QTableWidget cell through `delegate` onto a QImage."""
    table = QTableWidget(1, 1)
    table.setItem(0, 0, QTableWidgetItem(text))
    table.setItemDelegate(delegate)
    index = table.model().index(0, 0)
    option = QStyleOptionViewItem()
    option.rect = table.visualItemRect(table.item(0, 0))
    option.widget = table
    image = QImage(220, 40, QImage.Format_ARGB32)
    image.fill(QColor(0, 0, 0, 0))
    painter = QPainter(image)
    delegate.paint(painter, option, index)
    painter.end()
    return image


def test_kind_badge_delegate_paint_named_beats_empty():
    named = _table_render(KindBadgeDelegate(), "جزوه")
    empty = _table_render(KindBadgeDelegate(), "")
    assert _alpha_pixels(named) > 0
    assert _alpha_pixels(named) > _alpha_pixels(empty)


def test_kind_badge_colour_follows_english_labels(qapp):
    """English mode paints the localized kind label; the badge colour must
    still come from the stored kind instead of falling back to «سایر»."""
    from darspack import i18n
    from darspack.ui.delegates import KIND_BADGES, canonical_kind

    i18n.set_language("en")
    try:
        assert canonical_kind(i18n.tr("kind_exam")) == "نمونه‌سوال"
        image = _table_render(KindBadgeDelegate(), i18n.tr("kind_exam"))
        wanted = QColor(KIND_BADGES["نمونه‌سوال"]).rgb()
        other = QColor(KIND_BADGES["سایر"]).rgb()
        pixels = [QColor(image.pixel(x, y)).rgb()
                  for x in range(image.width()) for y in range(image.height())]
        assert wanted in pixels
        assert other not in pixels
    finally:
        i18n.set_language("fa")


def test_keycap_delegate_paint_draws_the_keycap():
    assert _alpha_pixels(_table_render(KeycapDelegate(), "Ctrl+Z")) > 0


def test_file_name_delegate_paint_draws_the_badge():
    assert _alpha_pixels(_table_render(FileNameDelegate(), "نمونه سوال.pdf")) > 0


def _hover_table_render(delegate, text):
    """Paint one cell through `delegate` onto a transparent image."""
    table = QTableWidget(1, 1)
    table.setItem(0, 0, QTableWidgetItem(text))
    table.setItemDelegate(delegate)
    index = table.model().index(0, 0)
    option = QStyleOptionViewItem()
    option.rect = table.visualItemRect(table.item(0, 0))
    option.widget = table
    image = QImage(220, 40, QImage.Format_ARGB32)
    image.fill(QColor(0, 0, 0, 0))
    painter = QPainter(image)
    delegate.paint(painter, option, index)
    painter.end()
    return image


def _exact_pixels(image, hex_color):
    color = QColor(hex_color)
    return sum(1 for x in range(image.width()) for y in range(image.height())
               if image.pixelColor(x, y) == color)


def test_row_hover_wash_paints_only_the_hovered_row(qapp):
    """The hover wash is row state shared by every column delegate: the
    hovered row gets the fill (and, on the name column, the accent bar),
    any other row gets neither — and a selected row keeps its selection
    colour instead of the wash."""
    hover_bg = theme.PALETTE["hover_bg"]
    accent = theme.PALETTE["accent"]

    for make, text in ((lambda h: FileNameDelegate(hover=h), "نمونه سوال.pdf"),
                       (lambda h: KindBadgeDelegate(hover=h), "جزوه"),
                       (lambda h: HoverRowDelegate(hover=h), "ریاضی")):
        hovered = _hover_table_render(make(RowHover(row=0)), text)
        other = _hover_table_render(make(RowHover(row=3)), text)
        assert _exact_pixels(hovered, hover_bg) > 0
        assert _exact_pixels(other, hover_bg) == 0
        assert _alpha_pixels(other) > 0  # content still painted

    name_hovered = _hover_table_render(
        FileNameDelegate(hover=RowHover(row=0)), "نمونه سوال.pdf")
    assert _exact_pixels(name_hovered, accent) > 0  # leading-edge bar

    # The selected guard is tested on the helper itself: deriving
    # State_Selected through a never-shown table's selection model is
    # unreliable, while paint_row_hover's contract is exact.
    for selected, expected in ((True, 0), (False, 1)):
        image = QImage(60, 30, QImage.Format_ARGB32)
        image.fill(QColor(0, 0, 0, 0))
        painter = QPainter(image)
        paint_row_hover(painter, QRectF(0, 0, 60, 30), RowHover(row=0), 0,
                        selected=selected)
        painter.end()
        assert (_exact_pixels(image, hover_bg) > 0) == bool(expected)


def test_row_hover_bar_does_not_leak_accent_pen_into_next_cell(qapp):
    """Cells painted after a hovered name cell in the same paint event
    (e.g. rows scrolling into view) must keep the normal text colour.
    The accent bar set the painter's pen to the accent colour without
    restoring it, and the generic delegate drew its text with
    drawItemText's default role (NoRole = current pen in Qt 6), so
    every later cell inherited the accent pen."""
    sentinel = QColor("#010203")
    image = QImage(60, 30, QImage.Format_ARGB32)
    image.fill(QColor(0, 0, 0, 0))
    painter = QPainter(image)
    painter.setPen(sentinel)
    paint_row_hover(painter, QRectF(0, 0, 60, 30), RowHover(row=0), 0,
                    accent_bar=True)
    assert painter.pen().color() == sentinel
    painter.end()

    # The real sequence: one painter, name cell (hovered, bar drawn)
    # then the next column's cell, exactly as one view paint event does.
    hover = RowHover(row=0)
    table = QTableWidget(1, 2)
    table.setItem(0, 0, QTableWidgetItem("نمونه سوال.pdf"))
    table.setItem(0, 1, QTableWidgetItem("ریاضی"))
    table.setItemDelegateForColumn(0, FileNameDelegate(hover=hover))
    table.setItemDelegateForColumn(1, HoverRowDelegate(hover=hover))
    pair = QImage(440, 40, QImage.Format_ARGB32)
    pair.fill(QColor(0, 0, 0, 0))
    painter = QPainter(pair)
    for col in (0, 1):
        index = table.model().index(0, col)
        option = QStyleOptionViewItem()
        option.rect = table.visualItemRect(
            table.item(0, col)).translated(col * 220, 0)
        option.widget = table
        table.itemDelegateForColumn(col).paint(painter, option, index)
    painter.end()

    accent = QColor(theme.PALETTE["accent"])

    def accent_in(x0, x1):
        return sum(1 for x in range(x0, x1) for y in range(pair.height())
                   if pair.pixelColor(x, y) == accent)

    assert accent_in(0, 220) > 0        # the bar itself is still painted
    assert accent_in(220, 440) == 0     # …but the next cell's text is not accent
    right_half_ink = sum(
        1 for x in range(220, 440) for y in range(pair.height())
        if qAlpha(pair.pixel(x, y)) > 0)
    assert right_half_ink > 0           # …and its text was really painted


def test_filename_delegate_keeps_item_icon_visible_on_hover(qapp):
    """The hover wash fills the whole name cell; the item icon must be
    repainted after it (as HoverRowDelegate does), or the file icon
    disappears behind the wash on the hovered row."""
    magenta = QPixmap(16, 16)
    magenta.fill(QColor("#ff00ff"))
    table = QTableWidget(1, 1)
    table.setIconSize(QSize(16, 16))
    item = QTableWidgetItem("نمونه سوال.pdf")
    item.setIcon(QIcon(magenta))
    table.setItem(0, 0, item)
    table.setItemDelegate(FileNameDelegate(hover=RowHover(row=0)))
    table.resize(300, 80)
    table.show()
    qapp.processEvents()
    # Paint through the real view: a hand-built QStyleOptionViewItem has
    # no decoration size, so only the view's own paint gives the icon a
    # valid rect.
    image = table.viewport().grab().toImage()

    assert _exact_pixels(image, "#ff00ff") > 0     # icon survived the wash
    assert _exact_pixels(image, theme.PALETTE["hover_bg"]) > 0  # wash painted


def test_row_hover_fade_blends_instead_of_snapping(qapp):
    """Mid-fade (alpha < 1) the wash blends with the row colour beneath
    it, so no pixel is exactly the settled hover colour yet."""
    half = _hover_table_render(
        HoverRowDelegate(hover=RowHover(row=0, alpha=0.5)), "ریاضی")
    assert _exact_pixels(half, theme.PALETTE["hover_bg"]) == 0
    assert _alpha_pixels(half) > 0


# --- untested delegate branches -----------------------------------------------

def test_split_filename_ext_non_ascii_extension_gets_no_badge():
    # the badge only decorates ASCII extensions; «name.فارسی» has no
    # recognizable extension and must keep the whole text as the stem
    assert split_filename_ext("name.فارسی") == ("name.فارسی", "")


def test_kind_badge_delegate_unknown_kind_falls_back_to_sayer(
        qapp, monkeypatch):
    """A kind the badge table does not know (a future kind, a corrupted
    row) renders with the «سایر» fallback colour instead of crashing. The
    sentinel foreground makes the fallback visible deterministically —
    ink-COUNT comparisons are font-dependent and failed on Linux."""
    import darspack.ui.delegates as delegates_mod
    sentinel = "#ff0000"
    monkeypatch.setattr(delegates_mod, "kind_badges",
                        lambda: {"سایر": sentinel})
    image = _table_render(KindBadgeDelegate(), "نوع ناشناخته")
    assert _alpha_pixels(image) > 0
    # the badge text is painted in the سایر foreground colour — glyph
    # interiors are exact sentinel pixels on every platform
    reds = sum(1 for x in range(image.width()) for y in range(image.height())
               if image.pixelColor(x, y) == QColor(sentinel))
    assert reds > 0


def test_paint_filename_badge_rtl_variants_render(qapp):
    """The RTL paths (the Persian UI's whole point) were never rendered:
    non-inline RTL paints the badge FIRST (at the far left), inline RTL
    puts the badge LEFT of a right-anchored stem — so its ink starts much
    further right. The LTR mirror pins the other two geometry branches."""
    text = "نمونه سوال.pdf"

    def render(rtl, inline):
        image = QImage(220, 40, QImage.Format_ARGB32)
        image.fill(QColor(0, 0, 0, 0))
        painter = QPainter(image)
        paint_filename_badge(painter, QRectF(0, 0, 220, 40), painter.font(),
                             text, text_color=QColor("#ffffff"),
                             selected=False, rtl=rtl, inline_badge=inline)
        painter.end()
        return image

    def xs_with_ink(image):
        return [x for x in range(image.width()) for y in range(image.height())
                if qAlpha(image.pixel(x, y)) > 0]

    for rtl in (True, False):
        non, inline = render(rtl, False), render(rtl, True)
        non_xs, inline_xs = xs_with_ink(non), xs_with_ink(inline)
        assert non_xs and inline_xs, rtl
        if rtl:
            # badge-first starts at the far left; inline starts after it
            assert min(non_xs) < 20
            assert min(inline_xs) > min(non_xs) + 40, rtl
        else:
            # badge-last reaches the far right; inline ends before it
            assert max(non_xs) > 200
            assert max(inline_xs) < max(non_xs) - 40, rtl


def test_keycap_delegate_multi_part_shortcut(qapp):
    # "Ctrl + Z" (with spaces) renders TWO pills and the plus — a strictly
    # wider ink footprint than the single-pill "Ctrl+Z" form (ink COUNT is
    # too fragile a proxy: anti-aliasing eats the margin)
    single = _table_render(KeycapDelegate(), "Ctrl+Z")
    multi = _table_render(KeycapDelegate(), "Ctrl + Z")

    def ink_span(image):
        xs = [x for x in range(image.width()) for y in range(image.height())
              if qAlpha(image.pixel(x, y)) > 0]
        return max(xs) - min(xs) + 1

    assert ink_span(multi) > ink_span(single)


def test_file_name_delegate_filename_role_branches(qapp):
    """With a filename_role set, the text comes from that role; an item
    WITHOUT the role data falls back to super().paint() — no crash."""
    delegate = FileNameDelegate(filename_role=Qt.UserRole + 77)
    table = QTableWidget(1, 1)
    table.setItemDelegate(delegate)
    index = table.model().index(0, 0)

    def render():
        option = QStyleOptionViewItem()
        option.rect = table.visualItemRect(table.item(0, 0))
        option.widget = table
        image = QImage(220, 40, QImage.Format_ARGB32)
        image.fill(QColor(0, 0, 0, 0))
        painter = QPainter(image)
        delegate.paint(painter, option, index)
        painter.end()
        return image

    # no role data → plain text paint (falls back to super), no crash
    table.setItem(0, 0, QTableWidgetItem("plain.pdf"))
    plain = render()
    assert _alpha_pixels(plain) > 0
    # role data present → badge paint of the role text: the pixels must
    # actually change, otherwise the role was ignored and both branches
    # would be indistinguishable
    table.item(0, 0).setData(Qt.UserRole + 77, "نمونه سوال.pdf")
    badge = render()
    assert _alpha_pixels(badge) > 0
    assert badge != plain
