"""Main window (پنجره‌ی اصلی): search, filters, catalog table, actions.

Layout mirrors how a student thinks: a search box + subject/kind filters
on top, the file table in the middle, and action buttons below. The
whole catalog is read through core.search(), so the window never builds
SQL itself. Heavy work (import, package import) runs in workers.
"""
from __future__ import annotations

import datetime as _dt
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtCore import (QEvent, QObject, QPoint, QRect, QRectF, QSize, Qt,
                            QThread, QTimer, QUrl, Signal, Slot)
from PySide6.QtGui import (QAction, QColor, QDesktopServices, QFontMetrics,
                           QKeySequence, QPainter, QPen, QShortcut)
from PySide6.QtSvgWidgets import QSvgWidget
from PySide6.QtWidgets import (
    QAbstractButton,
    QApplication,
    QComboBox, QFileDialog, QFrame, QGridLayout, QHBoxLayout, QHeaderView,
    QLabel, QLineEdit, QMainWindow, QMenu, QMessageBox, QPushButton,
    QScrollArea, QSizePolicy, QStatusBar, QTableWidget, QTableWidgetItem,
    QToolButton, QToolTip, QVBoxLayout, QWidget,
)

from .. import APP_NAME, __version__, asset_path, i18n
from ..core.content_safety import has_dangerous_suffix
from ..core.search import search as catalog_search
from ..i18n import tr
from . import dialogs, icons, theme, motion
from .delegates import (FileNameDelegate, FileNameLabel, HoverRowDelegate,
                        KIND_LABEL_KEYS, KindBadgeDelegate, RowHover,
                        kind_badge_qss)
from .flow_layout import FlowLayout
from .smooth_scroll import enable_smooth_scroll
from .user_errors import ensure_zip_suffix, needs_open_confirmation
from .workers import LINGERING_THREADS, ImportWorker, start_worker

if TYPE_CHECKING:      # F4 (perf audit): ShareServer pulls http/ssl/email —
    from ..web.server import ShareServer   # only needed when sharing starts

KINDS = ["جزوه", "نمونه‌سوال", "کاربرگ", "تکلیف", "سایر"]

TABLE_CAP = 2000       # rows loaded into the table per refresh
CARD_CAP = 200         # card widgets built at once (show-more adds more)


class _FilterComboBox(QComboBox):
    """Pill-shaped filter dropdown, painted by hand.

    Qt's Fusion style caps a QComboBox frame's border-radius at a few
    pixels no matter what QSS says (and the offscreen capture path never
    honours it), so the pill filters only appeared after a live palette
    switch happened to repolish the window. Painting the frame here —
    rounded fill/border, elided current text, chevron — makes the pill
    deterministic on every platform and theme. Only the three
    non-editable filter combos use it; popup behaviour stays QComboBox's.
    """

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        pal = theme.PALETTE
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        radius = rect.height() / 2
        if not self.isEnabled():
            fill, border, text_color = (
                pal["surface"], pal["border_soft"], pal["faint"])
        elif self.hasFocus():
            fill, border, text_color = (
                pal["surface"], pal["accent"], pal["text"])
        elif self.underMouse():
            fill, border, text_color = (
                pal["surface_2"], pal["hover_border"], pal["text"])
        else:
            fill, border, text_color = (
                pal["surface"], pal["border"], pal["text"])
        painter.setPen(QPen(QColor(border), 1))
        painter.setBrush(QColor(fill))
        painter.drawRoundedRect(rect, radius, radius)

        rtl = self.layoutDirection() == Qt.RightToLeft
        # Leading-aligned (right in RTL, left in LTR) with a moderate
        # inset. AlignLeading, not AlignRight: the RTL painter mirrors
        # physical alignment flags, which left-aligns the text (measured:
        # 40px from the right edge instead of the intended 16px).
        text_rect = QRectF(self.rect())
        if rtl:
            text_rect.setLeft(text_rect.left() + 28)
            text_rect.setRight(text_rect.right() - 16)
            align = Qt.AlignLeading | Qt.AlignVCenter
            arrow_rect = QRectF(
                self.rect().left() + 7, self.rect().top(),
                18, self.rect().height())
        else:
            text_rect.setLeft(text_rect.left() + 16)
            text_rect.setRight(text_rect.right() - 28)
            align = Qt.AlignLeading | Qt.AlignVCenter
            arrow_rect = QRectF(
                self.rect().right() - 24, self.rect().top(),
                18, self.rect().height())
        metrics = QFontMetrics(self.font())
        elide_mode = Qt.ElideLeft if rtl else Qt.ElideRight
        text = metrics.elidedText(
            self.currentText(), elide_mode, int(text_rect.width()))
        painter.setPen(QColor(text_color))
        painter.drawText(text_rect, align, text)
        chevron = icons.tinted_pixmap(
            "chevron-down",
            pal["faint"] if not self.isEnabled() else pal["muted"], 14)
        painter.drawPixmap(
            int(arrow_rect.center().x() - 7), int(arrow_rect.center().y() - 7),
            chevron)
        painter.end()

    def enterEvent(self, event) -> None:
        super().enterEvent(event)
        self.update()

    def leaveEvent(self, event) -> None:
        super().leaveEvent(event)
        self.update()

    def focusInEvent(self, event) -> None:
        super().focusInEvent(event)
        self.update()

    def focusOutEvent(self, event) -> None:
        super().focusOutEvent(event)
        self.update()


def human_size(n: int | None, lang: str | None = None) -> str:
    """Bytes → a human size in the UI language («۱٫۵ کیلوبایت», «1.5 KB»)."""
    if n is None or not isinstance(n, (int, float)) or n < 0:
        return "—"          # missing/corrupt size never crashes the table
    lang = lang or i18n.language()
    for unit, key in (("B", "unit_b"), ("KB", "unit_kb"),
                      ("MB", "unit_mb"), ("GB", "unit_gb")):
        if n < 1024 or unit == "GB":
            text = (str(int(n)) if unit == "B"
                    else f"{n:.1f}".rstrip("0").rstrip("."))
            if lang == "fa":
                text = text.replace(".", "٫")
            return f"{i18n.num(text, lang)} {tr(key, lang)}"
        n /= 1024
    return f"{i18n.num(n, lang)} {tr('unit_b', lang)}"


def chapter_lesson_display(chapter, lesson) -> str:
    """One table cell for the book position: «فصل ۳»، «درس ۵»، both, or —.

    The catalog keeps chapter (فصل) and lesson (درس) as separate optional
    columns (either, both, or neither may be set), so the table merges
    them into one readable cell instead of two mostly-empty columns.
    """
    parts = []
    if chapter:
        parts.append(f"{tr('chapter_word')} {i18n.num(chapter)}")
    if lesson:
        parts.append(f"{tr('lesson_word')} {i18n.num(lesson)}")
    return " / ".join(parts) if parts else "—"


def jalali_date(iso: str | None) -> str:
    if not iso or not isinstance(iso, str):
        return "—"          # missing date (old/partial rows) never crashes the table
    # F4 (perf audit): jdatetime costs ~200 ms of import time, but rows
    # need it only when the table fills — deferring it past window show
    # speeds up source runs (Python caches the module after first call).
    import jdatetime
    # imported_at is stored as a GREGORIAN isoformat string, so it must be
    # parsed by the stdlib first and then converted — parsing it directly
    # with jdatetime used to read the digits as a Jalali date and pass the
    # Gregorian components through unchanged (۲۰۲۶/۱۰/۲۴ shown as if Jalali).
    try:
        gregorian = _dt.datetime.fromisoformat(iso)
        return jdatetime.datetime.fromgregorian(
            datetime=gregorian).strftime("%Y/%m/%d")
    except (ValueError, TypeError, OverflowError):
        return iso          # bad input never crashes the table — passes through


def jalali_datetime(iso: str | None) -> str:
    """Jalali date AND time of day for activity stamps, digits localized.

    Same conversion as jalali_date (the stored value is a Gregorian
    isoformat), plus the clock time — an activity log that cannot tell
    morning from evening is only half a timestamp.
    """
    if not iso or not isinstance(iso, str):
        return "—"
    import jdatetime
    try:
        gregorian = _dt.datetime.fromisoformat(iso)
        stamp = jdatetime.datetime.fromgregorian(
            datetime=gregorian).strftime("%Y/%m/%d %H:%M")
    except (ValueError, TypeError, OverflowError):
        return iso          # bad input never crashes the table — passes through
    return i18n.num(stamp)


def localized_date(iso: str | None) -> str:
    """Catalogue date in the active language (Jalali in Persian mode,
    Gregorian in English mode); digits stay Latin here and are
    localized by the caller."""
    if i18n.language() != "en":
        return jalali_date(iso)
    if not iso or not isinstance(iso, str):
        return "—"
    try:
        gregorian = _dt.datetime.fromisoformat(iso)
        return gregorian.strftime("%Y/%m/%d")
    except (ValueError, TypeError, OverflowError):
        return iso


def localized_datetime(iso: str | None) -> str:
    """Activity stamp in the active language: Jalali date + time in
    Persian mode, Gregorian date + time in English mode, digits
    localized either way (nothing Persian leaks into English mode)."""
    if i18n.language() != "en":
        return jalali_datetime(iso)
    if not iso or not isinstance(iso, str):
        return "—"
    try:
        gregorian = _dt.datetime.fromisoformat(iso)
        return gregorian.strftime("%Y/%m/%d %H:%M")
    except (ValueError, TypeError, OverflowError):
        return iso


def capped_minimum_size(avail_width: int, avail_height: int,
                        want_width: int = 1000, want_height: int = 600,
                        margin: int = 32) -> tuple[int, int]:
    """The window minimum size, capped to the available screen.

    A fixed 1000x600 minimum overflows scaled-down displays (125-150%
    scaling shrinks the logical screen), leaving the window partly
    off-screen with unreachable controls. The cap keeps a small floor
    so a tiny screen still gets a usable window.
    """
    return (min(want_width, max(320, int(avail_width) - margin)),
            min(want_height, max(240, int(avail_height) - margin)))


def kind_display(kind) -> str:
    """The active-language label of a catalogued kind (stored values stay
    Persian in the catalog; only the presentation follows the language)."""
    return tr(KIND_LABEL_KEYS.get(kind, "kind_other"))


class TableSortItem(QTableWidgetItem):
    """QTableWidgetItem with support for logical sort keys stored in SORT_KEY_ROLE."""
    SORT_KEY_ROLE = Qt.UserRole + 1

    def __lt__(self, other: object) -> bool:
        if isinstance(other, QTableWidgetItem):
            my_key = self.data(self.SORT_KEY_ROLE)
            other_key = other.data(self.SORT_KEY_ROLE)
            if my_key is not None and other_key is not None:
                try:
                    return my_key < other_key
                except TypeError:
                    pass
            return self.text() < other.text()
        return False


_STD_ACTION_KEYS: dict[str, tuple[str, str]] = {
    "undo": ("menu_undo", "Ctrl+Z"),
    "redo": ("menu_redo", "Ctrl+Y"),
    "cut": ("menu_cut", "Ctrl+X"),
    "copy": ("menu_copy", "Ctrl+C"),
    "paste": ("menu_paste", "Ctrl+V"),
    "delete": ("menu_delete", "Delete"),
    "select all": ("menu_select_all", "Ctrl+A"),
}


def create_localized_line_edit_context_menu(
    edit: QLineEdit,
    parent: QWidget | None = None,
    include_clear: bool = False,
) -> QMenu:
    """Create a localized, clutter-free context menu for a QLineEdit.

    Translates standard action labels into the active language, formats
    shortcuts cleanly, removes unwanted platform submenus (like 'Insert Unicode
    control character'), strips redundant separators, and optionally adds a
    'Clear search' action if the field contains text.
    """
    menu = edit.createStandardContextMenu()
    if parent is not None:
        # Preserve Qt.Popup window flags so reparenting does not turn the
        # context menu into an embedded non-dismissible child widget.
        menu.setParent(parent, menu.windowFlags())

    for action in list(menu.actions()):
        if action.menu():
            # Remove platform submenus such as "Insert Unicode control character"
            menu.removeAction(action)
            continue
        if action.isSeparator():
            continue
        raw_text = action.text().replace("&", "")
        parts = raw_text.split("\t")
        keyword = parts[0].strip().lower()
        if keyword in _STD_ACTION_KEYS:
            trans_key, default_shortcut = _STD_ACTION_KEYS[keyword]
            shortcut = parts[1].strip() if len(parts) > 1 else default_shortcut
            localized = tr(trans_key)
            action.setText(f"{localized}\t{shortcut}" if shortcut else localized)

    # Clean up consecutive separators
    prev_sep = False
    for action in list(menu.actions()):
        if action.isSeparator():
            if prev_sep:
                menu.removeAction(action)
            else:
                prev_sep = True
        else:
            prev_sep = False

    # Strip trailing separators
    while menu.actions() and menu.actions()[-1].isSeparator():
        menu.removeAction(menu.actions()[-1])

    if include_clear and bool(edit.text()):
        menu.addSeparator()
        clear_act = menu.addAction(tr("clear_search"))
        clear_act.setIcon(icons.icon("x", theme.PALETTE["text"], 16))
        clear_act.triggered.connect(edit.clear)

    theme.apply_menu_style(menu)
    return menu


class _StopShareWorker(QObject):
    """M12: server.stop() can block while a transfer is in flight — run it
    off the UI thread so «قطع اشتراک» never freezes the window. A plain
    QObject moved onto a QThread (see workers.start_worker); `done`
    carries the result back to the UI thread."""

    done = Signal()

    def __init__(self, server):
        super().__init__()
        self._server = server

    @Slot()
    def run(self) -> None:
        try:
            self._server.stop()
        except Exception:
            pass
        finally:
            self.done.emit()


class MainWindow(QMainWindow):
    def __init__(self, library_root: Path, settings: dict, settings_path: Path):
        super().__init__()
        from ..core.library import Library
        self.settings = settings
        self.settings_path = settings_path
        # «پیروی از سیستم»: repaint when Windows flips light/dark while
        # the app runs. Qt 6.5+ exposes the platform hint; without it the
        # saved mode is still applied at startup (no live following).
        app = QApplication.instance()
        color_scheme_changed = (
            getattr(app.styleHints(), "colorSchemeChanged", None)
            if app is not None else None)
        if color_scheme_changed is not None:
            color_scheme_changed.connect(self._on_system_color_scheme)
        self.lib = Library(library_root).open()
        self.share_server: ShareServer | None = None
        self._share_dialog = None          # open ShareDialog card, if any
        self._share_urls: list = []        # phone URLs of the live session
        self._share_file_count = -1        # catalog size at last watcher poll
        self._share_new_count = 0          # new files this session (cumulative)
        self._share_read_only = True       # view-only unless the user picks sync
        # While sharing, watch the session even when the share dialog is
        # closed: the server's 30-minute TTL stops it from its own timer
        # thread, and this poll is what clears the InfoBar (and logs the
        # stop) — plus it refreshes the table when a phone upload lands.
        self._share_watch_timer = QTimer(self)
        self._share_watch_timer.setInterval(5000)
        self._share_watch_timer.timeout.connect(self._check_share_session)
        self.last_rows: list = []
        # Perf audit F2.4: (Jalali date, size) strings per file id — a
        # row's date never changes, re-formatting it on every keystroke
        # was the single most expensive part of the refresh fill.
        # _display_stamps tracks (imported_at, size_bytes) so SQLite id
        # reuse after an external delete still refreshes cached labels.
        self._display_strs: dict = {}
        self._display_stamps: dict = {}

        self.setWindowTitle(tr("app_title"))
        self.resize(1150, 720)
        _screen = QApplication.primaryScreen()
        if _screen is not None:
            _avail = _screen.availableGeometry()
            self.setMinimumSize(*capped_minimum_size(
                _avail.width(), _avail.height()))
        else:
            self.setMinimumSize(1000, 600)
        self._file_icon = icons.icon("file-text", theme.PALETTE["muted"], 16)
        self._pdf_icon = icons.icon("file-text", theme.PALETTE["file_pdf_tint"], 16)
        self._image_icon = icons.icon("image", theme.PALETTE["file_image_tint"], 16)
        self._archive_icon = icons.icon("archive", theme.PALETTE["muted"], 16)
        self._package_icon = icons.icon("package", theme.PALETTE["accent"], 16)

        # --- search + filter state -----------------------------------
        # A shell puts the magnifier on the leading (right) edge in RTL,
        # inside the field's rounded border — QLineEdit actions sit on the
        # physical left and looked misplaced next to right-aligned text.
        self.search_shell = QFrame()
        self.search_shell.setObjectName("SearchShell")
        self.search_shell.setFixedWidth(420)
        self.search_shell.setFixedHeight(40)
        shell = QHBoxLayout(self.search_shell)
        shell.setContentsMargins(12, 0, 10, 0)
        shell.setSpacing(8)
        search_icon = QLabel()
        search_icon.setPixmap(
            icons.tinted_pixmap("search", theme.PALETTE["muted"], 18))
        search_icon.setFixedSize(18, 18)
        search_icon.setAttribute(Qt.WA_TransparentForMouseEvents)
        self._search_icon_lbl = search_icon   # re-tinted on a theme switch
        shell.addWidget(search_icon)
        self.search_box = QLineEdit()
        self.search_box.setObjectName("SearchField")
        self.search_box.setAccessibleName(tr("search_placeholder"))
        self.search_box.setPlaceholderText(tr("search_placeholder"))
        self.search_box.setContextMenuPolicy(Qt.CustomContextMenu)
        self.search_box.customContextMenuRequested.connect(
            self._show_search_context_menu)
        shell.addWidget(self.search_box, 1)
        self.clear_search_button = QToolButton()
        self.clear_search_button.setObjectName("SearchClear")
        self.clear_search_button.setIcon(
            icons.icon("x", theme.PALETTE["muted"], 14))
        self.clear_search_button.setIconSize(QSize(14, 14))
        self.clear_search_button.setFixedSize(24, 24)
        self.clear_search_button.setToolTip(tr("clear_search"))
        self.clear_search_button.setAccessibleName(tr("clear_search"))
        self.clear_search_button.setCursor(Qt.PointingHandCursor)
        self.clear_search_button.clicked.connect(self.search_box.clear)
        self.clear_search_button.hide()
        shell.addWidget(self.clear_search_button)
        self.search_box.textChanged.connect(self._update_clear_button)
        self.search_box.installEventFilter(self)
        # C3 (perf audit F2.1): typing re-triggers the countdown instead of
        # refreshing per keystroke — fast typing costs exactly one refresh.
        # Filter combos stay connected to refresh directly (immediate).
        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(200)
        self._search_timer.timeout.connect(self.refresh)
        self.search_box.textChanged.connect(self._search_changed)

        self.subject_combo = _FilterComboBox()
        self.kind_combo = _FilterComboBox()
        self.year_combo = _FilterComboBox()
        for combo, width, label_key in (
                (self.subject_combo, 140, "all_subjects"),
                (self.kind_combo, 118, "all_kinds"),
                (self.year_combo, 128, "all_years")):
            combo.setAccessibleName(tr(label_key))
            combo._base_width = width   # apply_font_metrics re-scales it
            combo.setFixedWidth(width)
            combo.setFixedHeight(30)
            theme.setup_combobox(combo)
        self.subject_combo.currentIndexChanged.connect(self._on_filter_combo_changed)
        self.kind_combo.currentIndexChanged.connect(self._on_filter_combo_changed)
        self.year_combo.currentIndexChanged.connect(self._on_filter_combo_changed)

        self.import_button = QPushButton(tr("btn_import"))
        self.import_button.setObjectName("Primary")
        self.import_button.setAccessibleName(tr("btn_import"))
        self.import_button.setIcon(
            icons.icon("plus", theme.PALETTE["on_accent"], 18))
        self.import_button.setIconSize(QSize(18, 18))
        self.import_button.setFixedHeight(40)
        # Breathing room for «وارد کردن…» + icon at the default font; the
        # size-hint width alone looked clipped in screenshots.
        self.import_button.setMinimumWidth(132)
        self.import_button.clicked.connect(self.open_import_dialog)

        filter_bar = QWidget()
        filter_bar.setObjectName("FilterBar")
        # Wraps instead of clipping when the user's large font setting
        # makes the row wider than the window (FlowLayout mirrors RTL).
        toolbar = FlowLayout(filter_bar, spacing=8)
        toolbar.setContentsMargins(12, 8, 12, 8)

        self.packages_menu = QMenu(self)
        self._menu_action(self.packages_menu, tr("btn_export"), "upload",
                          self.export_package)
        self._menu_action(self.packages_menu, tr("btn_exam_pack"), "package",
                          self.open_exam_pack_dialog)
        self._menu_action(self.packages_menu, tr("btn_verify"), "circle-check",
                          self.verify_package)
        self._menu_action(self.packages_menu, tr("btn_verify_library"),
                          "circle-check", self.verify_library_integrity)
        self._menu_action(self.packages_menu, tr("btn_import_pkg"),
                          "folder-open", self.import_package)
        self._menu_action(self.packages_menu, tr("btn_backup"),
                          "archive", self.create_backup)
        self.packages_button = self._tool_button(tr("btn_packages"),
                          "package")
        self.packages_button.setProperty("hasDropdown", True)
        self.packages_button.setPopupMode(QToolButton.InstantPopup)
        self.packages_button.setMenu(self.packages_menu)
        pkg_overlay = QHBoxLayout(self.packages_button)
        pkg_overlay.setContentsMargins(8, 0, 8, 0)
        pkg_overlay.addStretch(1)
        pkg_chev = QLabel()
        pkg_chev.setFixedSize(12, 12)
        pkg_chev.setPixmap(icons.tinted_pixmap("chevron-down", theme.PALETTE["muted"], 12))
        pkg_chev.setAttribute(Qt.WA_TransparentForMouseEvents)
        self._pkg_chev_lbl = pkg_chev   # re-tinted on a theme switch
        pkg_overlay.addWidget(pkg_chev, 0, Qt.AlignVCenter)
        # Filters lead the row (right in RTL); the package/share actions
        # trail it, so the row reads as "narrow the list, then act on it".
        toolbar.addWidget(self.subject_combo)
        toolbar.addWidget(self.kind_combo)
        toolbar.addWidget(self.year_combo)
        toolbar.addStretch(1)
        toolbar.addWidget(self.packages_button)

        self.duplicates_button = self._tool_button(tr("btn_dups"), "copy")
        self.duplicates_button.clicked.connect(self.show_duplicates)
        toolbar.addWidget(self.duplicates_button)

        self.share_button = self._tool_button(tr("btn_share"), "share-2")
        self.share_button.clicked.connect(self.toggle_share)
        toolbar.addWidget(self.share_button)

        self.more_menu = QMenu(self)
        self.more_menu.setMinimumWidth(220)
        self.edit_action = self._menu_action(
            self.more_menu, tr("btn_edit_meta"), "file-text", self._on_shortcut_edit)
        self.delete_action = self._menu_action(
            self.more_menu, tr("btn_delete"), "trash-2",
            self.delete_selected_files, icon_color="danger")
        self.edit_action.setEnabled(False)
        self.delete_action.setEnabled(False)
        self.more_menu.addSeparator()
        self._menu_action(self.more_menu, tr("btn_trash_bin"), "archive",
                          self.open_trash_dialog)
        self._menu_action(self.more_menu, tr("btn_history"), "history",
                          self.show_history)
        self._menu_action(self.more_menu, tr("btn_stats"), "chart-column",
                          self.show_stats)
        self.more_menu.addSeparator()
        self._menu_action(
            self.more_menu, tr("btn_feedback"), "message-square",
            lambda: dialogs.FeedbackDialog(self, self.settings).exec())
        self._menu_action(self.more_menu, tr("btn_tour"), "compass",
                          self.open_welcome_tour)
        self._menu_action(self.more_menu, tr("btn_help"), "circle-help",
                          self.open_help_dialog)
        self._menu_action(
            self.more_menu, tr("btn_about"), "info",
            lambda: dialogs.text_dialog(
                self, tr("btn_about"),
                tr("about_text").format(__version__)))
        self._menu_action(self.more_menu, tr("btn_settings"), "settings",
                          self.open_settings)
        self.more_button = QToolButton()
        self.more_button.setObjectName("IconGhost")
        self.more_button.setIcon(
            icons.icon("ellipsis-vertical", theme.PALETTE["muted"], 16))
        self.more_button.setIconSize(QSize(16, 16))
        self.more_button.setToolTip(tr("more_actions"))
        self.more_button.setAccessibleName(tr("more_actions"))
        self.more_button.setFixedSize(30, 30)
        self.more_button.setPopupMode(QToolButton.InstantPopup)
        self.more_button.setMenu(self.more_menu)
        toolbar.addWidget(self.more_button)

        # --- center: catalog table -----------------------------------
        columns = [tr("col_name"), tr("col_subject"), tr("col_chapter_lesson"),
                   tr("col_kind"), tr("col_size"), tr("col_date"),
                   tr("col_year")]
        self.table = QTableWidget(0, len(columns))
        self.table.setHorizontalHeaderLabels(columns)
        hdr_text_align = Qt.AlignLeading | Qt.AlignVCenter
        for col in range(len(columns)):
            hdr_item = self.table.horizontalHeaderItem(col)
            if hdr_item is not None:
                hdr_item.setTextAlignment(
                    Qt.AlignCenter if col == 3 else hdr_text_align
                )
        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        # multi-select (Ctrl/Shift) feeds the bulk actions below
        self.table.setSelectionMode(QTableWidget.ExtendedSelection)
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        self.table.setShowGrid(False)
        self.table.setMouseTracking(True)
        # The viewport is where the mouse actually moves (the table widget
        # itself only wraps it); row hover needs its motion + leave events.
        self.table.viewport().setMouseTracking(True)
        # One shared hover state for every column delegate: the wash paints
        # the whole row. The fade timer only runs for the ~110 ms after the
        # cursor enters a row and repaints that row's rect, nothing else.
        self._row_hover = RowHover()
        self._hover_pos = QPoint(-1, -1)
        self._hover_timer = QTimer(self)
        self._hover_timer.setInterval(16)
        self._hover_timer.timeout.connect(self._tick_hover_fade)
        # Scroll-driven refresh only updates the hover STATE: the scroll
        # itself repaints the viewport on this same tick, so queueing
        # extra row updates here would repaint the same rects twice.
        self.table.verticalScrollBar().valueChanged.connect(
            lambda *_: self._refresh_hover_row(animate=False, repaint=False))
        self.table.setIconSize(QSize(16, 16))
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(
            theme.scaled_int(theme.METRICS["row_height"]))
        self.table.setItemDelegateForColumn(
            0, FileNameDelegate(self.table, hover=self._row_hover))
        self.table.setItemDelegateForColumn(
            3, KindBadgeDelegate(self.table, hover=self._row_hover))
        for col in (1, 2, 4, 5, 6):
            self.table.setItemDelegateForColumn(
                col, HoverRowDelegate(self.table, hover=self._row_hover))
        # Stretch the NAME column. setStretchLastSection stretched
        # «سال» (the last logical column in RTL), which squeezed «درس» into
        # «مطالعات ...» while the name stayed fixed at 420 px.
        header = self.table.horizontalHeader()
        header.setStretchLastSection(False)
        header.setMinimumSectionSize(80)
        header.setSectionResizeMode(0, QHeaderView.Stretch)
        # Year needs room for the Latin «1405-1406» in English mode;
        # every width is re-scaled in apply_font_metrics for large fonts.
        self._table_col_widths = {1: 132, 2: 150, 3: 96,
                                  4: 80, 5: 112, 6: 120}
        for col, width in self._table_col_widths.items():
            header.setSectionResizeMode(col, QHeaderView.Interactive)
            self.table.setColumnWidth(col, theme.scaled_int(width))
        self._sort_orders: dict[int, Qt.SortOrder] = {}
        header.setSortIndicator(5, Qt.DescendingOrder)
        header.setSortIndicatorShown(True)
        header.sectionClicked.connect(self._on_header_clicked)
        self.table.doubleClicked.connect(self.open_selected_file)
        # E3: right-click a row → «حذف از کتابخانه…» (confirmed, and the
        # file is MOVED to files/.trash — never erased)
        self.table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._show_row_menu)
        # Drag & Drop support on window and table
        self.setAcceptDrops(True)
        self.table.setAcceptDrops(True)
        self.table.viewport().setAcceptDrops(True)
        self.table.installEventFilter(self)
        self._scroller = enable_smooth_scroll(self.table)

        # Table shortcuts
        self.delete_shortcut = QShortcut(QKeySequence.Delete, self.table)
        self.delete_shortcut.setContext(Qt.WidgetShortcut)
        self.delete_shortcut.activated.connect(self.delete_selected_files)

        self.enter_shortcut = QShortcut(QKeySequence(Qt.Key_Return), self.table)
        self.enter_shortcut.setContext(Qt.WidgetShortcut)
        self.enter_shortcut.activated.connect(self.open_selected_file)

        self.enter_shortcut2 = QShortcut(QKeySequence(Qt.Key_Enter), self.table)
        self.enter_shortcut2.setContext(Qt.WidgetShortcut)
        self.enter_shortcut2.activated.connect(self.open_selected_file)

        self.table.itemSelectionChanged.connect(self._update_action_states)

        # E2: empty states — a fresh library and an empty search each get
        # one sentence instead of a silent blank table. The label lives on
        # the table's viewport so refresh() can show/hide it in place.
        self.empty_label = QLabel(self.table.viewport())
        self.empty_label.setObjectName("EmptyHint")
        self.empty_label.setAlignment(Qt.AlignCenter)
        self.empty_label.setWordWrap(True)
        self.empty_label.setFixedWidth(380)     # stable centered wrap
        self.empty_label.hide()
        # The empty state offers the action instead of only describing
        # it — one primary click starts the import dialog.
        self.empty_button = QPushButton(tr("btn_import"),
                                        self.table.viewport())
        self.empty_button.setObjectName("EmptyCta")
        self.empty_button.setFixedSize(170, 38)
        self.empty_button.clicked.connect(self.open_import_dialog)
        self.empty_button.hide()
        self.empty_guide_button = QPushButton(tr("empty_btn_help"),
                                              self.table.viewport())
        self.empty_guide_button.setObjectName("Secondary")
        self.empty_guide_button.setIcon(
            icons.icon("circle-help", theme.PALETTE["text"], 16))
        self.empty_guide_button.setFixedSize(170, 36)
        self.empty_guide_button.clicked.connect(self.open_help_dialog)
        self.empty_guide_button.hide()
        self.empty_clear_button = QPushButton(tr("empty_search_clear"),
                                              self.table.viewport())
        self.empty_clear_button.setObjectName("Secondary")
        self.empty_clear_button.setFixedSize(170, 36)
        self.empty_clear_button.clicked.connect(self._clear_all_filters)
        self.empty_clear_button.hide()
        # The viewport's final geometry arrives after the first layout, so
        # centering at refresh() time is stale — re-center on every
        # viewport resize (first show, scrollbars, window resizes).
        self.table.viewport().installEventFilter(self)

        # --- assembly: Windows 11 Fluent Layout ----------------------
        # Top-level container: Horizontal layout with NavRail on side and Canvas on main
        central = QWidget()
        root_layout = QHBoxLayout(central)
        root_layout.setContentsMargins(0, 0, 0, 0)
        root_layout.setSpacing(0)

        # 1. Navigation Rail (سایدبار ناوبری روان)
        self.nav_rail = QWidget()
        self.nav_rail.setObjectName("NavRail")
        # Grows with the font setting: nav labels need the room or they clip.
        self.nav_rail.setFixedWidth(theme.scaled_int(210))
        nav_vbox = QVBoxLayout(self.nav_rail)
        nav_vbox.setContentsMargins(8, 12, 8, 12)
        nav_vbox.setSpacing(4)

        # Brand header in rail. The mark's own SVG is already a navy
        # rounded square, so it sits naked — a tile around it double-framed
        # the logo into a muddy blob.
        brand_row = QHBoxLayout()
        brand_row.setContentsMargins(6, 4, 6, 12)
        brand_row.setSpacing(8)
        brand = QSvgWidget(str(asset_path("icon/darspack.svg")))
        brand.setFixedSize(34, 34)
        brand_row.addWidget(brand)
        titles = QVBoxLayout()
        titles.setSpacing(0)
        title = QLabel(tr("app_title"))
        title.setObjectName("BrandTitle")
        subtitle = QLabel(tr("app_subtitle"))
        subtitle.setObjectName("BrandSub")
        titles.addWidget(title)
        titles.addWidget(subtitle)
        brand_row.addLayout(titles)
        brand_row.addStretch(1)
        nav_vbox.addLayout(brand_row)

        self._nav_items = {}

        def _add_nav_item(key: str, label: str, icon_name: str, slot, count_badge=None) -> QToolButton:
            btn = QToolButton()
            btn.setObjectName("NavItem")
            btn.setText(label)
            btn.setAccessibleName(label)
            # Real checked state (queryable by assistive tech and tests);
            # the "active" property still drives the QSS highlight.
            btn.setCheckable(True)
            btn.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
            btn._icon_name = icon_name
            btn.setIcon(icons.icon(icon_name, theme.PALETTE["muted"], 16))
            btn.setIconSize(QSize(16, 16))
            btn.setCursor(Qt.PointingHandCursor)
            btn.setFixedHeight(36)
            btn.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
            btn.clicked.connect(slot)
            if key not in ("all", "unclass"):
                # Action entries (trash/stats/…) are not filters: the
                # press toggles the check, so clear it again right after
                # the slot runs — connected second, it runs second.
                btn.clicked.connect(lambda b=btn: b.setChecked(False))

            btn._base_label = label
            btn._badge_count = 0
            btn._badge = None
            overlay = QHBoxLayout(btn)
            overlay.setContentsMargins(6, 0, 6, 0)
            overlay.setSpacing(0)

            indicator = QFrame()
            indicator.setObjectName("NavIndicator")
            indicator.setFixedHeight(16)
            indicator.setMinimumWidth(0)
            indicator.setMaximumWidth(3)
            indicator.setAttribute(Qt.WA_TransparentForMouseEvents)
            indicator.hide()
            btn._indicator = indicator
            overlay.addWidget(indicator, 0, Qt.AlignVCenter)
            overlay.addStretch(1)

            if count_badge:
                btn.setProperty("hasBadge", True)
                badge = QLabel("")
                badge.setObjectName("NavBadge")
                badge.setAlignment(Qt.AlignCenter)
                badge.setFixedHeight(18)
                badge.setMinimumWidth(20)
                badge.setAttribute(Qt.WA_TransparentForMouseEvents)
                badge.hide()
                overlay.addWidget(badge, 0, Qt.AlignVCenter)
                btn._badge = badge

            nav_vbox.addWidget(btn)
            self._nav_items[key] = btn
            return btn

        # Section 1: Library (کتابخانه)
        sec_lib = QLabel(tr("nav_sec_library"))
        sec_lib.setObjectName("NavSectionHeader")
        nav_vbox.addWidget(sec_lib)

        self.nav_all = _add_nav_item("all", tr("nav_all_files"), "folder-open",
                                     lambda: self._select_nav_filter(None, None))
        self.nav_all.setProperty("active", True)
        self.nav_all._indicator.show()
        self.nav_all.setIcon(icons.icon("folder-open", theme.PALETTE["accent"], 16))

        self.nav_unclassified = _add_nav_item(
            "unclass", tr("nav_unclassified"), "triangle-alert",
            lambda: self._select_nav_filter(-1, None), count_badge=True)

        self.nav_trash = _add_nav_item(
            "trash", tr("nav_trash"), "archive", self.open_trash_dialog)

        # Subject shelf: the busiest subjects with live counts, clickable
        # as filters. It fills the rail's middle with the library's own
        # structure instead of empty space.
        sec_subj = QLabel(tr("nav_subjects"))
        sec_subj.setObjectName("NavSectionHeader")
        nav_vbox.addWidget(sec_subj)
        self.nav_subjects_box = QWidget()
        self.nav_subjects_layout = QVBoxLayout(self.nav_subjects_box)
        self.nav_subjects_layout.setContentsMargins(0, 0, 0, 0)
        self.nav_subjects_layout.setSpacing(2)
        nav_vbox.addWidget(self.nav_subjects_box)
        self._nav_subject_buttons: dict[int, QToolButton] = {}

        # Library summary card under the shelf: total size at a glance,
        # updated by refresh() with the same COUNT query it already runs.
        summary_card = QFrame()
        summary_card.setObjectName("BannerCard")
        summary_layout = QVBoxLayout(summary_card)
        summary_layout.setContentsMargins(12, 9, 12, 9)
        summary_layout.setSpacing(2)
        summary_caption = QLabel(tr("stats_total"))
        summary_caption.setObjectName("DialogHint")
        self.nav_summary_value = QLabel("—")
        self.nav_summary_value.setObjectName("DialogTitle")
        summary_layout.addWidget(summary_caption)
        summary_layout.addWidget(self.nav_summary_value)
        nav_vbox.addSpacing(10)
        nav_vbox.addWidget(summary_card)

        nav_vbox.addStretch(1)

        div2 = QFrame()
        div2.setObjectName("NavDivider")
        div2.setFrameShape(QFrame.HLine)
        nav_vbox.addWidget(div2)

        # Bottom section: Stats & Settings
        _add_nav_item("stats", tr("nav_stats"), "chart-column", self.show_stats)
        _add_nav_item("history", tr("nav_history"), "history", self.show_history)
        _add_nav_item("help", tr("btn_help"), "circle-help", self.open_help_dialog)
        _add_nav_item("settings", tr("nav_settings"), "settings", self.open_settings)

        root_layout.addWidget(self.nav_rail)

        # 2. Main Content Canvas
        canvas = QWidget()
        canvas_layout = QVBoxLayout(canvas)
        canvas_layout.setContentsMargins(0, 0, 0, 0)
        canvas_layout.setSpacing(0)

        # Fluent CommandBar (Top Header with Search + Primary CTA + View Switcher)
        command_bar = QWidget()
        command_bar.setObjectName("CommandBar")
        cmd_layout = QHBoxLayout(command_bar)
        cmd_layout.setContentsMargins(12, 10, 12, 10)
        cmd_layout.setSpacing(12)

        # Search Bar
        cmd_layout.addWidget(self.search_shell)
        cmd_layout.addStretch(1)

        # View Switcher (Table View vs Card Grid View)
        view_group = QFrame()
        view_group.setObjectName("SegmentGroup")
        vg_layout = QHBoxLayout(view_group)
        vg_layout.setContentsMargins(2, 2, 2, 2)
        vg_layout.setSpacing(2)

        self.btn_view_table = QToolButton()
        self.btn_view_table.setObjectName("SegmentBtn")
        self.btn_view_table.setIcon(
            icons.icon("list", theme.PALETTE["selection_text"], 16))
        self.btn_view_table.setIconSize(QSize(16, 16))
        self.btn_view_table.setFixedSize(32, 32)
        self.btn_view_table.setToolTip(tr("view_table"))
        self.btn_view_table.setAccessibleName(tr("view_table"))
        self.btn_view_table.setCheckable(True)
        self.btn_view_table.setChecked(True)
        self.btn_view_table.setProperty("active", True)
        self.btn_view_table.clicked.connect(lambda: self._set_view_mode("table"))
        vg_layout.addWidget(self.btn_view_table)

        self.btn_view_cards = QToolButton()
        self.btn_view_cards.setObjectName("SegmentBtn")
        self.btn_view_cards.setIcon(icons.icon("grid", theme.PALETTE["muted"], 16))
        self.btn_view_cards.setIconSize(QSize(16, 16))
        self.btn_view_cards.setFixedSize(32, 32)
        self.btn_view_cards.setToolTip(tr("view_cards"))
        self.btn_view_cards.setAccessibleName(tr("view_cards"))
        self.btn_view_cards.setCheckable(True)
        self.btn_view_cards.setChecked(False)
        self.btn_view_cards.setProperty("active", False)
        self.btn_view_cards.clicked.connect(lambda: self._set_view_mode("cards"))
        vg_layout.addWidget(self.btn_view_cards)

        cmd_layout.addWidget(view_group)

        # Primary Import Action
        cmd_layout.addWidget(self.import_button)

        canvas_layout.addWidget(command_bar)

        # Sub-header / FilterBar (Quick Subject, Kind & Year dropdowns + More menu)
        canvas_layout.addWidget(filter_bar)

        # Fluent InfoBar (Status notification banner for active Wi-Fi sharing or notices)
        self.info_bar = QFrame()
        self.info_bar.setObjectName("InfoBar")
        info_layout = QHBoxLayout(self.info_bar)
        info_layout.setContentsMargins(14, 6, 14, 6)
        info_layout.setSpacing(10)
        self.info_bar_icon = QLabel()
        self.info_bar_icon.setFixedSize(18, 18)
        info_layout.addWidget(self.info_bar_icon)
        self.info_bar_label = QLabel()
        self.info_bar_label.setObjectName("InfoBarText")
        info_layout.addWidget(self.info_bar_label, 1)
        self.info_bar_action = QPushButton(tr("infobar_share_view"))
        self.info_bar_action.setObjectName("InfoBarAction")
        self.info_bar_action.setCursor(Qt.PointingHandCursor)
        # "View" reopens the (modeless) share dialog — it must never stop
        # the session it is only asking to show. There is deliberately no
        # close (X) button: while sharing, this bar is the persistent
        # "you are on the LAN" reminder, not a dismissible toast. It goes
        # away by itself when sharing stops.
        self.info_bar_action.clicked.connect(self._show_share_dialog)
        info_layout.addWidget(self.info_bar_action)
        self.info_bar.hide()

        # Content area with Stacked Views: Table and Card Grid
        self.content_stack = QWidget()
        content_vbox = QVBoxLayout(self.content_stack)
        content_vbox.setContentsMargins(12, 8, 12, 12)
        content_vbox.setSpacing(10)
        content_vbox.addWidget(self.info_bar)

        # Table View
        content_vbox.addWidget(self.table, 1)

        # Card Grid View
        self.card_scroll = QScrollArea()
        self.card_scroll.setObjectName("CardGridScroll")
        self.card_scroll.setWidgetResizable(True)
        self.card_container = QWidget()
        self.card_container.setObjectName("CardGridContainer")
        self.card_grid = QGridLayout(self.card_container)
        self.card_grid.setContentsMargins(4, 4, 4, 4)
        self.card_grid.setSpacing(12)
        self.card_scroll.setWidget(self.card_container)
        self.card_scroll.hide()
        enable_smooth_scroll(self.card_scroll)
        content_vbox.addWidget(self.card_scroll, 1)

        canvas_layout.addWidget(self.content_stack, 1)

        self._status_bar = QStatusBar()
        self._status_bar.setSizeGripEnabled(False)
        self._status_bar.setContentsMargins(10, 2, 10, 3)
        self.count_label = QLabel("")
        self.count_label.setObjectName("Muted")
        self.count_label.setContentsMargins(10, 0, 10, 0)
        self._status_bar.addWidget(self.count_label)
        self.unclassified_button = QPushButton("")
        self.unclassified_button.setObjectName("WarnPill")
        self.unclassified_button.setIcon(
            icons.icon("triangle-alert", theme.PALETTE["accent"], 13))
        self.unclassified_button.setIconSize(QSize(13, 13))
        self.unclassified_button.setCursor(Qt.PointingHandCursor)
        self.unclassified_button.clicked.connect(self._show_unclassified)
        self._status_bar.addPermanentWidget(self.unclassified_button)
        canvas_layout.addWidget(self._status_bar)

        root_layout.addWidget(canvas, 1)
        self.setCentralWidget(central)

        QShortcut(QKeySequence(QKeySequence.StandardKey.Find),
                  self).activated.connect(self.search_box.setFocus)
        QShortcut(QKeySequence(QKeySequence.StandardKey.Open),
                  self).activated.connect(self.open_import_dialog)
        QShortcut(QKeySequence("Ctrl+E"), self).activated.connect(self._on_shortcut_edit)
        QShortcut(QKeySequence(Qt.Key_Escape), self).activated.connect(self._on_shortcut_esc)
        QShortcut(QKeySequence("F5"), self).activated.connect(self.refresh)
        QShortcut(QKeySequence(Qt.Key_F1), self).activated.connect(self.open_help_dialog)

        self.apply_font_metrics()
        self.reload_filters()
        self.refresh()
        # Outside-click selection clearing (issue #5): the application
        # filter in eventFilter. Installed once here; Qt removes it
        # when this window is destroyed.
        app = QApplication.instance()
        if app is not None:
            app.installEventFilter(self)

    def apply_font_metrics(self) -> None:
        """Size every font-dependent fixed dimension from the app font.

        Fixed pixel heights and widths are computed at construction, so
        a live font-size change (Settings) must recompute them or the
        grown text clips: the nav rail and its rows, the command bar
        controls, and the main table rows. Dialogs are built per-open
        and size themselves from the font they are created with.
        """
        # Nav rail: labels need the room or they clip.
        self.nav_rail.setFixedWidth(theme.scaled_int(224))
        # Nav rows follow the text height (36 px at the 10 pt default);
        # capping growth at the metrics keeps the rail inside short windows.
        nav_h = max(36, self.fontMetrics().height() + 14)
        badge_h = theme.scaled_int(18)
        for btn in self._nav_items.values():
            btn.setFixedHeight(nav_h)
            if btn._badge is not None:
                btn._badge.setFixedHeight(badge_h)
        for btn in getattr(self, "_nav_subject_buttons", {}).values():
            btn.setFixedHeight(nav_h)
            badge = getattr(btn, "_badge", None)
            if badge is not None:
                badge.setFixedHeight(badge_h)
        # Command bar controls.
        self.search_shell.setFixedHeight(theme.scaled_int(40))
        for combo in (self.subject_combo, self.kind_combo, self.year_combo):
            combo.setFixedHeight(theme.scaled_int(30))
            # Width too, or the wider labels clip at large font sizes.
            combo.setFixedWidth(theme.scaled_int(combo._base_width))
        self.import_button.setFixedHeight(theme.scaled_int(40))
        self.import_button.setMinimumWidth(theme.scaled_int(132))
        for btn in (self.packages_button, self.duplicates_button,
                    self.share_button):
            btn.setFixedHeight(theme.scaled_int(30))
        # Main table rows and columns: grown text needs taller rows and
        # wider cells, or a year / size / kind label gets elided.
        row_h = theme.scaled_int(theme.METRICS["row_height"])
        header = self.table.verticalHeader()
        header.setDefaultSectionSize(row_h)
        for row in range(self.table.rowCount()):
            header.resizeSection(row, row_h)
        for col, base_w in getattr(self, "_table_col_widths", {}).items():
            self.table.setColumnWidth(col, theme.scaled_int(base_w))

    def statusBar(self) -> QStatusBar:
        """Keep the status bar scoped to the canvas so the NavRail runs full height."""
        return self._status_bar

    def dragEnterEvent(self, event) -> None:
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            event.ignore()

    def dropEvent(self, event) -> None:
        urls = event.mimeData().urls()
        paths = [Path(u.toLocalFile()) for u in urls if u.isLocalFile()]
        if paths:
            event.acceptProposedAction()
            self.run_import_worker(paths)
        else:
            event.ignore()

    def _on_shortcut_edit(self) -> None:
        rows = self._selected_rows()
        if len(rows) == 1:
            self.edit_metadata()
        elif len(rows) > 1:
            self.bulk_edit_selected()

    def _on_shortcut_esc(self) -> None:
        if self.search_box.text():
            self.search_box.clear()
        elif self.table.selectedItems():
            self.table.clearSelection()

    def _tool_button(self, text: str, icon_name: str) -> QToolButton:
        button = QToolButton()
        button.setText(text)
        button.setAccessibleName(text)
        button.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        button._icon_name = icon_name     # re-tinted on a theme switch
        button.setIcon(icons.icon(icon_name, theme.PALETTE["text"], 15))
        button.setIconSize(QSize(15, 15))
        button.setCursor(Qt.PointingHandCursor)
        button.setFixedHeight(30)
        return button

    def _menu_action(self, menu: QMenu, text: str, icon_name: str,
                     slot, icon_color: str | None = None) -> QAction:
        # icon_color is a palette key ("danger") or a literal hex; kept on
        # the action so a theme switch can re-tint the persistent menus.
        color = self._icon_color(icon_color)
        action = menu.addAction(
            icons.icon(icon_name, color, 16), text)
        action._icon_name = icon_name
        action._icon_color_spec = icon_color
        action.triggered.connect(slot)
        return action

    @staticmethod
    def _icon_color(spec: str | None) -> str:
        """Resolve an icon colour spec: a palette key or a literal hex."""
        if spec is None:
            return theme.PALETTE["text"]
        return theme.PALETTE.get(spec, spec)

    def _reload_nav_subjects(self) -> None:
        """Rebuild (or just re-count) the rail's subject shelf.

        The shelf lists the busiest subjects (at most seven, so the rail
        keeps its shape on short windows) with a live file count each;
        clicking one applies it as the subject filter. When the subject
        set is unchanged only the badges are refreshed, so this is cheap
        enough to call from refresh().
        """
        layout = getattr(self, "nav_subjects_layout", None)
        if layout is None:
            return
        rows = self.lib.conn.execute(
            """SELECT s.id, s.name, COUNT(f.id) AS c
                 FROM subjects s JOIN files f ON f.subject_id = s.id
                GROUP BY s.id, s.name
                ORDER BY c DESC, s.name
                LIMIT 7""").fetchall()
        if [r["id"] for r in rows] == list(self._nav_subject_buttons):
            for r in rows:
                badge = getattr(self._nav_subject_buttons[r["id"]], "_badge", None)
                if badge is not None:
                    badge.setText(i18n.num(r["c"]))
            return
        while layout.count():
            item = layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
        self._nav_subject_buttons = {}
        for r in rows:
            btn = QToolButton()
            btn.setObjectName("NavItem")
            btn.setText(r["name"])
            btn.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
            btn._icon_name = "book-open"
            btn.setIcon(icons.icon("book-open", theme.PALETTE["muted"], 16))
            btn.setIconSize(QSize(16, 16))
            btn.setCursor(Qt.PointingHandCursor)
            btn.setFixedHeight(34)
            btn.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
            btn.setToolTip(r["name"])
            sid = r["id"]
            btn.clicked.connect(lambda _checked=False, s=sid: self._select_nav_subject(s))
            overlay = QHBoxLayout(btn)
            overlay.setContentsMargins(6, 0, 6, 0)
            overlay.setSpacing(0)
            indicator = QFrame()
            indicator.setObjectName("NavIndicator")
            indicator.setFixedHeight(16)
            indicator.setMinimumWidth(0)
            indicator.setMaximumWidth(3)
            indicator.setAttribute(Qt.WA_TransparentForMouseEvents)
            indicator.hide()
            btn._indicator = indicator
            overlay.addWidget(indicator, 0, Qt.AlignVCenter)
            overlay.addStretch(1)
            btn.setCheckable(True)
            btn.setAccessibleName(r["name"])
            btn.setProperty("hasBadge", True)
            badge = QLabel(i18n.num(r["c"]))
            badge.setObjectName("NavBadge")
            badge.setAlignment(Qt.AlignCenter)
            badge.setFixedHeight(18)
            badge.setMinimumWidth(20)
            badge.setAttribute(Qt.WA_TransparentForMouseEvents)
            overlay.addWidget(badge, 0, Qt.AlignVCenter)
            btn._badge = badge
            layout.addWidget(btn)
            self._nav_subject_buttons[sid] = btn

    def _select_nav_subject(self, subject_id: int) -> None:
        """Apply one shelf subject as the filter (kind/year reset)."""
        self.subject_combo.blockSignals(True)
        self.kind_combo.blockSignals(True)
        self.year_combo.blockSignals(True)
        idx = self.subject_combo.findData(subject_id)
        if idx >= 0:
            self.subject_combo.setCurrentIndex(idx)
        self.kind_combo.setCurrentIndex(0)
        self.year_combo.setCurrentIndex(0)
        self.subject_combo.blockSignals(False)
        self.kind_combo.blockSignals(False)
        self.year_combo.blockSignals(False)
        self._sync_nav_to_filters()
        self.refresh()

    def _sync_nav_to_filters(self) -> None:
        """Keep the NavRail highlight synchronized with combo-box filter state."""
        subj = self.subject_combo.currentData()
        has_extra = (
            (self.kind_combo.currentData() is not None)
            or (self.year_combo.currentData() is not None)
        )
        if subj == -1 and not has_extra:
            active_key = "unclass"
        elif subj is None and not has_extra:
            active_key = "all"
        else:
            active_key = ""
        def _apply(btn, is_act: bool) -> None:
            was_act = bool(btn.property("active"))
            btn.setProperty("active", is_act)
            if hasattr(btn, "setChecked"):
                btn.setChecked(is_act)
            ind = getattr(btn, "_indicator", None)
            if ind is not None:
                if not is_act:
                    ind.hide()
                elif not was_act:
                    # Slide the accent bar open instead of popping it in.
                    ind.setMaximumWidth(0)
                    ind.show()
                    motion.animate(ind, b"maximumWidth", 0, 3,
                                   motion.DURATION_FAST)
                else:
                    ind.show()
            if hasattr(btn, "_icon_name"):
                btn.setIcon(icons.icon(
                    btn._icon_name,
                    theme.PALETTE["accent"] if is_act else theme.PALETTE["muted"],
                    16,
                ))
            btn.style().unpolish(btn)
            btn.style().polish(btn)

        for key, btn in getattr(self, "_nav_items", {}).items():
            _apply(btn, key == active_key)
        for sid, btn in getattr(self, "_nav_subject_buttons", {}).items():
            _apply(btn, subj == sid)

    def _on_filter_combo_changed(self) -> None:
        self._sync_nav_to_filters()
        self.refresh()

    def _clear_all_filters(self) -> None:
        self.search_box.blockSignals(True)
        self.subject_combo.blockSignals(True)
        self.kind_combo.blockSignals(True)
        self.year_combo.blockSignals(True)
        self.search_box.clear()
        self.subject_combo.setCurrentIndex(0)
        self.kind_combo.setCurrentIndex(0)
        self.year_combo.setCurrentIndex(0)
        self.search_box.blockSignals(False)
        self.subject_combo.blockSignals(False)
        self.kind_combo.blockSignals(False)
        self.year_combo.blockSignals(False)
        self._update_clear_button("")
        self._sync_nav_to_filters()
        self.refresh()

    def _select_nav_filter(self, subject_id, kind) -> None:
        """Handle clicks on the Fluent Navigation Rail."""
        self.subject_combo.blockSignals(True)
        self.kind_combo.blockSignals(True)
        self.year_combo.blockSignals(True)
        if subject_id == -1:
            idx = self.subject_combo.findData(-1)
            if idx < 0:
                # the entry is only listed while uncategorised files exist;
                # an explicit request for it (nav rail) must still work
                self.subject_combo.insertItem(1, tr("unclassified"), -1)
                idx = 1
            self.subject_combo.setCurrentIndex(idx)
            self.kind_combo.setCurrentIndex(0)
            self.year_combo.setCurrentIndex(0)
        else:
            self.subject_combo.setCurrentIndex(0)
            self.kind_combo.setCurrentIndex(0)
            self.year_combo.setCurrentIndex(0)
        self.subject_combo.blockSignals(False)
        self.kind_combo.blockSignals(False)
        self.year_combo.blockSignals(False)
        self._sync_nav_to_filters()
        self.refresh()

    def _set_view_mode(self, mode: str) -> None:
        """Switch between detailed Windows table view and modern Fluent card grid."""
        is_cards = (mode == "cards")
        self.btn_view_table.setProperty("active", not is_cards)
        self.btn_view_cards.setProperty("active", is_cards)
        self.btn_view_table.setChecked(not is_cards)
        self.btn_view_cards.setChecked(is_cards)
        self.btn_view_table.setIcon(icons.icon(
            "list", theme.PALETTE["muted"] if is_cards else theme.PALETTE["selection_text"], 16))
        self.btn_view_cards.setIcon(icons.icon(
            "grid", theme.PALETTE["selection_text"] if is_cards else theme.PALETTE["muted"], 16))
        self.btn_view_table.style().unpolish(self.btn_view_table)
        self.btn_view_table.style().polish(self.btn_view_table)
        self.btn_view_cards.style().unpolish(self.btn_view_cards)
        self.btn_view_cards.style().polish(self.btn_view_cards)

        if is_cards:
            self._set_hover_row(-1)
            self.table.hide()
            self._card_limit = CARD_CAP
            self._populate_card_grid()
            self.card_scroll.show()
        else:
            self.card_scroll.hide()
            self.table.show()

    def _populate_card_grid(self) -> None:
        """Fill the Fluent card grid with visual tiles of the current result rows.

        At most CARD_CAP cards are built at once (a «show more» button
        raises the limit) so a huge library cannot freeze the window
        with thousands of widgets. Empty results get an empty-state
        label instead of a blank scroll area.
        """
        # Clear existing card widgets
        while self.card_grid.count():
            item = self.card_grid.takeAt(0)
            widget = item.widget()
            if widget:
                widget.hide()
                widget.deleteLater()
        self._card_widgets = []

        cols = 3  # 3 responsive columns
        total = len(self.last_rows)
        limit = getattr(self, "_card_limit", CARD_CAP) or CARD_CAP
        if total == 0:
            fresh = self.lib.conn.execute(
                "SELECT COUNT(*) c FROM files").fetchone()["c"] == 0
            empty = QLabel(tr("empty_library") if fresh else tr("empty_search"))
            empty.setObjectName("CardEmptyState")
            empty.setAlignment(Qt.AlignCenter)
            self.card_grid.addWidget(empty, 0, 0, 1, cols, Qt.AlignCenter)
            self._card_empty_label = empty
            import_btn = QPushButton(tr("btn_import"))
            import_btn.setObjectName("Secondary")
            import_btn.setAccessibleName(tr("btn_import"))
            import_btn.clicked.connect(self.open_import_dialog)
            self.card_grid.addWidget(
                import_btn, 1, 0, 1, cols, Qt.AlignCenter)
            clear_btn = QPushButton(tr("empty_clear_filters"))
            clear_btn.setObjectName("Secondary")
            clear_btn.setAccessibleName(tr("empty_clear_filters"))
            clear_btn.clicked.connect(self._clear_all_filters)
            self.card_grid.addWidget(
                clear_btn, 2, 0, 1, cols, Qt.AlignCenter)
        for idx, row in enumerate(self.last_rows[:limit]):
            card = QFrame()
            card.setObjectName("FileCard")
            card.setCursor(Qt.PointingHandCursor)
            card.setFocusPolicy(Qt.StrongFocus)
            card.setProperty("file_id", row["id"])
            card.setAccessibleName(row["original_name"])
            # The tooltip lives on the card itself: its children are
            # mouse-transparent, so hover events land on the card and a
            # label-only tooltip would never appear.
            card.setToolTip(row["original_name"])
            c_layout = QVBoxLayout(card)
            c_layout.setContentsMargins(12, 10, 12, 10)
            c_layout.setSpacing(6)

            # Top row: File Icon + File Name
            header_row = QHBoxLayout()
            header_row.setSpacing(8)
            f_icon = QLabel()
            f_icon.setFixedSize(24, 24)
            f_icon.setPixmap(self._file_icon_for(row["original_name"]).pixmap(24, 24))
            header_row.addWidget(f_icon)

            lbl_name = FileNameLabel(row["original_name"])
            lbl_name.setObjectName("CardTitle")
            lbl_name.setToolTip(row["original_name"])
            header_row.addWidget(lbl_name, 1)
            c_layout.addLayout(header_row)

            # Meta row: Subject badge + Kind badge
            chips_row = QHBoxLayout()
            chips_row.setSpacing(6)
            if row["subject_name"]:
                s_chip = QLabel(row["subject_name"])
                s_chip.setObjectName("CardSubjChip")
                chips_row.addWidget(s_chip)

            stored_kind = row["kind"] or "سایر"
            kind_text = kind_display(stored_kind)
            k_chip = QLabel(kind_text)
            k_chip.setObjectName("CardKindChip")
            k_chip.setStyleSheet(kind_badge_qss(stored_kind))
            chips_row.addWidget(k_chip)
            chips_row.addStretch(1)
            c_layout.addLayout(chips_row)

            # Footer row: Chapter/Lesson & Size
            foot_row = QHBoxLayout()
            ch_les = chapter_lesson_display(row["chapter"], row["lesson"])
            foot_lbl = QLabel(f"{ch_les}  ·  {human_size(row['size_bytes'])}")
            foot_lbl.setObjectName("CardMeta")
            foot_row.addWidget(foot_lbl)
            foot_row.addStretch(1)
            c_layout.addLayout(foot_row)

            # Double-click to open; Enter/Space open the focused card;
            # arrow keys move focus card-to-card; right-click offers
            # the same actions as the table row menu.
            card.mouseDoubleClickEvent = lambda e, r=row: self._open_card_file(r)
            card.keyPressEvent = lambda e, i=idx: self._card_key_pressed(i, e)
            # Focus/press on a card syncs the hidden table selection to
            # the same file (see eventFilter), so edit/delete act on it.
            card.installEventFilter(self)
            card.setContextMenuPolicy(Qt.CustomContextMenu)
            card.customContextMenuRequested.connect(
                lambda pos, r=row, c=card: self._show_card_menu(
                    r, c.mapToGlobal(pos)))
            # Hover (and double-click) belong to the card, not to whichever
            # label sits under the cursor: the labels cover most of the
            # card and swallowed its :hover, so it only reacted over its
            # padding. Mouse-transparent children let every pixel of the
            # card hit the card itself.
            for child in card.findChildren(QWidget):
                child.setAttribute(Qt.WA_TransparentForMouseEvents, True)

            # Why: a QGridLayout hands spare height to its rows, so with only
            # a few cards each card was stretched to the viewport height and
            # the chip labels grew into tall bars. Cards keep their natural
            # height; the leftover space goes to an empty row at the bottom.
            card.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Maximum)
            for i in range(chips_row.count()):
                w = chips_row.itemAt(i).widget()
                if w is not None:
                    w.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Fixed)

            r_idx = idx // cols
            c_idx = idx % cols
            self.card_grid.addWidget(card, r_idx, c_idx, Qt.AlignTop)
            self._card_widgets.append(card)

        shown = min(total, limit)
        last_row = (shown + cols - 1) // cols
        if total > shown:
            more = QPushButton(tr("cards_show_more").format(
                shown=i18n.num(shown), total=i18n.num(total)))
            more.setObjectName("Secondary")
            more.setAccessibleName(more.text())
            more.clicked.connect(self._show_more_cards)
            self.card_grid.addWidget(more, last_row, 0, 1, cols, Qt.AlignCenter)
            self._card_more_button = more
            last_row += 1

        # Equal-width columns even when the last row is short, and an empty
        # stretch row at the bottom that absorbs all extra vertical space.
        for c in range(cols):
            self.card_grid.setColumnStretch(c, 1)
        for r in range(last_row):
            self.card_grid.setRowStretch(r, 0)
        self.card_grid.setRowStretch(last_row, 1)

    def _show_more_cards(self) -> None:
        self._card_limit = (getattr(self, "_card_limit", CARD_CAP) or CARD_CAP) + CARD_CAP
        # Deferred: the clicked button is among the widgets the
        # repopulation removes, so let the click finish first.
        QTimer.singleShot(0, self, self._populate_card_grid)

    def _table_row_for_file_id(self, file_id) -> int:
        """The table row holding `file_id` (column 0 carries the id), or -1.

        The table may be sorted differently from the result order, so a
        file is always located by its id, never by a positional index.
        """
        for r in range(self.table.rowCount()):
            item = self.table.item(r, 0)
            if item is not None and item.data(Qt.UserRole) == file_id:
                return r
        return -1

    def _select_table_file(self, file_id) -> bool:
        """Select `file_id` in the (hidden) table and make it current."""
        r = self._table_row_for_file_id(file_id)
        if r < 0:
            return False
        self.table.clearSelection()
        self.table.setCurrentCell(r, 0)
        self.table.selectRow(r)
        return True

    def _card_key_pressed(self, index: int, event) -> None:
        """Keyboard on a focused card: Enter/Space open; arrows move;
        Delete removes the focused card's file."""
        key = event.key()
        widgets = getattr(self, "_card_widgets", [])
        card = widgets[index] if 0 <= index < len(widgets) else None
        file_id = card.property("file_id") if card is not None else None
        if key in (Qt.Key_Return, Qt.Key_Enter, Qt.Key_Space):
            row = next((r for r in self.last_rows
                        if r["id"] == file_id), None)
            if row is not None:
                self._open_card_file(row)
            event.accept()
            return
        if key == Qt.Key_Delete:
            if file_id is not None and self._select_table_file(file_id):
                self.delete_selected_files()
            event.accept()
            return
        cols = 3
        # Arrow keys follow the VISUAL direction: in RTL the Right arrow
        # moves focus right on screen, which is the previous card.
        right_delta = -1 if self.layoutDirection() == Qt.RightToLeft else 1
        delta = {Qt.Key_Right: right_delta, Qt.Key_Left: -right_delta,
                 Qt.Key_Down: cols, Qt.Key_Up: -cols}.get(key)
        if delta is None:
            event.ignore()
            return
        target = index + delta
        if 0 <= target < len(widgets):
            widgets[target].setFocus()
        event.accept()

    def _show_card_menu(self, row, global_pos) -> None:
        """Right-click a card: sync the table selection to that file
        (by id — the table order may differ), then offer the same menu
        as a table row."""
        self._select_table_file(row["id"])
        menu, actions = self.create_row_menu([row])
        chosen = menu.exec(global_pos)
        if chosen is not None:
            self._dispatch_row_menu_action(chosen, actions)

    def _open_stored_path(self, path, display_name: str,
                          stored_name: str | None = None) -> bool:
        """Open a stored file with the OS default handler.

        Executable suffixes need an explicit confirmation first
        (opening one runs code); BOTH the displayed name and the stored
        name are checked — a file shown as a document whose stored file
        is a program must still warn. A failed openUrl is reported in
        the status bar instead of failing silently.
        """
        displayed = display_name or str(path)
        stored = stored_name or str(path)
        if (needs_open_confirmation(displayed)
                or needs_open_confirmation(stored)
                or has_dangerous_suffix(displayed, stored)):
            answer = QMessageBox.question(
                self, APP_NAME,
                tr("open_exec_confirm").format(name=display_name),
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
            if answer != QMessageBox.Yes:
                return False
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(path))):
            self.statusBar().showMessage(tr("err_open_failed"), 3000)
            return False
        return True

    def _open_card_file(self, row) -> None:
        stored = row["stored_name"] if "stored_name" in row.keys() else ""
        if not stored:
            self.statusBar().showMessage(tr("err_file_gone"), 3000)
            return
        try:
            p = self.lib.stored_path(row)
        except ValueError:
            self.statusBar().showMessage(tr("err_file_unavailable"), 3000)
            return
        if not p.is_file():
            self.statusBar().showMessage(tr("err_file_gone"), 3000)
            self.refresh()
            return
        self._open_stored_path(p, row["original_name"], stored)

    def _update_clear_button(self, text: str) -> None:
        wanted = bool(text)
        if wanted == (not self.clear_search_button.isHidden()):
            return
        motion.fade_widget(self.clear_search_button, wanted)

    def _show_unclassified(self) -> None:
        self._select_nav_filter(-1, None)

    # ---- catalog view -------------------------------------------------

    def reload_filters(self) -> None:
        prev_subject = self.subject_combo.currentData()
        prev_kind = self.kind_combo.currentData()
        prev_year = self.year_combo.currentData()

        self.subject_combo.blockSignals(True)
        self.kind_combo.blockSignals(True)
        self.year_combo.blockSignals(True)
        self.subject_combo.clear()
        self.subject_combo.addItem(tr("all_subjects"), None)
        # listed only while uncategorised files exist -- or while it is the active
        # filter, so a selection is never silently dropped from under the user
        if prev_subject == -1 or self.lib.conn.execute(
                "SELECT 1 FROM files WHERE subject_id IS NULL LIMIT 1").fetchone():
            self.subject_combo.addItem(tr("unclassified"), -1)
        for row in self.lib.conn.execute(
                "SELECT DISTINCT s.id, s.name FROM subjects s JOIN files f ON f.subject_id = s.id ORDER BY s.name"):
            self.subject_combo.addItem(row["name"], row["id"])
        self.kind_combo.clear()
        self.kind_combo.addItem(tr("all_kinds"), None)
        for kind in KINDS:
            self.kind_combo.addItem(kind_display(kind), kind)
        self.year_combo.clear()
        self.year_combo.addItem(tr("all_years"), None)
        years = sorted({r["school_year"] for r in self.lib.conn.execute(
            "SELECT DISTINCT school_year FROM files WHERE school_year IS NOT NULL")},
            reverse=True)
        for y in years:
            self.year_combo.addItem(i18n.num(y), y)

        for combo, prev in (
            (self.subject_combo, prev_subject),
            (self.kind_combo, prev_kind),
            (self.year_combo, prev_year),
        ):
            idx = combo.findData(prev)
            combo.setCurrentIndex(idx if idx >= 0 else 0)

        self.subject_combo.blockSignals(False)
        self.kind_combo.blockSignals(False)
        self.year_combo.blockSignals(False)
        self._reload_nav_subjects()
        self._sync_nav_to_filters()

    def _file_icon_for(self, name: str):
        ext = Path(name).suffix.lower()
        if ext in (".zip", ".rar", ".7z", ".tar", ".gz"):
            return self._archive_icon
        if ext == ".darspack":
            return self._package_icon
        if ext == ".pdf":
            return self._pdf_icon
        if ext in (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".svg"):
            return self._image_icon
        return self._file_icon

    def _on_header_clicked(self, logical_index: int) -> None:
        """User clicked a column header: toggle sort direction and sort items logically."""
        current_order = self._sort_orders.get(logical_index, Qt.DescendingOrder)
        new_order = Qt.AscendingOrder if current_order == Qt.DescendingOrder else Qt.DescendingOrder
        self._sort_orders[logical_index] = new_order
        self.table.sortItems(logical_index, new_order)
        self.table.horizontalHeader().setSortIndicator(logical_index, new_order)
        self.table.horizontalHeader().setSortIndicatorShown(True)

    def _search_changed(self) -> None:
        self._sort_orders.clear()
        self.table.horizontalHeader().setSortIndicatorShown(False)
        self._search_timer.start()      # restart the countdown per keystroke

    def _display_strs_for(self, row) -> tuple:
        """Cached (Jalali date, human size) for one file id (perf F2.4)."""
        fid = row["id"]
        stamp = (row["imported_at"], row["size_bytes"])
        cached = self._display_strs.get(fid)
        if cached is None or self._display_stamps.get(fid) != stamp:
            cached = (localized_date(row["imported_at"]),
                      human_size(row["size_bytes"]))
            self._display_strs[fid] = cached
            self._display_stamps[fid] = stamp
        return cached

    # ---- catalog refresh (worker-backed, coalescing) -------------------
    # The search runs in a SearchWorker so typing/filtering never
    # blocks the window; calls made while a search is in flight are
    # coalesced into one follow-up with the latest snapshot. Headless
    # platforms (tests, screenshot harness) run the query inline so
    # widget tests observe settled rows without driving threads.

    def _filter_snapshot(self) -> dict:
        subject_data = self.subject_combo.currentData()
        return {
            "query": self.search_box.text(),
            "subject_data": subject_data,
            "subject_id": (subject_data
                           if isinstance(subject_data, int) and subject_data > 0
                           else None),
            "kind": self.kind_combo.currentData(),
            "school_year": self.year_combo.currentData(),
            "unclassified_only": subject_data == -1,
        }

    def filtered_file_ids(self) -> list:
        """Every file id matching the current filters (no display cap)."""
        snap = self._filter_snapshot()
        rows = catalog_search(
            self.lib.conn, snap["query"],
            subject_id=snap["subject_id"], kind=snap["kind"],
            school_year=snap["school_year"],
            unclassified_only=snap["unclassified_only"],
            limit=1_000_000)
        return [r["id"] for r in rows]

    def refresh(self) -> None:
        self._refresh_gen = getattr(self, "_refresh_gen", 0) + 1
        snap = self._filter_snapshot()
        thread = getattr(self, "_search_thread", None)
        if thread is not None and thread.isRunning():
            self._refresh_pending = snap      # coalesce into one rerun
            return
        app = QApplication.instance()
        if app is None or app.platformName() in ("offscreen", "minimal"):
            self._refresh_now(snap)
            return
        self._start_search(snap)

    def _start_search(self, snap) -> None:
        from .workers import SearchWorker
        self._search_snap = snap
        self._search_worker = SearchWorker(
            str(self.lib.root), self._refresh_gen,
            query=snap["query"], subject_id=snap["subject_id"],
            kind=snap["kind"], school_year=snap["school_year"],
            unclassified_only=snap["unclassified_only"], limit=TABLE_CAP)
        self._search_worker.done.connect(self._search_finished)
        failed = getattr(self._search_worker, "failed", None)
        if failed is not None:
            failed.connect(self._search_failed)
        self._search_thread = start_worker(self._search_worker, parent=self)

    def _search_failed(self, _message="") -> None:
        """A failed background search keeps the last good rows on
        screen and says so, instead of blanking the library into an
        empty state that looks like every file was deleted."""
        sender = self.sender()
        current = getattr(self, "_search_worker", None)
        if sender is not None and current is not None \
                and sender is not current:
            self.statusBar().showMessage(tr("search_failed"), 5000)
            return          # a newer search owns the window now
        self._search_worker = None
        thread = getattr(self, "_search_thread", None)
        self._search_thread = None
        if thread is not None:
            try:
                thread.quit()
            except Exception:
                pass
        self.statusBar().showMessage(tr("search_failed"), 5000)
        pending = getattr(self, "_refresh_pending", None)
        self._refresh_pending = None
        if pending is not None:
            self._start_search(pending)

    def _search_finished(self, rows, total, generation) -> None:
        self._search_worker = None
        self._search_thread = None
        pending = getattr(self, "_refresh_pending", None)
        self._refresh_pending = None
        if pending is not None:
            self._start_search(pending)
            return
        if generation != getattr(self, "_refresh_gen", 0):
            return                            # stale snapshot: drop it
        self._apply_search_rows(
            rows, total,
            getattr(self, "_search_snap", None) or self._filter_snapshot())

    def _refresh_now(self, snap) -> None:
        from ..core.search import search_total
        kwargs = dict(
            subject_id=snap["subject_id"], kind=snap["kind"],
            school_year=snap["school_year"],
            unclassified_only=snap["unclassified_only"])
        total = search_total(self.lib.conn, snap["query"], **kwargs)
        rows = catalog_search(
            self.lib.conn, snap["query"], limit=TABLE_CAP, **kwargs)
        self._apply_search_rows(rows, total, snap)

    def _apply_search_rows(self, rows, total_filtered, snap) -> None:
        subject_data = snap["subject_data"]
        year = snap["school_year"]
        # Bounded apply: never itemise more than the display cap, no
        # matter what the caller handed us.
        rows = list(rows)[:TABLE_CAP]
        self.last_rows = rows
        # Perf audit F2.2–F2.3: this fill runs on every debounced keystroke,
        # so mid-fill repaints are off and only column 0 carries the file id
        # (selected_file_id reads selectedItems()[0]; selection is row-wide).
        self.table.setUpdatesEnabled(False)
        # try/finally: one bad row must never leave the table frozen with
        # repaints disabled for the rest of the session.
        try:
            self.table.setRowCount(len(rows))
            for i, row in enumerate(rows):
                date_str, size_str = self._display_strs_for(row)
                name = row["original_name"] or "—"
                year_str = str(row["school_year"] or "—")
                values = [name,
                          row["subject_name"] or "—",
                          chapter_lesson_display(row["chapter"], row["lesson"]),
                          kind_display(row["kind"]) if row["kind"] else "—",
                          size_str or "—",
                          i18n.num(str(date_str or "—")),
                          i18n.num(year_str)]
                sort_keys = [
                    name.lower(),
                    row["subject_name"] or "",
                    (row["chapter"] or 0, row["lesson"] or 0),
                    row["kind"] or "",
                    row["size_bytes"] or 0,
                    row["imported_at"] or "",
                    row["school_year"] or "",
                ]
                for col, value in enumerate(values):
                    item = TableSortItem(value)
                    item.setData(TableSortItem.SORT_KEY_ROLE, sort_keys[col])
                    if col == 0:
                        item.setData(Qt.UserRole, row["id"])
                        item.setIcon(self._file_icon_for(name))
                        item.setToolTip(name)
                    elif col == 1:
                        item.setToolTip(row["subject_name"] or "—")
                    self.table.setItem(i, col, item)
            active_col = self.table.horizontalHeader().sortIndicatorSection()
            if self.table.horizontalHeader().isSortIndicatorShown() and active_col in self._sort_orders:
                self.table.sortItems(active_col, self._sort_orders[active_col])
        finally:
            self.table.setUpdatesEnabled(True)
        self._update_empty_state(len(rows))
        # Rows were rebuilt (filter/sort/import): the hovered index may now
        # name a different file — re-derive it from the cursor, settled.
        self._refresh_hover_row(animate=False)
        self._update_action_states()
        # One query for all three numbers (B10): the status bar wants the
        # total, the unclassified nudge, and the rail summary wants the
        # library size — COUNT/SUM over the same table once, not thrice.
        total_files, unclassified, total_bytes = self.lib.conn.execute(
            "SELECT COUNT(*) c, COALESCE(SUM(subject_id IS NULL), 0) u, "
            "COALESCE(SUM(size_bytes), 0) s "
            "FROM files").fetchone()
        if hasattr(self, "nav_summary_value"):
            # Caption already names the total; the size alone avoids a
            # number/size bidi pile-up in the small card.
            self.nav_summary_value.setText(human_size(total_bytes))
        is_filtered = bool(
            snap["query"].strip()
            or subject_data is not None
            or snap["kind"] is not None
            or year is not None
        )
        if total_filtered > len(rows):
            # The display cap was hit: say so instead of presenting
            # the capped list as the whole filtered set.
            self.count_label.setText(
                tr("status_files_capped").format(
                    shown=i18n.num(len(rows)),
                    total=i18n.num(total_filtered)))
        elif is_filtered and total_files > 0:
            self.count_label.setText(
                tr("status_files_filtered").format(
                    i18n.num(len(rows)), i18n.num(total_files)))
        else:
            self.count_label.setText(
                tr("status_files").format(i18n.num(len(rows))))
        self.unclassified_button.setText(
            tr("status_unclassified").format(i18n.num(unclassified)))
        self.unclassified_button.setVisible(bool(unclassified))

        # Update Navigation Rail unclassified count badge
        if hasattr(self, "nav_unclassified"):
            badge = getattr(self.nav_unclassified, "_badge", None)
            if isinstance(badge, QLabel):
                badge.setText(i18n.num(unclassified))
                badge.setVisible(unclassified > 0)
            else:
                base = getattr(self.nav_unclassified, "_base_label", tr("nav_unclassified"))
                self.nav_unclassified.setText(
                    f"{base} ({i18n.num(unclassified)})" if unclassified > 0 else base
                )
        # Coalesced shelf reload: several applies in a row schedule
        # ONE nav reload instead of rerunning it synchronously on
        # every refresh. The lambda looks the method up at fire time.
        nav_timer = getattr(self, "_nav_reload_timer", None)
        if nav_timer is None:
            nav_timer = QTimer(self)
            nav_timer.setSingleShot(True)

            def _fire_nav_reload() -> None:
                try:
                    self._reload_nav_subjects()
                except Exception:
                    pass        # window/library already gone at teardown

            nav_timer.timeout.connect(_fire_nav_reload)
            self._nav_reload_timer = nav_timer
        nav_timer.start(0)

        # If card view is currently active, re-populate cards. The
        # show-more limit survives refreshes: rebuilding the grid
        # must not silently un-expand what the user expanded.
        if hasattr(self, "card_scroll") and self.card_scroll.isVisible():
            self._populate_card_grid()

    def _update_action_states(self) -> None:
        """Edit/delete follow the table selection."""
        selected_rows = {i.row() for i in self.table.selectedItems()}
        has_selection = bool(selected_rows)
        self.edit_action.setText(
            tr("bulk_edit_menu") if len(selected_rows) > 1 else tr("btn_edit_meta")
        )
        self.edit_action.setEnabled(has_selection)
        self.delete_action.setEnabled(has_selection)

    def _update_empty_state(self, shown: int) -> None:
        """E2: hide the hint when rows exist; otherwise pick the right
        message — a fresh library vs a search that found nothing. A fresh
        library gets Import + Guide CTAs; a filtered empty state gets Clear."""
        if shown:
            self._set_empty_label_visible(False)
            self.empty_button.hide()
            self.empty_guide_button.hide()
            self.empty_clear_button.hide()
            return
        total = self.lib.conn.execute(
            "SELECT COUNT(*) c FROM files").fetchone()["c"]
        fresh = total == 0
        self.empty_label.setText(
            tr("empty_library") if fresh else tr("empty_search"))
        self.empty_button.setVisible(fresh)
        self.empty_guide_button.setVisible(fresh)
        self.empty_clear_button.setVisible(not fresh)
        self._center_empty_label()
        self._set_empty_label_visible(True)

    def _set_empty_label_visible(self, visible: bool) -> None:
        """Fade the empty-state hint instead of blinking it (motion.py
        skips the fade on headless platforms, so tests see it settled)."""
        if visible == (not self.empty_label.isHidden()):
            return
        motion.fade_widget(self.empty_label, visible)

    def _center_empty_label(self) -> None:
        vp = self.table.viewport()
        self.empty_label.adjustSize()
        show_button = not self.empty_button.isHidden()
        show_guide = not self.empty_guide_button.isHidden()
        show_clear = not self.empty_clear_button.isHidden()
        cta_btn = self.empty_button if show_button else (self.empty_clear_button if show_clear else None)
        gap = 12 if cta_btn is not None else 0
        guide_gap = 8 if (show_button and show_guide) else 0
        button_h = cta_btn.sizeHint().height() if cta_btn is not None else 0
        guide_h = self.empty_guide_button.sizeHint().height() if (show_button and show_guide) else 0
        block_h = self.empty_label.height() + gap + button_h + (guide_gap + guide_h if show_guide and show_button else 0)
        top = max(8, (vp.height() - block_h) // 2)
        center_x = (vp.width() - self.empty_label.width()) // 2
        self.empty_label.move(max(8, center_x), top)
        if cta_btn is not None:
            btn_top = top + self.empty_label.height() + gap
            btn_x = (vp.width() - cta_btn.width()) // 2
            cta_btn.move(max(8, btn_x), btn_top)
            if show_button and show_guide:
                guide_x = (vp.width() - self.empty_guide_button.width()) // 2
                self.empty_guide_button.move(
                    max(8, guide_x),
                    btn_top + button_h + guide_gap)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if not self.empty_label.isHidden():
            self._center_empty_label()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        # The native titlebar follows the saved theme at startup too,
        # not just after a Settings change.
        self._apply_dark_titlebar(theme.theme_is_dark(theme.active_theme()))
        if not getattr(self, "_welcome_checked", False):
            self._welcome_checked = True
            if (self.settings.get("show_welcome", True) and
                os.environ.get("QT_QPA_PLATFORM") != "offscreen"):
                # Pass the window as the timer's context object so the
                # timer is cancelled if the window is destroyed first.
                QTimer.singleShot(200, self, self.open_welcome_tour)

    def _apply_dark_titlebar(self, dark: bool = True) -> None:
        """Apply native Windows 11 Immersive Dark Mode and Mica backdrop.

        dark=False flips the titlebar to the light look (پوسته‌ی روشن);
        the theme switch calls this again so the change is live. The
        caption is painted in the theme's own colours, so the frame never
        disagrees with the window below it (see theme.apply_window_frame,
        which does the same for every dialog)."""
        from . import fluent_win32
        fluent_win32.apply_fluent_window_effects(
            self,
            dark=dark,
            background=theme.PALETTE["bg"],
            text=theme.PALETTE["text"],
            border=theme.PALETTE["border_soft"],
        )

    # ---- table row hover -------------------------------------------------
    # The delegates paint the wash; the window only tracks WHICH row is
    # hovered and repaints that row's rect on entry/leave (plus a few
    # frames of fade). Scrolling moves rows under a still cursor, so the
    # scrollbar re-derives the row from the last known position — without
    # a fade restart, which would flicker on every scroll tick.

    def _row_viewport_rect(self, row: int) -> QRect:
        first = self.table.item(row, 0)
        if first is None:
            return QRect()
        rect = self.table.visualItemRect(first)
        last = self.table.item(row, self.table.columnCount() - 1)
        if last is not None:
            rect = rect.united(self.table.visualItemRect(last))
        return rect

    def _update_row_rect(self, row: int) -> None:
        if 0 <= row < self.table.rowCount():
            rect = self._row_viewport_rect(row)
            if rect.isValid():
                self.table.viewport().update(rect)

    def _set_hover_row(self, row: int, *, animate: bool = True,
                       repaint: bool = True) -> None:
        hover = getattr(self, "_row_hover", None)
        if hover is None or hover.row == row:
            return
        old = hover.row
        hover.row = row
        if row >= 0 and animate:
            hover.alpha = 0.0
            self._hover_timer.start()
        else:
            hover.alpha = 1.0
            self._hover_timer.stop()
        if repaint:
            self._update_row_rect(old)
            self._update_row_rect(row)

    def _tick_hover_fade(self) -> None:
        hover = self._row_hover
        hover.alpha = min(1.0, hover.alpha + 16 / 110)
        if hover.alpha >= 1.0:
            self._hover_timer.stop()
        self._update_row_rect(hover.row)

    def _refresh_hover_row(self, *, animate: bool = True,
                           repaint: bool = True) -> None:
        if getattr(self, "_row_hover", None) is None:
            return
        row = -1
        pos = getattr(self, "_hover_pos", QPoint(-1, -1))
        if pos.y() >= 0:
            row = self.table.rowAt(pos.y())
        if not 0 <= row < self.table.rowCount():
            row = -1
        self._set_hover_row(row, animate=animate, repaint=repaint)

    def eventFilter(self, obj, event) -> bool:
        # A press/focus on a card selects the same file in the hidden
        # table (by id), so edit/delete/Ctrl+E act on the focused card.
        # Never consumed — the card still gets its own press/focus.
        if (isinstance(obj, QWidget) and obj.objectName() == "FileCard"
                and event.type() in (QEvent.FocusIn, QEvent.MouseButtonPress)):
            file_id = obj.property("file_id")
            if file_id is not None:
                self._select_table_file(file_id)
            return False
        if (event.type() == QEvent.MouseButtonPress
                and event.button() == Qt.LeftButton
                and isinstance(obj, QWidget)
                and obj.window() is self):
            # «کلیک بیرون از لیست، انتخاب را پاک می‌کند» — the press is
            # never consumed: it still reaches its widget as usual, so
            # buttons, combos and the table behave exactly as before.
            # The filter lives on the application (installed in __init__),
            # not on the windowHandle: installing this window as a filter
            # on its own QWindow segfaulted on Linux + Python 3.14 — the
            # QWindow can outlive the window in deferred teardown, and its
            # filter list then points at the destroyed MainWindow. The
            # app filter sees every press for the window tree (nav rail,
            # toolbar, canvas) before Qt routes it to the child widget,
            # and obj.window() is self only for this window's own widgets,
            # so dialogs and popups are untouched. The fast path is a
            # single event-type check, so the paint/timer/hover flood
            # costs almost nothing.
            self._clear_selection_on_outside_click(obj)
            return False
        table = getattr(self, "table", None)
        if (table is not None
                and obj is table.viewport()
                and event.type() == QEvent.Resize
                and not self.empty_label.isHidden()):
            self._center_empty_label()
        elif (obj is self.search_box
              and event.type() in (QEvent.FocusIn, QEvent.FocusOut)):
            focused = event.type() == QEvent.FocusIn
            self.search_shell.setProperty("focused", focused)
            self.search_shell.style().unpolish(self.search_shell)
            self.search_shell.style().polish(self.search_shell)
        elif (table is not None and (obj is table or obj is table.viewport())
              and event.type() in (QEvent.DragEnter, QEvent.Drop)):
            if event.type() == QEvent.DragEnter:
                if event.mimeData().hasUrls():
                    event.acceptProposedAction()
                    return True
            elif event.type() == QEvent.Drop:
                self.dropEvent(event)
                return True
        elif (table is not None and obj is table.viewport()
              and event.type() in (QEvent.MouseMove, QEvent.Leave)):
            if event.type() == QEvent.Leave:
                self._hover_pos = QPoint(-1, -1)
                self._set_hover_row(-1)
            else:
                self._hover_pos = event.pos()
                self._refresh_hover_row()
            return False
        elif (table is not None and obj is table.viewport()
              and event.type() == QEvent.ToolTip):
            index = table.indexAt(event.pos())
            if index.isValid() and self._cell_text_fits(index):
                QToolTip.hideText()
                return True
        return super().eventFilter(obj, event)

    def _clear_selection_on_outside_click(self, watched) -> None:
        """A left-press on the main window outside the file list drops its
        selection, so no old row keeps the inactive «half-blue» tint after
        focus moved away. The clear flows through itemSelectionChanged →
        _update_action_states, so edit/delete disable exactly as when
        nothing was selected. `watched` is the widget the press was
        delivered to — the MainWindow itself for a press on the window's
        own surface, which is always outside the table.

        Deliberately left alone:
        - clicks inside the table (viewport, header, scrollbars) — the
          table manages its own selection;
        - clicks in dialogs and popups — they are their own window()/QWindow,
          and a click blocked behind an open modal must not silently drop
          the rows the modal is working on (delete confirm, import…);
        - menu-opening buttons («بسته‌ها», «بیشتر») — their menus act on
          the selection (export scope, edit/delete), so the press must
          not discard it first.
        """
        table = getattr(self, "table", None)
        if table is None or not table.selectedItems():
            return
        if QApplication.activeModalWidget() is not None:
            return
        if watched is not None:
            if not isinstance(watched, QWidget):
                return
            if watched.window() is not self:
                return
            if table.isAncestorOf(watched):  # covers the table itself
                return
            card_scroll = getattr(self, "card_scroll", None)
            if card_scroll is not None and (
                    watched is card_scroll
                    or card_scroll.isAncestorOf(watched)):
                return          # a card press selects by id (eventFilter)
            if isinstance(watched, QAbstractButton) and watched.menu() is not None:
                return
        table.clearSelection()
        # Clear the current cell too: when the click lands on a widget
        # that does not take focus (the empty canvas), the table keeps
        # focus and the current cell would still paint its outline —
        # «clears completely», half-blue or otherwise.
        table.setCurrentCell(-1, -1)

    def _cell_text_fits(self, index) -> bool:
        """True when the cell shows its text in full; tooltips then add
        nothing. The name column reserves room for icon and ext pill."""
        text = str(index.data(Qt.DisplayRole) or "")
        reserved = 56 if index.column() == 0 else 20
        available = self.table.visualRect(index).width() - reserved
        return self.table.fontMetrics().horizontalAdvance(text) <= available

    def selected_file_id(self) -> int | None:
        """The current row's id (the id lives on column 0 only — perf F2.2)."""
        row = self.table.currentRow()
        item = self.table.item(row, 0) if row >= 0 else None
        file_id = item.data(Qt.UserRole) if item is not None else None
        if file_id is None:
            self.statusBar().showMessage(tr("err_no_selection"), 3000)
            return None
        return file_id

    def open_selected_file(self) -> None:
        """Double-click: open the file with the OS default app (PDF viewer…)."""
        file_id = self.selected_file_id()
        if file_id is None:
            return
        row = self.lib.conn.execute(
            "SELECT * FROM files WHERE id=?", (file_id,)).fetchone()
        if row is None:
            # M22: the row vanished between the table fill and the click
            # (second instance, or a phone delete while sharing) — say so
            # and refresh instead of crashing on a None row.
            self.statusBar().showMessage(tr("err_file_gone"), 3000)
            self.refresh()
            return
        try:
            path = self.lib.stored_path(row)
        except ValueError:
            self.statusBar().showMessage(tr("err_file_unavailable"), 3000)
            return
        if not row["stored_name"] or not path.is_file():
            self.statusBar().showMessage(tr("err_file_gone"), 3000)
            self.refresh()
            return
        self._open_stored_path(path, row["original_name"],
                               row["stored_name"])

    def reveal_selected_file(self) -> None:
        """Reveal the selected file in the system file manager."""
        file_id = self.selected_file_id()
        if file_id is None:
            return
        row = self.lib.conn.execute(
            "SELECT * FROM files WHERE id=?", (file_id,)).fetchone()
        if not row:
            return
        try:
            path = self.lib.stored_path(row)
        except ValueError:
            self.statusBar().showMessage(tr("err_file_unavailable"), 3000)
            return
        if not path.exists():
            return
        if sys.platform == "win32":
            try:
                import ctypes
                from ctypes import wintypes
                ole32 = ctypes.windll.ole32
                ole32.CoInitialize(None)
                shell32 = ctypes.windll.shell32
                shell32.ILCreateFromPathW.restype = ctypes.c_void_p
                shell32.ILCreateFromPathW.argtypes = [wintypes.LPCWSTR]
                shell32.ILFree.argtypes = [ctypes.c_void_p]
                shell32.SHOpenFolderAndSelectItems.argtypes = [
                    ctypes.c_void_p, wintypes.UINT, ctypes.c_void_p, wintypes.DWORD]
                abs_str = os.path.abspath(str(path))
                pidl = shell32.ILCreateFromPathW(abs_str)
                if pidl:
                    hr = shell32.SHOpenFolderAndSelectItems(pidl, 0, None, 0)
                    shell32.ILFree(pidl)
                    if hr == 0:
                        return
            except Exception:
                pass
            norm_path = os.path.normpath(str(path))
            try:
                subprocess.Popen(f'explorer.exe /select,"{norm_path}"')
            except (OSError, ValueError):
                # Policy limits / out of resources: open the folder at least.
                if not QDesktopServices.openUrl(
                        QUrl.fromLocalFile(str(path.parent))):
                    self.statusBar().showMessage(tr("err_open_failed"), 3000)
        else:
            if not QDesktopServices.openUrl(
                    QUrl.fromLocalFile(str(path.parent))):
                self.statusBar().showMessage(tr("err_open_failed"), 3000)

    def copy_selected_names(self) -> None:
        """Copy original filenames of selected files to clipboard."""
        rows = self._selected_rows()
        if not rows:
            return
        QApplication.clipboard().setText("\n".join(r["original_name"] for r in rows))

    def copy_selected_paths(self) -> None:
        """Copy full stored filesystem paths of selected files to clipboard."""
        rows = self._selected_rows()
        if not rows:
            return
        # One query for the whole selection (B14) instead of one per row.
        # Stored names are catalog data, not authority: only rows
        # whose stored name resolves safely inside files/ contribute
        # a path; violating rows are skipped, never joined unchecked.
        from ..core.library import safe_stored_path
        ids = [r["id"] for r in rows]
        marks = ",".join("?" * len(ids))
        stored = {r["id"]: r["stored_name"] for r in self.lib.conn.execute(
            f"SELECT id, stored_name FROM files WHERE id IN ({marks})", ids)}
        paths = []
        for r in rows:
            stored_name = stored.get(r["id"])
            if not stored_name:
                continue
            try:
                paths.append(str(safe_stored_path(
                    self.lib.files_dir, stored_name)))
            except (ValueError, TypeError):
                continue
        QApplication.clipboard().setText("\n".join(paths))

    def _show_search_context_menu(self, pos: QPoint) -> None:
        """Right-click on the search input box shows a localized, clean context menu."""
        menu = create_localized_line_edit_context_menu(
            self.search_box, parent=self, include_clear=True
        )
        menu.exec(self.search_box.mapToGlobal(pos))

    def _show_row_menu(self, pos) -> None:
        """Right-click anywhere on a row acts on the selection.

        The file id lives only on the name cell (perf F2.2), so the row
        is resolved from whatever cell was clicked and the id read from
        column 0. Clicking outside the current selection selects that row
        first (standard desktop behavior); clicking inside a multi-select
        applies the action to all selected rows.
        """
        item = self.table.itemAt(pos)
        if item is None:
            return
        row = item.row()
        selected = {i.row() for i in
                    self.table.selectionModel().selectedRows()}
        if row not in selected:
            self.table.clearSelection()
            self.table.selectRow(row)
        rows = self._selected_rows()
        if not rows:
            return

        menu, actions = self.create_row_menu(rows)
        chosen = menu.exec(self.table.viewport().mapToGlobal(pos))
        if chosen is not None:
            self._dispatch_row_menu_action(chosen, actions)

    def _dispatch_row_menu_action(self, chosen, actions) -> None:
        """Run the action picked in a row/card context menu."""
        if chosen == actions.get("delete"):
            self.delete_selected_files()
        elif chosen == actions.get("open"):
            self.open_selected_file()
        elif chosen == actions.get("reveal"):
            self.reveal_selected_file()
        elif chosen == actions.get("edit"):
            self.edit_metadata()
        elif chosen == actions.get("copy_name"):
            self.copy_selected_names()
        elif chosen == actions.get("copy_path"):
            self.copy_selected_paths()
        elif chosen == actions.get("bulk"):
            self.bulk_edit_selected()

    def create_row_menu(self, rows: list) -> tuple[QMenu, dict]:
        """Build the localized context menu for the given selected rows."""
        menu = QMenu(self)
        actions = {}

        def add_item(key: str, text: str, icon_name: str | None = None, icon_color: str | None = None):
            act = menu.addAction(text)
            if icon_name and hasattr(act, "setIcon"):
                color = icon_color or theme.PALETTE["text"]
                act.setIcon(icons.icon(icon_name, color, 16))
            actions[key] = act
            return act

        if len(rows) == 1:
            add_item("open", f"{tr('menu_open')}\tEnter", "external-link")
            add_item("reveal", tr("menu_reveal"), "folder-open")
            add_item("edit", f"{tr('btn_edit_meta')}\tCtrl+E", "file-text")
            add_item("copy_name", tr("menu_copy_name"), "copy")
            add_item("copy_path", tr("menu_copy_path"), "link")
        else:
            add_item("bulk", f"{tr('bulk_edit_menu')}\tCtrl+E", "file-text")
            add_item("copy_name", tr("menu_copy_names"), "copy")

        menu.addSeparator()
        add_item("delete", f"{tr('delete_menu')}\tDelete", "trash-2", theme.PALETTE["danger"])
        return menu, actions

    def delete_selected_files(self) -> None:
        """Del key / «حذف» button / context menu — act on every selected row."""
        rows = self._selected_rows()
        if rows:
            self.delete_files([r["id"] for r in rows])

    def delete_files(self, file_ids: list) -> None:
        """E3 (design-approved 2026-10-24; bulk added 2026-10-29): a
        confirmed, explicit user action may remove files from the library.
        Each stored file is MOVED to files/.trash/ (never unlinked — the
        trash copy is the safety net) and its row leaves the catalog, so
        re-importing the same content works. files/.trash is a SUBFOLDER,
        and sweep_orphans only touches top-level files of files/ — the
        trash is exempt by construction.

        One file per transaction: a crash can leave a file in the trash
        with its row still present (the next open's health check flags
        it), but never a row pointing at an erased file.
        """
        rows = []
        ids = list(file_ids)
        if ids:
            # One query for the batch (B14) — the delete loop below needs
            # the full row of every file anyway.
            marks = ",".join("?" * len(ids))
            rows_by_id = {row["id"]: row for row in self.lib.conn.execute(
                f"""SELECT f.*, s.name AS subject_name FROM files f
                    LEFT JOIN subjects s ON s.id=f.subject_id
                    WHERE f.id IN ({marks})""", ids)}
            rows = [rows_by_id[fid] for fid in ids if fid in rows_by_id]
        if not rows:
            return
        if len(rows) == 1:
            text = tr("delete_confirm").format(name=rows[0]["original_name"])
        else:
            text = tr("delete_confirm_many").format(
                count=i18n.num(len(rows)))
        answer = QMessageBox.question(
            self, tr("delete_title"), text,
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if answer != QMessageBox.Yes:
            return
        # M27: one file locked by another program (a PDF open in a
        # reader is the classic case) used to abort the whole delete
        # with a crash dialog, leaving some files moved and some not
        # with no message about which. Move each file on its own and
        # report the split at the end.
        moved, failed = [], []
        for row in rows:
            try:
                self.lib.move_to_trash(row["id"])
            except (OSError, KeyError, ValueError, sqlite3.DatabaseError):
                failed.append(row["original_name"])
                continue
            moved.append(row)
            self._display_strs.pop(row["id"], None)
            self._display_stamps.pop(row["id"], None)
        self.reload_filters()
        self.refresh()
        if failed and moved:
            message = tr("delete_partial").format(
                moved=i18n.num(len(moved)), failed=i18n.num(len(failed)))
        elif failed:
            message = tr("delete_none_moved")
        elif len(moved) == 1:
            message = tr("delete_done").format(
                name=moved[0]["original_name"])
        else:
            message = tr("delete_done_many").format(
                count=i18n.num(len(moved)))
        self.statusBar().showMessage(message, 5000)

    def delete_file(self, file_id: int) -> None:
        """Single-file entry point (kept for callers and tests)."""
        self.delete_files([file_id])

    def bulk_edit_selected(self) -> None:
        """«ویرایش گروهی»: one metadata form applied to the selection."""
        rows = self._selected_rows()
        if not rows:
            return
        dialog = dialogs.BulkEditDialog(self, self.lib,
                                        [r["id"] for r in rows])
        if dialog.exec():
            self.reload_filters()
            self.refresh()
            self.statusBar().showMessage(
                tr("bulk_edit_done").format(count=i18n.num(len(rows))), 5000)

    # ---- actions ------------------------------------------------------

    def open_import_dialog(self) -> None:
        dialogs.ImportDialog(self).exec()

    def run_import_worker(self, paths: list, keep_duplicates: bool = False,
                          **kwargs) -> bool:
        # Prevent re-entrant imports while an import is running or being reviewed.
        # Returns False when refused so callers holding resources
        # (picked paths, an extracted folder) keep ownership instead
        # of silently dropping them.
        if getattr(self, "_import_busy", False) or (
                getattr(self, "_worker_thread", None) is not None
                and self._worker_thread.isRunning()):
            self.statusBar().showMessage(tr("import_running_busy"), 3000)
            return False
        self._import_busy = True
        # kwargs (A5): metas/meta_base/cleanup_dir for a ?????? import
        self._worker = ImportWorker(
            str(self.lib.root), paths, keep_duplicates,
            detect=bool(self.settings.get("detect_from_content", False)),
            **kwargs)
        # Bound methods, not lambdas: a lambda connected to a worker
        # signal runs in the WORKER's thread (PySide6 routes a bare
        # callable to the sender object's thread), so a lambda would
        # touch the status bar off the UI thread. A bound method of
        # this window is queued back to the UI thread.
        self._worker.progress.connect(self._import_progress)
        self._worker.done.connect(self._import_finished)
        self._worker_thread = start_worker(self._worker, parent=self)
        # A visible progress dialog with a real Cancel (the worker checks
        # its cancel flag between files). Modeless on purpose: the import
        # has always run behind the main window with status-bar progress,
        # and _import_finished closes the dialog when the worker is done.
        progress = dialogs.PackageProgressDialog(
            self, tr("import_title"), tr("import_title"), worker_attr="_worker")
        self._import_progress_dlg = progress
        progress.show()
        return True

    def _import_progress(self, done: int, total: int, name: str) -> None:
        self.statusBar().showMessage(
            tr("import_running").format(
                i18n.num(done), i18n.num(total), name))
        dlg = getattr(self, "_import_progress_dlg", None)
        if dlg is not None:
            try:
                dlg.set_progress(done, total, name)
            except RuntimeError:       # dialog widget already deleted
                self._import_progress_dlg = None

    def _close_import_progress(self) -> None:
        dlg = getattr(self, "_import_progress_dlg", None)
        self._import_progress_dlg = None
        if dlg is not None:
            try:
                dlg.accept()
            except RuntimeError:       # C++ object already deleted
                pass

    def _import_finished(self, imported, duplicates, errors, messages,
                         new_ids) -> None:
        try:
            # `_import_progress` used a message with no timeout, so it stayed
            # on the status bar forever. Clear it as soon as the worker is
            # done — before the review dialog — so «در حال وارد کردن 1/1» can
            # never outlive the import it describes.
            self.statusBar().clearMessage()
            self._close_import_progress()
            # The user may have pressed Cancel in the progress dialog; the
            # worker then stopped between files and whatever it already
            # imported is still reviewed below. Read the flag now — the
            # finally block drops the worker reference.
            import_cancelled = bool(
                getattr(getattr(self, "_worker", None), "_cancelled", False))
            self.reload_filters()
            self.refresh()
            # Categorizing is the app's main job ? ask for the new files' info
            # right away, pre-filled with the filename suggestions (and, for a
            # ?????? import, the manifest's subject/tags as pre-fill ? A5).
            classify_dlg = None
            if new_ids:
                prefills = getattr(self._worker, "result_prefills", {})
                classify_dlg = dialogs.ClassifyDialog(
                    self, self.lib, new_ids, prefills=prefills)
                classify_dlg.exec()
                self.reload_filters()
                self.refresh()
            if getattr(classify_dlg, "import_cancelled", False):
                # The review dialog undid the batch (files trashed) — a
                # normal "imported" summary would contradict that.
                self.statusBar().showMessage(
                    tr("import_cancelled_status").format(
                        i18n.num(classify_dlg.cancelled_count)), 5000)
            elif import_cancelled:
                self.statusBar().showMessage(tr("pkg_cancelled"), 5000)
            else:
                text = tr("import_done").format(
                    i18n.num(imported), i18n.num(duplicates), i18n.num(errors))
                if messages:
                    text += "\n" + "\n".join(messages[:5])
                QMessageBox.information(self, APP_NAME, text)
                self.statusBar().showMessage(
                    tr("import_done_status").format(i18n.num(imported)), 5000)
        finally:
            # The worker deletes itself when its thread finishes — drop
            # the references now, while the object is still alive, so
            # nothing later touches a deleted wrapper.
            self._worker = None
            self._worker_thread = None
            self._import_busy = False

    def open_trash_dialog(self) -> None:
        dialog = dialogs.TrashDialog(self, self.lib)
        dialog.exec()
        if dialog.restored_any:
            self.reload_filters()
            self.refresh()

    def open_exam_pack_dialog(self) -> None:
        dialogs.ExamPackDialog(self, self.lib).exec()

    def export_package(self) -> None:
        selected_scope = [r["id"] for r in self._selected_rows()]
        dialogs.ExportDialog(self, selected_scope).exec()

    def create_backup(self) -> None:
        """Full-library backup ZIP (core backup_library) on a worker,
        behind the shared progress dialog with a real cancel."""
        old_thread = getattr(self, "_backup_thread", None)
        if old_thread is not None and old_thread.isRunning():
            self.statusBar().showMessage(tr("op_in_progress"), 3000)
            return
        from ..core.backup import backup_filename
        downloads = dialogs.downloads_dir()
        default = (str(Path(downloads) / backup_filename(directory=Path(downloads)))
                   if downloads else backup_filename())
        path, _ = QFileDialog.getSaveFileName(
            self, tr("btn_backup"), default, "ZIP (*.zip)")
        if not path:
            return
        path = ensure_zip_suffix(path)
        from .workers import BackupWorker
        self._backup_worker = BackupWorker(str(self.lib.root), path)
        progress = dialogs.PackageProgressDialog(
            self, tr("btn_backup"), tr("pkg_exporting"),
            worker_attr="_backup_worker")
        self._backup_progress = progress
        self._backup_worker.progress.connect(progress.set_progress)
        self._backup_worker.done.connect(self._backup_finished)
        self._backup_thread = start_worker(self._backup_worker, parent=self)
        progress.show()            # modeless: the window stays usable

    def _backup_finished(self, result: dict) -> None:
        progress = getattr(self, "_backup_progress", None)
        self._backup_worker = None
        self._backup_thread = None
        self._backup_progress = None
        if progress is not None:
            try:
                progress.accept()
            except RuntimeError:
                pass
        if result.get("cancelled"):
            self.statusBar().showMessage(tr("pkg_cancelled"), 4000)
            return
        if "error" in result:
            QMessageBox.critical(self, APP_NAME, result["error"])
            return
        info = result.get("info") or {}
        path = info.get("path", "")
        missing = info.get("missing") or []
        if missing:
            shown = "\n".join(f"• {name}" for name in missing[:10])
            if len(missing) > 10:
                shown += f"\n… (+{i18n.num(len(missing) - 10)})"
            self.statusBar().showMessage(tr("backup_incomplete_title"), 8000)
            QMessageBox.warning(
                self, tr("backup_incomplete_title"),
                tr("backup_incomplete_msg").format(
                    path=path, count=i18n.num(len(missing)), names=shown))
            return
        self.statusBar().showMessage(
            tr("backup_done").format(path=path), 6000)
        QMessageBox.information(
            self, tr("btn_backup"), tr("backup_done").format(path=path))

    def verify_library_integrity(self) -> None:
        """Re-hash every stored file against its catalogued SHA-256."""
        from .workers import IntegrityWorker
        worker = IntegrityWorker(str(self.lib.root))
        self._integrity_worker = worker
        self.statusBar().showMessage(tr("pkg_verifying"), 3000)

        def on_done(result: dict) -> None:
            self._integrity_worker = None
            if "error" in result:
                QMessageBox.critical(self, APP_NAME, result["error"])
                return
            self.refresh()
            if result["problems"]:
                QMessageBox.warning(
                    self, tr("btn_verify_library"),
                    tr("integrity_problems").format(
                        count=i18n.num(result["problems"])))
            else:
                QMessageBox.information(
                    self, tr("btn_verify_library"),
                    tr("integrity_ok").format(count=i18n.num(result["count"])))

        worker.done.connect(on_done)
        self._integrity_thread = start_worker(worker, parent=self)

    def _selected_rows(self) -> list:
        ids = set()
        for item in self.table.selectedItems():
            fid = item.data(Qt.UserRole)
            if fid is not None:    # only column 0 carries the id (perf F2.2)
                ids.add(fid)
        return [r for r in self.last_rows if r["id"] in ids]

    def verify_package(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, tr("verify_pick"), "", "ZIP (*.zip)")
        if not path:
            return
        # M24: hashing every file in the package used to freeze the
        # whole window with no progress and no cancel.
        self._run_package_worker(
            "verify", path, label=tr("pkg_verifying"),
            on_done=lambda result: dialogs.VerifyReportDialog(
                self, path, result["report"], library=self.lib).exec())

    def import_package(self) -> None:
        """Open a درس‌پک, verify it, offer to import its contents."""
        path, _ = QFileDialog.getOpenFileName(
            self, tr("verify_pick"), "", "ZIP (*.zip)")
        if not path:
            return
        self._run_package_worker(
            "verify", path, label=tr("pkg_verifying"),
            on_done=lambda result: dialogs.VerifyReportDialog(
                self, path, result["report"], library=self.lib,
                offer_import=True).exec())

    def _run_package_worker(self, kind: str, path: str, file_ids=None,
                            label: str = "", on_done=None) -> None:
        """Run a PackageWorker behind a progress dialog (M24).

        `on_done(result)` runs on the UI thread with the worker's
        result dict. Modelled on show_stats / StatsProgressDialog.
        """
        old_thread = getattr(self, "_pkg_thread", None)
        if old_thread is not None and old_thread.isRunning():
            self.statusBar().showMessage(tr("op_in_progress"), 3000)
            return
        from .workers import PackageWorker
        self._pkg_worker = PackageWorker(str(self.lib.root), kind, path,
                                         file_ids)
        progress = dialogs.PackageProgressDialog(
            self, tr("btn_verify") if kind == "verify" else tr("export_title"),
            label)
        # Kept on self so the bound-method done handler below can find
        # them (see _import_progress for why no lambda is used here).
        self._pkg_progress = progress
        self._pkg_on_done = on_done
        self._pkg_worker.progress.connect(progress.set_progress)
        self._pkg_worker.done.connect(self._package_finished)
        self._pkg_thread = start_worker(self._pkg_worker, parent=self)
        progress.exec()

    def _package_finished(self, result: dict) -> None:
        progress = self._pkg_progress
        on_done = self._pkg_on_done
        if progress is not None:  # Esc may have closed it already
            progress.accept()
        # The worker deletes itself when its thread finishes — drop the
        # references now, while the object is still alive.
        self._pkg_worker = None
        self._pkg_thread = None
        self._pkg_progress = None
        self._pkg_on_done = None
        if result.get("cancelled"):
            self.statusBar().showMessage(tr("pkg_cancelled"), 4000)
            return
        if "error" in result:
            QMessageBox.critical(self, APP_NAME, result["error"])
            return
        if on_done is not None:
            on_done(result)

    def show_duplicates(self) -> None:
        """Duplicates/conflicts/rename hints — three full-library scans.

        They run in a background worker (B17): on a large catalog the
        scans blocked the window long enough to look frozen. The progress
        dialog opens instantly and offers a real cancel, exactly like
        «آمار» (show_stats).
        """
        old_thread = getattr(self, "_dups_thread", None)
        if old_thread is not None and old_thread.isRunning():
            self.statusBar().showMessage(tr("op_in_progress"), 3000)
            return
        from .workers import DuplicatesWorker
        self._dups_worker = DuplicatesWorker(str(self.lib.root))
        progress = dialogs.StatsProgressDialog(
            self, title_key="dups_title", label_key="dups_computing",
            worker_attr="_dups_worker")
        # Kept on self so the bound-method done handler below can find it
        # (see _import_progress for why no lambda is used here).
        self._dups_progress = progress
        self._dups_worker.done.connect(self._duplicates_finished)
        self._dups_thread = start_worker(self._dups_worker, parent=self)
        progress.exec()          # modal; its cancel stops the worker

    def _duplicates_finished(self, report) -> None:
        progress = self._dups_progress
        if progress is not None:  # Esc may have closed it already
            progress.accept()
        # The worker deletes itself when its thread finishes — drop the
        # references now, while the object is still alive.
        self._dups_worker = None
        self._dups_thread = None
        self._dups_progress = None
        if report is None:       # user cancelled
            return
        if isinstance(report, dict) and "error" in report:
            QMessageBox.critical(self, APP_NAME, report["error"])
            return
        dialogs.DuplicatesDialog(self, {
            tr("dups_tab1"): report["groups"],
            tr("dups_tab2"): report["conflicts"],
            tr("dups_tab3"): report["renames"],
        }).exec()

    def show_history(self) -> None:
        """E1: the activity log viewer + learned-rules transparency tab."""
        dialogs.ActivityDialog(self, self.lib).exec()

    def show_stats(self) -> None:
        """E5: files per subject/kind, total size, dedup bytes avoided.

        The numbers are computed in a background thread; a small progress
        dialog opens instantly (what is happening + a cancel button) and
        the results dialog appears only when the worker finishes. The UI
        thread never blocks on the queries.
        """
        old_thread = getattr(self, "_stats_thread", None)
        if old_thread is not None and old_thread.isRunning():
            self.statusBar().showMessage(tr("op_in_progress"), 3000)
            return
        from .workers import StatsWorker
        self._stats_worker = StatsWorker(str(self.lib.root))
        progress = dialogs.StatsProgressDialog(self)
        # Kept on self so the bound-method done handler below can find
        # it (see _import_progress for why no lambda is used here).
        self._stats_progress = progress
        self._stats_worker.done.connect(self._stats_finished)
        self._stats_thread = start_worker(self._stats_worker, parent=self)
        progress.exec()          # modal; its cancel stops the worker

    def _stats_finished(self, stats) -> None:
        progress = self._stats_progress
        if progress is not None:  # Esc may have closed it already
            progress.accept()
        # The worker deletes itself when its thread finishes — drop the
        # references now, while the object is still alive.
        self._stats_worker = None
        self._stats_thread = None
        self._stats_progress = None
        if stats is None:        # user cancelled
            return
        if isinstance(stats, dict) and "error" in stats:
            QMessageBox.critical(self, APP_NAME, stats["error"])
            return
        dialogs.StatsDialog(self, stats).exec()

    def edit_metadata(self) -> None:
        """One row → the full metadata dialog; several rows → bulk edit."""
        if len(self._selected_rows()) > 1:
            self.bulk_edit_selected()
            return
        file_id = self.selected_file_id()
        if file_id is None:
            return
        # M22: the row may have vanished since the table was filled —
        # check before building the dialog (it dereferences the row).
        row = self.lib.conn.execute(
            "SELECT id FROM files WHERE id=?", (file_id,)).fetchone()
        if row is None:
            self.statusBar().showMessage(tr("err_file_gone"), 3000)
            self.refresh()
            return
        try:
            dialog = dialogs.MetadataDialog(self, self.lib, file_id)
        except ValueError:
            # The row vanished between the check above and the dialog's
            # own re-query (a phone delete while sharing, a second app
            # instance): degrade to the same «فایل دیگر نیست» nudge the
            # pre-check shows, instead of a crash dialog.
            self.statusBar().showMessage(tr("err_file_gone"), 3000)
            self.refresh()
            return
        if dialog.exec():
            self.reload_filters()
            self.refresh()

    def open_settings(self) -> None:
        old_library = self.settings.get("library")
        old_language = self.settings.get("language", i18n.language())
        if dialogs.SettingsDialog(self, self.settings,
                                  self.settings_path).exec():
            from .app import apply_font_size
            # Theme first: apply_font_size builds the stylesheet from the
            # live palette, so the palette must already be the new theme's.
            # (apply_theme sets an unscaled stylesheet; apply_font_size
            # right after re-scales it, then metrics follow the font.)
            self._apply_theme_setting()
            apply_font_size(self.settings)
            self.apply_font_metrics()
            if self.settings.get("library") != old_library:
                self._offer_restart_for_library_change()
            elif self.settings.get("language") != old_language:
                self._offer_restart_for_language_change()

    def _apply_theme_setting(self) -> None:
        """Live-apply the saved theme (پوسته): QSS, QPalette, icons, titlebar."""
        app = QApplication.instance()
        if app is None:
            return
        theme.apply_theme(app, theme.settings_theme_name(self.settings, app))
        self._refresh_theme_icons()
        self._apply_dark_titlebar(theme.theme_is_dark(theme.active_theme()))

    def _on_system_color_scheme(self, *_args) -> None:
        """Follow a live OS light/dark switch when the user asked to."""
        if not self.settings.get("follow_system"):
            return
        from .app import apply_font_size
        self._apply_theme_setting()
        # apply_theme installs an unscaled stylesheet; re-scale it to the
        # user's font setting, then re-measure the custom chrome.
        apply_font_size(self.settings)
        self.apply_font_metrics()

    def _refresh_theme_icons(self) -> None:
        """Re-tint the pixmaps that were baked at construction time.

        A live theme switch repolishes every QSS-driven widget, and the
        painters (menus, delegates) read the live palette — but QIcon
        pixmaps keep the colour they were rendered with until re-made.
        The table rows and card grid re-bake via refresh().
        """
        p = theme.PALETTE
        self._file_icon = icons.icon("file-text", p["muted"], 16)
        self._pdf_icon = icons.icon("file-text", p["file_pdf_tint"], 16)
        self._image_icon = icons.icon("image", p["file_image_tint"], 16)
        self._archive_icon = icons.icon("archive", p["muted"], 16)
        self._package_icon = icons.icon("package", p["accent"], 16)
        self._search_icon_lbl.setPixmap(
            icons.tinted_pixmap("search", p["muted"], 18))
        self.clear_search_button.setIcon(icons.icon("x", p["muted"], 14))
        self._pkg_chev_lbl.setPixmap(
            icons.tinted_pixmap("chevron-down", p["muted"], 12))
        self.more_button.setIcon(
            icons.icon("ellipsis-vertical", p["muted"], 16))
        self.empty_guide_button.setIcon(
            icons.icon("circle-help", p["text"], 16))
        for btn in (self.packages_button, self.duplicates_button,
                    self.share_button):
            name = getattr(btn, "_icon_name", None)
            if name:
                btn.setIcon(icons.icon(name, p["text"], 15))
        for menu in (self.packages_menu, self.more_menu):
            for act in menu.actions():
                name = getattr(act, "_icon_name", None)
                if name:
                    color = self._icon_color(
                        getattr(act, "_icon_color_spec", None))
                    act.setIcon(icons.icon(name, color, 16))
        self._sync_nav_to_filters()
        # View-segment icons: selection_text sits on the navy active pill
        # in both themes; the inactive one follows the palette.
        is_cards = self.card_scroll.isVisible()
        self.btn_view_table.setIcon(icons.icon(
            "list", p["muted"] if is_cards else p["selection_text"], 16))
        self.btn_view_cards.setIcon(icons.icon(
            "grid", p["selection_text"] if is_cards else p["muted"], 16))
        self.refresh()

    def _restart_now(self, spawn=None, quit_app=None) -> bool:
        """Relaunch safely and honestly.

        Parked background writers finish first (the new process must
        never open the library while an old import is still writing
        it), the single-instance lock is released, a fresh copy is
        spawned, and only a successful spawn may quit this one. A
        failed spawn tells the user and leaves the app running.
        Steps are injectable for tests."""
        from .app import (release_instance_lock, spawn_detached)
        if spawn is None:
            spawn = spawn_detached
        if quit_app is None:
            def quit_app():
                self.close()
                if QApplication.instance() is not None:
                    QApplication.quit()
        for thread in list(LINGERING_THREADS):
            try:
                thread.quit()
            except Exception:
                pass
            wait = getattr(thread, "wait", None)
            for _ in range(600):
                try:
                    running = thread.isRunning()
                except Exception:
                    break
                if not running:
                    break
                if wait is None:
                    break
                try:
                    wait(100)
                except Exception:
                    break
        try:
            release_instance_lock(QApplication.instance())
        except Exception:
            pass
        try:
            spawned = bool(spawn())
        except Exception:
            spawned = False
        if not spawned:
            # Still sitting here with no lock and no new copy: take
            # the lock back so a second launch cannot double-open
            # the library, and say plainly what happened.
            try:
                from .app import acquire_instance_lock
                app = QApplication.instance()
                if app is not None:
                    app._instance_lock = acquire_instance_lock(
                        self.lib.root)
            except Exception:
                pass
            QMessageBox.critical(self, APP_NAME, tr("restart_failed"))
            return False
        quit_app()
        return True

    def _offer_restart_for_library_change(self) -> None:
        """The library folder only takes effect after a restart (H6):
        offer to restart now instead of leaving the user wondering why
        nothing changed."""
        answer = QMessageBox.question(
            self, APP_NAME, tr("settings_restart_now"),
            QMessageBox.Yes | QMessageBox.No, QMessageBox.Yes)
        if answer == QMessageBox.Yes:
            self._restart_now()

    def _offer_restart_for_language_change(self) -> None:
        """The UI language only switches at startup: offer the same
        restart instead of silently keeping the old language."""
        answer = QMessageBox.question(
            self, APP_NAME, tr("lang_restart_prompt"),
            QMessageBox.Yes | QMessageBox.No, QMessageBox.Yes)
        if answer == QMessageBox.Yes:
            self._restart_now()
        else:
            self.statusBar().showMessage(tr("lang_restart_later"), 5000)

    def open_help_dialog(self) -> None:
        dialogs.HelpDialog(self, self.settings, self.settings_path).exec()

    def open_welcome_tour(self) -> None:
        dialogs.WelcomeDialog(self, self.settings, self.settings_path).exec()

    # ---- LAN sharing ----------------------------------------------------

    def toggle_share(self) -> None:
        if self.share_server is None:
            # F4 (perf audit): the http/ssl/email import chain is only
            # needed when sharing actually starts
            from ..web.server import ShareServer
            self.share_server = ShareServer(
                str(self.lib.root),
                read_only=bool(getattr(self, "_share_read_only", True)))
            try:
                urls = self.share_server.start()
            except OSError as exc:
                from .user_errors import user_error_text
                QMessageBox.critical(self, APP_NAME, user_error_text(exc))
                self.share_server = None
                self._update_share_button()
                return
            from ..core import db
            try:
                with self.lib.conn:
                    db.log(self.lib.conn, "share_start",
                           f"port={self.share_server.port}")
            except sqlite3.OperationalError:
                pass
            self._update_share_button()
            self._share_urls = list(urls)
            self._share_file_count = self._catalog_file_count()
            self._share_new_count = 0
            self._share_watch_timer.start()
            # Modeless card: the user may close/minimise it and keep
            # working while sharing continues behind the InfoBar. It is
            # reopened from that bar (or the share toolbar button, which
            # toggles the session itself), not by exec()-ing it here.
            self._show_share_dialog()
            # The card's mode choice (view-only vs sync) applies to the
            # live server at once and is named in the banner.
            dlg = getattr(self, "_share_dialog", None)
            chosen = getattr(dlg, "read_only", None) \
                if dlg is not None else None
            if isinstance(chosen, bool):
                self.share_server.read_only = chosen
                self._share_read_only = chosen
            if hasattr(self, "info_bar"):
                self.info_bar_icon.setPixmap(
                    icons.tinted_pixmap("share-2", theme.PALETTE["accent"], 18))
                self._refresh_share_info_bar()
                self._show_info_bar()
        else:
            self.stop_share()

    def _share_mode_text(self, read_only: bool) -> str:
        return tr("share_mode_viewonly") if read_only \
            else tr("share_mode_sync")

    def _refresh_share_info_bar(self) -> None:
        """Banner text for the live share: PIN, current mode, and the
        plain note that clears/deletes do not sync yet."""
        server = getattr(self, "share_server", None)
        if server is None or not hasattr(self, "info_bar_label"):
            return
        read_only = bool(getattr(server, "read_only", False))
        self.info_bar_label.setText(
            tr("infobar_share_active").format(
                pin=dialogs.latin_pin_text(server.pin))
            + f" — {self._share_mode_text(read_only)}"
            + f" — {tr('share_clears_not_synced')}")

    def _update_share_button(self) -> None:
        """The toolbar button says what it will do: start sharing, or
        stop it while a session is live."""
        sharing = getattr(self, "share_server", None) is not None
        text = tr("btn_stop_share") if sharing else tr("btn_share")
        if hasattr(self, "share_button"):
            self.share_button.setText(text)
            self.share_button.setToolTip(text)
            self.share_button.setAccessibleName(text)

    def _catalog_file_count(self) -> int:
        try:
            return self.lib.conn.execute(
                "SELECT COUNT(*) c FROM files").fetchone()["c"]
        except Exception:
            return -1

    def _show_info_bar(self) -> None:
        """Reveal the InfoBar with a short height slide.

        Motion is skipped on headless platforms (see ui/motion.py), so
        tests and screenshots see the bar settled immediately.
        """
        if not self.info_bar.isHidden():
            return
        motion.reveal_height(self.info_bar)

    def _hide_info_bar(self) -> None:
        """Hide the InfoBar with the matching slide."""
        if self.info_bar.isHidden():
            return
        motion.conceal_height(self.info_bar)

    def _show_share_dialog(self) -> None:
        """Open (or raise) the share card for the live session.

        Closing the card never stops sharing — only its stop button
        does, via ``on_close``. A fresh dialog is built per opening
        (PIN label/QR are cheap) and destroyed on close, so ``destroyed``
        just drops our reference; the identity check keeps a late
        ``destroyed`` from clearing a newer session's dialog."""
        if self.share_server is None:
            return
        dlg = self._share_dialog
        if dlg is not None:
            dlg.show()
            dlg.raise_()
            dlg.activateWindow()
            return
        dlg = dialogs.ShareDialog(self, self.share_server, self._share_urls,
                                  on_close=self.stop_share)
        self._share_dialog = dlg
        dlg.destroyed.connect(
            lambda *_a, d=dlg: self._clear_share_dialog(d))
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()

    def _clear_share_dialog(self, dlg) -> None:
        if self._share_dialog is dlg:
            self._share_dialog = None

    def _check_share_session(self) -> None:
        """Watcher poll while sharing (also when the dialog is closed).

        The server's TTL timer stops sharing from its own thread; when
        that has happened under us, run the normal stop cleanup (log,
        banner, dialog). Phone uploads also land here: refresh the
        table so they appear without reopening the share card."""
        server = self.share_server
        if server is None:
            self._share_watch_timer.stop()
            return
        if not server.is_running():
            self.stop_share()
            return
        count = self._catalog_file_count()
        if count >= 0 and self._share_file_count >= 0 \
                and count != self._share_file_count:
            if count > self._share_file_count:
                # Session-cumulative: batches add up, never reset to
                # just the latest batch.
                self._share_new_count = getattr(
                    self, "_share_new_count", 0) \
                    + (count - self._share_file_count)
                self.statusBar().showMessage(
                    tr("share_new_files").format(
                        i18n.num(self._share_new_count)), 5000)
            self._share_file_count = count
            self.refresh()

    def stop_share(self, sync: bool = False) -> None:
        """End sharing. Async by default (M12): server.stop() waits out
        in-flight transfers, so it runs on a worker thread while the
        banner shows a "stopping…" state. sync=True is for closeEvent —
        at shutdown the window is already going away, and the worker
        must not outlive the window it belongs to."""
        server = self.share_server
        if server is None:
            return
        self.share_server = None
        self._update_share_button()
        self._share_watch_timer.stop()
        self._share_urls = []
        # Close the share card with the session. Claim/clear our ref
        # first: a plain close never calls back into stop_share, and if
        # the dialog itself asked for this stop it is already closing.
        dlg = self._share_dialog
        self._share_dialog = None
        if dlg is not None:
            try:
                dlg.close()
            except (RuntimeError, AttributeError):
                pass
        from ..core import db
        try:
            with self.lib.conn:
                db.log(self.lib.conn, "share_stop", "")
        except sqlite3.OperationalError:
            pass
        if sync:
            server.stop()
            if hasattr(self, "info_bar"):
                self._hide_info_bar()
            self.refresh()
            return
        if hasattr(self, "info_bar"):
            self.info_bar_label.setText(tr("infobar_share_stopping"))
            self._show_info_bar()
        worker = _StopShareWorker(server)
        # `done` is wired to the slot below (queued to the UI thread);
        # start_worker wires done → thread.quit and deletes both
        # objects when the thread finishes.
        worker.done.connect(self._on_share_stopped)
        self._stop_worker = worker
        self._stop_thread = start_worker(worker, parent=self)

    @Slot()
    def _on_share_stopped(self) -> None:
        # sender() is the _StopShareWorker whose done just fired.
        worker = self.sender()
        if getattr(self, "_stop_worker", None) is worker:
            self._stop_worker = None
            self._stop_thread = None
        # The user may have started sharing again while the old server
        # was still stopping — only hide the banner when nothing is live.
        if self.share_server is None and hasattr(self, "info_bar"):
            self._hide_info_bar()
        self._update_share_button()
        self.refresh()

    def closeEvent(self, event) -> None:
        # M12: never destroy a running stop worker with its window —
        # wait for it (the server-side abort bounds this to well under
        # a second in practice), then stop synchronously for a clean exit.
        thread = getattr(self, "_stop_thread", None)
        if thread is not None and thread.isRunning():
            thread.quit()   # thread-safe; lets wait() return once run() ends
            thread.wait()
        self.stop_share(sync=True)   # never leave the server thread running
        self._stop_background_workers()   # never destroy a running QThread
        self.lib.close()
        super().closeEvent(event)

    def _stop_background_workers(self) -> None:
        """Stop every worker thread before the window is destroyed (M21).

        Destroying a QThread while it runs aborts the whole process
        ("QThread: Destroyed while thread is still running"), so the
        window must outlive its workers. Each worker is asked to stop
        and waited on: cancellable workers (import, stats, package)
        stop between steps, so 3 s is plenty; the feedback poster has
        no cancel point and its request times out after 8 s, so it gets
        9 s. The `done` handlers are disconnected first — a worker
        finishing during close must not pop dialogs onto a window that
        is already going away. Workers are plain QObjects on their own
        QThreads (see workers.start_worker); the pairs below are
        (worker, thread).
        """
        pairs = []
        for worker_attr, thread_attr in (("_worker", "_worker_thread"),
                                         ("_stats_worker", "_stats_thread"),
                                         ("_dups_worker", "_dups_thread"),
                                         ("_pkg_worker", "_pkg_thread"),
                                         ("_search_worker", "_search_thread"),
                                         ("_backup_worker", "_backup_thread"),
                                         ("_integrity_worker",
                                          "_integrity_thread")):
            worker = getattr(self, worker_attr, None)
            thread = getattr(self, thread_attr, None)
            if thread is not None and thread.isRunning():
                pairs.append((worker, thread))
        # FeedbackPoster threads are parented to the window, not kept
        # in an attribute — find them among the window's QThread children.
        known = {thread for _, thread in pairs}
        for thread in self.findChildren(QThread):
            if thread.isRunning() and thread not in known:
                pairs.append((None, thread))
        for worker, _thread in pairs:
            if worker is None:
                continue
            handler = {"_worker": "_import_finished",
                       "_stats_worker": "_stats_finished",
                       "_dups_worker": "_duplicates_finished",
                       "_pkg_worker": "_package_finished",
                       "_search_worker": "_search_finished",
                       "_backup_worker": "_backup_finished"}
            for attr, slot in handler.items():
                if getattr(self, attr, None) is worker:
                    try:
                        worker.done.disconnect(getattr(self, slot))
                    except (TypeError, RuntimeError):
                        pass
        for worker, _thread in pairs:
            if worker is not None:
                cancel = getattr(worker, "cancel", None)
                if callable(cancel):
                    try:
                        cancel()
                    except Exception:
                        pass
        for worker, thread in pairs:
            # Ask the thread's event loop to exit as soon as the
            # worker's run() returns (quit is thread-safe). Without
            # this, wait() below can time out: the done->quit wiring in
            # start_worker only fires once run() returns, and a worker
            # still mid-file has not emitted done yet.
            thread.quit()
            waited = thread.wait(5000 if worker is not None
                                 and hasattr(worker, "cancel") else 10000)
            if not waited and thread.isRunning():
                # The import's cancel flag only takes effect between
                # files: one big file (a 1 GB video over USB-2) or a
                # feedback POST can outlast any reasonable wait, and
                # destroying a running QThread aborts the process
                # (qFatal). Unparent it — the closing window can no
                # longer destroy it — and park a reference until it
                # finishes on its own (see LINGERING_THREADS).
                thread.setParent(None)
                LINGERING_THREADS.append(thread)