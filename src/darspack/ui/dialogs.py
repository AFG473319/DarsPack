"""All dialogs in one place (دیالوگ‌ها).

Each dialog is one small class with a single purpose; keeping them in
one file makes the UI easy to read end-to-end. File dialogs never
delete or overwrite anything — export writes a new ZIP, verify only
reads, package-import goes through the normal importer (duplicates
skipped).
"""
from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import (
    QAbstractAnimation, QEvent, QEasingCurve, QLocale, QObject, Property,
    QPropertyAnimation, QRectF, QSize, QStandardPaths, Qt, QTimer, QUrl,
)
from PySide6.QtGui import (
    QBrush, QColor, QDesktopServices, QFont, QKeySequence, QPainter, QPen,
)
from PySide6.QtWidgets import (
    QProgressBar,

    QAbstractButton, QApplication, QCheckBox, QComboBox, QDialog, QFileDialog, QFrame,
    QGraphicsOpacityEffect,
    QHBoxLayout, QHeaderView, QLabel, QLineEdit, QListWidget, QListWidgetItem, QMessageBox,
    QPushButton, QScrollArea, QSizePolicy, QSpinBox, QStackedWidget,
    QTableWidget, QTabWidget, QTableWidgetItem, QTextEdit, QVBoxLayout,
    QWidget,
)

from .. import asset_path, i18n
from ..core import db, manifest as manifest_core
from ..core.detect import confidence_band
from ..core.normalize import latin_digits, match_key, persian_digits
from ..core.stats import library_stats as library_stats   # re-exported for callers
from ..core.suggest import learn_hint, load_hints, suggest
from ..i18n import STRINGS, num, tr
from .workers import (
    LINGERING_THREADS, FeedbackPoster, PackageWorker,
    start_worker,
)
from .smooth_scroll import enable_smooth_scroll
from .delegates import FileNameDelegate, FileNameLabel, KeycapDelegate, KindBadgeDelegate
from .user_errors import (
    atomic_write_text, cap_size_to_screen,
    ensure_zip_suffix,
)
from . import icons, theme, motion


def text_dialog(parent, title: str, text: str) -> None:
    msg = QMessageBox(QMessageBox.Information, title, text, QMessageBox.Ok, parent)
    ok = msg.button(QMessageBox.Ok)   # setButtonText is deprecated in Qt 6
    if ok is not None:
        ok.setText(tr("btn_confirm"))
    msg.exec()


def set_accessible(widget, text: str, buddy: QLabel | None = None) -> None:
    """Give a control its screen-reader name (and optional label buddy)."""
    widget.setAccessibleName(text)
    if buddy is not None:
        buddy.setBuddy(widget)


def fit_dialog_to_screen(dialog) -> None:
    """Cap a dialog's size and minimum size to the available screen.

    A fixed minimum wider/taller than a small display makes the
    dialog unusable there; the cap lowers the minimum to fit while
    leaving every normal window untouched. No-op when no screen is
    known (headless construction in tests).
    """
    screen = dialog.screen() or QApplication.primaryScreen()
    if screen is None:
        return
    avail = screen.availableGeometry()
    w, h, min_w, min_h = cap_size_to_screen(
        dialog.width(), dialog.height(),
        dialog.minimumWidth(), dialog.minimumHeight(),
        avail.width(), avail.height())
    dialog.setMaximumWidth(max(280, int(avail.width() * 0.95)))
    dialog.setMaximumHeight(max(240, int(avail.height() * 0.92)))
    if min_w != dialog.minimumWidth():
        dialog.setMinimumWidth(min_w)
    if min_h != dialog.minimumHeight():
        dialog.setMinimumHeight(min_h)
    if w != dialog.width() or h != dialog.height():
        dialog.resize(w, h)


class _FitOnShowFilter(QObject):
    """Recompute the screen fit every time the dialog is shown, so a
    dialog built on one display (or before any display was known) still
    caps itself correctly on the screen it actually opens on."""

    def __init__(self, dialog):
        super().__init__(dialog)
        self._dialog = dialog

    def eventFilter(self, _obj, event) -> bool:
        if event.type() == QEvent.Show:
            fit_dialog_to_screen(self._dialog)
        return False


def polish_dialog(dialog, min_width: int | None = None) -> None:
    """One rhythm for every dialog: breathing room, spacing, min width."""
    layout = dialog.layout()
    if layout is not None:
        layout.setContentsMargins(24, 20, 24, 20)
        layout.setSpacing(12)
    if min_width:
        dialog.setMinimumWidth(min_width)
    fit_dialog_to_screen(dialog)
    if getattr(dialog, "_fit_on_show_filter", None) is None:
        dialog._fit_on_show_filter = _FitOnShowFilter(dialog)
        dialog.installEventFilter(dialog._fit_on_show_filter)
    # The native title bar is painted by Windows, not by the stylesheet:
    # without this a dialog keeps the OS frame and shows a black title bar
    # in the light theme (the main window already did this for itself).
    theme.apply_window_frame(dialog)


def _wrap_table_widget(widget: QWidget, height: int = 34) -> QWidget:
    """Center a cell editor inside a padded transparent cell wrapper.

    The editor height grows with the font setting so the editor never
    clips its own text at large sizes."""
    holder = QWidget()
    holder.setAttribute(Qt.WA_TranslucentBackground, True)
    lay = QHBoxLayout(holder)
    lay.setContentsMargins(3, 4, 3, 4)
    lay.setSpacing(0)
    widget.setFixedHeight(theme.scaled_int(height))
    lay.addWidget(widget)
    return holder


def _equalize_label_widths(labels: list[QLabel], padding: int = 8) -> None:
    """Give form labels a uniform width wide enough to avoid clipping."""
    if not labels:
        return
    width = max(lab.sizeHint().width() for lab in labels) + padding
    for lab in labels:
        lab.setFixedWidth(width)


_IMPORT_DETAIL_RE = re.compile(r"^(.*?)\s*→\s*\d+\.[A-Za-z0-9]+$")
_RESTORE_DETAIL_RE = re.compile(r"^(.*?)\s*\(id=\d+\)$")
_FILES_COUNT_RE = re.compile(r"^(\d+)\s+files?$")
_FILES_EXPORT_RE = re.compile(r"^(\d+)\s+files?\s*(?:→|->)\s*(.+)$")
_VERIFY_DETAIL_RE = re.compile(r"^(ok|\d+)\s+problems?\s*[—-]\s*(.+)$")
_ID_DETAIL_RE = re.compile(r"^id=(\d+)$")
_SHARE_URL_RE = re.compile(r"^(\d+)\s+URLs?$")
_HEALTH_DETAIL_RE = re.compile(r"^(\d+)\s+ok,\s*(\d+)\s+missing$")


def _format_activity_detail(action: str, detail: str) -> tuple[str, bool]:
    """Localize internal log details and flag filename rows for badge paint."""
    text = detail.strip()
    if action == "import":
        match = _IMPORT_DETAIL_RE.match(text)
        if match:
            return match.group(1).strip(), True
    elif action == "restore":
        match = _RESTORE_DETAIL_RE.match(text)
        if match:
            return match.group(1).strip(), True
    elif action in ("delete", "web_upload") and text:
        return text, True
    elif action in ("classify", "bulk_edit"):
        m = _FILES_COUNT_RE.match(text)
        if m:
            return (f"{num(m.group(1))} فایل" if i18n.language() == "fa" else text), False
    elif action in ("export", "exam_pack"):
        m = _FILES_EXPORT_RE.match(text)
        if m:
            fname = Path(m.group(2).strip()).name
            if i18n.language() == "fa":
                return f"{num(m.group(1))} فایل ← {fname}", False
            return f"{m.group(1)} files → {fname}", False
    elif action == "verify":
        m = _VERIFY_DETAIL_RE.match(text)
        if m:
            fname = Path(m.group(2).strip()).name
            if m.group(1) == "ok":
                return (f"تأیید شده — {fname}" if i18n.language() == "fa" else f"Verified — {fname}"), False
            return (f"{num(m.group(1))} اشکال — {fname}" if i18n.language() == "fa" else f"{m.group(1)} problems — {fname}"), False
    elif action == "edit_meta":
        m = _ID_DETAIL_RE.match(text)
        if m and i18n.language() == "fa":
            return f"پرونده شماره {num(m.group(1))}", False
    elif action == "feedback":
        if text in STRINGS.get(i18n.language(), {}):
            return tr(text), False
    elif action == "share_start":
        m = _SHARE_URL_RE.match(text)
        if m and i18n.language() == "fa":
            return f"{num(m.group(1))} نشانی شبکه", False
    elif action == "healthcheck":
        m = _HEALTH_DETAIL_RE.match(text)
        if m and i18n.language() == "fa":
            return f"{num(m.group(1))} سالم، {num(m.group(2))} گم‌شده", False
    return (persian_digits(detail) if i18n.language() == "fa" else detail), False


class _PersianSpinBox(QSpinBox):
    """QSpinBox subclass that renders Persian numerals (۰-۹) in `fa` mode."""

    def textFromValue(self, val: int) -> str:
        return num(val)

    def valueFromText(self, text: str) -> int:
        return super().valueFromText(latin_digits(text))


class _SubjectCombo(QComboBox):
    """Editable subject picker that stays tidy when it has nothing to list.

    With no entries (first run: the user has added no subjects yet) the
    popup would open as an empty highlighted sliver, so it is suppressed
    and the theme hides the arrow (property `emptyList`). Typing a new
    subject still works -- the box is editable.
    """

    def showPopup(self) -> None:
        if self.count() > 0:
            super().showPopup()

    def refresh_empty_state(self) -> None:
        empty = self.count() == 0
        if self.property("emptyList") != empty:
            self.setProperty("emptyList", empty)
            self.style().unpolish(self)
            self.style().polish(self)


def make_subject_combo(names, *, blank: bool = False) -> QComboBox:
    """Editable subject combo listing only the given (used) subjects.

    blank=True adds a leading empty entry («no subject») -- but only when
    there are real names to choose from, so the first-run list is truly
    empty. The placeholder tells the user they can type a new subject.
    """
    combo = _SubjectCombo()
    combo.setEditable(True)
    combo.lineEdit().setPlaceholderText(tr("subject_new_placeholder"))
    names = list(names)
    if blank and names:
        combo.addItem("")
    combo.addItems(names)
    combo.refresh_empty_state()
    return combo


def make_year_combo(current: str | None) -> QComboBox:
    """Editable school-year combo (A3): the row's year plus the years
    around it — anything else can be typed, the column is free text
    («1405-1406»). With no stored year the combo starts blank (neighbour
    years are still listed), so saving an untouched row never stamps the
    current school year onto a file that had none."""
    from ..core.schoolyear import current_school_year
    chosen = latin_digits(current) if current and str(current).strip() else None
    try:
        base = int(chosen[:4]) if chosen else int(current_school_year()[:4])
    except ValueError:
        base = int(current_school_year()[:4])
        chosen = chosen or current_school_year()
    middle = chosen if chosen else current_school_year()
    combo = QComboBox()
    combo.setEditable(True)
    # Digits follow the active language; every read goes through
    # latin_digits (the column itself stores «1405-1406» in Latin).
    for y in (f"{base - 1}-{base}", middle, f"{base + 1}-{base + 2}"):
        combo.addItem(num(y))
    combo.setCurrentText(num(chosen) if chosen else "")
    return combo


def _set_spinbox_value(spin: QSpinBox, value) -> None:
    """Clamp an untrusted catalog value into a QSpinBox's 32-bit range.

    A hand-edited or corrupted catalog can hold chapter/lesson beyond
    Qt's signed-int range; QSpinBox.setValue would raise OverflowError
    and open a crash dialog on the edit/classify screen.
    """
    try:
        number = int(value or 0)
    except (TypeError, ValueError, OverflowError):
        number = spin.minimum()
    spin.setValue(max(spin.minimum(), min(spin.maximum(), number)))


def make_spinbox(minimum: int = 0, maximum: int = 40, special_value: str = "—") -> QSpinBox:
    """A number field that renders ۰-۹ in the Persian UI."""
    spin = _PersianSpinBox()
    spin.setRange(minimum, maximum)
    if special_value and minimum == 0:
        spin.setSpecialValueText(special_value)
    if i18n.language() == "fa":
        spin.setLocale(QLocale(QLocale.Persian, QLocale.Iran))
        spin.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
    return spin


def package_metas(zip_path) -> dict:
    """A5: {path under files/: manifest entry} for a verified درس‌پک.

    The import worker matches each extracted file by its path relative
    to the extracted files/ folder; arc names carry the «001 - » prefix,
    so duplicate display names can never collide. Callers verify the
    package first (read_manifest raises on a ZIP without a manifest).
    """
    entries = manifest_core.read_manifest(zip_path)
    return {entry["path"].removeprefix("files/"): entry for entry in entries}


def latin_pin_text(pin) -> str:
    """A share PIN as Latin digits — phones only accept those, and
    the InfoBar text must stay copyable exactly as typed."""
    return str(pin)


def pick_lan_url(urls) -> str | None:
    """D3: the first URL a phone can reach — never a loopback one."""
    from urllib.parse import urlparse
    for url in urls:
        if (urlparse(url).hostname or "") not in ("127.0.0.1", "localhost",
                                                  "::1"):
            return url
    return None


def qr_svg_bytes(url: str) -> bytes:
    """D3: the share URL as a QR-code SVG (pure Python — the `qrcode`
    package, registered in docs/dependencies.md). The QR itself is path
    data with no text, so the URL is embedded as a <title>: the SVG
    stays self-describing and the tests can pin its content."""
    import io

    import qrcode
    import qrcode.image.svg          # needed before the factory resolves
    img = qrcode.make(url, image_factory=qrcode.image.svg.SvgPathImage)
    buf = io.BytesIO()
    img.save(buf)
    svg = buf.getvalue().decode("utf-8")
    if url not in svg:
        svg = svg.replace("</svg>", f"<title>{url}</title></svg>")
    return svg.encode("utf-8")


def save_feedback(parent, payload: dict) -> None:
    """Persist one feedback entry (in-app form → feedback.jsonl).

    `payload` is the full dict from build_feedback_payload — the same
    shape the online endpoint receives, so the local file is a complete
    mirror of what was (or could not be) sent. The mirror lives in the
    per-user app-data folder, never in the library root. Raises OSError
    on a failing disk; the caller (the dialog) decides how to tell the
    user.
    """
    root = _feedback_dir(parent)
    if root is None:
        raise OSError("no feedback storage folder")
    root.mkdir(parents=True, exist_ok=True)
    target = root / "feedback.jsonl"
    with open(target, "a", encoding="utf-8") as f:
        f.write(json.dumps(payload, ensure_ascii=False) + "\n")


MAX_MESSAGE_CHARS = 2000
MAX_CONTACT_CHARS = 120


def _lib_root(parent):
    """The folder where a dialog's sidecar files live, or None when the
    caller is a bare test double with no library."""
    try:
        return Path(parent.lib.root)
    except (AttributeError, TypeError):
        return None


def _feedback_dir(parent):
    """Folder for the feedback queue/draft/mirror files.

    They live in the per-user app-data folder
    (``feedback_config.feedback_storage_dir``), outside the library, so
    a shared/exported library never carries plaintext feedback. On
    first use, files an older build left in the library root are
    migrated here once (marker-guarded, see
    ``feedback_config.migrate_feedback_storage``); the library root is
    only the fallback when the app-data folder cannot be used.
    """
    try:
        from ..feedback_config import (feedback_storage_dir,
                                       migrate_feedback_storage)
    except ImportError:
        return _lib_root(parent)
    try:
        dest = Path(feedback_storage_dir())
        lib_root = _lib_root(parent)
        if lib_root is not None and dest.resolve() != lib_root.resolve():
            migrate_feedback_storage(lib_root)
        return dest
    except Exception:
        return _lib_root(parent)


# Payloads currently being posted, process-wide: closing and reopening
# the feedback dialog while a send is in flight must never start a
# second POST of the same payload.
_IN_FLIGHT_FEEDBACK: set = set()


def _feedback_payload_signature(payload: dict) -> str:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True,
                      default=str)


def _fallback_endpoint_ok(url) -> bool:
    """Pre-integration endpoint validation: https anywhere, http on
    loopback only, no embedded credentials (mirrors the integrated
    feedback_config validation)."""
    from urllib.parse import urlsplit
    if not isinstance(url, str) or not url.strip() or len(url) > 2048:
        return False
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return False
    if parts.username or parts.password:
        return False
    if parts.scheme == "https":
        return bool(parts.hostname)
    if parts.scheme == "http":
        return (parts.hostname or "").lower() in (
            "localhost", "127.0.0.1", "::1")
    return False


def _json_read(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None                      # missing or corrupt == absent


# --- the unsent queue (feedback_pending.json) -----------------------------

def load_pending(parent) -> list:
    """Feedback entries queued for sending: [{"payload": …, "mirrored":
    …}]. An entry goes in when the user submits and only leaves when a
    POST really got a 2xx — so detached Wi-Fi retries cleanly later,
    from the same dialog, without writing the entry to feedback.jsonl
    twice."""
    root = _feedback_dir(parent)
    if root is None:
        return []
    data = _json_read(root / "feedback_pending.json")
    if not isinstance(data, list):
        return []
    # A partially-written or hand-edited queue can hold non-dict
    # elements; callers index ["payload"] on them and would crash on
    # dialog open. Keep only well-shaped entries. Entries marked
    # never-send (local-only submissions) are never offered for
    # sending, even if sending is enabled later.
    return [e for e in data
            if isinstance(e, dict) and isinstance(e.get("payload"), dict)
            and not e.get("never_send") and not e.get("local_only")
            and not e["payload"].get("never_send")]


def save_pending(parent, entries: list) -> bool:
    root = _feedback_dir(parent)
    if root is None:
        return False
    try:
        atomic_write_text(root / "feedback_pending.json",
                          json.dumps(entries, ensure_ascii=False))
        return True
    except OSError:
        return False


def queue_pending(parent, payload: dict, mirrored: bool = True,
                  never_send: bool = False) -> bool:
    """Append one submitted entry to the unsent queue. `mirrored`
    records whether the feedback.jsonl append actually worked, so a
    later successful send can re-do that mirror. `never_send` marks a
    local-only entry that must never be offered for sending."""
    entries = load_pending(parent)
    entry = {"payload": payload, "mirrored": bool(mirrored)}
    if never_send:
        entry["never_send"] = True
    entries.append(entry)
    return save_pending(parent, entries)


def drop_pending(parent, payload: dict) -> list:
    """Remove only the FIRST queued entry whose payload equals
    `payload` (two identical submissions are two entries); returns
    what was removed (the caller re-mirrors any non-mirrored one)."""
    entries = load_pending(parent)
    if not entries:
        return []
    try:
        from ..feedback_config import drop_one_pending
    except ImportError:
        remaining, removed = [], []
        for entry in entries:
            if not removed and entry.get("payload") == payload:
                removed.append(entry)
                continue
            remaining.append(entry)
    else:
        remaining = drop_one_pending(entries, payload)
        removed = [e for e in entries if e.get("payload") == payload][:1]
    if removed and not save_pending(parent, remaining):
        return []                        # disk still failing: try next time
    return removed


# --- the draft (feedback_draft.json) --------------------------------------

def load_draft(parent) -> dict:
    """What the user typed in the form before closing it; {} when none.
    Accidental close (or Cancel, or the X button) must never throw a
    partially written report away."""
    root = _feedback_dir(parent)
    if root is None:
        return {}
    data = _json_read(root / "feedback_draft.json")
    return data if isinstance(data, dict) else {}


def save_draft(parent, state: dict) -> bool:
    root = _feedback_dir(parent)
    if root is None:
        return False
    try:
        atomic_write_text(root / "feedback_draft.json",
                          json.dumps(state, ensure_ascii=False))
        return True
    except OSError:
        return False


def clear_draft(parent) -> None:
    root = _feedback_dir(parent)
    if root is None:
        return
    try:
        (root / "feedback_draft.json").unlink(missing_ok=True)
    except OSError:
        pass


def build_feedback_payload(rating: int, category: str, message: str,
                           contact: str) -> dict:
    """One dict per feedback entry — the same shape saved locally and
    POSTed online, so nothing is ever lost and the receiver gets one
    predictable schema."""
    from datetime import datetime
    from .. import __version__
    return {
        "app": "DarsPack",
        "version": __version__,
        "rating": rating if rating else None,
        "category": category,
        "message": message,
        "contact": contact,
        "sent_at": datetime.now().isoformat(timespec="seconds"),
    }


class FeedbackDialog(QDialog):
    """The «بازخورد» dialog the way apps actually do it: star rating,
    topic, message, optional contact.

    Nothing typed here can be lost:
    - the whole form is auto-saved as a draft (feedback_draft.json) as
      the user types and restored the next time the dialog opens;
    - the message has a visible character limit (free-hosted forms cap
      the body — the user finds out while typing, not in an error);
    - submit saves locally FIRST (a failure never loses feedback),
      queues the entry in feedback_pending.json, then posts in a
      background thread with the form kept open and «در حال ارسال…» on
      the button — so a double click cannot queue one entry twice;
    - a network failure (or a dead/absent endpoint) keeps the entry
      queued and offers «ارسال دوباره»; the same prompt fires next time
      the dialog opens for whatever was left unsent;
    - Cancel during a send is safe: the post continues in the main
      window, the queued entry retries on the next open."""

    def __init__(self, parent, settings: dict):
        super().__init__(parent)
        self.parent_window = parent
        self.settings = settings
        self.setWindowTitle(tr("btn_feedback"))
        self.rating = 0
        self._submitted = False          # a later hide must NOT re-draft
        self._posting = False
        self._chain_active = False       # sending older queued entries
        self._pending_prompted = False   # one «ارسال نشده؟» per dialog
        self._active_payload = None
        self._active_signature = None
        self._last_payload = None       # last queued entry (retry guard)
        self._posting_from_chain = False
        self._poster = None
        self._poster_thread = None
        self._poster_threads = []    # every poster thread this dialog started
        self._closed = False

        layout = QVBoxLayout(self)
        self.notice = QLabel("")          # «پیش‌نویسِ قبلی بازگردانده شد»
        self.notice.setObjectName("SuccessText")
        self.notice.hide()
        layout.addWidget(self.notice)
        layout.addWidget(QLabel(tr("fb_rating")))
        stars = QHBoxLayout()
        stars.setSpacing(10)
        stars.addStretch(1)
        self.star_buttons = []
        for i in range(1, 6):
            star = QPushButton("☆")
            star.setObjectName("Star")          # flat QSS toggle, not a blue box
            star.setCheckable(True)
            star.setFixedSize(40, 40)
            star.setIconSize(QSize(28, 28))
            star.setIcon(icons.icon("star", theme.PALETTE["muted"], 28))
            star.setCursor(Qt.PointingHandCursor)
            set_accessible(star, tr("fb_star").format(count=num(i)))
            star.clicked.connect(lambda checked, n=i: self._toggle_star(n))
            stars.addWidget(star)
            self.star_buttons.append(star)
        stars.addStretch(1)
        layout.addLayout(stars)

        layout.addWidget(QLabel(tr("fb_category")))
        self.category = QComboBox()
        for key in ("fb_cat_bug", "fb_cat_idea", "fb_cat_question",
                    "fb_cat_praise"):
            self.category.addItem(tr(key), key)
        layout.addWidget(self.category)

        msg_box = QVBoxLayout()
        msg_box.setContentsMargins(0, 0, 0, 0)
        msg_box.setSpacing(4)
        self.message = QTextEdit()
        self.message.setPlaceholderText(tr("feedback_placeholder"))
        self.message.setMinimumHeight(110)
        msg_box.addWidget(self.message)

        self.counter = QLabel("")
        self.counter.setObjectName("Counter")
        msg_box.addWidget(self.counter)
        layout.addLayout(msg_box)

        self.contact = QLineEdit()
        self.contact.setPlaceholderText(tr("fb_contact"))
        self.contact.setMaxLength(MAX_CONTACT_CHARS)
        self.contact.setLayoutDirection(Qt.LeftToRight)
        layout.addWidget(self.contact)
        set_accessible(self.message, tr("feedback_placeholder"))
        set_accessible(self.contact, tr("fb_contact"))

        # Where the message goes must be visible before sending: the
        # host is derived from the configured endpoint (or form URL),
        # so the label always names the real destination.
        self.destination_label = QLabel(self._destination_text())
        self.destination_label.setObjectName("DialogHint")
        self.destination_label.setWordWrap(True)
        layout.addWidget(self.destination_label)

        self.submit = QPushButton(tr("fb_submit"))
        self.submit.setObjectName("Primary")
        self.submit.setDefault(True)
        self.submit.clicked.connect(self._submit)
        cancel = QPushButton(tr("cancel"))
        cancel.setObjectName("Secondary")
        cancel.clicked.connect(self.reject)
        self.buttons = QHBoxLayout()
        self.buttons.addWidget(self.submit)
        self.buttons.addWidget(cancel)
        self.buttons.addStretch(1)
        layout.addLayout(self.buttons)

        # the debounced draft writer lives before the restore below, so
        # widget signal handlers can already call it
        self._draft_timer = QTimer(self)
        self._draft_timer.setSingleShot(True)
        self._draft_timer.setInterval(600)
        self._draft_timer.timeout.connect(self._flush_draft)

        draft = load_draft(parent)
        if draft:
            try:
                rating = int(draft.get("rating") or 0)
            except (TypeError, ValueError):
                rating = 0   # a corrupt draft must not crash the dialog
            self._set_stars(rating)
            key = draft.get("category")
            if key:
                idx = self.category.findData(key)
                if idx >= 0:
                    self.category.setCurrentIndex(idx)
            self.message.setPlainText(str(draft.get("message") or ""))
            self.contact.setText(str(draft.get("contact") or ""))
            self.notice.setText(tr("fb_draft_restored"))
            self.notice.show()

        self.message.textChanged.connect(self._on_message_changed)
        self.contact.textChanged.connect(self._schedule_draft)
        self.category.currentIndexChanged.connect(self._schedule_draft)
        self._on_message_changed()

        polish_dialog(self, 480)

    def showEvent(self, event) -> None:
        """Queue the «ارسال نشده؟» prompt ONLY once the dialog is really
        shown — queued, not inline, so exec()'s event loop picks it up
        after the dialog is on screen. A test that never shows the
        dialog can therefore never accidentally open the modal."""
        if not self._pending_prompted:
            self._pending_prompted = True
            # Pass the dialog as the timer's context object so the timer
            # is cancelled if the dialog is destroyed before it fires.
            # A parentless singleShot holds the bound method and would
            # call into the deleted C++ object.
            QTimer.singleShot(0, self, self._maybe_prompt_pending)
        super().showEvent(event)

    def _toggle_star(self, n: int) -> None:
        self._set_stars(0 if self.rating == n else n)

    def _set_stars(self, n: int) -> None:
        self.rating = n
        for i, star in enumerate(self.star_buttons, start=1):
            is_active = (i <= n)
            star.setChecked(is_active)
            star.setText("★" if is_active else "☆")
            star.setIcon(
                icons.icon("star-filled" if is_active else "star",
                           theme.PALETTE["accent"] if is_active else theme.PALETTE["muted"],
                           28)
            )
        self._schedule_draft()

    def _draft_state(self) -> dict:
        return {"rating": self.rating,
                "category": self.category.currentData(),
                "message": self.message.toPlainText(),
                "contact": self.contact.text()}

    def _schedule_draft(self, *_) -> None:
        self._draft_timer.start()

    def _flush_draft(self) -> None:
        if self._submitted:
            clear_draft(self.parent_window)     # sent: the draft is done
            return
        save_draft(self.parent_window, self._draft_state())

    def hideEvent(self, event) -> None:
        """Dialogs hide on accept, reject AND the window X — flush the
        draft on all three paths (or clear it after a submission)."""
        self._flush_draft()
        super().hideEvent(event)

    def _on_message_changed(self) -> None:
        """Live length counter: the online receiver caps the body, so
        the bubble must burst while typing, not at a server 413."""
        n = len(self.message.toPlainText())
        over = n > MAX_MESSAGE_CHARS
        self.counter.setText(tr("fb_limit").format(
            num(n), num(MAX_MESSAGE_CHARS)))
        self.counter.setStyleSheet("color:#e5484d;" if over else "")
        if not self._posting:
            self.submit.setEnabled(not over)

    def _endpoint(self) -> str:
        """The POST target, or "" for local-only saving.

        Integrated builds resolve through
        ``feedback_config.resolve_feedback_endpoint`` (explicit
        opt-in + endpoint validation). The local fallback mirrors it
        — an explicit ``feedback_enabled: false`` stays local and
        invalid endpoints are refused — and only differs for
        settings that predate the opt-in key.
        """
        from .. import feedback_config
        resolve = getattr(feedback_config,
                          "resolve_feedback_endpoint", None)
        if resolve is not None:
            return resolve(self.settings)
        settings = self.settings if isinstance(self.settings, dict) else {}
        if ("feedback_enabled" in settings
                and settings.get("feedback_enabled") is not True):
            return ""
        if "feedback_endpoint" in settings:
            endpoint = settings.get("feedback_endpoint")
        else:
            endpoint = feedback_config.FEEDBACK_ENDPOINT
        return endpoint if _fallback_endpoint_ok(endpoint) else ""

    def _form_url(self) -> str:
        from .. import feedback_config
        settings = self.settings if isinstance(self.settings, dict) else {}
        if "feedback_form_url" in settings:
            return str(settings.get("feedback_form_url") or "")
        return feedback_config.FEEDBACK_FORM_URL

    def _destination_text(self) -> str:
        """The disclosure line: what Submit will actually do — send to
        the endpoint host, offer the web form, or save locally only."""
        from urllib.parse import urlparse
        endpoint = self._endpoint()
        if endpoint:
            host = urlparse(endpoint).hostname
            if host:
                return tr("fb_destination").format(host=host)
        form_url = self._form_url()
        if form_url:
            host = urlparse(form_url).hostname
            if host:
                return tr("fb_destination_form").format(host=host)
        return tr("fb_local_only")

    def _submit(self) -> None:
        if self._posting:
            return                        # double click → one entry, not two
        text = self.message.toPlainText().strip()
        if not text:
            QMessageBox.information(self, tr("btn_feedback"),
                                    tr("fb_need_message"))
            return
        if len(text) > MAX_MESSAGE_CHARS:
            QMessageBox.warning(
                self, tr("btn_feedback"),
                tr("fb_too_long").format(num(MAX_MESSAGE_CHARS)))
            return
        payload = build_feedback_payload(
            self.rating, self.category.currentData(), text,
            self.contact.text().strip())

        if self._submitted and self._last_payload is not None:
            # Same entry again (retry after a failed send): re-post the
            # already-queued payload instead of saving/queueing a copy.
            same = all(self._last_payload.get(k) == payload.get(k)
                       for k in ("message", "contact", "category",
                                 "rating"))
            if same:
                if self._endpoint():
                    self._start_post(self._last_payload)
                return
            self._submitted = False     # edited text: a genuinely new entry

        try:
            save_feedback(self.parent_window, payload)  # local first
            mirrored = True
        except OSError:
            mirrored = False
        # Only a sendable submission enters the unsent queue: a
        # local-only entry must never be offered for sending later,
        # when the user happens to enable sending.
        if self._endpoint():
            queued = queue_pending(self.parent_window, payload,
                                   mirrored=mirrored)
        else:
            queued = True
        if not (mirrored or queued):
            # both writes failed: the entry would live nowhere, so keep
            # the dialog open with the text intact and explain
            QMessageBox.critical(self, tr("btn_feedback"),
                                 tr("fb_buffer_failed"))
            return
        self._submitted = True
        self._last_payload = payload
        self.submit.setEnabled(False)   # in flight: no second entry
        try:
            with self.parent_window.lib.conn:
                db.log(self.parent_window.lib.conn, "feedback",
                       payload["category"])
        except Exception:
            pass                          # the log must not sink feedback

        if self._endpoint():
            self._start_post(payload)
            return                        # dialog stays open while sending
        form_url = self._form_url()
        if form_url:
            button = QPushButton(tr("fb_open_form"))
            button.clicked.connect(
                lambda: QDesktopServices.openUrl(QUrl(form_url))
                or QMessageBox.warning(
                    self, tr("btn_feedback"), tr("err_open_failed")))
            self.buttons.replaceWidget(self.submit, button)
            self.submit.hide()
            button.show()
            QMessageBox.information(self, tr("btn_feedback"),
                                    tr("fb_saved_local"))
            return
        QMessageBox.information(self, tr("btn_feedback"), tr("fb_saved_local"))
        self.accept()

    # --- sending ------------------------------------------------------------

    def _start_post(self, payload: dict, from_chain: bool = False) -> None:
        endpoint = self._endpoint()
        if not endpoint:
            return
        signature = _feedback_payload_signature(payload)
        if signature in _IN_FLIGHT_FEEDBACK:
            return                    # already sending this exact payload
        _IN_FLIGHT_FEEDBACK.add(signature)
        self._active_signature = signature
        self._posting = True
        self._active_payload = payload
        self._posting_from_chain = from_chain
        self.submit.setEnabled(False)
        self.submit.setText(tr("fb_sending"))
        # The poster is a plain QObject on its own thread (see
        # workers.start_worker); the thread is parented to the MAIN
        # WINDOW, so closing this dialog must never delete a running
        # thread (the failed-send contract: the queued entry just
        # retries on the next open).
        poster = FeedbackPoster(endpoint, payload)
        self._poster = poster
        poster.done.connect(self._post_done)
        self._poster_thread = start_worker(poster,
                                           parent=self.parent_window)
        # Keep every poster thread, not just the latest: a pending
        # chain starts one poster per entry, and a thread whose only
        # handle was overwritten can be destroyed while still running
        # when the parent window goes away — destroying a running
        # QThread aborts the whole process.
        self._poster_threads.append(self._poster_thread)

    def _post_done(self, ok: bool) -> None:
        payload = self._active_payload
        from_chain = self._posting_from_chain
        self._posting = False
        self._active_payload = None
        if payload is not None:
            _IN_FLIGHT_FEEDBACK.discard(_feedback_payload_signature(payload))
        self._active_signature = None
        closed = getattr(self, "_closed", False)
        if not closed:
            self.submit.setText(tr("fb_submit"))
            self._on_message_changed()    # recompute counter + submit state
        if not ok:
            if closed:
                self._chain_active = False
                return
            if from_chain:
                self._chain_active = False
                QMessageBox.warning(self, tr("btn_feedback"),
                                    tr("fb_unsent_failed"))
            else:
                answer = QMessageBox.question(
                    self, tr("btn_feedback"), tr("fb_retry_failed"),
                    QMessageBox.Retry | QMessageBox.Close,
                    QMessageBox.Retry)
                if answer == QMessageBox.Retry:
                    self._start_post(payload)
            return
        clear_draft(self.parent_window)   # sent: the draft is done
        removed = drop_pending(self.parent_window, payload)
        for entry in removed:
            if not entry.get("mirrored"):
                try:                       # the jsonl mirror missed earlier
                    save_feedback(self.parent_window,
                                  entry["payload"])
                except OSError:
                    pass
        if closed:
            self._chain_active = False
            return
        if from_chain:
            self._send_next_pending()
        else:
            QMessageBox.information(self, tr("btn_feedback"),
                                    tr("fb_thanks_sent"))
            self.accept()

    def _maybe_prompt_pending(self) -> None:
        """Entries left queued from earlier (failing Wi-Fi…) get one
        «اکنون ارسال شود؟» as the dialog opens."""
        entries = load_pending(self.parent_window)
        if not entries or not self._endpoint():
            return
        text = (tr("fb_unsent_one_prompt") if len(entries) == 1 else
                tr("fb_unsent_prompt").format(num(len(entries))))
        answer = QMessageBox.question(
            self, tr("btn_feedback"), text,
            QMessageBox.Yes | QMessageBox.No, QMessageBox.Yes)
        if answer == QMessageBox.Yes:
            self._chain_active = True
            self._send_next_pending()

    def _send_next_pending(self) -> None:
        if not self._chain_active or self._posting:
            return
        entries = load_pending(self.parent_window)
        if not entries:
            self._chain_active = False
            QMessageBox.information(self, tr("btn_feedback"),
                                    tr("fb_all_sent"))
            return
        self._start_post(entries[0]["payload"], from_chain=True)

    def reject(self) -> None:
        self._closed = True
        super().reject()

    def closeEvent(self, event) -> None:
        self._closed = True
        super().closeEvent(event)


def downloads_dir() -> str:
    """The user's Downloads folder, where downloaded جزوه usually land.

    Falls back to the home folder, then to "" (Qt's own default), if the
    path cannot be resolved or does not exist.
    """
    for loc in (QStandardPaths.DownloadLocation, QStandardPaths.HomeLocation):
        path = QStandardPaths.writableLocation(loc)
        if path and Path(path).is_dir():
            return path
    return ""


def paths_from_mime(mime) -> list:
    """Local file/folder paths carried by a drop or the clipboard.

    Shared by drag-and-drop and Ctrl+V, so both feed the same import path.
    """
    if mime is None or not mime.hasUrls():
        return []
    return [u.toLocalFile() for u in mime.urls() if u.isLocalFile()]


class ImportDialog(QDialog):
    """Pick files or a folder; import runs in a background worker."""

    def __init__(self, parent):
        super().__init__(parent)
        self.setWindowTitle(tr("import_title"))
        self.parent_window = parent
        self.setAcceptDrops(True)

        layout = QVBoxLayout(self)
        layout.setSpacing(14)

        header_frame = QFrame()
        header_frame.setObjectName("BannerCard")
        header_lay = QVBoxLayout(header_frame)
        header_lay.setContentsMargins(16, 12, 16, 12)
        header_lay.setSpacing(4)
        title_lbl = QLabel(tr("import_title"))
        title_lbl.setObjectName("DialogTitle")
        hint_lbl = QLabel(tr("import_hint"))
        hint_lbl.setObjectName("DialogHint")
        hint_lbl.setWordWrap(True)
        header_lay.addWidget(title_lbl)
        header_lay.addWidget(hint_lbl)
        layout.addWidget(header_frame)

        drop_zone = QFrame()
        drop_zone.setObjectName("DropZone")
        dz_lay = QVBoxLayout(drop_zone)
        dz_lay.setContentsMargins(16, 18, 16, 18)
        dz_lay.setSpacing(8)
        dz_icon = QLabel()
        dz_icon.setAlignment(Qt.AlignCenter)
        dz_icon.setPixmap(icons.tinted_pixmap("upload", theme.PALETTE["accent"], 28))
        dz_lbl = QLabel(tr("import_drop_hint"))
        dz_lbl.setObjectName("DialogHint")
        dz_lbl.setAlignment(Qt.AlignCenter)
        dz_lbl.setWordWrap(True)
        dz_lay.addWidget(dz_icon)
        dz_lay.addWidget(dz_lbl)
        layout.addWidget(drop_zone)

        pick_files = QPushButton(tr("import_pick_files"))
        pick_files.setObjectName("Primary")
        pick_files.setIcon(icons.icon("file-text", theme.PALETTE["on_accent"], 18))
        pick_files.setIconSize(QSize(18, 18))
        pick_files.setFixedHeight(theme.scaled_int(38))

        pick_folder = QPushButton(tr("import_pick_folder"))
        pick_folder.setObjectName("Secondary")
        pick_folder.setIcon(icons.icon("folder-open", theme.PALETTE["text"], 18))
        pick_folder.setIconSize(QSize(18, 18))
        pick_folder.setFixedHeight(theme.scaled_int(38))

        row = QHBoxLayout()
        row.setSpacing(10)
        row.addWidget(pick_files)
        row.addWidget(pick_folder)
        layout.addLayout(row)

        self.keep = QCheckBox(tr("import_keep"))
        layout.addWidget(self.keep)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        cancel_btn = QPushButton(tr("cancel"))
        cancel_btn.setObjectName("Secondary")
        cancel_btn.setFixedHeight(theme.scaled_int(36))
        cancel_btn.clicked.connect(self.reject)
        btn_row.addWidget(cancel_btn)
        layout.addLayout(btn_row)

        pick_files.clicked.connect(self._pick_files)
        pick_folder.clicked.connect(self._pick_folder)
        polish_dialog(self, 480)

    def dragEnterEvent(self, event) -> None:
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            event.ignore()

    def dropEvent(self, event) -> None:
        paths = paths_from_mime(event.mimeData())
        if paths:
            event.acceptProposedAction()
            self._start(paths)
        else:
            event.ignore()

    def keyPressEvent(self, event) -> None:
        """Ctrl+V pastes files/folders copied in Explorer.

        Why: copying a file and pasting it is as common as dragging it.
        The clipboard carries the same file URLs as a drop, so the paths
        go through the very same _start() as drag-and-drop; there is no
        second import path. Folders work too (the importer walks them).
        """
        if event.matches(QKeySequence.Paste):
            paths = paths_from_mime(QApplication.clipboard().mimeData())
            if paths:
                self._start(paths)
            return
        super().keyPressEvent(event)

    def _pick_files(self) -> None:
        paths, _ = QFileDialog.getOpenFileNames(
            self, tr("import_title"), downloads_dir())
        if paths:
            self._start(paths)

    def _pick_folder(self) -> None:
        path = QFileDialog.getExistingDirectory(
            self, tr("import_title"), downloads_dir())
        if path:
            self._start([path])

    def _start(self, paths) -> None:
        if self.parent_window.run_import_worker(
                paths, self.keep.isChecked()) is False:
            # The parent refused (an import is already running): stay
            # open with the picked paths intact instead of silently
            # dropping them, and never start a second import.
            QMessageBox.warning(self, tr("import_title"),
                                tr("import_running_busy"))
            return
        self.accept()


def _parent_filtered_ids(parent) -> list:
    """Full filtered file ids from the owner window when it can answer
    (``filtered_file_ids``); bare parents fall back to their loaded
    rows (the test-double contract)."""
    getter = getattr(parent, "filtered_file_ids", None)
    if callable(getter):
        try:
            return list(getter())
        except Exception:
            pass
    return [r["id"] for r in getattr(parent, "last_rows", []) or []]


class ExportDialog(QDialog):
    """Export selected files or the whole current filter as a درس‌پک."""

    def __init__(self, parent, selected_ids: list):
        super().__init__(parent)
        self.parent_window = parent
        self.selected_ids = selected_ids
        self.setWindowTitle(tr("export_title"))

        layout = QVBoxLayout(self)
        layout.setSpacing(12)

        header = QFrame()
        header.setObjectName("BannerCard")
        h_lay = QHBoxLayout(header)
        h_lay.setContentsMargins(14, 10, 14, 10)
        h_lay.setSpacing(12)
        h_icon = QLabel()
        h_icon.setPixmap(icons.tinted_pixmap("package", theme.PALETTE["accent"], 26))
        h_lay.addWidget(h_icon)
        h_text = QVBoxLayout()
        h_text.setSpacing(3)
        h_title = QLabel(tr("export_title"))
        h_title.setObjectName("DialogTitle")
        h_sub = QLabel(tr("export_header_sub"))
        h_sub.setObjectName("DialogHint")
        h_sub.setWordWrap(True)
        h_text.addWidget(h_title)
        h_text.addWidget(h_sub)
        h_lay.addLayout(h_text, 1)
        layout.addWidget(header)

        # Opening this dialog must never run a full-catalog search on
        # the UI thread: the scope button counts the rows already
        # loaded, and the FULL filtered set is resolved only when
        # the user actually exports (_export with file_ids=None).
        filtered_ids = [r["id"] for r in
                        getattr(parent, "last_rows", []) or []]
        self._filtered_ids = filtered_ids
        btn_selected = QPushButton(
            tr("export_scope_selected").format(num(len(selected_ids))))
        btn_filtered = QPushButton(
            tr("export_scope_filtered").format(num(len(filtered_ids))))
        btn_selected.setEnabled(bool(selected_ids))
        btn_filtered.setEnabled(bool(filtered_ids))
        btn_selected.setObjectName("Primary" if selected_ids else "Secondary")
        btn_filtered.setObjectName("Secondary" if selected_ids else "Primary")
        btn_selected.setFixedHeight(theme.scaled_int(38))
        btn_filtered.setFixedHeight(theme.scaled_int(38))
        btn_selected.setIcon(icons.icon(
            "package",
            theme.PALETTE["on_accent"] if selected_ids else theme.PALETTE["muted"],
            16,
        ))
        btn_filtered.setIcon(icons.icon(
            "download",
            theme.PALETTE["text"] if selected_ids else theme.PALETTE["on_accent"],
            16,
        ))
        layout.addWidget(btn_selected)
        layout.addWidget(btn_filtered)

        btn_box = QHBoxLayout()
        btn_box.addStretch(1)
        btn_cancel = QPushButton(tr("cancel"))
        btn_cancel.setObjectName("Secondary")
        btn_cancel.clicked.connect(self.reject)
        btn_box.addWidget(btn_cancel)
        layout.addLayout(btn_box)

        set_accessible(btn_selected, btn_selected.text())
        set_accessible(btn_filtered, btn_filtered.text())
        btn_selected.clicked.connect(lambda: self._export(selected_ids))
        btn_filtered.clicked.connect(lambda: self._export(None))
        polish_dialog(self, 480)

    def _export(self, file_ids) -> None:
        if file_ids is None:
            # Filtered scope chosen: resolve the FULL filtered set
            # now (the dialog itself never searches at open time).
            file_ids = _parent_filtered_ids(self.parent_window)
            self._filtered_ids = file_ids
        if not file_ids:
            return
        old_thread = getattr(self, "_pkg_thread", None)
        if old_thread is not None and old_thread.isRunning():
            QMessageBox.information(self, tr("export_title"),
                                    tr("op_in_progress"))
            return
        default = f"darspack-{datetime.now():%Y%m%d-%H%M}.zip"
        path, _ = QFileDialog.getSaveFileName(
            self, tr("export_title"), default, "ZIP (*.zip)")
        if not path:
            return
        path = ensure_zip_suffix(path)
        # M24: zipping runs in a worker — the old direct call froze the
        # whole window on a big package, with no progress and no cancel.
        self._pkg_worker = PackageWorker(
            str(self.parent_window.lib.root), "export", path, file_ids)
        progress = PackageProgressDialog(self, tr("export_title"),
                                         tr("pkg_exporting"))
        # Kept on self so the bound-method done handler below can find
        # them: a lambda connected to a worker signal runs in the
        # WORKER's thread (PySide6 routes a bare callable to the sender
        # object's thread), so a lambda would touch dialogs off the UI
        # thread and hang the modal progress dialog.
        self._pkg_progress = progress
        self._pkg_path = path
        self._pkg_worker.progress.connect(progress.set_progress)
        self._pkg_worker.done.connect(self._export_finished)
        self._pkg_thread = start_worker(self._pkg_worker, parent=self)
        progress.exec()

    def _export_finished(self, result: dict) -> None:
        progress = self._pkg_progress
        path = self._pkg_path
        if progress is not None:      # already closed by Esc / cancel
            progress.accept()
        # The worker deletes itself when its thread finishes — drop the
        # references now, while the object is still alive.
        self._pkg_worker = None
        self._pkg_thread = None
        self._pkg_progress = None
        self._pkg_path = None
        if result.get("cancelled"):
            return            # stay open so the user can retry
        if "error" in result:
            QMessageBox.critical(self, tr("export_title"), result["error"])
            return
        info = result["info"]
        lib = self.parent_window.lib
        try:
            with lib.conn:
                db.log(lib.conn, "export", f"{info['count']} files → {path}")
        except sqlite3.OperationalError:
            pass
        QMessageBox.information(
            self, tr("export_title"),
            tr("export_done").format(num(info["count"]), info["manifest_sha256"][:16]))
        self.accept()

    def reject(self) -> None:
        _stop_pkg_thread(self)
        super().reject()

    def closeEvent(self, event) -> None:
        _stop_pkg_thread(self)
        super().closeEvent(event)


def _stop_pkg_thread(dialog) -> None:
    """Cancel and join a still-running package worker before its parent
    dialog goes away. Qt aborts the whole process (qFatal "QThread:
    Destroyed while thread is still running") if a child thread outlives
    the dialog that owns it."""
    worker = getattr(dialog, "_pkg_worker", None)
    thread = getattr(dialog, "_pkg_thread", None)
    if worker is not None:
        try:
            worker.cancel()
        except RuntimeError:          # C++ object already deleted
            pass
    if thread is not None:
        try:
            if thread.isRunning():
                thread.quit()
                if not thread.wait(5000) and thread.isRunning():
                    # Cancel only bites at the next progress callback, so
                    # one large file can outlast any wait — and an
                    # unbounded wait() froze the GUI for that whole file.
                    # Destroying a running QThread aborts the process
                    # (qFatal): unparent and park it instead (see
                    # LINGERING_THREADS in workers.py).
                    thread.setParent(None)
                    LINGERING_THREADS.append(thread)
        except RuntimeError:
            pass


def _file_exists(conn, fid: int) -> bool:
    """True while the file row is still in the catalog. Dialogs check it
    before writing tags: with foreign keys ON, tagging a row deleted
    meanwhile raises sqlite3.IntegrityError."""
    return conn.execute("SELECT 1 FROM files WHERE id=?",
                        (fid,)).fetchone() is not None


def _save_tags(conn, fid: int, text: str) -> None:
    """Replace a file's tags with the comma/«،»-separated text field.

    Shared by the classify and metadata save paths — one definition of
    what a tag field means (B12).
    """
    conn.execute("DELETE FROM file_tags WHERE file_id=?", (fid,))
    for tag in text.replace(",", "،").split("،"):
        tag = tag.strip()
        if not tag:
            continue
        tag_id = db.get_or_create(conn, "tags", tag)
        if tag_id is not None:
            conn.execute(
                "INSERT OR IGNORE INTO file_tags(file_id, tag_id) VALUES (?,?)",
                (fid, tag_id))


KIND_VALUES = ("جزوه", "نمونه‌سوال", "کاربرگ", "تکلیف", "سایر")

# Canonical (stored) kind -> i18n display key, so the picker follows the
# active language while the catalog keeps the Persian value.
KIND_KEYS = {"جزوه": "kind_note", "نمونه‌سوال": "kind_exam",
             "کاربرگ": "kind_worksheet", "تکلیف": "kind_homework",
             "سایر": "kind_other"}


def _kind_display(canonical: str) -> str:
    key = KIND_KEYS.get(canonical)
    return tr(key) if key else canonical


def _resolve_kind_text(text: str) -> str | None:
    """Canonical kind for user-typed text in either language."""
    resolved = db.resolve_kind(text)
    if resolved is not None:
        return resolved
    for canonical, key in KIND_KEYS.items():
        for lang in ("fa", "en"):
            if tr(key, lang) == text:
                return canonical
    return None


def _combo_kind_value(combo) -> str:
    """The canonical kind a kind combo currently holds ("" when blank).

    Item data carries the canonical value; typed text goes through the
    resolver (both languages) and anything else is returned as typed so
    legacy values survive validation untouched.
    """
    text = (combo.currentText() or "").strip()
    if not text:
        return ""
    idx = combo.currentIndex()
    if idx >= 0:
        data = combo.itemData(idx)
        if isinstance(data, str) and data:
            return data
    return _resolve_kind_text(text) or text


def make_kind_combo(current: str | None) -> QComboBox:
    """Kind picker that preserves a stored value outside the ready list.

    The combo is editable (a legacy/out-of-vocabulary kind stays
    visible as-is instead of resetting to the first entry); saving
    validates a CHANGED value against the core kind resolver. With no
    stored kind it starts blank, so an untouched save never stamps the
    default kind onto the file.
    """
    combo = QComboBox()
    combo.setEditable(True)
    for canonical in KIND_VALUES:
        combo.addItem(_kind_display(canonical), canonical)
    current = (current or "").strip()
    if not current:
        combo.setCurrentText("")
        return combo
    canonical = _resolve_kind_text(current)
    if canonical is not None:
        idx = combo.findData(canonical)
        if idx >= 0:
            combo.setCurrentIndex(idx)
            return combo
    if current not in KIND_VALUES:
        combo.addItem(current, current)
    combo.setCurrentText(_kind_display(current) if current in KIND_KEYS
                         else current)
    return combo


def validated_kind(text: str, original: str | None) -> str | None:
    """Canonical kind for saving, or None when the user typed an
    unlisted kind. An unchanged stored value is preserved as-is; an
    empty value keeps the original (or "" when there never was one)."""
    text = (text or "").strip()
    original = (original or "").strip()
    if not text:
        return original
    if text == original:
        return text
    resolved = _resolve_kind_text(text)
    if resolved is not None:
        return resolved
    if original and _resolve_kind_text(original) == _resolve_kind_text(text):
        return original
    return None


def _metadata_snapshot(lib, file_id: int, fallback_row=None) -> dict:
    """The row as this dialog first saw it (drift-detection baseline).

    Uses the row the caller already queried whenever one was given (no
    per-file re-query loop); the core ``file_metadata`` reader is only
    a fallback for callers that did not query.
    """
    if fallback_row is not None:
        try:
            return dict(fallback_row)
        except (TypeError, ValueError):
            pass
    getter = getattr(lib, "file_metadata", None)
    if callable(getter):
        try:
            snapshot = getter(file_id)
        except Exception:
            snapshot = None
        if isinstance(snapshot, dict):
            return snapshot
    return {}


def _parse_tag_text(text: str) -> list:
    """Tag field text -> cleaned list (duplicates collapse, first wins)."""
    tags, seen = [], set()
    for raw in (text or "").replace(",", "،").split("،"):
        tag = raw.strip()
        if tag and tag not in seen:
            seen.add(tag)
            tags.append(tag)
    return tags


def _more_line(count: int) -> str:
    return tr("more_items").format(count=num(count))


def _changed_expected(snapshot: dict, values: dict) -> tuple[dict, dict]:
    """(changed fields, expected baseline) for a metadata update.

    Only fields whose new value differs from the open-time snapshot
    are sent, and `expected` carries the snapshot value for exactly
    those fields — a concurrent edit then raises instead of being
    silently overwritten. A non-canonical legacy kind is never put
    in `expected` (its cleaned form would false-positive as drift).
    """
    changed, expected = {}, {}
    for field, new_value in values.items():
        old_value = snapshot.get(field)
        if field == "kind":
            new_cmp = db.resolve_kind(new_value) or new_value
            old_cmp = db.resolve_kind(old_value) or old_value
            if new_cmp == old_cmp:
                continue
            changed[field] = new_value
            if old_cmp == old_value:
                expected[field] = old_value
            continue
        if new_value != old_value:
            changed[field] = new_value
            expected[field] = old_value
    return changed, expected


def _metadata_update_error_text(exc: Exception) -> str:
    """Localized text for a core metadata-update refusal: concurrent
    drift gets its own sentence, validation failures the generic
    invalid-value one. The core message itself is never shown."""
    if "رکورد" in str(exc):
        return tr("err_changed_elsewhere")
    return tr("err_invalid_value")


class ClassifyDialog(QDialog):
    """Review the info of freshly imported files (بازبینی اطلاعات).

    Categorizing IS the app's main job, so after every import this
    dialog asks for each new file's subject / chapter / kind, pre-filled
    from the filename heuristic. Saving is one bulk update; «بعداً»
    leaves files unclassified (the «بدون درس» filter finds them again).
    """

    def __init__(self, parent, lib, file_ids: list, prefills: dict | None = None):
        """prefills (A5): {file_id: {"subject": str, "tags": [str]}} from a
        درس‌پک manifest — overrides the filename heuristic for those ids.
        Content detection (opt-in) adds chapter/lesson/kind and a
        `confidence` map to the same dict; every value stays a
        suggestion, and saving still goes through the user's review."""
        super().__init__(parent)
        self.lib = lib
        # Set by _cancel_import: the batch was undone (files trashed), so
        # the caller reports that instead of a normal import-done.
        self.import_cancelled = False
        self.cancelled_count = 0
        self.cancel_failed_count = 0
        # Paging state: only one page of editor widgets exists at a
        # time, so a huge import batch cannot freeze the dialog.
        self._page_values: dict[int, dict] = {}   # fid → edited values
        self._initial_values: dict[int, dict] = {}  # fid → as-first-shown
        self._discard_confirmed = False
        self._page = 0
        self.rows = []                            # (file_id, widgets) page
        self.setWindowTitle(tr("classify_title"))
        # M22: an id may have vanished between the import and this dialog
        # (second instance, or a phone delete while sharing) — drop the
        # missing ones instead of crashing on a None row below. If all
        # are gone the dialog simply shows an empty table.
        # One query for the whole batch: the rows are needed for the table
        # anyway, so this doubles as the existence check (B11).
        rows_by_id = {}
        if file_ids:
            ids = list(file_ids)
            for start in range(0, len(ids), 500):
                chunk = ids[start:start + 500]
                marks = ",".join("?" * len(chunk))
                for row in lib.conn.execute(
                        f"""SELECT f.*, s.name AS subject_name
                            FROM files f
                            LEFT JOIN subjects s ON s.id=f.subject_id
                            WHERE f.id IN ({marks})""", chunk):
                    rows_by_id[row["id"]] = row
        file_ids = [fid for fid in file_ids if fid in rows_by_id]
        self._rows_by_id = rows_by_id
        self._open_snapshot = {
            fid: _metadata_snapshot(lib, fid, rows_by_id[fid])
            for fid in rows_by_id}
        # Tag snapshot for the drift guard, from one bulk query (not a
        # per-file loop): which tags each file had when the dialog opened.
        self._open_tags: dict[int, list] = {fid: [] for fid in rows_by_id}
        if rows_by_id:
            all_ids = list(rows_by_id)
            for start in range(0, len(all_ids), 500):
                chunk = all_ids[start:start + 500]
                marks = ",".join("?" * len(chunk))
                for trow in lib.conn.execute(
                        f"""SELECT ft.file_id AS fid, t.name AS name
                            FROM file_tags ft JOIN tags t ON t.id=ft.tag_id
                            WHERE ft.file_id IN ({marks}) ORDER BY t.name""",
                        chunk):
                    self._open_tags.setdefault(trow["fid"], []).append(
                        trow["name"])
        self._defaults_cache: dict[int, dict] = {}
        self._touched_fields: set = set()
        self._prefills = prefills or {}
        self._all_ids = list(file_ids)
        self._names: dict[int, str] = {
            fid: rows_by_id[fid]["original_name"] for fid in file_ids}
        self.resize(1120, max(360, min(580, 230 + len(file_ids) * 46)))

        headers = [tr("col_name"), tr("meta_subject"), tr("meta_chapter"),
                   tr("meta_kind"), tr("meta_lesson"),
                   tr("meta_year"), tr("meta_tags_col")]
        self.table = QTableWidget(0, len(headers))
        self.table.setObjectName("InlineEditTable")
        # The header's square top corners must follow the table frame's
        # rounded corners instead of poking out past them.
        theme.rounded_table_corners(self.table)
        self.table.setFocusPolicy(Qt.ClickFocus)
        self.table.setHorizontalHeaderLabels(headers)
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(theme.scaled_int(46))
        self.table.setShowGrid(False)
        self.table.setAlternatingRowColors(True)
        self.table.setSelectionMode(QTableWidget.NoSelection)
        # Columns are sized to fit at the design width; when the window
        # is narrower than that, horizontal scrolling must be available
        # instead of squeezing (or clipping) the editor columns.
        self.table.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.table.setItemDelegateForColumn(0, FileNameDelegate(self.table))
        header = self.table.horizontalHeader()
        header.setStretchLastSection(False)
        header.setSectionResizeMode(0, QHeaderView.Stretch)
        for col, width in ((1, 165), (2, 86), (3, 152),
                           (4, 86), (5, 150), (6, 160)):
            header.setSectionResizeMode(col, QHeaderView.Interactive)
            self.table.setColumnWidth(col, theme.scaled_int(width))
        name_align = Qt.AlignLeading | Qt.AlignVCenter
        for col in range(len(headers)):
            hi = self.table.horizontalHeaderItem(col)
            if hi is not None:
                hi.setTextAlignment(name_align if col == 0 else Qt.AlignCenter)
        self._scroller = enable_smooth_scroll(self.table)

        self._subjects = [r["name"] for r in lib.used_subjects()]
        self._hints = load_hints(lib.conn)       # one query, not one per file (B11)
        # The whole library vocabulary (like the importer and detect()),
        # not just the defaults, so custom subjects are suggested too.
        from ..core.suggest import active_subjects
        self._vocab = active_subjects([row["name"] for row in lib.conn.execute(
            "SELECT name FROM subjects ORDER BY name")])
        # Editor widgets are built per page by _build_page (called once
        # the buttons row exists); _default_values/_page_values carry
        # every file's values across pages.

        layout = QVBoxLayout(self)
        layout.setSpacing(10)

        banner = QFrame()
        banner.setObjectName("BannerCard")
        banner_layout = QVBoxLayout(banner)
        banner_layout.setContentsMargins(14, 10, 14, 10)
        banner_layout.setSpacing(4)
        title_lbl = QLabel(tr("classify_title"))
        title_lbl.setObjectName("DialogTitle")
        # When any row was guessed from the file's own text, say it in
        # the banner: the user should know why a value appeared without
        # them typing it.
        detected_any = any(
            isinstance(p, dict) and p.get("source") == "content"
            for p in (prefills or {}).values())
        hint_lbl = QLabel(tr("classify_detect_hint") if detected_any
                          else tr("classify_hint"))
        hint_lbl.setObjectName("DialogHint")
        hint_lbl.setWordWrap(True)
        banner_layout.addWidget(title_lbl)
        banner_layout.addWidget(hint_lbl)
        layout.addWidget(banner)

        # A2: bulk actions toolbar
        bulk_bar = QFrame()
        bulk_bar.setObjectName("BulkBar")
        bulk_layout = QHBoxLayout(bulk_bar)
        bulk_layout.setContentsMargins(12, 6, 12, 6)
        bulk_layout.setSpacing(8)

        bulk_caption = QLabel(tr("bulk_caption"))
        bulk_caption.setObjectName("Muted")
        bulk_caption.setStyleSheet("font-weight: 600;")
        bulk_layout.addWidget(bulk_caption)

        for attr, key in (("subject", "bulk_subject"),
                          ("chapter", "bulk_chapter"),
                          ("kind", "bulk_kind"),
                          ("lesson", "bulk_lesson")):
            btn = QPushButton(tr(key))
            btn.setObjectName("BulkBtn")
            # Narrow screens cap the dialog width and elide these labels;
            # the full action stays readable on hover.
            btn.setToolTip(btn.text())
            btn.clicked.connect(lambda _, a=attr: self._bulk_apply(a))
            bulk_layout.addWidget(btn)
        bulk_layout.addStretch(1)
        bulk_bar.setVisible(len(file_ids) > 1)
        layout.addWidget(bulk_bar)

        layout.addWidget(self.table)
        buttons = QHBoxLayout()
        buttons.setContentsMargins(0, 4, 0, 0)
        buttons.setSpacing(10)
        later = QPushButton(tr("classify_later"))
        later.setObjectName("Secondary")
        later.clicked.connect(self.reject)
        save = QPushButton(tr("classify_save"))
        save.setObjectName("Primary")
        save.setDefault(False)
        save.setAutoDefault(False)
        save.clicked.connect(self._save_all)
        # «بعداً» keeps the files for later classification; cancelling the
        # import is the other intent a user may have here — undo the batch
        # (files go to the trash, restorable) instead of keeping them.
        cancel_import = QPushButton(tr("classify_cancel_import"))
        cancel_import.setObjectName("Secondary")
        cancel_import.clicked.connect(self._cancel_import)
        buttons.addWidget(save)
        buttons.addWidget(later)
        buttons.addWidget(cancel_import)
        set_accessible(save, tr("classify_save"))
        set_accessible(later, tr("classify_later"))
        set_accessible(cancel_import, tr("classify_cancel_import"))
        buttons.addStretch(1)
        # Page controls: only PAGE_SIZE editor rows exist at a time.
        self._prev_btn = QPushButton("‹")
        self._prev_btn.setObjectName("Secondary")
        self._prev_btn.clicked.connect(lambda: self._goto_page(self._page - 1))
        self._page_label = QLabel("")
        self._page_label.setObjectName("DialogHint")
        self._next_btn = QPushButton("›")
        self._next_btn.setObjectName("Secondary")
        self._next_btn.clicked.connect(lambda: self._goto_page(self._page + 1))
        buttons.addWidget(self._prev_btn)
        buttons.addWidget(self._page_label)
        buttons.addWidget(self._next_btn)
        layout.addLayout(buttons)
        self._build_page(0)
        polish_dialog(self, 1100)

    # self.rows layout (positions 0–3 pinned by existing tests):
    # (file_id, subject, chapter, kind, lesson, year, tags)
    _BULK_INDEX = {"subject": 1, "chapter": 2, "kind": 3, "lesson": 4}
    _BULK_EMPTY = {"chapter": 0, "lesson": 0, "kind": "سایر"}
    PAGE_SIZE = 100        # editor rows built at once (freeze guard)

    # --- paging ---------------------------------------------------------
    # Values live in plain dicts between pages; widgets exist only for
    # the visible page. _default_values is the one place pre-fill
    # (stored row → manifest prefill → filename heuristic) is decided,
    # used when a page is first built and for pages never visited.

    def _default_values(self, fid: int) -> dict:
        cache = getattr(self, "_defaults_cache", None)
        if cache is None:
            cache = self._defaults_cache = {}
        if fid in cache:
            return dict(cache[fid])
        file_row = self._rows_by_id[fid]
        prefill = self._prefills.get(fid) or {}
        suggested = suggest(Path(file_row["original_name"]).stem,
                            subjects=self._vocab, learned=self._hints)
        # Blank defaults for NULL fields: an untouched row must not gain
        # the default kind or the current school year at save time.
        year = (latin_digits(str(file_row["school_year"]))
                if file_row["school_year"] else "")
        values = {
            "subject": (file_row["subject_name"] or prefill.get("subject")
                        or suggested["subject"] or ""),
            "chapter": (prefill.get("chapter") or file_row["chapter"]
                        or suggested["chapter"] or 0),
            "kind": (prefill.get("kind") or file_row["kind"]
                     or suggested["kind"] or ""),
            "lesson": (prefill.get("lesson") or file_row["lesson"]
                       or suggested["lesson"] or 0),
            "year": year,
            "tags": "، ".join(prefill.get("tags")
                              or list(self._open_tags.get(fid, []))),
        }
        cache[fid] = dict(values)
        return values

    @staticmethod
    def _widget_values(row) -> dict:
        _fid, subject, chapter, kind, lesson, year, tags = row
        return {
            "subject": subject.currentText().strip(),
            "chapter": chapter.value(),
            "kind": _combo_kind_value(kind),
            "lesson": lesson.value(),
            "year": latin_digits(year.currentText().strip()),
            "tags": tags.text(),
        }

    def _snapshot_page(self) -> None:
        for row in self.rows:
            self._page_values[row[0]] = self._widget_values(row)

    def _is_dirty(self) -> bool:
        self._snapshot_page()
        return any(self._page_values.get(fid) != self._initial_values[fid]
                   for fid in self._initial_values)

    def _page_count(self) -> int:
        return max(1, -(-len(self._all_ids) // self.PAGE_SIZE))

    def _goto_page(self, page: int) -> None:
        page = max(0, min(page, self._page_count() - 1))
        if page != self._page:
            self._build_page(page)

    def _build_page(self, page: int) -> None:
        self._snapshot_page()
        page = max(0, min(page, self._page_count() - 1))
        self._page = page
        start = page * self.PAGE_SIZE
        page_ids = self._all_ids[start:start + self.PAGE_SIZE]
        self.table.setRowCount(len(page_ids))
        self.rows = []
        for r, fid in enumerate(page_ids):
            file_row = self._rows_by_id[fid]
            values = self._page_values.get(fid) or self._default_values(fid)
            prefill = self._prefills.get(fid) or {}

            name_item = QTableWidgetItem(file_row["original_name"])
            name_item.setToolTip(file_row["original_name"])
            name_item.setFlags(name_item.flags() & ~Qt.ItemIsEditable)
            self.table.setItem(r, 0, name_item)

            subject = make_subject_combo(self._subjects, blank=True)
            subject.setCurrentText(values["subject"])
            subject_wrap = _wrap_table_widget(subject)
            self.table.setCellWidget(r, 1, subject_wrap)

            # Wide spinbox range: typed chapter/lesson numbers pass
            # through as-is instead of being silently clamped at 40.
            chapter = make_spinbox(0, 999)
            _set_spinbox_value(chapter, values["chapter"])
            chapter_wrap = _wrap_table_widget(chapter)
            self.table.setCellWidget(r, 2, chapter_wrap)

            kind = make_kind_combo(values["kind"])
            kind_wrap = _wrap_table_widget(kind)
            self.table.setCellWidget(r, 3, kind_wrap)

            lesson = make_spinbox(0, 999)
            _set_spinbox_value(lesson, values["lesson"])
            lesson_wrap = _wrap_table_widget(lesson)
            self.table.setCellWidget(r, 4, lesson_wrap)

            if prefill.get("source") == "content":
                confidence = prefill.get("confidence") or {}
                for field, widget, holder, shown in (
                        ("subject", subject, subject_wrap,
                         prefill.get("subject") == subject.currentText().strip()),
                        ("chapter", chapter, chapter_wrap,
                         prefill.get("chapter") == chapter.value()),
                        ("kind", kind, kind_wrap,
                         prefill.get("kind") == kind.currentText()),
                        ("lesson", lesson, lesson_wrap,
                         prefill.get("lesson") == lesson.value())):
                    score = confidence.get(field)
                    if not (shown and score):
                        continue
                    tip = tr("detect_tooltip").format(
                        tr(f"detect_conf_{confidence_band(score)}"))
                    widget.setToolTip(tip)
                    holder.setToolTip(tip)

            year = make_year_combo(values["year"] or None)
            self.table.setCellWidget(r, 5, _wrap_table_widget(year))

            tags_edit = QLineEdit()
            tags_edit.setPlaceholderText(tr("meta_tags_placeholder"))
            tags_edit.setText(values["tags"])
            self.table.setCellWidget(r, 6, _wrap_table_widget(tags_edit))

            # widget positions 0–3 are pinned by existing tests; the
            # newer fields go after them
            row = (fid, subject, chapter, kind, lesson, year, tags_edit)
            self.rows.append(row)
            if fid not in self._initial_values:
                self._initial_values[fid] = self._widget_values(row)
        if hasattr(self, "_page_label"):
            self._page_label.setText(tr("classify_page").format(
                page=num(page + 1), pages=num(self._page_count())))
            self._prev_btn.setEnabled(page > 0)
            self._next_btn.setEnabled(page < self._page_count() - 1)

    def _all_values(self) -> list:
        """(fid, values) for every file: edited pages from their
        widgets/snapshots, unvisited pages from their defaults."""
        self._snapshot_page()
        return [(fid, self._page_values.get(fid)
                 or self._default_values(fid)) for fid in self._all_ids]

    # --- discard guard ----------------------------------------------------

    def _confirm_discard(self) -> bool:
        if self._discard_confirmed or not self._is_dirty():
            return True
        answer = QMessageBox.question(
            self, self.windowTitle(), tr("classify_discard_confirm"),
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if answer == QMessageBox.Yes:
            self._discard_confirmed = True
            return True
        return False

    def reject(self) -> None:
        if not self._confirm_discard():
            return
        super().reject()

    def closeEvent(self, event) -> None:
        if not self._confirm_discard():
            event.ignore()
            return
        super().closeEvent(event)

    def _bulk_apply(self, attr: str) -> None:
        """A2: copy the first row's value onto rows where the field is
        still undecided — across the WHOLE batch, not just the visible
        page. «Undecided» = empty subject text, chapter/lesson 0 (this
        app's «none»), or kind «سایر» — a deliberate user choice is
        never overwritten. A no-op when the first row itself is
        undecided."""
        if not self.rows:
            return
        index = self._BULK_INDEX[attr]
        source = self.rows[0][index]
        if attr == "subject":
            value = source.currentText().strip()
        elif attr == "kind":
            value = source.currentText()
        else:
            value = source.value()
        if value == self._BULK_EMPTY.get(attr, ""):
            return                     # first row undecided → nothing to copy
        stored_value = _combo_kind_value(source) if attr == "kind" \
            else value

        def undecided(current) -> bool:
            if attr == "subject":
                return not str(current or "").strip()
            if attr == "kind":
                return current in ("", None, "سایر")
            return not current

        self._snapshot_page()
        for fid in self._all_ids:
            current_values = self._page_values.get(fid)
            if current_values is None:
                current_values = dict(self._default_values(fid))
            else:
                current_values = dict(current_values)
            if undecided(current_values.get(attr)):
                current_values[attr] = stored_value
                self._page_values[fid] = current_values
        # Sync the visible page's widgets from the updated values.
        for row in self.rows:
            widget = row[index]
            if attr == "subject":
                if not widget.currentText().strip():
                    widget.setCurrentText(value)
            elif attr == "kind":
                if widget.currentText() == self._BULK_EMPTY["kind"] \
                        or not widget.currentText().strip():
                    widget.setCurrentText(value)
            else:                      # chapter / lesson spinboxes
                if widget.value() == self._BULK_EMPTY[attr]:
                    _set_spinbox_value(widget, value)

    def _learn_tokens(self, fid: int, subject_name: str,
                      subject_keys: set[str]) -> None:
        """A4: remember the class's naming habits — each filename token
        (≥3 chars, not itself a subject name) votes token→subject. Only
        the next import's PRE-FILL gets smarter; nothing is auto-applied.

        `subject_keys` is the subject table's match keys, computed once
        per save by `_save_all` instead of once per file (B12).
        """
        name = self._names.get(fid)
        if not name:
            return
        for token in match_key(Path(name).stem).split():
            if len(token) >= 3 and token not in subject_keys:
                learn_hint(self.lib.conn, token, subject_name)

    def _save_all(self) -> None:
        conn = self.lib.conn
        all_values = self._all_values()
        # Validate kinds before writing anything: a changed kind must
        # resolve to a library kind; an unchanged stored value is
        # preserved as-is (see validated_kind).
        for fid, values in all_values:
            original = self._rows_by_id[fid]["kind"]
            if validated_kind(values["kind"], original) is None:
                QMessageBox.warning(
                    self, self.windowTitle(), tr("err_kind_not_allowed"))
                return
        subject_keys = {match_key(r["name"])
                        for r in conn.execute("SELECT name FROM subjects")}
        update_atomic = getattr(self.lib,
                                "update_files_metadata_atomic", None)
        if callable(update_atomic):
            self._save_all_atomic(update_atomic, all_values, subject_keys)
            return
        update = getattr(self.lib, "update_file_metadata", None)
        if callable(update):
            self._save_all_via_core(update, all_values, subject_keys)
            return
        skipped = 0
        try:
            with conn:
                for fid, values in all_values:
                    # A file deleted while this dialog was open (trash, web
                    # client, another instance) is skipped, not a crash.
                    if not _file_exists(conn, fid):
                        skipped += 1
                        continue
                    name = values["subject"].strip()
                    subject_id = (db.get_or_create(conn, "subjects", name)
                                  if name else None)
                    kind_value = validated_kind(
                        values["kind"], self._rows_by_id[fid]["kind"])
                    conn.execute(
                        """UPDATE files SET subject_id=?, chapter=?, kind=?,
                           lesson=?, school_year=? WHERE id=?""",
                        (subject_id, values["chapter"] or None,
                         kind_value, values["lesson"] or None,
                         latin_digits(values["year"]) or None, fid))
                    if name:
                        self._learn_tokens(fid, name, subject_keys)
                    _save_tags(conn, fid, values["tags"])
                db.log(conn, "classify",
                       f"{len(all_values) - skipped} files")
        except sqlite3.IntegrityError:
            QMessageBox.warning(self, self.windowTitle(), tr("err_file_gone"))
            return
        except sqlite3.OperationalError:
            QMessageBox.warning(self, self.windowTitle(), tr("err_db_busy"))
            return
        if skipped:
            QMessageBox.information(self, self.windowTitle(), tr("err_file_gone"))
        self._discard_confirmed = True
        self.accept()

    def _save_all_atomic(self, apply_atomic, all_values,
                         subject_keys) -> None:
        """Save the whole classify batch in ONE core transaction.

        Every entry is validated by the core before anything is
        written, subjects/tags are created inside that transaction,
        and tags ride along with their own drift guard — an invalid
        or drifted row anywhere leaves the whole batch unwritten, so
        the dialog can simply be fixed and saved again."""
        conn = self.lib.conn
        entries = []
        learned = []
        skipped = 0
        for fid, values in all_values:
            if not _file_exists(conn, fid):
                skipped += 1
                continue
            snapshot = self._open_snapshot.get(fid, {})
            kind_value = validated_kind(
                values["kind"], self._rows_by_id[fid]["kind"]) or None
            new_values = {
                "chapter": values["chapter"] or None,
                "kind": kind_value,
                "lesson": values["lesson"] or None,
                "school_year": latin_digits(values["year"]) or None,
            }
            changed, expected = _changed_expected(snapshot, new_values)
            entry = {
                "file_id": fid,
                "values": changed,
                "expected": expected,
                "tags": _parse_tag_text(values["tags"]),
                "expected_tags": list(self._open_tags.get(fid, [])),
            }
            name = values["subject"].strip()
            if name != (snapshot.get("subject_name") or ""):
                entry["subject_name"] = name
                expected["subject_id"] = snapshot.get("subject_id")
            entries.append(entry)
            if name:
                learned.append((fid, name))
        try:
            apply_atomic(entries)
        except KeyError:
            QMessageBox.warning(self, self.windowTitle(),
                                tr("err_file_gone"))
            self.reject()
            return
        except ValueError as exc:
            QMessageBox.warning(self, self.windowTitle(),
                                _metadata_update_error_text(exc))
            return
        except sqlite3.OperationalError:
            QMessageBox.warning(self, self.windowTitle(), tr("err_db_busy"))
            return
        except sqlite3.IntegrityError:
            QMessageBox.warning(self, self.windowTitle(), tr("err_file_gone"))
            self.reject()
            return
        # Hint learning is suggestion-only bookkeeping: it runs after
        # the save commits and must never undo or block it.
        try:
            with conn:
                for fid, name in learned:
                    self._learn_tokens(fid, name, subject_keys)
                db.log(conn, "classify",
                       f"{len(all_values) - skipped} files")
        except sqlite3.Error:
            pass
        if skipped:
            QMessageBox.information(self, self.windowTitle(),
                                    tr("err_file_gone"))
        self._discard_confirmed = True
        self.accept()

    def _save_all_via_core(self, update, all_values, subject_keys) -> None:
        """Save through Library.update_file_metadata when the core
        offers it: only changed fields are sent, with the open-time
        snapshot as `expected`, so a concurrent edit surfaces as a
        reopen message instead of a silent overwrite."""
        conn = self.lib.conn
        skipped = 0
        try:
            for fid, values in all_values:
                if not _file_exists(conn, fid):
                    skipped += 1
                    continue
                name = values["subject"].strip()
                subject_id = (db.get_or_create(conn, "subjects", name)
                              if name else None)
                kind_value = validated_kind(
                    values["kind"], self._rows_by_id[fid]["kind"]) or None
                new_values = {
                    "subject_id": subject_id,
                    "chapter": values["chapter"] or None,
                    "kind": kind_value,
                    "lesson": values["lesson"] or None,
                    "school_year": latin_digits(values["year"]) or None,
                }
                changed, expected = _changed_expected(
                    self._open_snapshot.get(fid, {}), new_values)
                try:
                    update(fid, expected=expected, **changed)
                except KeyError:
                    skipped += 1
                    continue
                with conn:
                    if name:
                        self._learn_tokens(fid, name, subject_keys)
                    _save_tags(conn, fid, values["tags"])
            with conn:
                db.log(conn, "classify",
                       f"{len(all_values) - skipped} files")
        except ValueError as exc:
            QMessageBox.warning(self, self.windowTitle(),
                                _metadata_update_error_text(exc))
            return
        except sqlite3.OperationalError:
            QMessageBox.warning(self, self.windowTitle(), tr("err_db_busy"))
            return
        if skipped:
            QMessageBox.information(self, self.windowTitle(), tr("err_file_gone"))
        self._discard_confirmed = True
        self.accept()

    def _cancel_import(self) -> None:
        """Undo this import batch: move its files to the trash (restorable
        from there) and close without saving. Distinct from «بعداً»,
        which keeps the files and only postpones classifying them."""
        if not self._all_ids:
            self._discard_confirmed = True
            self.reject()
            return
        answer = QMessageBox.question(
            self, tr("classify_cancel_import"),
            tr("classify_cancel_confirm").format(num(len(self._all_ids))),
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if answer != QMessageBox.Yes:
            return
        trashed = failed = 0
        for fid in self._all_ids:
            try:
                self.lib.move_to_trash(fid)
            except (OSError, KeyError, sqlite3.OperationalError):
                failed += 1         # one locked file must not abort the rest
                continue
            trashed += 1
        if trashed:
            try:
                with self.lib.conn:
                    db.log(self.lib.conn, "import_cancel", f"{trashed} files")
            except sqlite3.OperationalError:
                pass
        self.import_cancelled = True
        self.cancelled_count = trashed
        self.cancel_failed_count = failed
        self._discard_confirmed = True
        if failed:
            QMessageBox.warning(
                self, tr("classify_cancel_import"),
                tr("classify_cancel_partial").format(
                    trashed=num(trashed), failed=num(failed)))
        self.reject()


class VerifyReportDialog(QDialog):
    """Show a درس‌پک verification report; optionally import its contents."""

    def __init__(self, parent, path, report, library, offer_import=False):
        super().__init__(parent)
        self.parent_window = parent
        self.path, self.report = path, report
        self.setWindowTitle(tr("btn_verify"))
        layout = QVBoxLayout(self)
        layout.setSpacing(12)

        header = QFrame()
        header.setObjectName("BannerCard")
        h_lay = QHBoxLayout(header)
        h_lay.setContentsMargins(14, 10, 14, 10)
        h_lay.setSpacing(12)
        h_icon = QLabel()
        h_icon.setPixmap(icons.tinted_pixmap(
            "circle-check" if report.ok else "triangle-alert",
            theme.PALETTE["success"] if report.ok else theme.PALETTE["danger"],
            26,
        ))
        h_lay.addWidget(h_icon)
        h_text = QVBoxLayout()
        h_text.setSpacing(4)
        h_title = QLabel(tr("verify_header_title"))
        h_title.setObjectName("DialogTitle")
        file_row = QHBoxLayout()
        file_row.setContentsMargins(0, 0, 0, 0)
        file_row.setSpacing(6)
        h_sub = QLabel(tr("verify_file_label"))
        h_sub.setObjectName("DialogHint")
        fn_lbl = FileNameLabel(Path(str(path)).name)
        fn_lbl.setToolTip(str(path))
        file_row.addWidget(h_sub)
        file_row.addWidget(fn_lbl, 1)
        h_text.addWidget(h_title)
        h_text.addLayout(file_row)
        h_lay.addLayout(h_text, 1)
        layout.addWidget(header)

        body = QFrame()
        body.setObjectName("SuccessCard" if report.ok else "DangerCard")
        b_lay = QVBoxLayout(body)
        b_lay.setContentsMargins(14, 12, 14, 12)
        b_lay.setSpacing(8)
        if report.ok:
            label = QLabel(tr("verify_ok"))
            label.setWordWrap(True)
            label.setObjectName("SuccessText")
            label.setTextInteractionFlags(Qt.TextSelectableByMouse)
            b_lay.addWidget(label)
        else:
            head_err = QLabel(f"<b>{tr('verify_problems')}</b>")
            head_err.setStyleSheet(f"color: {theme.PALETTE['danger']};")
            b_lay.addWidget(head_err)
            scroll = QScrollArea()
            scroll.setWidgetResizable(True)
            scroll.setFrameShape(QFrame.NoFrame)
            scroll.setMaximumHeight(220)
            inner = QWidget()
            inner_lay = QVBoxLayout(inner)
            inner_lay.setContentsMargins(0, 0, 0, 0)
            inner_lay.setSpacing(4)
            for prob in report.problems:
                p_lbl = QLabel(f"• {prob}")
                p_lbl.setWordWrap(True)
                p_lbl.setStyleSheet(f"color: {theme.PALETTE['error_text']};")
                p_lbl.setTextInteractionFlags(Qt.TextSelectableByMouse)
                inner_lay.addWidget(p_lbl)
            inner_lay.addStretch(1)
            scroll.setWidget(inner)
            enable_smooth_scroll(scroll)
            b_lay.addWidget(scroll)
            bad_hint = QLabel(tr("verify_bad_hint"))
            bad_hint.setObjectName("DialogHint")
            bad_hint.setWordWrap(True)
            b_lay.addWidget(bad_hint)
        layout.addWidget(body)

        try:
            with library.conn:
                db.log(library.conn, "verify",
                       f"{'ok' if report.ok else len(report.problems)} problems — {path}")
        except sqlite3.OperationalError:
            pass
        if report.ok and offer_import:
            btn = QPushButton(tr("pkg_import_btn"))
            btn.setObjectName("Primary")
            btn.setFixedHeight(theme.scaled_int(38))
            btn.setIcon(icons.icon("download", theme.PALETTE["on_accent"], 16))
            btn.clicked.connect(self._import_contents)
            layout.addWidget(btn)
        polish_dialog(self, 520)

    def _import_contents(self) -> None:
        """Import through the core package path, on the import worker.

        The worker re-verifies the archive at import time, stages
        only the manifest members, re-hashes the staged copies and
        imports them under the manifest display names with manifest
        note/teacher/date restore and duplicate blank-filling — so
        the bytes imported are exactly the bytes verified, even if
        the file at this path changed since the report was shown.
        Extra members, case-colliding members and dangerous suffixes
        never reach the catalog. The report dialog closes as soon as
        the worker starts; its progress dialog (on the main window)
        owns cancel from there.
        """
        if getattr(self.parent_window, "_import_busy", False) or (
                getattr(self.parent_window, "_worker_thread", None) is not None
                and self.parent_window._worker_thread.isRunning()):
            QMessageBox.information(self, self.windowTitle(), tr("import_running_busy"))
            return
        # Cheap manifest read (no extraction, no hashing): an archive
        # with no manifest entries has nothing to import, so say so
        # before starting a worker.
        try:
            metas = package_metas(self.path)
        except Exception:
            metas = {}
        if not metas:
            QMessageBox.information(self, self.windowTitle(), tr("pkg_empty"))
            return
        started = self.parent_window.run_import_worker(
            [], package_path=str(self.path))
        if started is False:
            QMessageBox.information(self, self.windowTitle(),
                                    tr("import_running_busy"))
            return
        self.accept()

    def reject(self) -> None:
        _stop_pkg_thread(self)
        super().reject()

    def closeEvent(self, event) -> None:
        _stop_pkg_thread(self)
        super().closeEvent(event)


class DuplicatesDialog(QDialog):
    """Read-only flag view of R1/R2/R3 groups. Double-click searches the name."""

    def __init__(self, parent, groups_by_tab: dict):
        super().__init__(parent)
        self.parent_window = parent
        self.setWindowTitle(tr("btn_dups"))
        self.resize(700, 420)
        tabs = QTabWidget()
        tabs.tabBar().setUsesScrollButtons(False)
        clean_sub_keys = ("dups_clean_sub1", "dups_clean_sub2", "dups_clean_sub3")
        for tab_idx, (title, groups) in enumerate(groups_by_tab.items()):
            if not groups:
                empty_card = QFrame()
                empty_card.setStyleSheet("QFrame { background: transparent; border: none; }")
                e_lay = QVBoxLayout(empty_card)
                e_lay.setContentsMargins(20, 40, 20, 40)
                e_lay.setAlignment(Qt.AlignCenter)
                ic_lbl = QLabel()
                ic_lbl.setAlignment(Qt.AlignCenter)
                ic_lbl.setPixmap(icons.tinted_pixmap("circle-check", theme.PALETTE["success"], 36))
                msg_lbl = QLabel(tr("dups_clean_msg"))
                msg_lbl.setObjectName("DialogTitle")
                msg_lbl.setAlignment(Qt.AlignCenter)
                sub_key = clean_sub_keys[tab_idx] if tab_idx < len(clean_sub_keys) else "dups_clean_sub"
                sub_lbl = QLabel(tr(sub_key))
                sub_lbl.setObjectName("DialogHint")
                sub_lbl.setWordWrap(True)
                sub_lbl.setAlignment(Qt.AlignCenter)
                e_lay.addWidget(ic_lbl)
                e_lay.addSpacing(8)
                e_lay.addWidget(msg_lbl)
                e_lay.addWidget(sub_lbl)
                tabs.addTab(empty_card, f"{title} ({num(0)})")
            else:
                listing = QListWidget()
                enable_smooth_scroll(listing)
                for group in groups:
                    names = " ، ".join(
                        i18n.bidi_filename(r["original_name"]) for r in group.rows)
                    # Labels/details come from the active language
                    # table, never the core's Persian strings.
                    if tab_idx == 0:
                        label_txt = tr("dups_tab1")
                        try:
                            first_size = group.rows[0]["size_bytes"] \
                                if group.rows else 0
                        except (KeyError, TypeError, IndexError):
                            first_size = 0
                        wasted = (len(group.rows) - 1) * (first_size or 0) \
                            if group.rows else 0
                        detail_txt = tr("dups_detail_exact").format(
                            count=num(len(group.rows)), size=num(wasted))
                    elif tab_idx == 1:
                        label_txt = tr("dups_tab2")
                        detail_txt = tr("dups_detail_version")
                    elif tab_idx == 2:
                        label_txt = tr("dups_tab3")
                        detail_txt = tr("dups_detail_rename")
                    else:
                        label_txt = group.label_fa
                        detail_txt = persian_digits(group.detail_fa) \
                            if i18n.language() == "fa" else group.detail_fa
                    item = QListWidgetItem(f"[{label_txt}] {names}\n    {detail_txt}")
                    # The first row's id rides along so the jump never
                    # has to parse the rendered display text back.
                    first_id = group.rows[0]["id"] if group.rows else None
                    if first_id is not None:
                        item.setData(Qt.UserRole, first_id)
                    listing.addItem(item)
                listing.itemDoubleClicked.connect(self._jump)
                listing.itemActivated.connect(self._jump)
                tabs.addTab(listing, f"{title} ({num(len(groups))})")
        layout = QVBoxLayout(self)
        layout.addWidget(tabs)

        btn_box = QHBoxLayout()
        btn_box.addStretch()
        close_btn = QPushButton(tr("close"))
        close_btn.setObjectName("Secondary")
        close_btn.clicked.connect(self.accept)
        btn_box.addWidget(close_btn)
        layout.addLayout(btn_box)
        polish_dialog(self, 700)

    def _jump(self, item) -> None:
        """Jump to the item's first file: resolve its name by id in
        the catalog (the visible rows may be filtered/capped), clear
        the owner's filters so the file cannot hide behind them,
        then search its name."""
        file_id = item.data(Qt.UserRole)
        parent = self.parent_window
        name = None
        if file_id is not None:
            conn = getattr(getattr(parent, "lib", None), "conn", None)
            if conn is not None:
                try:
                    row = conn.execute(
                        "SELECT original_name FROM files WHERE id=?",
                        (file_id,)).fetchone()
                except Exception:
                    row = None
                if row is not None:
                    name = row[0]
            if name is None:
                for row in getattr(parent, "last_rows", []) or []:
                    try:
                        if row["id"] == file_id:
                            name = row["original_name"]
                            break
                    except (KeyError, TypeError, IndexError):
                        continue
        if name is None:
            # Fallback: item text: "[label] name1 ، name2\n    detail"
            body = item.text().split("] ", 1)[1] \
                if "] " in item.text() else item.text()
            name = body.splitlines()[0].split(" ، ", 1)[0].strip()
            name = name.translate(
                str.maketrans("", "", "\u200f\u2066\u2067\u2068\u2069"))
        clear_filters = getattr(parent, "_clear_all_filters", None)
        if callable(clear_filters):
            clear_filters()
        if hasattr(parent, "search_box"):
            parent.search_box.setText(name)
        self.accept()


class MetadataDialog(QDialog):
    """Edit one file's subject/chapter/kind/tags/note."""

    def __init__(self, parent, lib, file_id: int):
        super().__init__(parent)
        self.lib, self.file_id = lib, file_id
        self.setWindowTitle(tr("meta_title"))
        # joins so the dialog can show the current subject's NAME
        # instead of a bare id
        self.row = lib.conn.execute(
            """SELECT f.*, s.name AS subject_name
               FROM files f
               LEFT JOIN subjects s ON s.id = f.subject_id
               WHERE f.id=?""", (file_id,)).fetchone()
        if self.row is None:
            # M22: fail fast with a clear error instead of crashing on
            # self.row["..."] below. Callers check first (MainWindow.
            # edit_metadata) and show "no longer in the library".
            raise ValueError(f"File id {file_id} not found in catalog")
        self._open_snapshot = _metadata_snapshot(lib, file_id, self.row)

        self.subject = make_subject_combo(
            r["name"] for r in lib.used_subjects())
        self.subject.setCurrentText(self.row["subject_name"] or "")

        # Wide range: typed values pass through instead of clamping.
        self.chapter = make_spinbox(0, 999)         # 0 = no chapter
        _set_spinbox_value(self.chapter, self.row["chapter"])

        self.kind = make_kind_combo(self.row["kind"])

        # A3b: درس (lesson) is a separate number from فصل (chapter) —
        # either, both, or neither may be set (design decision).
        self.lesson = make_spinbox(0, 999)
        _set_spinbox_value(self.lesson, self.row["lesson"])

        self.year = make_year_combo(self.row["school_year"])

        self.tags = QLineEdit()
        tag_names = [t["name"] for t in lib.conn.execute(
            """SELECT t.name FROM tags t JOIN file_tags ft ON ft.tag_id=t.id
               WHERE ft.file_id=?""", (file_id,))]
        self.tags.setText("، ".join(tag_names))
        self._open_tags = list(tag_names)

        self.note = QLineEdit(self.row["note"] or "")
        self.note.setPlaceholderText(tr("meta_note_placeholder"))

        save = QPushButton(tr("ok"))
        save.setObjectName("Primary")
        save.setDefault(True)
        save.clicked.connect(self._save)
        cancel = QPushButton(tr("cancel"))
        cancel.setObjectName("Secondary")
        cancel.clicked.connect(self.reject)

        form = QVBoxLayout(self)
        from .main_window import human_size, jalali_date
        header_card = QFrame()
        header_card.setObjectName("BannerCard")
        header_lay = QVBoxLayout(header_card)
        header_lay.setContentsMargins(14, 10, 14, 10)
        header_lay.setSpacing(3)
        fn_lbl = FileNameLabel(self.row['original_name'])
        fn_lbl.setObjectName("DialogTitle")
        fn_lbl.setToolTip(self.row['original_name'])
        sub_lbl = QLabel(
            f"{human_size(self.row['size_bytes'])} · "
            f"{num(jalali_date(self.row['imported_at']))}")
        sub_lbl.setObjectName("DialogHint")
        header_lay.addWidget(fn_lbl)
        header_lay.addWidget(sub_lbl)
        form.addWidget(header_card)
        self.tags.setPlaceholderText(tr("meta_tags_placeholder"))
        row_labels: list[QLabel] = []
        for label, widget in ((tr("meta_subject"), self.subject),
                              (tr("meta_chapter"), self.chapter),
                              (tr("meta_lesson"), self.lesson),
                              (tr("meta_kind"), self.kind),
                              (tr("meta_year"), self.year),
                              (tr("meta_tags_short"), self.tags),
                              (tr("meta_note"), self.note)):
            row = QHBoxLayout()
            lab = QLabel(label)
            row_labels.append(lab)
            set_accessible(widget, label, buddy=lab)
            widget.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
            row.addWidget(lab)
            row.addWidget(widget, 1)
            form.addLayout(row)
        _equalize_label_widths(row_labels)
        set_accessible(save, tr("ok"))
        buttons = QHBoxLayout()
        buttons.addWidget(save)
        buttons.addWidget(cancel)
        buttons.addStretch(1)
        form.addLayout(buttons)
        polish_dialog(self, 520)

    def _save(self) -> None:
        conn = self.lib.conn
        if not _file_exists(conn, self.file_id):
            QMessageBox.warning(self, self.windowTitle(), tr("err_file_gone"))
            self.reject()
            return
        kind_value = validated_kind(self.kind.currentText(),
                                    self.row["kind"])
        if kind_value is None:
            QMessageBox.warning(self, self.windowTitle(),
                                tr("err_kind_not_allowed"))
            return
        update = getattr(self.lib, "update_file_metadata", None)
        if callable(update):
            self._save_via_core(update, kind_value)
            return
        try:
            with conn:
                subject_text = self.subject.currentText().strip()
                subject_id = (db.get_or_create(conn, "subjects",
                                               subject_text)
                              if subject_text else None)
                if subject_text and subject_id is None:
                    # a name with no searchable text changes nothing
                    subject_id = self.row["subject_id"]
                chapter = self.chapter.value() or None
                conn.execute(
                    """UPDATE files SET subject_id=?, chapter=?, lesson=?,
                       kind=?, school_year=?, note=?
                       WHERE id=?""",
                    (subject_id, chapter, self.lesson.value() or None,
                     kind_value or None,
                     latin_digits(self.year.currentText().strip()) or None,
                     self.note.text(), self.file_id))
                _save_tags(conn, self.file_id, self.tags.text())
                db.log(conn, "edit_meta", f"id={self.file_id}")
        except sqlite3.IntegrityError:
            QMessageBox.warning(self, self.windowTitle(), tr("err_file_gone"))
            self.reject()
            return
        except sqlite3.OperationalError:   # e.g. "database is locked"
            QMessageBox.warning(self, self.windowTitle(), tr("err_db_busy"))
            return
        self.accept()

    def _save_via_core(self, update, kind_value) -> None:
        """Save changed fields through Library.update_file_metadata
        with the open-time snapshot as `expected`; a drift refusal
        tells the user to reopen instead of overwriting. The subject
        goes by name and the tags go in the same core call, so the
        core resolves/creates the subject inside its transaction and
        metadata+tags commit together or not at all."""
        new_values = {
            "chapter": self.chapter.value() or None,
            "lesson": self.lesson.value() or None,
            "kind": kind_value or None,
            "school_year": latin_digits(
                self.year.currentText().strip()) or None,
            "note": self.note.text(),
        }
        changed, expected = _changed_expected(
            self._open_snapshot, new_values)
        subject_text = self.subject.currentText().strip()
        snapshot_subject = self._open_snapshot.get("subject_name") or ""
        extra = {}
        if subject_text != snapshot_subject:
            extra["subject_name"] = subject_text
            expected["subject_id"] = self._open_snapshot.get("subject_id")
        try:
            update(self.file_id, expected=expected,
                   tags=_parse_tag_text(self.tags.text()),
                   expected_tags=list(
                       getattr(self, "_open_tags", [])),
                   **changed, **extra)
        except KeyError:
            QMessageBox.warning(self, self.windowTitle(), tr("err_file_gone"))
            self.reject()
            return
        except ValueError as exc:
            QMessageBox.warning(self, self.windowTitle(),
                                _metadata_update_error_text(exc))
            return
        except sqlite3.OperationalError:
            QMessageBox.warning(self, self.windowTitle(), tr("err_db_busy"))
            return
        except sqlite3.IntegrityError:
            QMessageBox.warning(self, self.windowTitle(), tr("err_file_gone"))
            self.reject()
            return
        self.accept()


class BulkEditDialog(QDialog):
    """«ویرایش گروهی»: one form applied to every selected file.

    Each field starts at «بدون تغییر»; only the fields the user touches
    are written. A bulk pass never blanks an existing value, and it never
    merges or removes files — the same flag-only spirit as everywhere.
    """

    def __init__(self, parent, lib, file_ids: list):
        super().__init__(parent)
        self.lib = lib
        self.file_ids = list(file_ids)
        self.setWindowTitle(tr("bulk_edit_title"))
        self.setMinimumWidth(480)
        self.resize(500, 360)
        none = tr("bulk_none")

        self.subject = QComboBox()
        self.subject.setEditable(True)
        self.subject.lineEdit().setPlaceholderText(tr("subject_new_placeholder"))
        self.subject.addItem(none)
        for r in lib.used_subjects():
            self.subject.addItem(r["name"])

        self.chapter = make_spinbox(0, 999)
        self.chapter.setSpecialValueText(none)

        self.lesson = make_spinbox(0, 999)
        self.lesson.setSpecialValueText(none)

        self.kind = QComboBox()
        self.kind.addItem(none)
        for k in ("جزوه", "نمونه‌سوال", "کاربرگ", "تکلیف", "سایر"):
            self.kind.addItem(k)

        self.year = QComboBox()
        self.year.setEditable(True)
        self.year.addItem(none)
        from ..core.schoolyear import current_school_year
        base = int(current_school_year()[:4])
        for y in (f"{base - 1}-{base}", current_school_year(),
                  f"{base + 1}-{base + 2}"):
            self.year.addItem(persian_digits(y))
        self.year.setCurrentIndex(0)

        # Select «بدون تغییر» automatically on focus so first typed key replaces it
        for combo in (self.subject, self.year):
            le = combo.lineEdit()
            if le is not None:
                le.installEventFilter(self)

        form = QVBoxLayout(self)
        header_card = QFrame()
        header_card.setObjectName("BannerCard")
        header_lay = QVBoxLayout(header_card)
        header_lay.setContentsMargins(14, 12, 14, 12)
        header_lay.setSpacing(4)
        title_lbl = QLabel(tr("bulk_edit_title"))
        title_lbl.setObjectName("DialogTitle")
        hint = QLabel(tr("bulk_edit_hint").format(
            count=num(len(self.file_ids))))
        hint.setObjectName("DialogHint")
        hint.setWordWrap(True)
        hint.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Minimum)
        header_lay.addWidget(title_lbl)
        header_lay.addWidget(hint)
        form.addWidget(header_card)
        row_labels: list[QLabel] = []
        for label, widget in ((tr("meta_subject"), self.subject),
                              (tr("meta_chapter"), self.chapter),
                              (tr("meta_lesson"), self.lesson),
                              (tr("meta_kind"), self.kind),
                              (tr("meta_year"), self.year)):
            row = QHBoxLayout()
            lab = QLabel(label)
            row_labels.append(lab)
            set_accessible(widget, label, buddy=lab)
            widget.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
            row.addWidget(lab)
            row.addWidget(widget, 1)
            form.addLayout(row)
        _equalize_label_widths(row_labels)
        buttons = QHBoxLayout()
        save = QPushButton(tr("ok"))
        save.setObjectName("Primary")
        save.setDefault(True)
        save.clicked.connect(self._apply)
        cancel = QPushButton(tr("cancel"))
        cancel.setObjectName("Secondary")
        cancel.clicked.connect(self.reject)
        buttons.addWidget(save)
        buttons.addWidget(cancel)
        buttons.addStretch(1)
        form.addLayout(buttons)
        polish_dialog(self, 520)
        self.adjustSize()
        self.resize(max(self.width(), 520), max(395, self.sizeHint().height()))

    def eventFilter(self, obj, event) -> bool:
        from PySide6.QtCore import QEvent
        if event.type() == QEvent.FocusIn and isinstance(obj, QLineEdit):
            if obj.text() == tr("bulk_none"):
                # Pass the line edit as the timer's context object so
                # the timer is cancelled if the dialog is destroyed
                # before it fires (same hazard as above).
                QTimer.singleShot(0, obj, obj.selectAll)
        return super().eventFilter(obj, event)

    def _chosen_values(self) -> tuple[dict, str, bool]:
        """(values, subject_name, subject_unusable) for the fields the
        user chose. A subject name with no searchable text (diacritics
        only) is reported by the caller and never reaches the core,
        where it would resolve to no subject at all."""
        none = tr("bulk_none")
        values: dict = {}
        if self.kind.currentIndex() > 0:
            values["kind"] = self.kind.currentText()
        if self.chapter.value():
            values["chapter"] = self.chapter.value()
        if self.lesson.value():
            values["lesson"] = self.lesson.value()
        year = latin_digits(self.year.currentText().strip())
        if year and year != none:
            values["school_year"] = year
        subject_name = self.subject.currentText().strip()
        subject_unusable = bool(
            subject_name and subject_name != none
            and not match_key(subject_name))
        return values, subject_name, subject_unusable

    def _apply(self) -> None:
        conn = self.lib.conn
        values, subject_name, subject_unusable = self._chosen_values()
        use_subject = bool(
            subject_name and subject_name != tr("bulk_none")
            and not subject_unusable)
        if subject_unusable:
            QMessageBox.warning(self, self.windowTitle(),
                                tr("bulk_subject_unchanged"))
        if not values and not use_subject:
            # nothing (usable) chosen → no write at all
            self.reject()
            return
        apply_atomic = getattr(self.lib,
                               "update_files_metadata_atomic", None)
        try:
            if callable(apply_atomic):
                entries = []
                for fid in self.file_ids:
                    entry = {"file_id": fid, "values": dict(values)}
                    if use_subject:
                        entry["subject_name"] = subject_name
                    entries.append(entry)
                apply_atomic(entries)
            else:
                with conn:
                    sets, params = [], []
                    if use_subject:
                        subject_id = db.get_or_create(
                            conn, "subjects", subject_name)
                        if subject_id is not None:
                            sets.append("subject_id=?")
                            params.append(subject_id)
                    for field in ("chapter", "lesson", "kind",
                                  "school_year"):
                        if field in values:
                            sets.append(f"{field}=?")
                            params.append(values[field])
                    if sets:
                        for fid in self.file_ids:
                            conn.execute(
                                f"UPDATE files SET "
                                f"{', '.join(sets)} WHERE id=?",
                                (*params, fid))
                        db.log(conn, "bulk_edit",
                               f"{len(self.file_ids)} files")
        except ValueError:
            # e.g. an overlong subject: the core validates the whole
            # batch before writing anything, so a retry is safe.
            QMessageBox.warning(self, self.windowTitle(),
                                tr("err_invalid_value"))
            return
        except sqlite3.OperationalError:
            # e.g. "database is locked" while a phone upload writes; the
            # transaction rolled back, so the user can simply retry.
            QMessageBox.warning(self, self.windowTitle(), tr("err_db_busy"))
            return
        self.accept()


class ToggleSwitch(QAbstractButton):
    """A compact on/off switch (حالت تیره); Qt has no switch widget.

    Painted from the live palette like the other custom painters, so it
    matches whichever theme the dialog was opened in. The knob slides
    between the two ends (a cheap float property animation); the state
    itself is the button's checked flag, never the animation.
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setCheckable(True)
        self.setCursor(Qt.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setFixedSize(46, 24)
        # 0.0 = knob at the off end, 1.0 = at the on end. Starts settled.
        self._knob_offset = 1.0 if self.isChecked() else 0.0
        self._knob_anim = QPropertyAnimation(self, b"knobOffset", self)
        self._knob_anim.setDuration(motion.DURATION_FAST)
        self._knob_anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self.toggled.connect(self._animate_knob)

    def get_knob_offset(self) -> float:
        return self._knob_offset

    def set_knob_offset(self, value: float) -> None:
        self._knob_offset = float(value)
        self.update()

    knobOffset = Property(float, get_knob_offset, set_knob_offset)

    def _animate_knob(self, on: bool) -> None:
        target = 1.0 if on else 0.0
        if not motion.animations_enabled():
            self.set_knob_offset(target)
            return
        self._knob_anim.stop()
        self._knob_anim.setStartValue(self._knob_offset)
        self._knob_anim.setEndValue(target)
        self._knob_anim.start()

    def sizeHint(self) -> QSize:
        return QSize(46, 24)

    def paintEvent(self, event) -> None:
        pal = theme.PALETTE
        enabled = self.isEnabled()
        on = self.isChecked()
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        track = QRectF(0.5, 0.5, self.width() - 1, self.height() - 1)
        radius = track.height() / 2
        if on:
            fill = pal["accent"] if enabled else pal["accent_soft"]
            border = pal["accent"] if enabled else pal["check_border"]
        else:
            fill = pal["surface_3"]
            border = pal["check_border"] if enabled else pal["border_soft"]
        painter.setPen(QPen(QColor(border), 1))
        painter.setBrush(QColor(fill))
        painter.drawRoundedRect(track, radius, radius)
        knob_d = track.height() - 6
        off_x = track.left() + 3
        on_x = track.right() - knob_d - 2
        x = off_x + (on_x - off_x) * self._knob_offset
        knob = QRectF(x, track.top() + 3, knob_d, knob_d)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(
            pal["on_accent"] if (on and enabled)
            else pal["muted"] if enabled else pal["faint"]))
        painter.drawEllipse(knob)
        if self.hasFocus():
            painter.setPen(QPen(QColor(pal["accent"]), 1.5))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRoundedRect(track.adjusted(2, 2, -2, -2), radius, radius)
        painter.end()


class SettingsDialog(QDialog):
    """Language, font size, library folder. Saved next to the catalog."""

    def __init__(self, parent, settings: dict, settings_path: Path):
        super().__init__(parent)
        self.settings, self.settings_path = settings, settings_path
        self.setWindowTitle(tr("settings_title"))

        self.lang = QComboBox()
        self.lang.addItem("فارسی", "fa")
        self.lang.addItem("English", "en")
        self.lang.setCurrentIndex(0 if settings.get("language", "fa") == "fa" else 1)

        self.font_size = make_spinbox(8, 18)
        self.font_size.setSuffix(" pt")
        try:
            _font_size = int(settings.get("font_size", 10))
        except (TypeError, ValueError, OverflowError):
            # OverflowError: json turns 1e400 into float("inf") and
            # int(inf) raises it (same gap as sanitize_settings in app.py)
            _font_size = 10  # damaged value (H5): fall back, don't crash
        self.font_size.setValue(max(8, min(18, _font_size)))

        # Colour theme = family + mode. The family combo lists the
        # registry groupings (theme.THEME_FAMILIES); the switch is the
        # mode and the checkbox hands control to the OS. The saved
        # palette is derived from these two, never stored separately.
        family, mode, follow = theme.theme_settings(settings)
        self.theme_family = QComboBox()
        for family_name in theme.THEME_FAMILIES:
            self.theme_family.addItem(
                tr(f"settings_family_{family_name}"), family_name)
        index = self.theme_family.findData(family)
        self.theme_family.setCurrentIndex(index if index >= 0 else 0)

        self.dark_mode = ToggleSwitch()
        set_accessible(self.dark_mode, tr("settings_dark_mode"))
        self.dark_mode.setChecked(mode == "dark")
        self.follow_system = QCheckBox(tr("settings_follow_system"))
        self.follow_system.setChecked(follow)
        self.follow_system.toggled.connect(self._on_follow_system)
        self._on_follow_system(follow)

        self.library = QLineEdit(str(settings.get("library", "")))
        self.library.setPlaceholderText(tr("settings_lib_placeholder"))
        # A long Windows path is LTR text in an RTL form: left-align it and
        # start at the first character, so the beginning is never scrolled
        # out of view. The tooltip always shows the full path.
        self.library.setLayoutDirection(Qt.LeftToRight)
        self.library.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        self.library.setCursorPosition(0)
        self.library.setToolTip(str(settings.get("library", "")))

        # Opt-in content detection (off by default). A plain checkbox:
        # the user must be able to find it and understand the cost —
        # import reads the first pages of each new file.
        self.detect = QCheckBox(tr("settings_detect"))
        self.detect.setChecked(bool(settings.get("detect_from_content", False)))

        browse = QPushButton()
        browse.setObjectName("Secondary")
        browse.setIcon(icons.icon("folder-open", theme.PALETTE["text"], 16))
        browse.setIconSize(QSize(16, 16))
        browse.setFixedSize(38, 36)
        browse.setToolTip(tr("import_pick_folder"))
        set_accessible(browse, tr("import_pick_folder"))
        browse.clicked.connect(self._browse)

        from .. import feedback_config
        ep = (settings["feedback_endpoint"] if "feedback_endpoint" in settings
              else feedback_config.FEEDBACK_ENDPOINT)
        fu = (settings["feedback_form_url"] if "feedback_form_url" in settings
              else feedback_config.FEEDBACK_FORM_URL)
        self.fb_endpoint = QLineEdit(str(ep or ""))
        self.fb_endpoint.setLayoutDirection(Qt.LeftToRight)
        self.fb_form_url = QLineEdit(str(fu or ""))
        self.fb_form_url.setLayoutDirection(Qt.LeftToRight)
        # Sending is opt-in: this switch is the only supported way to
        # turn it on (hand-editing settings.json also works, but the
        # dialog must offer the choice it saves).
        self.fb_enabled = QCheckBox(tr("settings_fb_enabled"))
        self.fb_enabled.setChecked(
            feedback_config.feedback_enabled(settings))

        save = QPushButton(tr("btn_save"))
        save.setObjectName("Primary")
        save.setDefault(True)
        save.clicked.connect(self._save)
        reset_btn = QPushButton(tr("settings_reset"))
        reset_btn.setObjectName("Ghost")
        reset_btn.clicked.connect(self._reset_defaults)
        cancel = QPushButton(tr("cancel"))
        cancel.setObjectName("Secondary")
        cancel.clicked.connect(self.reject)

        # The form lives in a scroll area so a small laptop screen can
        # never push the save/cancel row out of reach when the
        # «پیشرفته» section expands; the buttons stay pinned below.
        outer = QVBoxLayout(self)
        body = QWidget()
        body.setAutoFillBackground(False)
        form = QVBoxLayout(body)
        form.setContentsMargins(0, 0, 0, 0)
        form.setSpacing(10)
        body_scroll = QScrollArea()
        body_scroll.viewport().setAutoFillBackground(False)
        body_scroll.setObjectName("TabScrollArea")
        body_scroll.setWidgetResizable(True)
        body_scroll.setFrameShape(QFrame.NoFrame)
        body_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        body_scroll.setWidget(body)
        # setWidget re-enables auto-fill on the content, which would paint
        # the light palette window over the dark dialog (washed-out text
        # in screenshots); turn it back off and name the parts for QSS.
        body.setObjectName("DialogScrollBody")
        body.setAutoFillBackground(False)
        body_scroll.viewport().setObjectName("DialogScrollViewport")
        body_scroll.viewport().setAutoFillBackground(False)
        body_scroll.setMinimumHeight(300)
        outer.addWidget(body_scroll, 1)
        row_labels: list[QLabel] = []

        def add_row(label: str, widget: QWidget, *extra: QWidget) -> None:
            row = QHBoxLayout()
            lab = QLabel(label)
            row_labels.append(lab)
            set_accessible(widget, label, buddy=lab)
            row.addWidget(lab)
            widget.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
            row.addWidget(widget, 1)
            for other in extra:
                row.addWidget(other)
            form.addLayout(row)

        add_row(tr("settings_lang"), self.lang)
        add_row(tr("settings_font"), self.font_size)
        add_row(tr("settings_family"), self.theme_family)

        mode_row = QHBoxLayout()
        mode_label = QLabel(tr("settings_dark_mode"))
        row_labels.append(mode_label)
        mode_row.addWidget(mode_label)
        mode_row.addWidget(self.dark_mode)
        mode_row.addStretch(1)
        form.addLayout(mode_row)
        # Follow-system gets its own row: sharing a row with the switch
        # read as one combined control.
        form.addWidget(self.follow_system)

        library_row = QHBoxLayout()
        library_label = QLabel(tr("settings_lib"))
        row_labels.append(library_label)
        library_row.addWidget(library_label)
        self.library.setLayoutDirection(Qt.LeftToRight)
        library_row.addWidget(self.library, 1)
        library_row.addWidget(browse)
        form.addLayout(library_row)
        _equalize_label_widths(row_labels)

        detect_row = QHBoxLayout()
        detect_row.addWidget(self.detect)
        detect_row.addStretch(1)
        form.addLayout(detect_row)
        detect_hint = QLabel(tr("settings_detect_hint"))
        detect_hint.setObjectName("DialogHint")
        detect_hint.setWordWrap(True)
        form.addWidget(detect_hint)

        restart = QLabel(tr("settings_restart"))
        restart.setObjectName("DialogHint")
        restart.setWordWrap(True)
        form.addWidget(restart)

        # endpoints are developer-facing: behind an «پیشرفته» toggle
        self.advanced = QCheckBox(tr("settings_advanced"))
        self.advanced_fields = QFrame()
        self.advanced_fields.setObjectName("BannerCard")
        advanced_layout = QVBoxLayout(self.advanced_fields)
        advanced_layout.setContentsMargins(12, 10, 12, 10)
        advanced_layout.setSpacing(8)
        advanced_layout.addWidget(self.fb_enabled)
        for lbl_key, field in (("settings_fb_endpoint", self.fb_endpoint),
                               ("settings_fb_form_url", self.fb_form_url)):
            adv_lbl = QLabel(tr(lbl_key))
            adv_lbl.setObjectName("DialogHint")
            advanced_layout.addWidget(adv_lbl)
            advanced_layout.addWidget(field)
        self.advanced_fields.setVisible(False)
        self.advanced.toggled.connect(self._toggle_advanced)
        form.addWidget(self.advanced)
        form.addWidget(self.advanced_fields)

        buttons = QHBoxLayout()
        buttons.addWidget(save)
        buttons.addWidget(cancel)
        buttons.addStretch(1)
        buttons.addWidget(reset_btn)
        outer.addLayout(buttons)
        self._body_scroll = body_scroll
        self.resize(620, 480)
        polish_dialog(self, 540)

    def _toggle_advanced(self, visible: bool) -> None:
        self.advanced_fields.setVisible(visible)
        if self.layout() is not None:
            self.layout().activate()
        self.adjustSize()
        screen = self.screen()
        max_h = (screen.availableGeometry().height() - 80
                 if screen is not None else 800)
        self.resize(max(self.width(), 540), min(self.sizeHint().height(), max_h))
        if visible:
            # Reveal the fields just opened instead of leaving them below
            # the fold of the scroll area.
            def _reveal() -> None:
                bar = self._body_scroll.verticalScrollBar()
                bar.setValue(bar.maximum())
            QTimer.singleShot(0, self, _reveal)

    def _on_follow_system(self, follow: bool) -> None:
        """Follow-system takes the switch out of the user's hands."""
        self.dark_mode.setDisabled(follow)
        if follow:
            self.dark_mode.setChecked(theme.system_is_dark(QApplication.instance()))

    def _reset_defaults(self) -> None:
        from .. import feedback_config
        self.lang.setCurrentIndex(0)
        self.font_size.setValue(10)
        self.theme_family.setCurrentIndex(0)
        self.follow_system.setChecked(False)
        self.dark_mode.setChecked(True)
        self.detect.setChecked(False)
        self.fb_endpoint.setText(feedback_config.FEEDBACK_ENDPOINT)
        self.fb_form_url.setText(feedback_config.FEEDBACK_FORM_URL)
        self.fb_enabled.setChecked(False)

    def _browse(self) -> None:
        path = QFileDialog.getExistingDirectory(self, tr("settings_lib"))
        if path:
            self.library.setText(path)

    def _save(self) -> None:
        # Validate the library path before saving it (H6): a typo, a
        # file, or a missing drive must not brick the next launch.
        library_text = self.library.text().strip()
        if not library_text:
            QMessageBox.warning(
                self, tr("settings_title"), tr("settings_lib_empty"))
            return
        path = Path(library_text)
        if path.exists() and not path.is_dir():
            QMessageBox.warning(
                self, tr("settings_title"), tr("settings_lib_not_dir"))
            return
        if not path.exists():
            answer = QMessageBox.question(
                self, tr("settings_title"),
                tr("settings_lib_create").format(library_text),
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
            if answer != QMessageBox.Yes:
                return
            try:
                path.mkdir(parents=True, exist_ok=True)
            except (OSError, ValueError):
                QMessageBox.warning(
                    self, tr("settings_title"),
                    tr("settings_lib_mkdir_failed"))
                return
        # Validate the feedback addresses before anything is written:
        # an endpoint that can never be posted to (or a form URL with
        # a non-web scheme) is rejected here with a message, instead
        # of being saved silently and treated as local-only later.
        # An empty endpoint is allowed: it disables sending.
        from .. import feedback_config as _fb_config
        endpoint_text = self.fb_endpoint.text().strip()
        form_text = self.fb_form_url.text().strip()
        if endpoint_text and not _fb_config.validate_feedback_endpoint(
                endpoint_text):
            QMessageBox.warning(self, tr("settings_title"),
                                tr("settings_fb_invalid"))
            return
        if form_text and not _fb_config.validate_feedback_form_url(
                form_text):
            QMessageBox.warning(self, tr("settings_title"),
                                tr("settings_fb_invalid"))
            return
        # Build the candidate on a COPY: live settings are only
        # replaced after both files are written successfully, so a
        # failed write can never leave the running app (and this
        # dialog) believing values that were never saved.
        candidate = dict(self.settings)
        candidate["language"] = self.lang.currentData()
        candidate["font_size"] = self.font_size.value()
        candidate["theme_family"] = self.theme_family.currentData()
        candidate["theme_mode"] = (
            "dark" if self.dark_mode.isChecked() else "light")
        candidate["follow_system"] = self.follow_system.isChecked()
        candidate["detect_from_content"] = self.detect.isChecked()
        candidate.pop("theme", None)   # migrated: family + mode win now
        candidate["library"] = library_text
        candidate["feedback_enabled"] = self.fb_enabled.isChecked()
        candidate["feedback_endpoint"] = endpoint_text
        candidate["feedback_form_url"] = form_text
        payload = json.dumps(candidate, ensure_ascii=False, indent=2)
        # load_settings() only ever reads the bootstrap file in the default
        # library, so it must always learn the current library path;
        # otherwise a second relocation is forgotten on the next launch.
        # The LIBRARY file goes first and the bootstrap last: if the
        # library write fails, the bootstrap still holds the old
        # settings and the next launch cannot apply this candidate.
        # (If the bootstrap write then fails, the reported failure is
        # safe too: startup rewrites the library file from the old
        # bootstrap values.)
        from . import app as _app      # same constant load_settings reads
        bootstrap = Path(_app.DEFAULT_LIBRARY) / "settings.json"
        try:
            atomic_write_text(self.settings_path, payload)
            if bootstrap.resolve() != Path(self.settings_path).resolve():
                atomic_write_text(bootstrap, payload)
        except OSError:
            QMessageBox.warning(self, tr("settings_title"),
                                tr("settings_lib_mkdir_failed"))
            return
        self.settings.clear()
        self.settings.update(candidate)
        self.accept()


class ShareDialog(QDialog):
    """Shows the PIN + phone URLs while the LAN server runs.

    The dialog is only a view onto the share session, not the session
    itself: closing it (title-bar X, Esc or the close button) merely
    dismisses this card and sharing carries on — the owner's InfoBar
    stays up as the persistent "sharing is on" reminder and can reopen
    this dialog. Only the explicit stop button (or noticing the server
    already stopped, e.g. its 30-minute TTL) fires ``on_close``, which
    asks the owner to end the session.
    """

    def __init__(self, parent, server, urls: list, on_close):
        super().__init__(parent)
        # Modeless and single-use: the owner creates a fresh dialog each
        # time it is reopened from the InfoBar, so a close must destroy
        # this one instead of leaving a stale hidden card around.
        self.setAttribute(Qt.WA_DeleteOnClose, True)
        self.setModal(False)
        self.server = server
        self.on_close = on_close
        self._closed_notified = False
        self._stop_requested = False
        self._qr_host = None
        self.setWindowTitle(tr("share_title"))
        # Tall content (PIN, URLs) lives in a scroll area: on short
        # windows the card used to overflow the screen with the stop
        # buttons unreachable. The scroll area owns the overflow, while
        # the scannable QR and the exit row stay pinned below it and
        # _fit_to_screen caps the dialog itself to the screen.
        content = QWidget(self)
        content.setAutoFillBackground(False)
        layout = QVBoxLayout(content)
        layout.setContentsMargins(4, 4, 4, 8)
        layout.setSpacing(12)
        scroll = QScrollArea(self)
        scroll.viewport().setAutoFillBackground(False)
        scroll.setObjectName("TabScrollArea")
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setWidget(content)
        self._scroll = scroll
        # setWidget re-enables auto-fill on the content (see Settings):
        # named parts + no auto-fill keep the dark dialog background.
        content.setObjectName("DialogScrollBody")
        content.setAutoFillBackground(False)
        scroll.viewport().setObjectName("DialogScrollViewport")
        scroll.viewport().setAutoFillBackground(False)
        outer_layout = QVBoxLayout(self)
        outer_layout.addWidget(scroll)

        port = getattr(server, "port", None)
        if not port and urls:
            import urllib.parse as _up
            try:
                port = _up.urlparse(urls[0]).port
            except ValueError:
                port = None
        if port:
            live_text = tr("share_status_live").format(persian_digits(str(port)))
        else:
            live_text = (
                tr("share_status_live")
                .replace(" (پورت {})", "")
                .replace(" (port {})", "")
            )
        live_pill = QLabel(live_text)
        live_pill.setObjectName("SuccessText")
        live_pill.setAlignment(Qt.AlignCenter)
        layout.addWidget(live_pill)

        # Sharing mode: view-only (the default for a new session)
        # never accepts uploads or sync writes; sync mode lets phones
        # upload and fill metadata blanks. The choice applies to the
        # live server at once and stays visible in the banner.
        from PySide6.QtWidgets import QRadioButton
        self.read_only = bool(getattr(server, "read_only", False))
        mode_caption = QLabel(tr("share_mode"))
        mode_caption.setObjectName("DialogHint")
        mode_caption.setAlignment(Qt.AlignCenter)
        layout.addWidget(mode_caption)
        self._share_view_btn = QRadioButton(tr("share_mode_view_only"))
        self._share_sync_btn = QRadioButton(tr("share_mode_sync"))
        self._share_view_btn.setChecked(self.read_only)
        self._share_sync_btn.setChecked(not self.read_only)
        mode_desc = QLabel("")
        mode_desc.setObjectName("DialogHint")
        mode_desc.setAlignment(Qt.AlignCenter)
        mode_desc.setWordWrap(True)

        def _apply_share_mode() -> None:
            self.read_only = self._share_view_btn.isChecked()
            try:
                server.read_only = self.read_only
            except Exception:
                pass
            mode_desc.setText(tr(
                "share_mode_view_only_desc" if self.read_only
                else "share_mode_sync_desc"))
            refresh = getattr(self.parent(),
                              "_refresh_share_info_bar", None)
            if callable(refresh):
                refresh()

        self._share_view_btn.toggled.connect(
            lambda _checked: _apply_share_mode())
        self._share_sync_btn.toggled.connect(
            lambda _checked: _apply_share_mode())
        mode_row = QHBoxLayout()
        mode_row.addStretch(1)
        mode_row.addWidget(self._share_view_btn)
        mode_row.addWidget(self._share_sync_btn)
        mode_row.addStretch(1)
        layout.addLayout(mode_row)
        layout.addWidget(mode_desc)
        _apply_share_mode()

        caption = QLabel(tr("share_pin"))
        caption.setObjectName("DialogHint")
        caption.setAlignment(Qt.AlignCenter)
        layout.addWidget(caption)
        # M23: the phone only accepts Latin digits (the server compares
        # with hmac.compare_digest against its Latin-digit PIN), so show
        # exactly what must be typed — Persian digits read off the screen
        # used to fail with a bare "wrong PIN".
        pin_label = QLabel(str(server.pin))
        pin_label.setObjectName("PinDigits")
        pin_label.setAlignment(Qt.AlignCenter)
        pin_label.setLayoutDirection(Qt.LeftToRight)
        pin_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        layout.addWidget(pin_label)
        self._pin_label = pin_label
        pin_hint = QLabel(tr("share_pin_hint"))
        pin_hint.setObjectName("DialogHint")
        pin_hint.setAlignment(Qt.AlignCenter)
        layout.addWidget(pin_hint)
        copy_pin = QPushButton(tr("copy_pin"))
        copy_pin.setObjectName("Secondary")
        copy_pin.setIcon(icons.icon("copy", theme.PALETTE["text"], 14))

        def _copy_with_feedback(btn: QPushButton, text: str, orig_label: str, orig_icon: str) -> None:
            cb = QApplication.clipboard()
            if cb:
                cb.setText(text)
            btn.setText(tr("copied_done"))
            btn.setIcon(icons.icon("check", theme.PALETTE["success"], 14))
            QTimer.singleShot(1800, btn, lambda b=btn, lbl=orig_label, i=orig_icon: (
                b.setText(lbl),
                b.setIcon(icons.icon(i, theme.PALETTE["text"], 14)),
            ))

        copy_pin.clicked.connect(
            lambda: _copy_with_feedback(copy_pin, str(server.pin), tr("copy_pin"), "copy"))
        # H2: a fresh PIN on demand — the old one stops working at once,
        # so a link a classmate forwarded (or a stranger sniffed) dies.
        # The copy button reads server.pin at click time, so it follows
        # the rotation for free; only the big label needs refreshing.
        new_pin_btn = QPushButton(tr("new_pin"))
        new_pin_btn.setObjectName("Secondary")
        new_pin_btn.setIcon(icons.icon("refresh-cw", theme.PALETTE["text"], 14))

        def _rotate_pin() -> None:
            server.rotate_pin()
            pin_label.setText(str(server.pin))
            parent = self.parent()
            if parent is not None and hasattr(parent, "info_bar_label"):
                parent.info_bar_label.setText(
                    tr("infobar_share_active").format(
                        pin=latin_pin_text(server.pin)))

        new_pin_btn.clicked.connect(_rotate_pin)
        pin_row = QHBoxLayout()
        pin_row.addStretch(1)
        pin_row.addWidget(copy_pin)
        pin_row.addWidget(new_pin_btn)
        pin_row.addStretch(1)
        layout.addLayout(pin_row)

        urls_lbl = QLabel(tr("share_urls"))
        urls_lbl.setWordWrap(True)
        urls_lbl.setAlignment(Qt.AlignCenter)
        layout.addWidget(urls_lbl)
        from urllib.parse import urlparse
        non_loopback = [
            u for u in urls
            if (urlparse(u).hostname or "") not in ("127.0.0.1", "localhost", "::1")
        ]
        shown_urls = non_loopback or urls
        for url in shown_urls:
            u_row = QHBoxLayout()
            u_row.setSpacing(6)
            line = QLineEdit(url)
            line.setReadOnly(True)
            line.setLayoutDirection(Qt.LeftToRight)
            line.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
            line.setCursorPosition(0)
            line.setToolTip(url)
            u_btn = QPushButton()
            u_btn.setObjectName("Secondary")
            u_btn.setFixedSize(36, 36)
            u_btn.setToolTip(tr("copy_url"))
            set_accessible(u_btn, tr("copy_url"))
            u_btn.setIcon(icons.icon("copy", theme.PALETTE["text"], 14))
            u_btn.clicked.connect(
                lambda _, u=url, b=u_btn: (
                    QApplication.clipboard().setText(u),
                    b.setIcon(icons.icon("check", theme.PALETTE["success"], 14)),
                    QTimer.singleShot(1800, b, lambda btn=b: btn.setIcon(
                        icons.icon("copy", theme.PALETTE["text"], 14))),
                ))
            u_row.addWidget(line, 1)
            u_row.addWidget(u_btn)
            layout.addLayout(u_row)
        lan = pick_lan_url(urls)
        if lan is not None:
            copy_url = QPushButton(tr("copy_url"))
            copy_url.setObjectName("Secondary")
            copy_url.setIcon(icons.icon("link", theme.PALETTE["text"], 14))
            copy_url.clicked.connect(
                lambda: _copy_with_feedback(copy_url, lan, tr("copy_url"), "link"))
            layout.addWidget(copy_url, 0, Qt.AlignCenter)
        else:
            warn = QFrame()
            warn.setObjectName("InfoCallout")
            w_lay = QHBoxLayout(warn)
            w_lay.setContentsMargins(12, 8, 12, 8)
            w_lay.setSpacing(8)
            w_ic = QLabel()
            w_ic.setPixmap(icons.tinted_pixmap("triangle-alert", theme.PALETTE["accent"], 18))
            w_lbl = QLabel(tr("share_no_lan_warn"))
            w_lbl.setObjectName("DialogHint")
            w_lbl.setWordWrap(True)
            w_lay.addWidget(w_ic)
            w_lay.addWidget(w_lbl, 1)
            layout.addWidget(warn)
        # D3 (design-approved dependency): a scannable QR of the LAN URL —
        # typing the address on a phone keyboard is the share flow's
        # weakest link. The dependency-free URL list above stays. The QR
        # sits on a padded white card instead of a bare white block.
        if lan is not None:
            try:
                from PySide6.QtSvgWidgets import QSvgWidget
                qr = QSvgWidget()
                qr.load(qr_svg_bytes(lan))
                # A shorter screen caps the dialog to 92% of its height;
                # a smaller QR leaves the scroll viewport tall enough to
                # show the PIN and mode controls together on first paint.
                scr = self.screen() or QApplication.primaryScreen()
                short_screen = (scr is not None
                                and scr.availableGeometry().height() < 680)
                qr_side = 136 if short_screen else 180
                qr.setFixedSize(qr_side, qr_side)
                card = QFrame()
                card.setObjectName("QrCard")
                card.setStyleSheet(
                    "QFrame#QrCard { background: #ffffff; border: 1px solid #d7deea; border-radius: 12px; }")
                card_layout = QVBoxLayout(card)
                card_layout.setContentsMargins(10, 10, 10, 10)
                card_layout.addWidget(qr, 0, Qt.AlignCenter)
                qr_cap = QLabel(tr("qr_caption"))
                qr_cap.setObjectName("DialogHint")
                qr_cap.setAlignment(Qt.AlignCenter)
                # The QR stays OUTSIDE the scroll area, above the exit row:
                # on short displays a clipped QR cannot be scanned, while
                # the PIN / URL text above it can scroll safely.
                qr_host = QVBoxLayout()
                qr_host.setContentsMargins(0, 2, 0, 0)
                qr_host.setSpacing(6)
                qr_host.addWidget(qr_cap, 0, Qt.AlignCenter)
                qr_host.addWidget(card, 0, Qt.AlignCenter)
                outer_layout.addLayout(qr_host)
                self._qr_host = qr_host
            except Exception:
                # A build without the qrcode dependency (it is bundled by
                # static analysis of this lazy import, so a stripped venv
                # can ship without it) or a QR that cannot encode the URL
                # must not crash the share dialog — the plain-URL list
                # above already covers the flow.
                pass
        hint_lbl = QLabel(tr("share_hint"))
        hint_lbl.setObjectName("DialogHint")
        hint_lbl.setAlignment(Qt.AlignCenter)
        hint_lbl.setWordWrap(True)
        layout.addWidget(hint_lbl)
        # D4: poll the catalog every 5 s — a phone upload becomes visible
        # on the desktop while sharing, not only after the dialog closes.
        self._upload_label = QLabel("")
        self._upload_label.setObjectName("SuccessText")
        self._upload_label.setAlignment(Qt.AlignCenter)
        self._upload_label.hide()
        layout.addWidget(self._upload_label)
        self._file_count_at_start = self._count_files()
        self._new_files_total = 0
        from PySide6.QtCore import QTimer
        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(5000)
        self._poll_timer.timeout.connect(self._check_files)
        self._poll_timer.start()
        stop_row = QHBoxLayout()
        stop_row.addStretch(1)
        # Two different exits, kept apart on purpose: closing just puts
        # this card away (sharing continues behind the InfoBar), while
        # the stop button is the one that ends the session. The row lives
        # OUTSIDE the scroll area so both exits stay reachable however
        # tall the QR/URL content grows.
        close_btn = QPushButton(tr("close"))
        close_btn.setObjectName("Secondary")
        close_btn.clicked.connect(self.reject)
        stop_row.addWidget(close_btn)
        stop = QPushButton(tr("btn_stop_share"))
        stop.setObjectName("Danger")
        stop.clicked.connect(self._request_stop)
        stop_row.addWidget(stop)
        stop_row.addStretch(1)
        outer_layout.addLayout(stop_row)
        self._stop_row = stop_row
        polish_dialog(self, 440)
        self._fit_to_screen()

    def _ensure_pin_visible(self) -> None:
        try:
            scroll = getattr(self, "_scroll", None)
            pin = getattr(self, "_pin_label", None)
            if scroll is None or pin is None or not self.isVisible():
                return
            scroll.ensureWidgetVisible(pin)
        except RuntimeError:
            # WA_DeleteOnClose can destroy the C++ dialog before a
            # deferred layout-ensure callback runs.
            return

    def _fit_to_screen(self) -> None:
        """Cap the dialog to the current screen at any size or DPI:
        never taller than 92% of the available height, never wider
        than 95% of the available width. Excess content scrolls."""
        screen = self.screen() or QApplication.primaryScreen()
        if screen is None:
            return
        avail = screen.availableGeometry()
        max_w = max(280, int(avail.width() * 0.95))
        max_h = max(240, int(avail.height() * 0.92))
        self.setMaximumWidth(max_w)
        self.setMaximumHeight(max_h)
        # Open tall enough to show the PIN and the scannable QR together;
        # only a genuinely short screen forces the upper text to scroll.
        self.setMinimumHeight(min(520, max_h))
        hint = self.sizeHint()
        # The scroll area's own hint is only its viewport; sum the natural
        # heights of the scroll content and the fixed QR / exit rows so a
        # tall screen opens at full content height and a short one caps.
        desired_h = hint.height()
        scroll = self.findChild(QScrollArea)
        outer = self.layout()
        if scroll is not None and scroll.widget() is not None:
            parts = [scroll.widget().sizeHint().height()]
            fixed = getattr(self, "_qr_host", None)
            if fixed is not None:
                parts.append(fixed.sizeHint().height())
            stop_row = getattr(self, "_stop_row", None)
            if stop_row is not None:
                parts.append(stop_row.sizeHint().height())
            margins = outer.contentsMargins() if outer is not None else None
            extra = (margins.top() + margins.bottom()) if margins else 0
            spacing = outer.spacing() * max(0, outer.count() - 1) \
                if outer is not None else 0
            desired_h = max(desired_h, sum(parts) + extra + spacing + 6)
        self.resize(min(max(hint.width(), self.minimumWidth()), max_w),
                    min(max(desired_h, self.minimumHeight()), max_h))
        # The resize squeezes the scroll viewport on short screens; defer
        # one event-loop turn so the layout settles and the PIN is scrolled
        # fully into view on the very first render (even when the parent
        # window is hidden and showEvent never fires).
        from PySide6.QtCore import QTimer
        QTimer.singleShot(0, self, self._ensure_pin_visible)

    def _count_files(self) -> int:
        parent = self.parent()
        if parent is None or not hasattr(parent, "lib"):
            return -1
        return parent.lib.conn.execute(
            "SELECT COUNT(*) c FROM files").fetchone()["c"]

    def _check_files(self) -> None:
        """D4: refresh the owner window when the file count changed."""
        if not self.server.is_running():
            # H2: the TTL auto-stop ended sharing under us. The server is
            # already gone, so ask the owner to clear the session (its
            # watcher does the same when this dialog is closed) and shut
            # this card — this is a stop, not a plain close.
            self._request_stop()
            return
        parent = self.parent()
        count = self._count_files()
        if count < 0 or parent is None:
            return
        if count > self._file_count_at_start >= 0:
            # Session-cumulative: batches add up instead of the label
            # resetting to only the latest batch.
            self._new_files_total = getattr(
                self, "_new_files_total", 0) \
                + (count - self._file_count_at_start)
            self._upload_label.setText(
                tr("share_new_files").format(num(self._new_files_total)))
            self._upload_label.show()
            # Advance the baseline: without this the same upload
            # re-triggers a full refresh every poll, forever.
            self._file_count_at_start = count
            if hasattr(parent, "refresh"):
                parent.refresh()
        elif count != self._file_count_at_start:
            self._file_count_at_start = count   # deletions reset the baseline
            self._upload_label.hide()
            if hasattr(parent, "refresh"):
                parent.refresh()

    def _request_stop(self) -> None:
        """End sharing via the owner (stop button / TTL already fired).

        Sets the flag first so the done()/closeEvent() this triggers
        report a stop rather than a plain close, then accepts — the
        historical result for "the session ended from this dialog"."""
        self._stop_requested = True
        self.accept()

    def _notify_stopped(self) -> None:
        """Fire on_close exactly once, and only for a requested stop."""
        timer = getattr(self, "_poll_timer", None)
        if timer is not None:
            timer.stop()
        if self._stop_requested and not self._closed_notified:
            self._closed_notified = True
            if callable(self.on_close):
                self.on_close()

    def done(self, result: int) -> None:
        self._notify_stopped()
        super().done(result)

    def showEvent(self, event) -> None:
        # Polling only makes sense while the card is visible.
        timer = getattr(self, "_poll_timer", None)
        if timer is not None and self.server.is_running():
            timer.start()
        super().showEvent(event)
        from PySide6.QtCore import QTimer
        QTimer.singleShot(0, self, self._ensure_pin_visible)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        # A resize (screen fit, adjustSize(), user drag) can squeeze the
        # scroll viewport so the PIN is half-clipped; keep it in view.
        from PySide6.QtCore import QTimer
        QTimer.singleShot(0, self, self._ensure_pin_visible)

    def hideEvent(self, event) -> None:
        timer = getattr(self, "_poll_timer", None)
        if timer is not None:
            timer.stop()
        super().hideEvent(event)

    def closeEvent(self, event) -> None:
        # A plain close (X / Esc / close button) lands here too: sharing
        # continues, so _notify_stopped stays silent unless a stop was
        # requested — it only stops the poll timer.
        self._notify_stopped()
        super().closeEvent(event)


# --- E1: activity history + learned rules (A4 transparency) ----------------

# Persian display names for the activity_log actions (the log stores
# short English keys; this is the only place that translates them).
ACTION_FA = {
    "import": "وارد کردن",
    "classify": "دسته‌بندی",
    "edit_meta": "ویرایش اطلاعات",
    "export": "خروجی بسته",
    "verify": "راستی‌آزمایی",
    "share_start": "شروع اشتراک‌گذاری",
    "share_stop": "قطع اشتراک‌گذاری",
    "web_upload": "دریافت از گوشی",
    "delete": "حذف از کتابخانه",
    "feedback": "بازخورد",
    "healthcheck": "بررسی سلامت فایل‌ها",
    "seed_subjects": "درس‌های پیش‌فرض",
    "backup": "پشتیبان‌گیری",
    "restore": "بازیابی از سطل زباله",
    "delete_trash": "حذف دائمی از سطل زباله",
    "empty_trash": "پاک‌سازی سطل زباله",
    "exam_pack": "بسته شب امتحان",
}

ACTION_EN = {
    "import": "Import",
    "classify": "Classify",
    "edit_meta": "Edit info",
    "export": "Export package",
    "verify": "Verify",
    "share_start": "Sharing started",
    "share_stop": "Sharing stopped",
    "web_upload": "Received from phone",
    "delete": "Delete from library",
    "feedback": "Feedback",
    "healthcheck": "File health check",
    "seed_subjects": "Default subjects",
    "backup": "Backup",
    "restore": "Restore from trash",
    "delete_trash": "Delete permanently from trash",
    "empty_trash": "Empty trash",
    "exam_pack": "Exam pack",
}


class ActivityDialog(QDialog):
    """«تاریخچه»: the last 50 activity_log events, plus the A4
    transparency tab listing the learned token→subject rules."""

    def __init__(self, parent, lib):
        super().__init__(parent)
        self.lib = lib
        self.setWindowTitle(tr("history_title"))
        self.resize(640, 460)
        tabs = QTabWidget()
        tabs.tabBar().setUsesScrollButtons(False)

        events = lib.conn.execute(
            """SELECT ts, action, detail FROM activity_log
               ORDER BY id DESC LIMIT 50""").fetchall()
        if events:
            self.event_table = QTableWidget(len(events), 3)
            self.event_table.setHorizontalHeaderLabels(
                (tr("hist_time"), tr("hist_action"), tr("hist_detail")))
            self.event_table.setEditTriggers(QTableWidget.NoEditTriggers)
            self.event_table.verticalHeader().setVisible(False)
            self.event_table.verticalHeader().setDefaultSectionSize(
                theme.scaled_int(38))
            self.event_table.setShowGrid(False)
            self.event_table.setAlternatingRowColors(True)
            self.event_table.setSelectionBehavior(QTableWidget.SelectRows)
            self.event_table.setFocusPolicy(Qt.ClickFocus)
            self.event_table.setWordWrap(False)
            eh = self.event_table.horizontalHeader()
            eh.setSectionResizeMode(0, QHeaderView.Fixed)
            self.event_table.setColumnWidth(0, 115)
            eh.setSectionResizeMode(1, QHeaderView.Fixed)
            self.event_table.setColumnWidth(1, 140)
            eh.setSectionResizeMode(2, QHeaderView.Stretch)
            detail_align = Qt.AlignLeading | Qt.AlignVCenter
            for col in range(3):
                hi = self.event_table.horizontalHeaderItem(col)
                if hi is not None:
                    hi.setTextAlignment(detail_align if col == 2 else Qt.AlignCenter)
            self.event_table.setItemDelegateForColumn(
                2, FileNameDelegate(self.event_table, filename_role=Qt.UserRole)
            )
            enable_smooth_scroll(self.event_table)
            from .main_window import localized_datetime
            for i, ev in enumerate(events):
                detail_str = str(ev["detail"] or "")
                shown_detail, is_filename = _format_activity_detail(
                    ev["action"], detail_str
                )
                action_names = ACTION_FA if i18n.language() == "fa" else ACTION_EN
                stamp = localized_datetime(ev["ts"])
                values = (stamp,
                          action_names.get(ev["action"], ev["action"]),
                          shown_detail)
                for col, value in enumerate(values):
                    item = QTableWidgetItem(str(value))
                    if col in (0, 1):
                        item.setTextAlignment(Qt.AlignCenter)
                    elif col == 2:
                        item.setData(Qt.UserRole, is_filename)
                        item.setToolTip(shown_detail)
                    self.event_table.setItem(i, col, item)
            layout = QVBoxLayout()
            layout.setContentsMargins(6, 10, 6, 4)
            layout.addWidget(self.event_table)
            page = QWidget()
            page.setLayout(layout)
            tabs.addTab(page, tr("history_title"))
        else:
            tabs.addTab(self._message_page(tr("history_empty")),
                        tr("history_title"))

        # v2: show what suggest() actually uses — each token's leading
        # subject and its margin over the runner-up.
        from darspack.core.suggest import load_hints
        rules = sorted(
            ({"token": tok, "subject": v["subject"], "hits": v["hits"]}
             for tok, v in load_hints(lib.conn).items()),
            key=lambda r: -r["hits"])
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(6, 10, 6, 4)
        layout.setSpacing(10)
        explain_lbl = QLabel(tr("hints_explain"))
        explain_lbl.setObjectName("DialogHint")
        explain_lbl.setWordWrap(True)
        layout.addWidget(explain_lbl)
        self._rules_empty_page = self._message_page(tr("hints_empty"))
        self._rules_empty_page.hide()
        if rules:
            self.rule_table = QTableWidget(len(rules), 3)
            self.rule_table.setHorizontalHeaderLabels(
                (tr("hints_token"), tr("meta_subject"), tr("hints_hits_col")))
            self.rule_table.setEditTriggers(QTableWidget.NoEditTriggers)
            self.rule_table.verticalHeader().setVisible(False)
            self.rule_table.verticalHeader().setDefaultSectionSize(
                theme.scaled_int(38))
            self.rule_table.setShowGrid(False)
            self.rule_table.setAlternatingRowColors(True)
            self.rule_table.setSelectionBehavior(QTableWidget.SelectRows)
            self.rule_table.setFocusPolicy(Qt.ClickFocus)
            rh = self.rule_table.horizontalHeader()
            rh.setSectionResizeMode(0, QHeaderView.Stretch)
            rh.setSectionResizeMode(1, QHeaderView.Fixed)
            self.rule_table.setColumnWidth(1, 140)
            rh.setSectionResizeMode(2, QHeaderView.Fixed)
            self.rule_table.setColumnWidth(2, 110)
            tok_align = Qt.AlignLeading | Qt.AlignVCenter
            for col in range(3):
                hi = self.rule_table.horizontalHeaderItem(col)
                if hi is not None:
                    hi.setTextAlignment(Qt.AlignCenter if col == 2 else tok_align)
            enable_smooth_scroll(self.rule_table)
            for i, rule in enumerate(rules):
                self.rule_table.setItem(i, 0, QTableWidgetItem(rule["token"]))
                self.rule_table.setItem(i, 1, QTableWidgetItem(rule["subject"]))
                hits_item = QTableWidgetItem(tr("hints_hits").format(
                    num(rule["hits"])))
                hits_item.setTextAlignment(Qt.AlignCenter)
                self.rule_table.setItem(i, 2, hits_item)
            layout.addWidget(self.rule_table)
            forget_row = QHBoxLayout()
            self.forget_btn = QPushButton(tr("hints_forget"))
            self.forget_btn.setObjectName("Danger")
            self.forget_btn.setIcon(icons.icon("trash-2", theme.PALETTE["danger"], 15))
            self.forget_btn.setEnabled(False)
            self.rule_table.itemSelectionChanged.connect(
                lambda: self.forget_btn.setEnabled(
                    bool(self.rule_table.selectedItems())
                )
            )
            self.forget_btn.clicked.connect(self._forget_selected_rule)
            forget_row.addWidget(self.forget_btn)
            forget_row.addStretch(1)
            layout.addLayout(forget_row)
            layout.addWidget(self._rules_empty_page)
        else:
            self._rules_empty_page.show()
            layout.addWidget(self._rules_empty_page, 1)
        tabs.addTab(page, tr("hints_title"))

        layout = QVBoxLayout(self)
        layout.addWidget(tabs)
        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        close_btn = QPushButton(tr("close"))
        close_btn.setObjectName("Secondary")
        close_btn.clicked.connect(self.accept)
        btn_row.addWidget(close_btn)
        layout.addLayout(btn_row)
        polish_dialog(self, 720)

    def _forget_selected_rule(self) -> None:
        """A4 transparency: delete the selected learned rule — the app's
        memory is fully user-controllable, nothing hidden."""
        from ..core.suggest import forget_hint
        row = self.rule_table.currentRow()
        if row < 0:
            return
        item = self.rule_table.item(row, 0)
        if item is None:
            return
        token = item.text()
        try:
            with self.lib.conn:
                forget_hint(self.lib.conn, token)
        except sqlite3.OperationalError:
            QMessageBox.warning(self, self.windowTitle(), tr("err_db_busy"))
            return
        self.rule_table.removeRow(row)
        if self.rule_table.rowCount() == 0:
            self.rule_table.hide()
            self.forget_btn.hide()
            self._rules_empty_page.show()

    def _message_page(self, text: str) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        label = QLabel(text)
        label.setAlignment(Qt.AlignCenter)
        layout.addWidget(label)
        return page


# --- E5: library stats -----------------------------------------------------

def stat_bar_row(name: str, count: int, max_count: int) -> QWidget:
    """One stats row: label + a real bar + count. The old ▓/░ text bar
    rendered as gray tiles in Segoe UI."""
    row = QWidget()
    layout = QHBoxLayout(row)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(8)
    name_label = QLabel(name)
    name_label.setObjectName("StatNameLabel")
    name_label.setMinimumWidth(110)
    bar = QProgressBar()
    bar.setRange(0, max(1, max_count))
    bar.setValue(count)
    bar.setTextVisible(False)
    bar.setFixedHeight(8)
    bar.setObjectName("StatBar")
    count_label = QLabel(num(count))
    count_label.setMinimumWidth(32)
    count_label.setAlignment(Qt.AlignCenter)
    layout.addWidget(name_label)
    layout.addWidget(bar, 1)
    layout.addWidget(count_label)
    return row


class StatsProgressDialog(QDialog):
    """Opens the instant «آمار» is clicked: says what is happening and
    offers a real cancel (the user asked for exactly this after the old
    silent UI-thread freeze). The worker runs in the background.

    The same dialog serves the duplicates scan (B17) through the three
    keyword arguments: it only needs a title, a label and the attribute
    name its parent window keeps the worker under (so cancel reaches the
    right worker).
    """

    def __init__(self, parent, *, title_key: str = "stats_title",
                 label_key: str = "stats_computing",
                 worker_attr: str = "_stats_worker"):
        super().__init__(parent)
        self._worker_attr = worker_attr
        self.setWindowTitle(tr(title_key))
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel(tr(label_key)))
        bar = QProgressBar()
        bar.setRange(0, 0)                    # indeterminate = "working…"
        layout.addWidget(bar)
        cancel = QPushButton(tr("cancel"))
        cancel.setObjectName("Secondary")
        cancel.clicked.connect(self._cancel)
        layout.addWidget(cancel)
        polish_dialog(self, 420)

    def _cancel(self) -> None:
        parent = self.parent()
        worker = getattr(parent, self._worker_attr, None)
        if worker is not None:
            worker.cancel()
        super().reject()

    def reject(self) -> None:
        # Esc and the window's X call reject(); route them through cancel
        # so the background worker is stopped as well.
        self._cancel()


class PackageProgressDialog(QDialog):
    """Progress + cancel for package verify/export (M24).

    The work runs in a PackageWorker; the dialog shows the current
    file and a determinate bar when the worker knows the total
    (export), or an indeterminate bar when it doesn't (verify).
    Modelled on StatsProgressDialog.
    """

    def __init__(self, parent, title: str, label: str,
                 worker_attr: str = "_pkg_worker"):
        super().__init__(parent)
        # Attribute on the parent window holding the worker to cancel —
        # "_pkg_worker" for package work, "_worker" for an import.
        self._worker_attr = worker_attr
        self.setWindowTitle(title)
        layout = QVBoxLayout(self)
        self._label = QLabel(label)
        self._label.setWordWrap(True)
        layout.addWidget(self._label)
        self._bar = QProgressBar()
        self._bar.setRange(0, 0)          # indeterminate until a total arrives
        layout.addWidget(self._bar)
        cancel = QPushButton(tr("cancel"))
        cancel.setObjectName("Secondary")
        cancel.clicked.connect(self._cancel)
        layout.addWidget(cancel)
        polish_dialog(self, 420)

    def set_progress(self, done: int, total: int, name: str) -> None:
        if total > 0:
            self._bar.setRange(0, total)
            self._bar.setValue(done)
        if name:
            self._label.setText(name)

    def _cancel(self) -> None:
        parent = self.parent()
        worker = getattr(parent, self._worker_attr, None)
        cancel = getattr(worker, "cancel", None)
        if callable(cancel):
            cancel()
        super().reject()

    def reject(self) -> None:
        # Esc and the window's X call reject(); route them through cancel
        # so the background worker is stopped as well.
        self._cancel()


class StatsDialog(QDialog):
    """«آمار»: the results view. Pure display — it receives the already
    computed stats dict (StatsWorker computed it off the UI thread)."""

    def __init__(self, parent, stats: dict):
        super().__init__(parent)
        self.setWindowTitle(tr("stats_title"))
        self.resize(600, 540)

        layout = QVBoxLayout(self)
        if stats["file_count"] == 0 and not stats["dedup_bytes"]:
            layout.addWidget(QLabel(tr("stats_empty")))
        else:
            from .main_window import human_size
            stat_cards_layout = QHBoxLayout()
            stat_cards_layout.setSpacing(10)

            def make_stat_card(title: str, value: str, icon_name: str,
                               tooltip: str = "") -> QFrame:
                card = QFrame()
                card.setObjectName("BannerCard")
                if tooltip:
                    card.setToolTip(tooltip)
                c_lay = QVBoxLayout(card)
                c_lay.setContentsMargins(12, 10, 12, 10)
                c_lay.setSpacing(4)
                top_row = QHBoxLayout()
                ic_lbl = QLabel()
                ic_lbl.setPixmap(icons.tinted_pixmap(icon_name, theme.PALETTE["accent"], 18))
                t_lbl = QLabel(title)
                t_lbl.setObjectName("DialogHint")
                top_row.addWidget(ic_lbl)
                top_row.addWidget(t_lbl)
                top_row.addStretch()
                v_lbl = QLabel(value)
                v_lbl.setObjectName("DialogTitle")
                # Physical alignment under the title: AlignLeading inside a
                # size-hint-width label left the bare «۱» at the far edge.
                # (The dialog's own layout direction stays LTR in the
                # Persian UI, so key off the app language instead.)
                value_align = (Qt.AlignRight if i18n.language() == "fa"
                               else Qt.AlignLeft)
                v_lbl.setAlignment(value_align | Qt.AlignVCenter)
                # Expand to the card width and let the label's own
                # alignment place the text (addWidget alignment would be
                # mirrored by the RTL layout, landing it at the far edge).
                v_lbl.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
                c_lay.addLayout(top_row)
                c_lay.addWidget(v_lbl)
                return card

            stat_cards_layout.addWidget(make_stat_card(tr("stats_total"), human_size(stats["total_bytes"]), "archive"))
            stat_cards_layout.addWidget(make_stat_card(
                tr("stats_dedup"), human_size(stats["dedup_bytes"]),
                "sparkles", tr("stats_dedup_hint")))
            stat_cards_layout.addWidget(make_stat_card(tr("stats_unclassified"), num(stats["unclassified"]), "file-text"))
            layout.addLayout(stat_cards_layout)

            scroll = QScrollArea()
            scroll.setObjectName("TabScrollArea")
            scroll.setWidgetResizable(True)
            scroll.setFrameShape(QFrame.NoFrame)
            scroll.viewport().setObjectName("TabScrollViewport")
            scroll.viewport().setAutoFillBackground(False)
            bars_host = QWidget()
            bars_host.setObjectName("TabScrollContent")
            bars_host.setAutoFillBackground(False)
            bars_layout = QVBoxLayout(bars_host)
            bars_layout.setContentsMargins(0, 6, 0, 6)
            bars_layout.setSpacing(8)

            bar_labels: list[QLabel] = []
            bars_layout.addWidget(QLabel(f"<b>{tr('stats_per_subject')}</b>"))
            max_sub = max((c for _, c in stats["per_subject"]), default=0)
            for name, count in stats["per_subject"]:
                row_w = stat_bar_row(name, count, max_sub)
                lbl = row_w.findChild(QLabel, "StatNameLabel")
                if lbl is not None:
                    bar_labels.append(lbl)
                bars_layout.addWidget(row_w)
            bars_layout.addSpacing(8)
            bars_layout.addWidget(QLabel(f"<b>{tr('stats_per_kind')}</b>"))
            max_kind = max((c for _, c in stats["per_kind"]), default=0)
            for kind, count in stats["per_kind"]:
                row_w = stat_bar_row(kind, count, max_kind)
                lbl = row_w.findChild(QLabel, "StatNameLabel")
                if lbl is not None:
                    bar_labels.append(lbl)
                bars_layout.addWidget(row_w)
            bars_layout.addStretch(1)
            _equalize_label_widths(bar_labels, padding=10)
            scroll.setWidget(bars_host)
            enable_smooth_scroll(scroll)
            layout.addWidget(scroll, 1)

        close = QPushButton(tr("close"))
        close.setObjectName("Secondary")
        close.clicked.connect(self.accept)
        buttons = QHBoxLayout()
        buttons.addStretch(1)
        buttons.addWidget(close)
        layout.addLayout(buttons)
        polish_dialog(self, 600)


def _safe_trash_item(item) -> dict:
    """One trash row with every field coerced to a displayable type.

    A corrupt or hand-edited sidecar (wrong JSON types) must never
    crash the trash dialog: names fall back to the trash file name,
    sizes to 0, everything else to an empty string.
    """
    if not isinstance(item, dict):
        item = {}
    trash_name = str(item.get("trash_name") or "")
    original = item.get("original_name")
    if not isinstance(original, str) or not original:
        original = trash_name
    try:
        size = int(item.get("size") or 0)
    except (TypeError, ValueError, OverflowError):
        # A hand-edited sidecar can hold 1e400 (int(inf) raises
        # OverflowError); an out-of-range size falls back to 0.
        size = 0
    subject = item.get("subject_name")
    return {
        "trash_name": trash_name,
        "original_name": original,
        "subject_name": subject if isinstance(subject, str) else "",
        "size": size,
        "deleted_at": (item.get("deleted_at")
                       if isinstance(item.get("deleted_at"), str) else ""),
    }


class TrashDialog(QDialog):
    """View deleted files in files/.trash/ with restore, permanent delete of the selection, and safe empty."""

    def __init__(self, parent, lib):
        super().__init__(parent)
        self.lib = lib
        self.restored_any = False
        self.setWindowTitle(tr("trash_title"))
        self.resize(750, 480)

        layout = QVBoxLayout(self)

        headers = [tr("trash_col_name"), tr("trash_col_subject"), tr("trash_col_size"), tr("trash_col_date")]
        self.table = QTableWidget(0, len(headers))
        self.table.setHorizontalHeaderLabels(headers)
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(
            theme.scaled_int(theme.METRICS["row_height"]))
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        self.table.setShowGrid(False)
        self.table.setFocusPolicy(Qt.ClickFocus)
        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        self.table.setSelectionMode(QTableWidget.ExtendedSelection)
        self.table.setItemDelegateForColumn(0, FileNameDelegate(self.table))

        header = self.table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.Stretch)
        header.setSectionResizeMode(1, QHeaderView.Fixed)
        self.table.setColumnWidth(1, 130)
        header.setSectionResizeMode(2, QHeaderView.Fixed)
        self.table.setColumnWidth(2, 95)
        header.setSectionResizeMode(3, QHeaderView.Fixed)
        self.table.setColumnWidth(3, 130)
        name_align = Qt.AlignLeading | Qt.AlignVCenter
        for col in range(len(headers)):
            hi = self.table.horizontalHeaderItem(col)
            if hi is not None:
                hi.setTextAlignment(name_align if col == 0 else Qt.AlignCenter)
        self._scroller = enable_smooth_scroll(self.table)

        layout.addWidget(self.table)

        self.empty_label = QFrame()
        self.empty_label.setObjectName("BannerCard")
        e_lay = QVBoxLayout(self.empty_label)
        e_lay.setContentsMargins(24, 36, 24, 36)
        e_lay.setSpacing(8)
        e_lay.setAlignment(Qt.AlignCenter)
        e_icon = QLabel()
        e_icon.setAlignment(Qt.AlignCenter)
        e_icon.setPixmap(icons.tinted_pixmap("archive", theme.PALETTE["muted"], 36))
        e_title = QLabel(tr("trash_empty_state"))
        e_title.setObjectName("DialogTitle")
        e_title.setAlignment(Qt.AlignCenter)
        e_hint = QLabel(tr("trash_empty_hint"))
        e_hint.setObjectName("DialogHint")
        e_hint.setWordWrap(True)
        e_hint.setAlignment(Qt.AlignCenter)
        e_lay.addWidget(e_icon)
        e_lay.addWidget(e_title)
        e_lay.addWidget(e_hint)
        layout.addWidget(self.empty_label)

        btn_box = QHBoxLayout()
        self.btn_restore = QPushButton(tr("trash_restore_btn"))
        self.btn_restore.setObjectName("Primary")
        self.btn_restore.setIcon(icons.icon("refresh-cw", theme.PALETTE["on_accent"], 16))
        self.btn_restore.setIconSize(QSize(16, 16))
        self.btn_restore.clicked.connect(self._restore_selected)
        btn_box.addWidget(self.btn_restore)

        self.btn_delete_selected = QPushButton(tr("trash_delete_btn"))
        self.btn_delete_selected.setObjectName("Danger")
        self.btn_delete_selected.setIcon(icons.icon("trash-2", theme.PALETTE["danger"], 16))
        self.btn_delete_selected.setIconSize(QSize(16, 16))
        self.btn_delete_selected.clicked.connect(self._delete_selected_permanently)
        btn_box.addWidget(self.btn_delete_selected)

        self.btn_empty = QPushButton(tr("trash_empty_btn"))
        self.btn_empty.setObjectName("Danger")
        self.btn_empty.setIcon(icons.icon("trash-2", theme.PALETTE["danger"], 16))
        self.btn_empty.setIconSize(QSize(16, 16))
        self.btn_empty.clicked.connect(self._empty_trash)
        btn_box.addWidget(self.btn_empty)

        btn_box.addStretch()
        btn_close = QPushButton(tr("close"))
        btn_close.setObjectName("Secondary")
        btn_close.clicked.connect(self.accept)
        btn_box.addWidget(btn_close)

        layout.addLayout(btn_box)
        polish_dialog(self, 650)
        self._reload()

    def _reload(self) -> None:
        from .main_window import human_size, jalali_date
        try:
            raw_items = self.lib.list_trash()
        except Exception:
            raw_items = []
        items = [_safe_trash_item(it) for it in raw_items]
        self.trash_items = items
        self.table.setRowCount(len(items))
        if not items:
            self.table.hide()
            self.empty_label.show()
            self.btn_restore.setEnabled(False)
            self.btn_delete_selected.setEnabled(False)
            self.btn_empty.setEnabled(False)
            return

        self.table.show()
        self.empty_label.hide()
        self.btn_restore.setEnabled(True)
        self.btn_delete_selected.setEnabled(True)
        self.btn_empty.setEnabled(True)

        for row, it in enumerate(items):
            # Display only: underscores read as word joins in Persian
            # filenames; the tooltip (and the stored name) stay exact.
            name_item = QTableWidgetItem(
                it["original_name"].replace("_", " "))
            name_item.setIcon(icons.icon("file-text", theme.PALETTE["muted"], 16))
            name_item.setData(Qt.UserRole, it["trash_name"])
            name_item.setToolTip(it["original_name"])
            name_item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
            self.table.setItem(row, 0, name_item)

            subj_raw = it["subject_name"]
            subj = "" if subj_raw in (None, "", "?") else subj_raw
            sub_item = QTableWidgetItem(subj or "—")
            sub_item.setTextAlignment(Qt.AlignCenter)
            sub_item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
            self.table.setItem(row, 1, sub_item)

            size_item = QTableWidgetItem(human_size(it["size"]))
            size_item.setTextAlignment(Qt.AlignCenter)
            size_item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
            self.table.setItem(row, 2, size_item)

            date_str = num(jalali_date(it["deleted_at"])) if it.get("deleted_at") else "—"
            date_item = QTableWidgetItem(date_str)
            date_item.setTextAlignment(Qt.AlignCenter)
            date_item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
            self.table.setItem(row, 3, date_item)

    def _restore_selected(self) -> None:
        selected_rows = sorted(set(idx.row() for idx in self.table.selectedIndexes()))
        if not selected_rows:
            QMessageBox.information(self, tr("trash_title"), tr("trash_no_selection"))
            return

        restored_count = 0
        failed_names = []
        for r in selected_rows:
            item = self.table.item(r, 0)
            if item is None:
                continue
            trash_name = item.data(Qt.UserRole)
            try:
                self.lib.restore_trash_file(trash_name)
                restored_count += 1
            except Exception:
                failed_names.append(item.text())

        if restored_count > 0:
            self.restored_any = True
            QMessageBox.information(
                self, tr("trash_title"),
                tr("trash_restore_done").format(i18n.num(restored_count)))
            self._reload()
        if failed_names:
            QMessageBox.warning(
                self, tr("trash_title"),
                tr("trash_restore_failed").format(i18n.num(len(failed_names))) + f"\n({', '.join(failed_names[:3])})")

    def _delete_selected_permanently(self) -> None:
        selected_rows = sorted(set(idx.row() for idx in self.table.selectedIndexes()))
        trash_names = []
        for r in selected_rows:
            item = self.table.item(r, 0)
            if item is not None and item.data(Qt.UserRole):
                trash_names.append(item.data(Qt.UserRole))
        if not trash_names:
            QMessageBox.information(self, tr("trash_title"), tr("trash_delete_no_selection"))
            return

        if QMessageBox.question(
            self,
            tr("trash_delete_btn"),
            tr("trash_delete_confirm").format(i18n.num(len(trash_names))),
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        ) != QMessageBox.Yes:
            return
        try:
            result = self.lib.delete_trash_files(trash_names)
        except sqlite3.OperationalError:
            QMessageBox.warning(self, tr("trash_delete_btn"),
                                tr("trash_delete_failed"))
            return
        deleted, failed = result["deleted"], result["failed"]
        if failed:
            QMessageBox.information(
                self, tr("trash_delete_btn"),
                tr("trash_delete_partial").format(
                    i18n.num(deleted), i18n.num(failed)))
        else:
            QMessageBox.information(
                self, tr("trash_delete_btn"),
                tr("trash_delete_done").format(i18n.num(deleted)))
        self._reload()

    def _empty_trash(self) -> None:
        if QMessageBox.question(
            self,
            tr("trash_empty_btn"),
            tr("trash_empty_confirm"),
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        ) == QMessageBox.Yes:
            try:
                result = self.lib.empty_trash()
            except sqlite3.OperationalError:
                # the last UI-triggered DB write without a lock guard:
                # a phone upload's transaction can outlast the 5 s busy
                # timeout — same treatment as the other save paths
                QMessageBox.warning(self, tr("trash_empty_btn"),
                                    tr("trash_empty_failed"))
                return
            deleted, failed = result["deleted"], result["failed"]
            if failed:
                QMessageBox.information(
                    self, tr("trash_empty_btn"),
                    tr("trash_empty_partial").format(
                        i18n.num(deleted), i18n.num(failed)))
            else:
                QMessageBox.information(
                    self, tr("trash_empty_btn"),
                    tr("trash_empty_done").format(i18n.num(deleted)))
            self._reload()


class _CheckableHeader(QHeaderView):
    """Paints a native-style select-all checkbox inside column 0 of ExamPackDialog."""

    def __init__(self, parent=None):
        super().__init__(Qt.Horizontal, parent)
        self._state = Qt.Checked
        self.setSectionsClickable(True)

    def set_check_state(self, state: Qt.CheckState) -> None:
        if self._state != state:
            self._state = state
            self.viewport().update()

    def paintSection(self, painter, rect, logicalIndex: int) -> None:
        painter.save()
        super().paintSection(painter, rect, logicalIndex)
        painter.restore()
        if logicalIndex != 0 or not rect.isValid():
            return
        from PySide6.QtCore import QRectF
        from PySide6.QtGui import QPainter, QPainterPath, QPen
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing)
        sz = 16
        box = QRectF(
            rect.center().x() - sz / 2.0,
            rect.center().y() - sz / 2.0,
            sz, sz,
        )
        if self._state in (Qt.Checked, Qt.PartiallyChecked):
            painter.setBrush(QColor(theme.PALETTE["accent"]))
            painter.setPen(QPen(QColor(theme.PALETTE["accent"]), 1))
            painter.drawRoundedRect(box, 4, 4)
            pen = QPen(QColor(theme.PALETTE["on_accent"]), 2.0)
            pen.setCapStyle(Qt.RoundCap)
            pen.setJoinStyle(Qt.RoundJoin)
            painter.setPen(pen)
            if self._state == Qt.Checked:
                path = QPainterPath()
                path.moveTo(box.left() + 3.5, box.center().y() + 0.5)
                path.lineTo(box.center().x() - 1.0, box.bottom() - 3.8)
                path.lineTo(box.right() - 3.3, box.top() + 4.0)
                painter.drawPath(path)
            else:
                painter.drawLine(
                    int(box.left() + 4), int(box.center().y()),
                    int(box.right() - 4), int(box.center().y()),
                )
        else:
            painter.setBrush(QColor(theme.PALETTE["surface_2"]))
            painter.setPen(QPen(QColor(theme.PALETTE["border"]), 1.4))
            painter.drawRoundedRect(box, 4, 4)
        painter.restore()


class ExamPackDialog(QDialog):
    """Build a curated exam revision package ('بسته‌ساز شب امتحان') for a subject."""

    EXAM_KINDS = {"نمونه‌سوال", "جزوه", "کاربرگ"}

    def __init__(self, parent, lib):
        super().__init__(parent)
        self.lib = lib
        self.setWindowTitle(tr("exam_pack_title"))
        self.resize(820, 580)
        self.setMinimumSize(760, 540)

        layout = QVBoxLayout(self)

        filter_card = QFrame()
        filter_card.setObjectName("BannerCard")
        card_layout = QHBoxLayout(filter_card)
        card_layout.setContentsMargins(12, 8, 12, 8)
        card_layout.setSpacing(14)

        card_layout.addWidget(QLabel(tr("exam_pack_subject")))
        self.subject_combo = QComboBox()
        self.subject_combo.setMinimumWidth(160)
        self.subject_combo.addItem(tr("all_subjects"), "")
        subjects = [r["name"] for r in lib.used_subjects()]
        for s in subjects:
            self.subject_combo.addItem(s, s)
        self.subject_combo.currentIndexChanged.connect(self._reload_files)
        card_layout.addWidget(self.subject_combo)

        card_layout.addSpacing(15)
        self.exam_only_check = QCheckBox(tr("exam_pack_filter_kinds"))
        self.exam_only_check.setChecked(True)
        self.exam_only_check.toggled.connect(self._reload_files)
        card_layout.addWidget(self.exam_only_check)
        card_layout.addStretch()

        layout.addWidget(filter_card)

        headers = ["", tr("col_name"), tr("col_subject"), tr("col_kind"), tr("col_chapter"), tr("col_size")]
        self.table = QTableWidget(0, len(headers))
        self._chk_header = _CheckableHeader(self.table)
        self.table.setHorizontalHeader(self._chk_header)
        self.table.setHorizontalHeaderLabels(headers)
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(
            theme.scaled_int(theme.METRICS["row_height"]))
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        self.table.setShowGrid(False)
        self.table.setFocusPolicy(Qt.ClickFocus)
        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        self.table.setItemDelegateForColumn(1, FileNameDelegate(self.table))
        self.table.setItemDelegateForColumn(3, KindBadgeDelegate(self.table))

        header = self.table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.Fixed)
        self.table.setColumnWidth(0, 42)
        header.sectionClicked.connect(self._on_header_clicked)
        header.setSectionResizeMode(1, QHeaderView.Stretch)
        for col, width in ((2, 105), (3, 112), (4, 74), (5, 72)):
            header.setSectionResizeMode(col, QHeaderView.Fixed)
            self.table.setColumnWidth(col, width)
        name_align = Qt.AlignLeading | Qt.AlignVCenter
        for col in range(len(headers)):
            hi = self.table.horizontalHeaderItem(col)
            if hi is not None:
                hi.setTextAlignment(name_align if col == 1 else Qt.AlignCenter)
        self._scroller = enable_smooth_scroll(self.table)
        self.table.itemChanged.connect(self._on_item_changed)
        layout.addWidget(self.table)

        self.summary_label = QLabel()
        self.summary_label.setObjectName("DialogHint")
        layout.addWidget(self.summary_label)

        btn_box = QHBoxLayout()
        self.btn_create = QPushButton(tr("exam_pack_btn_create"))
        self.btn_create.setObjectName("Primary")
        self.btn_create.clicked.connect(self._create_package)
        btn_box.addWidget(self.btn_create)

        btn_box.addStretch()
        btn_cancel = QPushButton(tr("cancel"))
        btn_cancel.setObjectName("Secondary")
        btn_cancel.clicked.connect(self.reject)
        btn_box.addWidget(btn_cancel)

        layout.addLayout(btn_box)
        polish_dialog(self, 760)
        self._updating = False
        self._reload_files()

    def _reload_files(self) -> None:
        from .main_window import human_size
        self._updating = True
        subject = self.subject_combo.currentData()
        exam_only = self.exam_only_check.isChecked()

        query = """SELECT f.*, s.name AS subject_name FROM files f
                   LEFT JOIN subjects s ON s.id=f.subject_id
                   WHERE f.available=1"""
        params = []
        if subject:
            query += " AND s.name=?"
            params.append(subject)
        query += " ORDER BY s.name, f.kind, f.original_name"

        rows = self.lib.conn.execute(query, params).fetchall()
        matching_rows = []
        for r in rows:
            if exam_only:
                kind = r["kind"] or ""
                orig = r["original_name"] or ""
                is_exam = (any(k in kind for k in self.EXAM_KINDS) or
                           any(k in orig for k in ("امتحان", "سوال", "سؤال", "خلاصه", "فرمول", "جزوه")))
                if not is_exam:
                    continue
            matching_rows.append(r)

        self.table.setRowCount(len(matching_rows))
        for i, r in enumerate(matching_rows):
            chk_item = QTableWidgetItem()
            chk_item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable | Qt.ItemIsUserCheckable)
            chk_item.setCheckState(Qt.Checked)
            chk_item.setData(Qt.UserRole, r["id"])
            self.table.setItem(i, 0, chk_item)

            name_item = QTableWidgetItem(r["original_name"])
            name_item.setToolTip(r["original_name"])
            name_item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
            self.table.setItem(i, 1, name_item)

            sub_item = QTableWidgetItem(r["subject_name"] or "—")
            sub_item.setTextAlignment(Qt.AlignCenter)
            sub_item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
            self.table.setItem(i, 2, sub_item)

            kind_item = QTableWidgetItem(
                _kind_display(r["kind"]) if r["kind"] else "—")
            kind_item.setTextAlignment(Qt.AlignCenter)
            kind_item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
            self.table.setItem(i, 3, kind_item)

            if r["chapter"] is not None:
                pos_txt = num(r["chapter"])
            elif r["lesson"] is not None:
                pos_txt = f"{tr('lesson_word')} {num(r['lesson'])}"
            else:
                pos_txt = "—"
            chap_item = QTableWidgetItem(pos_txt)
            chap_item.setTextAlignment(Qt.AlignCenter)
            chap_item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
            self.table.setItem(i, 4, chap_item)

            sz_item = QTableWidgetItem(human_size(r["size_bytes"]))
            sz_item.setData(Qt.UserRole, r["size_bytes"])
            sz_item.setTextAlignment(Qt.AlignCenter)
            sz_item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
            self.table.setItem(i, 5, sz_item)

        # Keep at least six rows fully visible: a half-cut row above the
        # footer reads as broken, however well the table itself scrolls.
        visible_rows = min(len(matching_rows), 6)
        row_h = self.table.verticalHeader().defaultSectionSize()
        header_h = max(36, self.table.horizontalHeader().height())
        self.table.setMinimumHeight(header_h + visible_rows * row_h + 2)

        self._updating = False
        self._update_summary()

    def _on_header_clicked(self, col: int) -> None:
        if col != 0 or self.table.rowCount() == 0:
            return
        all_checked = all(
            (self.table.item(r, 0).checkState() == Qt.Checked)
            for r in range(self.table.rowCount())
            if self.table.item(r, 0) is not None
        )
        new_state = Qt.Unchecked if all_checked else Qt.Checked
        self._updating = True
        for r in range(self.table.rowCount()):
            it = self.table.item(r, 0)
            if it is not None:
                it.setCheckState(new_state)
        self._updating = False
        self._update_summary()

    def _on_item_changed(self, item) -> None:
        if not self._updating and item.column() == 0:
            self._update_summary()

    def _selected_file_ids_and_size(self) -> tuple[list[int], int]:
        ids = []
        total_size = 0
        for r in range(self.table.rowCount()):
            chk_item = self.table.item(r, 0)
            if chk_item and chk_item.checkState() == Qt.Checked:
                ids.append(chk_item.data(Qt.UserRole))
                sz_item = self.table.item(r, 5)
                if sz_item:
                    total_size += sz_item.data(Qt.UserRole) or 0
        return ids, total_size

    def _update_summary(self) -> None:
        from .main_window import human_size
        ids, total_sz = self._selected_file_ids_and_size()
        self.summary_label.setText(
            tr("exam_pack_summary_count").format(
                i18n.num(len(ids)), human_size(total_sz)))
        if hasattr(self, "btn_create"):
            self.btn_create.setEnabled(bool(ids))
        total_rows = self.table.rowCount()
        if total_rows == 0 or len(ids) == 0:
            self._chk_header.set_check_state(Qt.Unchecked)
        elif len(ids) == total_rows:
            self._chk_header.set_check_state(Qt.Checked)
        else:
            self._chk_header.set_check_state(Qt.PartiallyChecked)

    def _create_package(self) -> None:
        old_thread = getattr(self, "_pkg_thread", None)
        if old_thread is not None and old_thread.isRunning():
            QMessageBox.information(
                self, tr("exam_pack_title"), tr("op_in_progress"))
            return
        ids, _ = self._selected_file_ids_and_size()
        if not ids:
            QMessageBox.information(
                self, tr("exam_pack_title"), tr("exam_pack_no_files"))
            return

        subject = self.subject_combo.currentText()
        if not self.subject_combo.currentData():
            subject = "جامع"
        safe_subj = manifest_core.safe_name(subject)
        default_name = f"بسته-امتحان-{safe_subj}-{datetime.now():%Y%m%d}.zip"

        path, _ = QFileDialog.getSaveFileName(
            self, tr("exam_pack_title"), default_name, "ZIP (*.zip)")
        if not path:
            return
        path = ensure_zip_suffix(path)

        # M24: zipping runs in a worker — the old direct call froze the
        # whole window on a big package, with no progress and no cancel.
        self._pkg_worker = PackageWorker(
            str(self.lib.root), "export", path, ids)
        progress = PackageProgressDialog(self, tr("exam_pack_title"),
                                         tr("pkg_exporting"))
        # Kept on self so the bound-method done handler below can find
        # them (see ExportDialog._export for why no lambda is used).
        self._pkg_progress = progress
        self._pkg_path = path
        self._pkg_worker.progress.connect(progress.set_progress)
        self._pkg_worker.done.connect(self._create_finished)
        self._pkg_thread = start_worker(self._pkg_worker, parent=self)
        progress.exec()

    def _create_finished(self, result: dict) -> None:
        progress = self._pkg_progress
        path = self._pkg_path
        if progress is not None:      # already closed by Esc / cancel
            progress.accept()
        # The worker deletes itself when its thread finishes — drop the
        # references now, while the object is still alive.
        self._pkg_worker = None
        self._pkg_thread = None
        self._pkg_progress = None
        self._pkg_path = None
        if result.get("cancelled"):
            return            # stay open so the user can retry
        if "error" in result:
            QMessageBox.critical(self, tr("exam_pack_title"),
                                 result["error"])
            return
        info = result["info"]
        try:
            with self.lib.conn:
                db.log(self.lib.conn, "exam_pack", f"{info['count']} files -> {path}")
        except sqlite3.OperationalError:
            pass
        QMessageBox.information(
            self, tr("exam_pack_title"),
            tr("exam_pack_done").format(i18n.num(info["count"])))
        # Stay open with the selection intact: building another pack
        # (or fixing the selection) must not start from scratch.

    def reject(self) -> None:
        _stop_pkg_thread(self)
        super().reject()

    def closeEvent(self, event) -> None:
        _stop_pkg_thread(self)
        super().closeEvent(event)


class WelcomeDialog(QDialog):
    """Interactive first-run welcome tour with 3 visual slides."""

    def __init__(self, parent=None, settings: dict | None = None, settings_path: Path | None = None):
        super().__init__(parent)
        self.settings = settings if settings is not None else {}
        self.settings_path = settings_path
        self.setWindowTitle(tr("welcome_title"))
        self.setModal(True)
        self.resize(600, 520)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 20, 24, 20)
        layout.setSpacing(14)

        header_layout = QHBoxLayout()
        header_layout.setSpacing(12)
        try:
            from PySide6.QtSvgWidgets import QSvgWidget
            # The mark itself is a finished navy rounded square; no tile
            # around it (the rail header does the same).
            logo = QSvgWidget(str(asset_path("icon/darspack.svg")))
            logo.setFixedSize(40, 40)
            header_layout.addWidget(logo)
        except Exception:
            pass

        title_layout = QVBoxLayout()
        title_layout.setSpacing(2)
        title_lbl = QLabel(tr("welcome_title"))
        title_lbl.setObjectName("DialogTitle")
        sub_lbl = QLabel(tr("welcome_subtitle"))
        sub_lbl.setObjectName("DialogHint")
        title_layout.addWidget(title_lbl)
        title_layout.addWidget(sub_lbl)
        header_layout.addLayout(title_layout)
        header_layout.addStretch()
        layout.addLayout(header_layout)

        self.stack = QStackedWidget()
        slides_data = [
            ("folder-open", tr("welcome_slide1_title"), tr("welcome_slide1_desc")),
            ("search", tr("welcome_slide2_title"), tr("welcome_slide2_desc")),
            ("share-2", tr("welcome_slide3_title"), tr("welcome_slide3_desc")),
        ]
        for icon_name, heading, desc in slides_data:
            slide_widget = QFrame()
            slide_widget.setObjectName("SlideCard")
            s_layout = QVBoxLayout(slide_widget)
            s_layout.setContentsMargins(28, 32, 28, 24)
            s_layout.setSpacing(14)

            badge_wrap = QFrame()
            badge_wrap.setObjectName("WelcomeIconBadge")
            badge_wrap.setFixedSize(76, 76)
            badge_wrap.setStyleSheet(
                f"#WelcomeIconBadge {{ background: {theme.PALETTE['accent_soft']}; "
                f"border: 1px solid {theme.PALETTE['warn_pill_border']}; border-radius: 38px; }} "
                "#WelcomeIconBadge QLabel { background: transparent; border: none; }"
            )
            bw_lay = QVBoxLayout(badge_wrap)
            bw_lay.setContentsMargins(0, 0, 0, 0)
            icon_lbl = QLabel()
            icon_lbl.setAlignment(Qt.AlignCenter)
            icon_lbl.setPixmap(icons.tinted_pixmap(icon_name, theme.PALETTE["accent"], 38))
            bw_lay.addWidget(icon_lbl)
            s_layout.addWidget(badge_wrap, 0, Qt.AlignHCenter)

            h_lbl = QLabel(heading)
            h_lbl.setObjectName("DialogTitle")
            h_lbl.setAlignment(Qt.AlignCenter)
            s_layout.addWidget(h_lbl, 0, Qt.AlignHCenter)

            d_lbl = QLabel(desc)
            d_lbl.setObjectName("DialogHint")
            d_lbl.setAlignment(Qt.AlignCenter)
            d_lbl.setWordWrap(True)
            d_lbl.setMinimumWidth(400)
            s_layout.addWidget(d_lbl)
            s_layout.addStretch()

            self.stack.addWidget(slide_widget)

        self.stack.currentChanged.connect(lambda _: self._update_slide_view())
        layout.addWidget(self.stack, 1)

        dots_row = QHBoxLayout()
        dots_row.setSpacing(6)
        dots_row.addStretch(1)
        self._step_dots = []
        for _ in slides_data:
            dot = QFrame()
            dot.setFixedHeight(6)
            dots_row.addWidget(dot)
            self._step_dots.append(dot)
        dots_row.addSpacing(8)
        self.indicator_lbl = QLabel()
        self.indicator_lbl.setObjectName("DialogHint")
        self.indicator_lbl.setAlignment(Qt.AlignCenter)
        dots_row.addWidget(self.indicator_lbl)
        dots_row.addStretch(1)
        layout.addLayout(dots_row)

        self.dont_show_check = QCheckBox(tr("welcome_dont_show"))
        self.dont_show_check.setChecked(True)
        layout.addWidget(self.dont_show_check)

        btn_bar = QHBoxLayout()
        self.btn_prev = QPushButton(tr("welcome_prev"))
        self.btn_prev.setObjectName("Secondary")
        self.btn_prev.clicked.connect(self._prev_slide)
        btn_bar.addWidget(self.btn_prev)

        btn_bar.addStretch()

        self.btn_next = QPushButton(tr("welcome_next"))
        self.btn_next.setObjectName("Primary")
        self.btn_next.clicked.connect(self._next_slide)
        btn_bar.addWidget(self.btn_next)

        layout.addLayout(btn_bar)

        self._update_slide_view()
        polish_dialog(self, 560)

    def _update_slide_view(self) -> None:
        idx = self.stack.currentIndex()
        count = self.stack.count()
        self.indicator_lbl.setText(
            tr("welcome_step").format(i18n.num(idx + 1), i18n.num(count)))
        for d_idx, dot in enumerate(getattr(self, "_step_dots", [])):
            is_cur = (d_idx == idx)
            dot.setFixedWidth(22 if is_cur else 6)
            color = (theme.PALETTE["accent"] if is_cur
                     else theme.PALETTE["step_dot"])
            dot.setStyleSheet(f"QFrame {{ background: {color}; border-radius: 3px; }}")
        self.btn_prev.setEnabled(idx > 0)
        if idx == count - 1:
            self.btn_next.setText(tr("welcome_start"))
        else:
            self.btn_next.setText(tr("welcome_next"))
        # Crossfade the incoming slide. Headless runs skip it (motion.py),
        # so screenshots always show the settled slide.
        if motion.animations_enabled():
            page = self.stack.currentWidget()
            if page is not None:
                effect = QGraphicsOpacityEffect(page)
                page.setGraphicsEffect(effect)
                anim = QPropertyAnimation(effect, b"opacity", page)
                anim.setDuration(motion.DURATION)
                anim.setStartValue(0.0)
                anim.setEndValue(1.0)
                anim.setEasingCurve(QEasingCurve.Type.OutCubic)
                anim.finished.connect(lambda p=page: p.setGraphicsEffect(None))
                anim.start(QAbstractAnimation.DeletionPolicy.DeleteWhenStopped)

    def _prev_slide(self) -> None:
        idx = self.stack.currentIndex()
        if idx > 0:
            self.stack.setCurrentIndex(idx - 1)
            self._update_slide_view()

    def _next_slide(self) -> None:
        idx = self.stack.currentIndex()
        if idx < self.stack.count() - 1:
            self.stack.setCurrentIndex(idx + 1)
            self._update_slide_view()
        else:
            self._finish()

    def _persist_seen(self) -> None:
        """Record «don't show again» — on ANY close path (finish, Esc,
        window X), or the tour would repeat on the next launch."""
        if not self.dont_show_check.isChecked():
            return
        self.settings["show_welcome"] = False
        if self.settings_path:
            try:
                atomic_write_text(
                    self.settings_path,
                    json.dumps(self.settings, ensure_ascii=False, indent=2))
            except Exception:
                pass

    def _finish(self) -> None:
        self._persist_seen()
        self.accept()

    def reject(self) -> None:
        self._persist_seen()
        super().reject()

    def closeEvent(self, event) -> None:
        self._persist_seen()
        super().closeEvent(event)


class HelpDialog(QDialog):
    """Comprehensive offline in-app help center with tabs for quick guide, shortcuts, Wi-Fi phone sharing, and FAQ."""

    def __init__(self, parent=None, settings: dict | None = None, settings_path: Path | None = None):
        super().__init__(parent)
        self.settings = settings or {}
        self.settings_path = settings_path
        self.setWindowTitle(tr("help_dialog_title"))
        self.setMinimumSize(760, 540)
        self.resize(780, 680)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 16, 20, 16)
        layout.setSpacing(12)

        top_bar = QHBoxLayout()
        title_lbl = QLabel(tr("help_dialog_title"))
        title_lbl.setObjectName("DialogTitle")
        top_bar.addWidget(title_lbl)
        top_bar.addStretch()

        btn_tour = QPushButton(tr("btn_tour"))
        btn_tour.setObjectName("Secondary")
        btn_tour.setIcon(icons.icon("compass", theme.PALETTE["text"], 16))
        btn_tour.clicked.connect(self._launch_tour)
        top_bar.addWidget(btn_tour)
        layout.addLayout(top_bar)

        self.tabs = QTabWidget()
        # Five short titles fit the bar; the scroll buttons only added
        # stray pill outlines at its edges (and hid the last tab in RTL).
        self.tabs.tabBar().setUsesScrollButtons(False)
        self.tabs.addTab(self._make_scrollable(self._build_quick_tab()), tr("help_tab_quick"))
        self.tabs.addTab(self._make_scrollable(self._build_shortcuts_tab()), tr("help_tab_shortcuts"))
        self.tabs.addTab(self._make_scrollable(self._build_phone_tab()), tr("help_tab_phone"))
        self.tabs.addTab(self._make_scrollable(self._build_mcp_tab()), tr("help_tab_mcp"))
        self.tabs.addTab(self._make_scrollable(self._build_faq_tab()), tr("help_tab_faq"))
        layout.addWidget(self.tabs, 1)

        btn_box = QHBoxLayout()
        btn_box.addStretch()
        btn_close = QPushButton(tr("close"))
        btn_close.setObjectName("Secondary")
        btn_close.clicked.connect(self.accept)
        btn_box.addWidget(btn_close)
        layout.addLayout(btn_box)

        polish_dialog(self, 760)
        self._clamp_to_screen()

    def _make_scrollable(self, widget: QWidget) -> QScrollArea:
        """Wrap a tab content widget in a smooth-scrolling frameless QScrollArea."""
        scroll = QScrollArea()
        scroll.setObjectName("TabScrollArea")
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.viewport().setObjectName("TabScrollViewport")
        scroll.viewport().setAutoFillBackground(False)
        widget.setObjectName("TabScrollContent")
        widget.setAutoFillBackground(False)
        enable_smooth_scroll(scroll)
        scroll.setWidget(widget)
        return scroll

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._clamp_to_screen()

    def _clamp_to_screen(self) -> None:
        """Keep the dialog well within the available screen area.

        If the dialog's default geometry would place it too close to (or
        below) the bottom edge, shrink it and re-position so there is always
        a comfortable breathing room (at least 48px) higher than the
        absolute bottom and taskbar.
        """
        from PySide6.QtWidgets import QApplication
        screen = None
        if self.parent():
            screen = self.parent().screen()
        if screen is None:
            screen = QApplication.primaryScreen()
        if screen is None:
            return
        avail = screen.availableGeometry()
        margin = 48
        max_h = avail.height() - margin * 2
        if self.height() > max_h:
            self.resize(self.width(), max(360, max_h))
        # Center horizontally, and keep comfortably above the bottom edge
        geo = self.frameGeometry()
        geo.moveCenter(avail.center())
        if geo.bottom() > avail.bottom() - margin:
            geo.moveBottom(avail.bottom() - margin)
        if geo.top() < avail.top() + margin:
            geo.moveTop(avail.top() + margin)
        self.move(geo.topLeft())

    def _launch_tour(self) -> None:
        dlg = WelcomeDialog(self, self.settings, self.settings_path)
        dlg.exec()

    def _build_quick_tab(self) -> QWidget:
        widget = QWidget()
        vbox = QVBoxLayout(widget)
        vbox.setContentsMargins(12, 10, 12, 10)
        vbox.setSpacing(8)

        intro = QLabel(f"<b>{tr('help_quick_title')}</b>")
        intro.setStyleSheet(f"QLabel {{ font-size: {theme.scaled_px(13.5)}; "
                            f"color: {theme.PALETTE['accent_text']}; }}")
        vbox.addWidget(intro)

        steps = [
            ("plus", tr("help_quick_step1")),
            ("file-text", tr("help_quick_step2")),
            ("search", tr("help_quick_step3")),
            ("share-2", tr("help_quick_step4")),
        ]
        for icon_name, text in steps:
            card = QFrame()
            card.setObjectName("StepCard")
            c_lay = QHBoxLayout(card)
            c_lay.setContentsMargins(14, 10, 14, 10)
            c_lay.setSpacing(12)

            ic = QLabel()
            ic.setPixmap(icons.tinted_pixmap(icon_name, theme.PALETTE["accent"], 20))
            c_lay.addWidget(ic)

            lbl = QLabel(text)
            lbl.setWordWrap(True)
            c_lay.addWidget(lbl, 1)

            vbox.addWidget(card)

        vbox.addStretch()
        return widget

    def _build_shortcuts_tab(self) -> QWidget:
        widget = QWidget()
        vbox = QVBoxLayout(widget)
        vbox.setContentsMargins(8, 8, 8, 8)
        vbox.setSpacing(6)

        shortcuts = [
            ("Enter", tr("help_sc_open")),
            ("Ctrl + E", tr("help_sc_edit")),
            ("Delete", tr("help_sc_delete")),
            ("Ctrl + F", tr("help_sc_find")),
            ("Ctrl + O", tr("help_sc_import")),
            ("Esc", tr("help_sc_esc")),
            ("F1", tr("help_sc_f1")),
            ("F5", tr("help_sc_f5")),
        ]

        table = QTableWidget(len(shortcuts), 2)
        table.setHorizontalHeaderLabels([tr("help_col_key"), tr("help_col_action")])
        table.verticalHeader().setVisible(False)
        table.verticalHeader().setDefaultSectionSize(theme.scaled_int(38))
        table.setShowGrid(False)
        table.setAlternatingRowColors(True)
        table.setEditTriggers(QTableWidget.NoEditTriggers)
        table.setSelectionMode(QTableWidget.NoSelection)
        table.setFocusPolicy(Qt.NoFocus)
        table.setItemDelegateForColumn(0, KeycapDelegate(table))
        h_hdr = table.horizontalHeader()
        h_hdr.setSectionResizeMode(0, QHeaderView.Fixed)
        # Keycap pills paint wider as the font setting grows; give them room.
        table.setColumnWidth(0, theme.scaled_int(165))
        h_hdr.setSectionResizeMode(1, QHeaderView.Stretch)
        enable_smooth_scroll(table)
        h_hdr.setSectionResizeMode(1, QHeaderView.Stretch)
        action_align = Qt.AlignLeading | Qt.AlignVCenter
        if table.horizontalHeaderItem(0):
            table.horizontalHeaderItem(0).setTextAlignment(Qt.AlignCenter)
        if table.horizontalHeaderItem(1):
            table.horizontalHeaderItem(1).setTextAlignment(Qt.AlignLeading | Qt.AlignVCenter)

        # Follow the user's font size (10 pt at the default, like before).
        key_font = QFont("Consolas")
        key_font.setPointSizeF(theme.current_font_size())
        key_font.setBold(True)
        key_brush = QBrush(QColor(theme.PALETTE["accent_text"]))
        for i, (k, action) in enumerate(shortcuts):
            k_item = QTableWidgetItem(k)
            k_item.setTextAlignment(Qt.AlignCenter)
            k_item.setFont(key_font)
            k_item.setForeground(key_brush)
            k_item.setFlags(Qt.ItemIsEnabled)
            table.setItem(i, 0, k_item)

            a_item = QTableWidgetItem(action)
            a_item.setTextAlignment(action_align)
            a_item.setFlags(Qt.ItemIsEnabled)
            table.setItem(i, 1, a_item)

        vbox.addWidget(table)
        return widget

    def _build_phone_tab(self) -> QWidget:
        widget = QWidget()
        vbox = QVBoxLayout(widget)
        vbox.setContentsMargins(12, 8, 12, 6)
        vbox.setSpacing(6)

        intro = QLabel(f"<b>{tr('help_phone_title')}</b>")
        intro.setStyleSheet(f"QLabel {{ font-size: {theme.scaled_px(13.5)}; "
                            f"color: {theme.PALETTE['accent_text']}; }}")
        intro.setWordWrap(True)
        vbox.addWidget(intro)

        phone_steps = [
            ("share-2", tr("help_phone_step1_t"), tr("help_phone_step1_d")),
            ("link", tr("help_phone_step2_t"), tr("help_phone_step2_d")),
            ("circle-check", tr("help_phone_step3_t"), tr("help_phone_step3_d")),
        ]
        for icon_name, title, desc in phone_steps:
            card = QFrame()
            card.setObjectName("StepCard")
            c_lay = QHBoxLayout(card)
            c_lay.setContentsMargins(12, 7, 12, 7)
            c_lay.setSpacing(10)

            ic = QLabel()
            ic.setPixmap(icons.tinted_pixmap(icon_name, theme.PALETTE["accent"], 20))
            ic.setAlignment(Qt.AlignTop)
            c_lay.addWidget(ic)

            txt = QVBoxLayout()
            txt.setSpacing(2)
            t_lbl = QLabel(f"<b>{title}</b>")
            t_lbl.setWordWrap(True)
            d_lbl = QLabel(desc)
            d_lbl.setObjectName("DialogHint")
            d_lbl.setWordWrap(True)
            txt.addWidget(t_lbl)
            txt.addWidget(d_lbl)
            c_lay.addLayout(txt, 1)
            vbox.addWidget(card)

        note_card = QFrame()
        note_card.setObjectName("InfoCallout")
        n_lay = QHBoxLayout(note_card)
        n_lay.setContentsMargins(12, 7, 12, 7)
        n_lay.setSpacing(10)
        n_ic = QLabel()
        n_ic.setPixmap(icons.tinted_pixmap("info", theme.PALETTE["accent"], 18))
        n_lay.addWidget(n_ic)
        n_lbl = QLabel(tr("help_phone_note"))
        n_lbl.setObjectName("DialogHint")
        n_lbl.setWordWrap(True)
        n_lay.addWidget(n_lbl, 1)
        vbox.addWidget(note_card)

        vbox.addStretch()
        return widget

    def _build_mcp_tab(self) -> QWidget:
        from ..mcp.launch import (
            SERVER_EXE_NAME,
            build_mcp_config,
            config_json,
            resolve_launch,
        )
        from ..paths import opencode_command
        from ..mcp.prompt import build_agent_prompt

        widget = QWidget()
        vbox = QVBoxLayout(widget)
        vbox.setContentsMargins(12, 10, 12, 10)
        vbox.setSpacing(10)

        library_path = self.settings.get("library")
        self._mcp_launch = resolve_launch(library_path)
        self._mcp_prompt = build_agent_prompt(library_path)
        mcp_config = build_mcp_config(library_path)
        self._mcp_json_str = config_json(mcp_config)
        self._claude_cli_cmd = (
            f"claude mcp add darspack -- {self._mcp_launch.command_line()}"
        )
        self._opencode_cli_cmd = (
            f"{opencode_command()} mcp add darspack -- {self._mcp_launch.command_line()}"
        )

        # 1. Overview Card
        intro_card = QFrame()
        intro_card.setObjectName("StepCard")
        intro_lay = QHBoxLayout(intro_card)
        intro_lay.setContentsMargins(14, 10, 14, 10)
        intro_lay.setSpacing(12)

        ic = QLabel()
        ic.setPixmap(icons.tinted_pixmap("sparkles", theme.PALETTE["accent"], 22))
        ic.setAlignment(Qt.AlignTop)
        intro_lay.addWidget(ic)

        text_box = QVBoxLayout()
        text_box.setSpacing(3)
        title_lbl = QLabel(f"<b>{tr('help_mcp_title')}</b>")
        title_lbl.setStyleSheet(f"QLabel {{ font-size: {theme.scaled_px(13.5)}; "
                                f"color: {theme.PALETTE['accent_text']}; }}")
        text_box.addWidget(title_lbl)

        desc_lbl = QLabel(tr("help_mcp_intro"))
        desc_lbl.setObjectName("DialogHint")
        desc_lbl.setWordWrap(True)
        text_box.addWidget(desc_lbl)
        intro_lay.addLayout(text_box, 1)
        vbox.addWidget(intro_card)

        headless_lbl = QLabel(tr("help_mcp_headless_note"))
        headless_lbl.setObjectName("DialogHint")
        headless_lbl.setWordWrap(True)
        vbox.addWidget(headless_lbl)

        if not self._mcp_launch.available:
            warn_lbl = QLabel(
                tr("help_mcp_unavailable").format(exe=SERVER_EXE_NAME)
            )
            warn_lbl.setWordWrap(True)
            warn_lbl.setStyleSheet(f"color: {theme.PALETTE['danger']};")
            vbox.addWidget(warn_lbl)

        # 2. 1-Click Agent Setup Card
        auto_card = QFrame()
        auto_card.setObjectName("StepCard")
        auto_lay = QVBoxLayout(auto_card)
        auto_lay.setContentsMargins(14, 12, 14, 12)
        auto_lay.setSpacing(8)

        step_heading = QLabel(f"<b>{tr('help_mcp_step_heading')}</b>")
        step_heading.setStyleSheet(f"QLabel {{ font-size: {theme.scaled_px(13)}; "
                                   f"color: {theme.PALETTE['accent_text']}; }}")
        auto_lay.addWidget(step_heading)

        step_desc = QLabel(tr("help_mcp_step_desc"))
        step_desc.setWordWrap(True)
        auto_lay.addWidget(step_desc)

        btn_row = QHBoxLayout()
        self.btn_copy_mcp_prompt = QPushButton(tr("help_mcp_btn_copy"))
        self.btn_copy_mcp_prompt.setObjectName("Primary")
        self.btn_copy_mcp_prompt.setFixedHeight(theme.scaled_int(36))
        self.btn_copy_mcp_prompt.setIcon(icons.icon("copy", theme.PALETTE["on_accent"], 16))
        self.btn_copy_mcp_prompt.setCursor(Qt.PointingHandCursor)

        def on_copy_prompt():
            cb = QApplication.clipboard()
            if cb:
                cb.setText(self._mcp_prompt)
            self.btn_copy_mcp_prompt.setText(tr("help_mcp_copied"))
            self.btn_copy_mcp_prompt.setIcon(icons.icon("check", theme.PALETTE["on_accent"], 16))
            QTimer.singleShot(2500, self, lambda: (
                self.btn_copy_mcp_prompt.setText(tr("help_mcp_btn_copy")),
                self.btn_copy_mcp_prompt.setIcon(icons.icon("copy", theme.PALETTE["on_accent"], 16))
            ))

        self.btn_copy_mcp_prompt.clicked.connect(on_copy_prompt)
        btn_row.addWidget(self.btn_copy_mcp_prompt)
        btn_row.addStretch()
        auto_lay.addLayout(btn_row)

        preview_lbl = QLabel(f"<small>{tr('help_mcp_prompt_preview')}</small>")
        preview_lbl.setObjectName("DialogHint")
        auto_lay.addWidget(preview_lbl)

        prompt_box = QTextEdit()
        prompt_box.setObjectName("McpCodeBox")
        prompt_box.setLayoutDirection(Qt.LeftToRight)
        prompt_box.setPlainText(self._mcp_prompt)
        prompt_box.setReadOnly(True)
        prompt_box.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        prompt_lines = self._mcp_prompt.count("\n") + 4
        prompt_box.setFixedHeight(max(theme.scaled_int(210),
                                      min(theme.scaled_int(320),
                                          prompt_lines * theme.scaled_int(19))))
        prompt_box.setStyleSheet(
            f"QTextEdit#McpCodeBox {{ background: {theme.PALETTE['code_bg']}; color: {theme.PALETTE['text']}; "
            f"border: 1px solid {theme.PALETTE['code_border']}; border-radius: {theme.METRICS['radius']}px; "
            f"font-family: Consolas, 'Cascadia Code', monospace; "
            f"font-size: {theme.scaled_px(12)}; padding: 12px; }}"
        )
        auto_lay.addWidget(prompt_box)
        vbox.addWidget(auto_card)

        # 3. Manual Configuration Card
        manual_card = QFrame()
        manual_card.setObjectName("StepCard")
        manual_lay = QVBoxLayout(manual_card)
        manual_lay.setContentsMargins(14, 12, 14, 12)
        manual_lay.setSpacing(8)

        man_heading = QLabel(f"<b>{tr('help_mcp_manual_heading')}</b>")
        manual_lay.addWidget(man_heading)

        def add_cli_row(heading_key: str, command: str) -> QPushButton:
            """One read-only command line plus its own copy button."""
            lbl = QLabel(f"<small>{tr(heading_key)}</small>")
            lbl.setObjectName("DialogHint")
            manual_lay.addWidget(lbl)

            row = QHBoxLayout()
            field = QLineEdit(command)
            field.setObjectName("McpCliInput")
            field.setLayoutDirection(Qt.LeftToRight)
            field.setReadOnly(True)
            field.setToolTip(command)
            field.setCursorPosition(0)
            field.setStyleSheet(
                f"QLineEdit#McpCliInput {{ background: {theme.PALETTE['code_bg']}; color: {theme.PALETTE['text']}; "
                f"border: 1px solid {theme.PALETTE['code_border']}; border-radius: {theme.METRICS['radius']}px; "
                f"font-family: Consolas, monospace; font-size: {theme.scaled_px(12)}; "
                f"padding: 6px 10px; }}"
            )
            row.addWidget(field, 1)

            btn = QPushButton()
            btn.setObjectName("Secondary")
            btn.setFixedSize(36, 36)
            btn.setToolTip("کپی دستور" if i18n.language() == "fa" else "Copy command")
            btn.setIcon(icons.icon("copy", theme.PALETTE["text"], 15))

            def on_copy():
                cb = QApplication.clipboard()
                if cb:
                    cb.setText(command)
                btn.setIcon(icons.icon("check", theme.PALETTE["success"], 15))
                QTimer.singleShot(
                    2500,
                    self,
                    lambda: btn.setIcon(icons.icon("copy", theme.PALETTE["text"], 15)),
                )

            btn.clicked.connect(on_copy)
            row.addWidget(btn)
            manual_lay.addLayout(row)
            return btn

        self.btn_copy_mcp_cli = add_cli_row("help_mcp_cli_heading", self._claude_cli_cmd)
        self.btn_copy_mcp_cli_opencode = add_cli_row(
            "help_mcp_cli_heading_opencode", self._opencode_cli_cmd
        )

        # JSON config
        json_lbl_row = QHBoxLayout()
        json_title = QLabel(f"<small>{tr('help_mcp_json_label')}</small>")
        json_title.setObjectName("DialogHint")
        json_lbl_row.addWidget(json_title)
        json_lbl_row.addStretch()

        self.btn_copy_mcp_json = QPushButton(tr("help_mcp_btn_copy_json"))
        self.btn_copy_mcp_json.setObjectName("Secondary")
        self.btn_copy_mcp_json.setIcon(icons.icon("copy", theme.PALETTE["text"], 14))

        def on_copy_json():
            cb = QApplication.clipboard()
            if cb:
                cb.setText(self._mcp_json_str)
            self.btn_copy_mcp_json.setText(tr("help_mcp_json_copied"))
            self.btn_copy_mcp_json.setIcon(icons.icon("check", theme.PALETTE["success"], 14))
            QTimer.singleShot(2500, self, lambda: (
                self.btn_copy_mcp_json.setText(tr("help_mcp_btn_copy_json")),
                self.btn_copy_mcp_json.setIcon(icons.icon("copy", theme.PALETTE["text"], 14))
            ))

        self.btn_copy_mcp_json.clicked.connect(on_copy_json)
        json_lbl_row.addWidget(self.btn_copy_mcp_json)
        manual_lay.addLayout(json_lbl_row)

        json_box = QTextEdit()
        json_box.setObjectName("McpJsonBox")
        json_box.setLayoutDirection(Qt.LeftToRight)
        json_box.setPlainText(self._mcp_json_str)
        json_box.setReadOnly(True)
        json_box.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        json_lines = self._mcp_json_str.count("\n") + 2
        json_box.setFixedHeight(max(theme.scaled_int(150),
                                    min(theme.scaled_int(260),
                                        json_lines * theme.scaled_int(19))))
        json_box.setStyleSheet(
            f"QTextEdit#McpJsonBox {{ background: {theme.PALETTE['code_bg']}; color: {theme.PALETTE['text']}; "
            f"border: 1px solid {theme.PALETTE['code_border']}; border-radius: {theme.METRICS['radius']}px; "
            f"font-family: Consolas, monospace; font-size: {theme.scaled_px(12)}; "
            f"padding: 12px; }}"
        )
        manual_lay.addWidget(json_box)
        vbox.addWidget(manual_card)

        vbox.addStretch()
        return widget

    def _build_faq_tab(self) -> QWidget:
        widget = QWidget()
        vbox = QVBoxLayout(widget)
        vbox.setContentsMargins(12, 10, 12, 8)
        vbox.setSpacing(8)

        faqs = [
            (tr("help_faq_q1"), tr("help_faq_a1")),
            (tr("help_faq_q2"), tr("help_faq_a2")),
            (tr("help_faq_q3"), tr("help_faq_a3")),
            (tr("help_faq_q4"), tr("help_faq_a4")),
        ]

        for q, a in faqs:
            card = QFrame()
            card.setObjectName("StepCard")
            c_lay = QVBoxLayout(card)
            c_lay.setContentsMargins(14, 10, 14, 10)
            c_lay.setSpacing(4)

            q_lbl = QLabel(f"<b>{q}</b>")
            q_lbl.setStyleSheet(f"QLabel {{ font-size: {theme.scaled_px(13)}; "
                                f"color: {theme.PALETTE['accent_text']}; }}")
            q_lbl.setWordWrap(True)
            c_lay.addWidget(q_lbl)

            a_lbl = QLabel(a)
            a_lbl.setWordWrap(True)
            c_lay.addWidget(a_lbl)

            vbox.addWidget(card)

        vbox.addStretch()
        return widget

