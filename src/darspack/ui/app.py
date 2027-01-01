"""Application wiring (اجراهای برنامه): settings, language, theme, fonts.

Settings live in `settings.json` inside the library folder — one place
for everything the app owns, easy to back up by copying one folder.
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

from PySide6.QtCore import QLockFile, Qt, QThread, QTranslator
from PySide6.QtGui import QFont, QIcon
from PySide6.QtWidgets import QApplication, QMessageBox

from .. import APP_NAME, asset_path
from .. import i18n
from ..paths import default_library_path, library_location_risk
from . import theme
from . import motion
from .user_errors import atomic_write_text

DEFAULT_LIBRARY = default_library_path()


class PersianTranslator(QTranslator):
    """Translate Qt's built-in dialog and button strings to Persian (Yes/No/OK/Cancel/Close)."""

    _MAPPING = {
        "&Yes": "بله",
        "Yes": "بله",
        "&No": "خیر",
        "No": "خیر",
        "&OK": "تأیید",
        "OK": "تأیید",
        "&Cancel": "لغو",
        "Cancel": "لغو",
        "&Close": "بستن",
        "Close": "بستن",
        "&Save": "ذخیره",
        "Save": "ذخیره",
        "&Open": "باز کردن",
        "Open": "باز کردن",
        "&Discard": "رد کردن",
        "Discard": "رد کردن",
        "&Apply": "اعمال",
        "Apply": "اعمال",
        "&Help": "راهنما",
        "Help": "راهنما",
    }

    def translate(self, context, sourceText, disambiguation=None, n=-1):
        if sourceText in self._MAPPING:
            return self._MAPPING[sourceText]
        # Return None (null QString) so Qt keeps unmapped native strings/shortcuts
        # instead of replacing them with an empty string.
        return None


FONT_SIZE_MIN = theme.FONT_SIZE_MIN
FONT_SIZE_MAX = theme.FONT_SIZE_MAX


def sanitize_settings(settings: dict) -> tuple[dict, bool]:
    """Validate a settings dict in place; return (settings, damaged).

    Mistyped values fall back to safe defaults instead of crashing
    startup (H5): a corrupt settings.json must never open an empty
    library silently or raise AttributeError on a non-dict document.
    `damaged` is True when anything had to be repaired.
    """
    if not isinstance(settings, dict):
        return {}, True
    damaged = False
    language = settings.get("language", "fa")
    if language not in ("fa", "en"):
        settings["language"] = "fa"
        damaged = True
    # Theme (پوسته): a family + a dark/light mode, migrated from the
    # legacy single `theme` key so an existing settings file keeps the
    # look it had ("light" → Classic light, "green" → Green dark).
    if "theme" in settings:
        legacy = settings.pop("theme")
        family, mode = theme.family_and_mode(legacy)
        settings["theme_family"] = family
        settings["theme_mode"] = mode
        if legacy not in theme.THEMES:
            damaged = True
    if ("theme_family" in settings
            and settings["theme_family"] not in theme.THEME_FAMILIES):
        settings["theme_family"] = "classic"
        damaged = True
    if "theme_mode" in settings and settings["theme_mode"] not in theme.THEME_MODES:
        settings["theme_mode"] = "dark"
        damaged = True
    if "follow_system" in settings and not isinstance(settings["follow_system"], bool):
        settings["follow_system"] = False
        damaged = True
    # Opt-in content detection: only a real bool counts, and a damaged
    # value must fall back to OFF — never silently switch it on.
    if ("detect_from_content" in settings
            and not isinstance(settings["detect_from_content"], bool)):
        settings["detect_from_content"] = False
        damaged = True
    raw_size = settings.get("font_size", 10)
    if isinstance(raw_size, bool) or not isinstance(raw_size, (int, float, str)):
        settings["font_size"] = 10
        damaged = True
    else:
        try:
            size = int(raw_size)
        except (TypeError, ValueError, OverflowError):
            # OverflowError: json parses 1e400 (and bare Infinity) as
            # float("inf"), and int(inf) raises it — a value TypeError
            # and ValueError never see.
            settings["font_size"] = 10
            damaged = True
        else:
            clamped = max(FONT_SIZE_MIN, min(FONT_SIZE_MAX, size))
            settings["font_size"] = clamped
            if clamped != size:
                damaged = True
    library = settings.get("library")
    if library is not None and (not isinstance(library, str)
                                or not library.strip()):
        settings.pop("library", None)
        damaged = True
    return settings, damaged


_LIBRARY_RE = re.compile(r'"library"\s*:\s*"((?:[^"\\]|\\.)*)"')


def _decode_json_string_loose(raw: str) -> str:
    """Decode a JSON string body, tolerating invalid escapes.

    A settings file written by json.dumps escapes Windows backslashes
    and decodes strictly. But a damaged file can hold a raw Windows
    path, with single backslashes, whose escape-like sequences are
    not valid JSON escapes, so strict decoding fails. In that case
    the value is returned exactly as written: decoding its backslash
    sequences as JSON escapes would corrupt the path (a folder name
    starting with "r" is not a carriage return).
    """
    try:
        return json.loads(f'"{raw}"')
    except (json.JSONDecodeError, ValueError):
        return raw


def _recover_library_path(raw_text: str) -> Path | None:
    """Best-effort recovery of the library path from a damaged settings.json.

    A file truncated mid-write usually still holds the "library" line;
    if that path is a real folder, the user's library is found instead
    of silently opening an empty default one (H5). Both readings of
    the value are tried: the strictly decoded one (a properly escaped
    path) and the raw text as written (a raw Windows path, whose
    backslash sequences are not valid JSON escapes). The first one
    that is a real folder wins. Returns None when nothing usable
    can be recovered.
    """
    match = _LIBRARY_RE.search(raw_text)
    if not match:
        return None
    raw_value = match.group(1)
    for value in (_decode_json_string_loose(raw_value), raw_value):
        if value.strip():
            path = Path(value)
            if path.is_dir():
                return path
    return None


def load_settings(warnings: list[str] | None = None) -> tuple[dict, Path, bool]:
    """Read settings.json from the (possibly default) library folder.

    Returns (settings, settings_path, damaged). A corrupt file, a
    non-dict document, or mistyped values never crash startup and
    never silently open an empty library: values fall back to safe
    defaults, the last known library path is recovered when it is
    still readable, and `damaged` tells run() to warn the user (H5).
    A library path that points at a file (not a folder) — the H6
    brick — falls back to the default library instead of crashing
    the next launch.
    """
    library = DEFAULT_LIBRARY
    bootstrap = library / "settings.json"
    settings: dict = {}
    damaged = False
    if bootstrap.exists():
        try:
            raw_text = bootstrap.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            damaged = True
        else:
            try:
                parsed = json.loads(raw_text)
            except json.JSONDecodeError:
                damaged = True
                recovered = _recover_library_path(raw_text)
                if recovered is not None:
                    library = recovered
            else:
                if not isinstance(parsed, dict):
                    damaged = True
                else:
                    settings = parsed
    settings, bad_values = sanitize_settings(settings)
    damaged = damaged or bad_values
    raw_library = settings.get("library")
    if isinstance(raw_library, str) and raw_library.strip():
        candidate = Path(raw_library)
        if candidate.exists() and not candidate.is_dir():
            # a file, not a folder (H6's brick): fall back, warn
            settings["library"] = str(library)
            damaged = True
        else:
            # A typo in the configured path used to create and open an
            # empty library silently, looking like total data loss.
            if not candidate.exists() and warnings is not None:
                warnings.append("library_missing")
            library = candidate
    try:
        library.mkdir(parents=True, exist_ok=True)
    except (OSError, ValueError):
        # ValueError: a hand-edited path with an embedded NUL character —
        # not an OSError, and it runs before any dialog could catch it.
        library = DEFAULT_LIBRARY
        settings["library"] = str(library)
        damaged = True
        try:
            library.mkdir(parents=True, exist_ok=True)
        except (OSError, ValueError):
            pass
    settings.setdefault("library", str(library))
    settings.setdefault("language", "fa")
    settings.setdefault("font_size", 10)
    settings.setdefault("theme_family", "classic")
    settings.setdefault("theme_mode", "dark")
    settings.setdefault("follow_system", False)
    # Off by default: reading file contents during import is the user's
    # call, so an existing settings.json without the key stays off.
    settings.setdefault("detect_from_content", False)
    path = library / "settings.json"
    try:
        atomic_write_text(
            path, json.dumps(settings, ensure_ascii=False, indent=2))
    except OSError:
        pass  # read-only folder: keep running with in-memory settings
    return settings, path, damaged


def apply_font_size(settings: dict, app: QApplication | None = None) -> None:
    """Apply the user's font size to the whole UI, live and at startup.

    The application font covers every widget without an explicit QSS
    size; the stylesheet is rebuilt with its sizes scaled to the same
    setting so the rest (nav rail, titles, chips, dialogs) follows too —
    an explicit QSS font-size would otherwise override the app font.
    """
    app = app or QApplication.instance()
    if app is not None:
        font = QFont(theme.load_fonts())
        try:
            size = int(settings.get("font_size", theme.BASE_FONT_SIZE))
        except (TypeError, ValueError, OverflowError):
            size = theme.BASE_FONT_SIZE
        size = max(FONT_SIZE_MIN, min(FONT_SIZE_MAX, size))
        font.setPointSize(size)
        app.setFont(font)
        app.setStyleSheet(theme.build_qss(font_size=size))


def _install_excepthook() -> None:
    """Show unexpected crashes instead of dying silently.

    The windowed exe has no console, so without this an uncaught
    exception in the UI thread would close the app with no message.
    """
    import threading
    from PySide6.QtCore import QObject, Signal
    from PySide6.QtWidgets import QMessageBox

    # Background Python threads (LAN web server, helpers) bypass
    # sys.excepthook, and Qt signals can also fire off non-GUI threads.
    # A QMessageBox may only be created on the GUI thread, so hop there
    # through a queued signal whenever we are off the UI thread.
    class _Bridge(QObject):
        report = Signal(str)

        def show(self, text: str) -> None:
            try:
                QMessageBox.critical(None, APP_NAME, text)
            except Exception:
                pass

    bridge = _Bridge()            # lives on the GUI thread
    bridge.report.connect(bridge.show)
    _install_excepthook._bridge = bridge      # keep it alive

    showing = False               # re-entrancy guard (see hook below)

    def hook(etype, value, tb):
        # The QMessageBox runs an application-modal event loop that still
        # dispatches timers and paints. A faulting periodic timer or a
        # paint callback that raises on every repaint would otherwise
        # re-enter this hook inside its own dialog, stacking one modal
        # per firing until the stack runs out. One dialog per exception
        # burst is enough; the rest just chain to the default hook.
        nonlocal showing
        if showing:
            return
        showing = True
        try:
            # The dialog gets the localized sentence only; the full
            # traceback still goes to the default hook (console/dev
            # builds) and is never shown to the user.
            try:
                sys.__excepthook__(etype, value, tb)
            except Exception:
                pass
            text = i18n.tr("err_unexpected")
            app = QApplication.instance()
            if app is not None and QThread.currentThread() != app.thread():
                bridge.report.emit(text)
            elif app is not None:
                QMessageBox.critical(None, APP_NAME, text)
            else:
                # No QApplication (startup/teardown window): a QWidget
                # here would abort the process natively (qFatal), so
                # only the default hook runs.
                sys.__excepthook__(etype, value, tb)
        except Exception:
            pass
        finally:
            showing = False

    sys.excepthook = hook

    def thread_hook(args):
        if args.exc_type is SystemExit:
            return
        try:
            bridge.report.emit(i18n.tr("err_unexpected"))
        except Exception:
            pass
        threading.__excepthook__(args)

    threading.excepthook = thread_hook


def _try_acquire_instance_lock(library: Path) -> tuple[QLockFile | None, object]:
    """Acquire the per-library lock and return ``(lock, error)``."""
    try:
        library.mkdir(parents=True, exist_ok=True)
    except OSError:
        return None, QLockFile.PermissionError
    lock = QLockFile(str(library / ".darspack.lock"))
    # tryLock() takes a timeout in ms — 0 means "don't wait at all".
    if lock.tryLock(0):
        return lock, None
    return None, lock.error()


def acquire_instance_lock(library: Path) -> QLockFile | None:
    """One running copy per library (M20).

    Double-clicking the desktop icon twice used to open two windows on
    the same SQLite library: edits in one were invisible in the other
    until a manual refresh, and one window could delete a file the
    other still showed. The lock file lives in the library folder, so
    each library gets its own guard. A stale lock (a crashed run) is
    released automatically — QLockFile checks that the owning process
    is still alive. Returns the lock to hold, or None if another copy
    already holds it. The caller must keep the returned object alive
    for the whole session; destroying it releases the lock.
    """
    lock, _ = _try_acquire_instance_lock(library)
    return lock


def release_instance_lock(app=None) -> None:
    """Unlock the single-instance lock held by `app` (idempotent)."""
    app = app or QApplication.instance()
    lock = getattr(app, "_instance_lock", None) if app is not None else None
    if lock is None:
        return
    try:
        lock.unlock()
    except Exception:
        pass
    try:
        app._instance_lock = None
    except Exception:
        pass


def spawn_detached() -> bool:
    """Launch a fresh copy of the app as a detached process."""
    from PySide6.QtCore import QProcess
    # From source (`python -m darspack`), sys.argv[0] points directly at
    # __main__.py whose relative imports fail unless invoked with -m.
    launch_args = (sys.argv[1:] if getattr(sys, "frozen", False)
                   else ["-m", "darspack", *sys.argv[1:]])
    return bool(QProcess.startDetached(sys.executable, launch_args))


def restart_application(spawn=None, release=None, quit_app=None) -> bool:
    """Restart without racing the single-instance lock.

    Order matters: the lock is released FIRST (a new process that
    starts while the old one still holds it sees «already running»
    and exits), then quit is requested, then the new process is
    spawned. Each step is best-effort so a failure in one never
    strands the user without a relaunch attempt. Steps are
    injectable for tests.
    """
    app = QApplication.instance()
    release = release or (lambda: release_instance_lock(app))
    spawn = spawn or spawn_detached
    if quit_app is None:
        quit_app = (lambda: QApplication.quit()) if app is not None else (lambda: None)
    try:
        release()
    except Exception:
        pass
    try:
        quit_app()
    except Exception:
        pass
    try:
        return bool(spawn())
    except Exception:
        return False


APP_USER_MODEL_ID = "ArianArvin.DarsPack"


def _set_app_user_model_id() -> None:
    """Give this process an explicit Windows AppUserModelID (win32 only).

    A portable exe launched by path has no shortcut to inherit an
    identity from, and the Windows 11 taskbar then groups its window
    under the bare exe name with a generic icon — even though both the
    exe's icon resource and the window icon are correct (launching the
    same exe through a shortcut shows the right icon). An explicit ID
    makes the taskbar resolve the app icon from the executable.
    Best-effort by design: any failure leaves the default behaviour.
    """
    if sys.platform != "win32":
        return
    try:
        import ctypes
        set_id = ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID
        # Without argtypes ctypes passes a plain string as char*, and the
        # wide-string parameter then fails silently (verified locally).
        set_id.argtypes = [ctypes.c_wchar_p]
        set_id.restype = ctypes.c_int
        set_id(APP_USER_MODEL_ID)
    except Exception:
        pass


def _set_window_class_icon(hwnd: int) -> None:
    """Point the Qt window class at the app icon's HICONs (win32 only).

    Qt registers its window class with Qt's default window glyph before
    `setWindowIcon` can influence it, and for an app launched without a
    shortcut the taskbar takes its icon from that class — so a portable
    exe showed the generic window glyph in the taskbar even though the
    exe resource and the window icon were both correct. Replacing the
    class big/small icons with the bundled .ico fixes every window of
    the shared class. Best-effort: failures leave Qt's defaults.
    """
    if sys.platform != "win32" or not hwnd:
        return
    try:
        import ctypes
        user32 = ctypes.windll.user32
        user32.LoadImageW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p,
                                      ctypes.c_uint, ctypes.c_int,
                                      ctypes.c_int, ctypes.c_uint]
        user32.LoadImageW.restype = ctypes.c_void_p
        user32.SetClassLongPtrW.argtypes = [ctypes.c_void_p, ctypes.c_int,
                                            ctypes.c_void_p]
        user32.SetClassLongPtrW.restype = ctypes.c_void_p
        ico_path = str(asset_path("icon/darspack.ico"))
        # GCLP_HICON=-14 sized SM_CXICON=26; GCLP_HICONSM=-34 sized
        # SM_CXSMICON=49. IMAGE_ICON=1, LR_LOADFROMFILE=0x10.
        for class_icon, metric in ((-14, 26), (-34, 49)):
            size = user32.GetSystemMetrics(metric)
            hicon = user32.LoadImageW(None, ico_path, 1, size, size, 0x10)
            if hicon:
                user32.SetClassLongPtrW(hwnd, class_icon, hicon)
    except Exception:
        pass


def _smoke_requested(argv=None) -> bool:
    """True when the process was launched with ``--smoke``."""
    return "--smoke" in (sys.argv if argv is None else argv)


def _smoke_run(window, app) -> int:
    """Startup self-check for CI: show the main window, let one event
    pass run, close again and report success — never the blocking
    event loop (a startup deadlock or modal error therefore times
    out the job instead of passing as 'still running')."""
    window.show()
    app.processEvents()
    window.close()
    return 0


def run() -> None:
    # The QApplication and the crash hook exist BEFORE settings are read:
    # load_settings touches the filesystem (settings.json, mkdir), and an
    # exception there used to run before any hook — a silent death in the
    # windowed exe, which has no console to print a traceback to.
    app = QApplication(sys.argv)
    _install_excepthook()

    warnings: list[str] = []
    settings, settings_path, damaged = load_settings(warnings=warnings)
    i18n.set_language(settings.get("language", "fa"))
    # A second copy shows a message and exits instead of opening
    # a second window on the same library; permission/path errors report cleanly.
    lock, lock_err = _try_acquire_instance_lock(Path(settings["library"]))
    if lock is None:
        if lock_err == QLockFile.LockFailedError:
            QMessageBox.information(None, APP_NAME, i18n.tr("already_running"))
        else:
            QMessageBox.critical(
                None, APP_NAME,
                i18n.tr("lock_open_failed").format(path=settings["library"]))
        return
    app._instance_lock = lock           # held until the app quits
    app.aboutToQuit.connect(lambda: release_instance_lock(app))
    if damaged:
        # Plain warning, not a silent fallback: the user must know the
        # app did not open their usual library.
        QMessageBox.warning(
            None, i18n.tr("settings_damaged_title"),
            i18n.tr("settings_damaged_msg"))
    if i18n.language() == "fa":
        app._fa_translator = PersianTranslator(app)
        app.installTranslator(app._fa_translator)
    app.setApplicationName(APP_NAME)
    app.setWindowIcon(QIcon(str(asset_path("icon/darspack.ico"))))
    # After QApplication exists: platform integration may stamp its own
    # process identity at construction, so the explicit ID must be the
    # last word before any window is created.
    _set_app_user_model_id()
    app.setLayoutDirection(
        Qt.RightToLeft if i18n.language() == "fa" else Qt.LeftToRight)
    app.setStyle("Fusion")          # one predictable base before the QSS
    # Short fades for popups and dialogs; skipped on headless platforms
    # and with DARSPACK_NO_MOTION (see ui/motion.py).
    motion.install(app)
    theme.load_fonts()
    theme.apply_theme(app, theme.settings_theme_name(settings, app))
    # apply_font_size below rebuilds the stylesheet with the font scaled,
    # reading the palette apply_theme just installed.
    apply_font_size(settings, app)

    from .main_window import MainWindow
    try:
        window = MainWindow(Path(settings["library"]), settings, settings_path)
    except Exception as exc:
        # A corrupt or unopenable catalog (power loss, a pulled USB
        # drive, a locked db) used to die with the raw Python traceback.
        # The library files are untouched — say so in Persian and exit
        # cleanly; the backup/restore guide is the recovery path.
        from .user_errors import user_error_text
        QMessageBox.critical(
            None, APP_NAME,
            i18n.tr("library_open_failed_msg").format(
                path=settings["library"], err=user_error_text(exc)))
        return
    # Explicitly stamp the icon on the main window itself (not only the
    # application): the taskbar reads the window icon for apps that have
    # no shortcut registration to take one from.
    window.setWindowIcon(app.windowIcon())
    _set_window_class_icon(int(window.winId()))
    # Data-safety warnings: never silent about an empty-catalog recovery,
    # a mistyped/missing configured library, or a cloud/USB location.
    if getattr(getattr(window, "lib", None), "catalog_empty_with_files", False):
        QMessageBox.warning(
            window, i18n.tr("empty_catalog_title"),
            i18n.tr("empty_catalog_msg").format(path=settings["library"]))
    if "library_missing" in warnings:
        QMessageBox.warning(
            window, i18n.tr("library_risk_title"),
            i18n.tr("library_missing_msg").format(path=settings["library"]))
    if library_location_risk(Path(settings["library"])) is not None:
        QMessageBox.warning(
            window, i18n.tr("library_risk_title"),
            i18n.tr("library_cloud_msg").format(path=settings["library"]))
    if _smoke_requested():
        print("DarsPack ready", flush=True)
        sys.exit(_smoke_run(window, app))
    window.show()
    sys.exit(app.exec())
