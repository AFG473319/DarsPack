"""Small table painters (نقاش‌های جدول).

The kind column is a rounded badge, painted by a delegate instead of a
widget per row — 2,000 rows stay cheap, and the badge stays crisp.
"""
from __future__ import annotations

from PySide6.QtCore import QRectF, QSize, Qt
from PySide6.QtGui import (QColor, QFont, QFontMetrics, QIcon, QPainter,
                           QPalette)
from PySide6.QtWidgets import (
    QApplication, QLabel, QSizePolicy, QStyle, QStyledItemDelegate, QStyleOptionViewItem,
)

from .. import i18n
from ..i18n import tr
from . import theme

# Canonical stored kind -> i18n label key, shared with the main window and
# the dialogs so every badge resolves the same colour in either language.
KIND_LABEL_KEYS = {
    "جزوه": "kind_note",
    "نمونه‌سوال": "kind_exam",
    "کاربرگ": "kind_worksheet",
    "تکلیف": "kind_homework",
    "سایر": "kind_other",
}


def canonical_kind(text: str) -> str:
    """Resolve a badge's displayed label back to its stored kind key."""
    for canonical, label_key in KIND_LABEL_KEYS.items():
        if text == tr(label_key):
            return canonical
    return text

# Kind colours are EXACTLY darspack-mobile's kindColors
# (darspack-mobile/src/ui/theme.ts): the mobile badge paints the text in
# this colour on a 15% (0x26) alpha fill with a 40% (0x66) alpha border.
# The desktop delegate and the card chip use the same formula, so a kind
# badge is the same colour work on desktop and on the phone.
KIND_BADGES = {
    "جزوه": "#7cc7ff",
    "نمونه‌سوال": "#f2c14e",
    "کاربرگ": "#8fe3b0",
    "تکلیف": "#c9a7eb",
    "سایر": "#b8bec9",
}

KIND_BADGES_LIGHT = {
    "جزوه": "#1d6fb8",
    "نمونه‌سوال": "#a8740a",
    "کاربرگ": "#1e8a4c",
    "تکلیف": "#7c4dbd",
    "سایر": "#5b6472",
}


def kind_badges() -> dict:
    """The kind-colour pairs for the active theme (table rows and cards)."""
    if not theme.theme_is_dark(theme.active_theme()):
        return KIND_BADGES_LIGHT
    return KIND_BADGES


def kind_badge_qss(kind: str) -> str:
    """Card-chip stylesheet in the mobile badge formula.

    Foreground is the exact mobile kind colour; the fill is that colour
    at 15% alpha (0x26) and the border at 40% (0x66), as on the phone.
    """
    foreground = kind_badges().get(kind, KIND_BADGES["سایر"])
    color = QColor(foreground)
    fill = f"rgba({color.red()}, {color.green()}, {color.blue()}, 0.149)"
    border = f"rgba({color.red()}, {color.green()}, {color.blue()}, 0.4)"
    return (f"background: {fill}; color: {foreground}; "
            f"border: 1px solid {border};")


def _font_key(font: QFont):
    """Hashable identity of the font attributes metrics/elision depend on."""
    return (font.family(), font.pointSizeF(), font.pixelSize(),
            font.weight(), font.italic(), font.letterSpacing(),
            font.letterSpacingType())


# Pixel scrolling repaints every visible cell on every animation tick, and
# constructing QFontMetrics + eliding per cell made each repaint pay full
# font shaping over and over. The delegates paint with a handful of font
# variants (one app font, a smaller badge font), so cache metrics and
# elided strings by font identity; both caches are bounded and simply
# clear when full — a miss only costs the shaping it always cost.
_METRICS_CACHE: dict = {}
_ELIDE_CACHE: dict = {}


def _font_metrics(font: QFont) -> QFontMetrics:
    """Cached QFontMetrics for `font` (see module cache note above)."""
    key = _font_key(font)
    metrics = _METRICS_CACHE.get(key)
    if metrics is None:
        if len(_METRICS_CACHE) >= 64:
            _METRICS_CACHE.clear()
        metrics = QFontMetrics(font)
        _METRICS_CACHE[key] = metrics
    return metrics


def _elided_text(font: QFont, text: str, mode, width: int) -> str:
    """Cached `QFontMetrics.elidedText` for (font, mode, width, text)."""
    if width <= 0:
        return ""
    key = (_font_key(font), mode, width, text)
    elided = _ELIDE_CACHE.get(key)
    if elided is None:
        if len(_ELIDE_CACHE) >= 1024:
            _ELIDE_CACHE.clear()
        elided = _font_metrics(font).elidedText(text, mode, width)
        _ELIDE_CACHE[key] = elided
    return elided


class RowHover:
    """Shared hover state for the catalog table's row delegates.

    One instance is handed to every column delegate of the table, so the
    wash paints the whole ROW under the cursor instead of only the cell
    (a cell-only `::item:hover` looked like a stray coloured box). The
    window fills the hovered row once on entry and on leave and runs a
    short fade (`alpha` 0 → 1) in between — repainting one row rect per
    tick, never the table. `alpha` defaults to 1 (instant) so delegates
    used outside the catalog table paint the settled colour.
    """

    def __init__(self, row: int = -1, alpha: float = 1.0):
        self.row = row
        self.alpha = alpha


def paint_row_hover(painter, rect, hover, row, *, selected=False,
                    rtl=False, accent_bar=False) -> None:
    """Paint the hovered row's wash (and optional leading accent bar).

    Called between the style's background pass and the text pass, so the
    wash sits UNDER the text/badges, never over them. A selected row
    keeps its selection colour — hover never fights it.
    """
    if hover is None or hover.row != row or selected:
        return
    alpha = min(1.0, max(0.0, hover.alpha))
    if alpha <= 0:
        return
    # Save/restore around everything below: the view reuses ONE painter
    # for every cell in a paint event, and the bar's accent pen must not
    # carry into the next cell — a later cell painting its text with the
    # inherited pen came out in the accent colour.
    painter.save()
    color = QColor(theme.PALETTE["hover_bg"])
    color.setAlphaF(alpha)
    painter.fillRect(rect, color)
    if accent_bar:
        bar = QColor(theme.PALETTE["accent"])
        bar.setAlphaF(alpha)
        painter.setPen(bar)
        painter.setBrush(bar)
        x = rect.right() - 2 if rtl else rect.left()
        painter.drawRoundedRect(
            QRectF(x, rect.top() + 4, 3, max(0.0, rect.height() - 8)), 1.5, 1.5)
    painter.restore()


class KindBadgeDelegate(QStyledItemDelegate):
    """Paint the kind cell as a centered rounded pill."""

    def __init__(self, parent=None, *, hover=None):
        super().__init__(parent)
        self._hover = hover

    def paint(self, painter, option, index) -> None:
        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        text = opt.text
        opt.text = ""
        style = opt.widget.style() if opt.widget else QApplication.style()
        style.drawControl(QStyle.CE_ItemViewItem, opt, painter, opt.widget)
        paint_row_hover(
            painter, QRectF(option.rect), self._hover, index.row(),
            selected=bool(opt.state & QStyle.State_Selected))
        if not text:
            return
        badges = kind_badges()
        # Cells carry the localized kind label; the colour map is keyed by
        # stored Persian values, so resolve the label before looking up.
        foreground = badges.get(canonical_kind(text), badges["سایر"])
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing)
        # Paint with the cell's font (the app font scaled by the setting)
        # and size the pill from the same metrics so it never clips.
        painter.setFont(opt.font)
        metrics = _font_metrics(opt.font)
        width = max(54, metrics.horizontalAdvance(text) + 20)
        height = max(21, metrics.height() + 2)
        rect = QRectF(option.rect.center().x() - width / 2,
                      option.rect.center().y() - height / 2, width, height)
        # Mobile badge formula: 40% border, 15% fill, exact text colour.
        border_color = QColor(foreground)
        border_color.setAlpha(0x66)
        fill_color = QColor(foreground)
        fill_color.setAlpha(0x26)
        painter.setPen(border_color)
        painter.setBrush(fill_color)
        painter.drawRoundedRect(rect, 10, 10)
        painter.setPen(QColor(foreground))
        painter.drawText(rect, Qt.AlignCenter, text)
        painter.restore()


def split_filename_ext(name: str) -> tuple[str, str]:
    """Split an ASCII file extension into `(stem, EXT)` for badge display."""
    dot = name.rfind(".")
    if 0 < dot < len(name) - 1:
        ext = name[dot + 1:]
        if ext.isascii() and ext.isalnum() and 1 <= len(ext) <= 6:
            return name[:dot], ext.upper()
    return name, ""


def paint_filename_badge(
    painter: QPainter,
    rect: QRectF,
    font: QFont,
    text: str,
    *,
    text_color: QColor,
    selected: bool,
    rtl: bool,
    inline_badge: bool = False,
) -> None:
    """Paint a filename stem plus a muted ASCII extension pill without BiDi glitches."""
    if not text:
        return
    stem, ext = split_filename_ext(text)
    painter.save()
    painter.setRenderHint(QPainter.Antialiasing)

    painter.setFont(font)
    fm = _font_metrics(font)

    if ext:
        badge_font = QFont(font)
        badge_font.setPointSizeF(max(7.2, badge_font.pointSizeF() - 1.5))
        badge_font.setWeight(QFont.DemiBold)
        bm = _font_metrics(badge_font)
        ext_w = max(36, bm.horizontalAdvance(ext) + 12)
        ext_h = max(19, bm.height() + 4)
        gap = 8
        cy = rect.center().y()

        if inline_badge:
            max_stem_w = max(24.0, rect.width() - ext_w - gap - 4)
            elided = _elided_text(font, stem, Qt.ElideMiddle, int(max_stem_w))
            drawn_w = min(float(fm.horizontalAdvance(elided)), max_stem_w)
            if rtl:
                stem_rect = QRectF(
                    rect.right() - drawn_w, rect.top(), drawn_w + 1, rect.height()
                )
                bx = stem_rect.left() - gap - ext_w
            else:
                stem_rect = QRectF(
                    rect.left(), rect.top(), drawn_w + 1, rect.height()
                )
                bx = stem_rect.right() + gap
        else:
            elided = None
            if rtl:
                bx = rect.left() + 4
                stem_rect = QRectF(
                    bx + ext_w + gap, rect.top(),
                    max(24.0, rect.right() - (bx + ext_w + gap)),
                    rect.height(),
                )
            else:
                bx = rect.right() - ext_w - 4
                stem_rect = QRectF(
                    rect.left(), rect.top(),
                    max(24.0, bx - gap - rect.left()),
                    rect.height(),
                )

        badge_rect = QRectF(bx, cy - ext_h / 2, ext_w, ext_h)
        pal = theme.PALETTE
        painter.setPen(QColor(
            pal["ext_border_sel"] if selected else pal["ext_border"]))
        painter.setBrush(QColor(
            pal["ext_bg_sel"] if selected else pal["ext_bg"]))
        painter.drawRoundedRect(badge_rect, 5, 5)
        painter.setFont(badge_font)
        painter.setPen(QColor(
            pal["ext_text_sel"] if selected else pal["ext_text"]))
        painter.drawText(badge_rect, Qt.AlignCenter, ext)

        painter.setFont(font)
        if elided is None:
            elided = _elided_text(font, stem, Qt.ElideMiddle, int(stem_rect.width()))
    else:
        stem_rect = QRectF(rect)
        elided = _elided_text(font, stem, Qt.ElideMiddle, int(stem_rect.width()))

    painter.setPen(text_color)
    align = (Qt.AlignRight if rtl else Qt.AlignLeft) | Qt.AlignAbsolute | Qt.AlignVCenter
    painter.drawText(stem_rect, align, i18n.isolate_rtl(elided))
    painter.restore()


class FileNameLabel(QLabel):
    """QLabel that keeps the raw filename in `.text()` while painting the stem
    and an inline extension pill cleanly in RTL/LTR banners."""

    def __init__(self, text: str = "", parent=None):
        super().__init__(text, parent)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)

    def sizeHint(self) -> QSize:
        fm = self.fontMetrics()
        stem, ext = split_filename_ext(self.text())
        badge_w = 0
        if ext:
            badge_font = QFont(self.font())
            badge_font.setPointSizeF(max(7.2, badge_font.pointSizeF() - 1.5))
            badge_font.setWeight(QFont.DemiBold)
            badge_w = max(36, QFontMetrics(badge_font).horizontalAdvance(ext) + 12) + 8
        w = fm.horizontalAdvance(stem) + badge_w + 8
        return QSize(max(120, min(640, w)), max(fm.height() + 8, 28))

    def minimumSizeHint(self) -> QSize:
        return QSize(120, max(self.fontMetrics().height() + 8, 28))

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        rtl = self.layoutDirection() == Qt.RightToLeft
        color = self.palette().color(QPalette.ColorRole.WindowText)
        paint_filename_badge(
            painter, QRectF(self.rect()), self.font(), self.text(),
            text_color=color, selected=False, rtl=rtl, inline_badge=True,
        )


class KeycapDelegate(QStyledItemDelegate):
    """Paint keyboard shortcuts inside crisp styled `<kbd>` keycap pills while
    preserving the raw text in `QTableWidgetItem`."""

    def paint(self, painter, option, index) -> None:
        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        text = opt.text
        opt.text = ""
        style = opt.widget.style() if opt.widget else QApplication.style()
        style.drawControl(QStyle.CE_ItemViewItem, opt, painter, opt.widget)
        if not text:
            return
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setLayoutDirection(Qt.LeftToRight)
        # Follow the user's font size: the item font is the view font
        # (the app font scaled by the setting); keycaps run one point
        # smaller, as they did at the 10 pt default.
        key_font = QFont(opt.font)
        key_font.setPointSizeF(max(8.0, opt.font.pointSizeF() - 1.0))
        painter.setFont(key_font)
        fm = painter.fontMetrics()
        parts = [p.strip() for p in text.split("+")] if " + " in text else [text]
        gap = 4
        plus_w = fm.horizontalAdvance("+") + 4
        pill_widths = [max(26, fm.horizontalAdvance(p) + 14) for p in parts]
        total_w = sum(pill_widths) + (len(parts) - 1) * (plus_w + gap * 2)
        h = max(22, fm.height() + 8)
        y = option.rect.center().y() - h / 2
        x = option.rect.center().x() - total_w / 2
        pal = theme.PALETTE
        for idx, (part, pw) in enumerate(zip(parts, pill_widths)):
            pill = QRectF(x, y, pw, h)
            painter.setPen(QColor(pal["keycap_border"]))
            painter.setBrush(QColor(pal["keycap_bg"]))
            painter.drawRoundedRect(pill, 6, 6)
            painter.setPen(QColor(pal["keycap_text"]))
            painter.drawText(pill, Qt.AlignCenter, part)
            x += pw + gap
            if idx < len(parts) - 1:
                plus_rect = QRectF(x, y, plus_w, h)
                painter.setPen(QColor(pal["keycap_plus"]))
                painter.drawText(plus_rect, Qt.AlignCenter, "+")
                x += plus_w + gap
        painter.restore()


class FileNameDelegate(QStyledItemDelegate):
    """Render filenames cleanly in RTL/LTR tables with a muted extension badge
    so Latin extensions (e.g. PDF, PNG) never collide with Persian numerals or
    strand a leading dot at the end of a line."""

    _split_ext = staticmethod(split_filename_ext)

    def __init__(self, parent=None, *, filename_role: int | None = None,
                 hover=None):
        super().__init__(parent)
        self._filename_role = filename_role
        self._hover = hover

    def paint(self, painter, option, index) -> None:
        if self._filename_role is not None and not index.data(self._filename_role):
            super().paint(painter, option, index)
            return
        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        text = opt.text
        # Copy-construct: opt.icon is a live wrapper in PySide6, so a
        # plain alias would turn null when opt.icon is cleared below.
        icon = QIcon(opt.icon)
        style = opt.widget.style() if opt.widget else QApplication.style()
        # Measure with the icon still on the option: clearing it first
        # would shrink the decoration space out of the text rect.
        icon_rect = style.subElementRect(
            QStyle.SE_ItemViewItemDecoration, opt, opt.widget)
        text_rect = style.subElementRect(QStyle.SE_ItemViewItemText, opt, opt.widget)
        opt.text = ""
        opt.icon = QIcon()
        style.drawControl(QStyle.CE_ItemViewItem, opt, painter, opt.widget)
        selected = bool(opt.state & QStyle.State_Selected)
        # The name column sits at the table's outer edge, so its leading
        # edge is where the row's accent bar belongs.
        paint_row_hover(
            painter, QRectF(option.rect), self._hover, index.row(),
            selected=selected, rtl=opt.direction == Qt.RightToLeft,
            accent_bar=True)
        # Repaint the decoration AFTER the wash, as HoverRowDelegate does:
        # the wash fills the whole cell, so an icon painted by drawControl
        # would be covered by it and the file icon would vanish on hover.
        if not icon.isNull():
            mode = (QIcon.Mode.Normal if opt.state & QStyle.State_Enabled
                    else QIcon.Mode.Disabled)
            icon.paint(painter, icon_rect, Qt.AlignCenter, mode, QIcon.Off)
        rtl = opt.direction == Qt.RightToLeft
        text_color = (
            opt.palette.color(QPalette.ColorRole.HighlightedText)
            if selected else opt.palette.color(QPalette.ColorRole.Text)
        )
        paint_filename_badge(
            painter, QRectF(text_rect), opt.font, text,
            text_color=text_color, selected=selected, rtl=rtl, inline_badge=True,
        )


class HoverRowDelegate(QStyledItemDelegate):
    """Plain-text delegate for the catalog table's remaining columns.

    Paints exactly what the default delegate paints (background, icon,
    elided text) with the shared row-hover wash slipped between the
    background and the content, so every cell of the hovered row reacts
    together. Content-free cells are just the wash over the row colour.
    """

    def __init__(self, parent=None, *, hover=None):
        super().__init__(parent)
        self._hover = hover

    def paint(self, painter, option, index) -> None:
        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        text = opt.text
        # Copy-construct (see FileNameDelegate): clearing opt.icon below
        # would otherwise null this alias too.
        icon = QIcon(opt.icon)
        style = opt.widget.style() if opt.widget else QApplication.style()
        # Measure with the icon still on the option: clearing it first
        # would shrink the decoration space out of the text rect.
        icon_rect = style.subElementRect(
            QStyle.SE_ItemViewItemDecoration, opt, opt.widget)
        text_rect = style.subElementRect(
            QStyle.SE_ItemViewItemText, opt, opt.widget)
        opt.text = ""
        opt.icon = QIcon()
        style.drawControl(QStyle.CE_ItemViewItem, opt, painter, opt.widget)
        paint_row_hover(
            painter, QRectF(option.rect), self._hover, index.row(),
            selected=bool(opt.state & QStyle.State_Selected))
        if not icon.isNull():
            mode = (QIcon.Mode.Normal if opt.state & QStyle.State_Enabled
                    else QIcon.Mode.Disabled)
            icon.paint(painter, icon_rect, Qt.AlignCenter, mode, QIcon.Off)
        if text:
            # Qt 6's drawItemText takes no elide mode (elision is the
            # caller's job), so elide to the cell first, as the default
            # delegate does internally.
            elided = _elided_text(
                opt.font, text, opt.textElideMode, text_rect.width())
            # Pass the text role explicitly: drawItemText's default
            # (NoRole) draws with the painter's CURRENT pen, so the text
            # colour would depend on whatever the previous cell left in
            # the pen. The default delegate pins Text/HighlightedText.
            text_role = (QPalette.ColorRole.HighlightedText
                         if opt.state & QStyle.State_Selected
                         else QPalette.ColorRole.Text)
            style.drawItemText(
                painter, text_rect,
                opt.displayAlignment | Qt.AlignVCenter,
                opt.palette, bool(opt.state & QStyle.State_Enabled),
                elided, text_role)
