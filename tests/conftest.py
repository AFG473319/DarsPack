"""Shared test setup for the whole suite.

- Puts src/ on sys.path so the package imports without installation.
  Running the suite needs more than pytest itself: the autouse fixtures
  below import PySide6 (Qt widgets, offscreen) and some tooling tests
  import PyYAML, so the full requirements-dev.txt set (PySide6-Essentials,
  PyYAML, pytest-timeout, ...) must be installed.
- Sets Qt's offscreen platform BEFORE any test module can import
  PySide6 or create a QApplication — a widget test without a display
  would otherwise crash Qt silently, with no error message anywhere.
- One session-scoped QApplication shared by every Qt test: creating a
  second QApplication in the same process is a classic source of
  order-dependent crashes.
"""
import os
import sys
import time
import warnings
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

SRC = Path(__file__).resolve().parent.parent / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

import pytest

from darspack.core.library import Library

# Every modal call the stubs below answer, in order, as
# (kind, positional-args) tuples. Cleared at the start of each test so a
# test can assert which dialogs its code path reached and what the stub
# answered ("question" entries record the returned button too).
MESSAGE_BOX_CALLS = []


def _attr_value(obj, name):
    """Read an attribute that may be a plain value or a zero-arg method."""
    try:
        value = getattr(obj, name, "")
    except Exception:
        return ""
    if callable(value):
        try:
            value = value()
        except Exception:
            return ""
    return value or ""


def widget_label(widget):
    """Short human-readable name for a widget: class, objectName, title."""
    label = type(widget).__name__
    name = _attr_value(widget, "objectName")
    title = _attr_value(widget, "windowTitle")
    details = [text for text in (name, title) if text]
    if details:
        label += "(" + ", ".join(repr(text) for text in details) + ")"
    return label


def leaked_widget_names(before, after):
    """Labels for widgets in `after` that are not held by `before`.

    Identity is by object, not by id(): `before` holds references, so a
    pre-existing widget can neither be recycled into a false leak nor
    silently destroyed by teardown (wider-fixture windows stay put).
    """
    return [widget_label(widget) for widget in after
            if not any(widget is old for old in before)]


def thread_label(thread):
    """Short human-readable name for a QThread or a threading.Thread."""
    name = _attr_value(thread, "objectName") or _attr_value(thread, "name")
    label = type(thread).__name__
    if name:
        label += f"({name!r})"
    return label


def wait_for_threads(threads, budget_seconds=15.0):
    """Wait for each thread within one shared budget; name the stuck ones.

    `threads` are objects with a Qt-style ``wait(milliseconds) -> bool``
    (or any object whose wait returns a truthy value when finished).
    Returns the labels of threads that did not finish within the budget.
    """
    from PySide6.QtCore import QThread

    deadline = time.monotonic() + budget_seconds
    stuck = []
    for thread in threads:
        if thread is QThread.currentThread():
            continue
        remaining_ms = max(0, int((deadline - time.monotonic()) * 1000))
        try:
            finished = thread.wait(remaining_ms)
        except Exception:
            finished = False
        if not finished:
            stuck.append(thread_label(thread))
    return stuck


@pytest.fixture(scope="session")
def qapp():
    """The one QApplication for the whole test run (offscreen).

    Teardown destroys every Qt object while the interpreter is still
    fully alive. Thousands of widgets (dialogs, main windows) are
    created during the run; left alive, they are only destroyed by
    PySide's shutdown cleanup during interpreter finalization, where
    deleting them segfaults or corrupts the heap about one run in
    three (CI 3.12/3.14, local malloc_consolidate abort). Draining the
    event loop and deleting the top-level widgets, any stray worker
    thread and the application itself here, before pytest finishes,
    removes the whole crash class. Stuck QThreads are waited on within
    one ~15 s budget and named; still-alive plain Python threads are
    reported by name instead of ignored.
    """
    import gc
    import threading

    from PySide6.QtCore import QEvent, QThread
    from PySide6.QtWidgets import QApplication

    import shiboken6

    app = QApplication.instance() or QApplication([])
    yield app
    app.sendPostedEvents(None, QEvent.DeferredDelete)
    app.processEvents()
    for widget in list(app.topLevelWidgets()):
        widget.deleteLater()
    app.sendPostedEvents(None, QEvent.DeferredDelete)
    app.processEvents()
    running = []
    for thread in [o for o in gc.get_objects() if isinstance(o, QThread)]:
        if thread is QThread.currentThread():
            continue
        try:
            is_running = shiboken6.isValid(thread) and thread.isRunning()
        except RuntimeError:
            is_running = False
        if is_running:
            running.append(thread)
    stuck = wait_for_threads(running)
    python_threads = [
        thread_label(t) for t in threading.enumerate()
        if t is not threading.current_thread() and t.is_alive()
    ]
    problems = []
    if stuck:
        problems.append("QThreads still running at teardown: "
                        + ", ".join(stuck))
    if python_threads:
        problems.append("Python threads still running at teardown: "
                        + ", ".join(python_threads))
    if problems:
        report = "\n".join(problems)
        warnings.warn(report, UserWarning, stacklevel=1)
        if stuck and os.environ.get("CI", "").lower() in ("true", "1"):
            raise AssertionError(report)
    shiboken6.delete(app)


@pytest.fixture(autouse=True)
def _no_modal_message_boxes(monkeypatch):
    """A real modal dialog blocks forever under the offscreen platform —
    there is no user to click it, so any code path that reaches one hangs
    the whole suite until the job times out. Stub every modal surface to
    answer at once with the safe (non-destructive) choice:

    - ``QMessageBox.question`` answers No (the decline answer for the
      Yes/No confirmations the UI asks) and records the call.
    - Instance ``QMessageBox.exec`` answers a button the box actually
      offers: No when No is offered, then Cancel/Close, then Ok, then
      Yes; with none of those it returns the dialog Accepted value.
    - ``QFileDialog`` statics answer "cancelled" (empty selection).
    - ``QProgressDialog.exec`` answers Rejected and ``QDrag.exec``
      answers IgnoreAction, so neither can block a test.

    Tests that care about a specific answer monkeypatch their own,
    which replaces these stubs for that test.
    """
    from PySide6.QtCore import QUrl, Qt
    from PySide6.QtGui import QDrag
    from PySide6.QtWidgets import QDialog, QFileDialog, QMessageBox, QProgressDialog

    MESSAGE_BOX_CALLS.clear()

    def question(*args, **kwargs):
        result = QMessageBox.No
        MESSAGE_BOX_CALLS.append(("question", args, kwargs, result))
        return result

    def info_like(kind):
        def answer(*args, **kwargs):
            result = QMessageBox.Ok
            MESSAGE_BOX_CALLS.append((kind, args, kwargs, result))
            return result
        return answer

    def exec_box(self, *args, **kwargs):
        try:
            flags = int(self.standardButtons())
        except Exception:
            flags = 0
        result = int(QDialog.Accepted)
        for button in (QMessageBox.No, QMessageBox.Cancel,
                       QMessageBox.Close, QMessageBox.Ok, QMessageBox.Yes):
            if flags & int(button):
                result = button
                break
        MESSAGE_BOX_CALLS.append(("exec", (), {}, result))
        return result

    monkeypatch.setattr(QMessageBox, "question", staticmethod(question))
    for name in ("information", "warning", "critical", "about"):
        monkeypatch.setattr(QMessageBox, name,
                            staticmethod(info_like(name)))
    monkeypatch.setattr(QMessageBox, "exec", exec_box)
    monkeypatch.setattr(QMessageBox, "exec_", exec_box)

    monkeypatch.setattr(
        QFileDialog, "getOpenFileName",
        staticmethod(lambda *a, **k: ("", "")))
    monkeypatch.setattr(
        QFileDialog, "getOpenFileNames",
        staticmethod(lambda *a, **k: ([], "")))
    monkeypatch.setattr(
        QFileDialog, "getSaveFileName",
        staticmethod(lambda *a, **k: ("", "")))
    monkeypatch.setattr(
        QFileDialog, "getExistingDirectory",
        staticmethod(lambda *a, **k: ""))
    monkeypatch.setattr(
        QFileDialog, "getOpenFileUrl",
        staticmethod(lambda *a, **k: (QUrl(), "")))
    monkeypatch.setattr(
        QFileDialog, "getSaveFileUrl",
        staticmethod(lambda *a, **k: (QUrl(), "")))
    monkeypatch.setattr(
        QFileDialog, "getExistingDirectoryUrl",
        staticmethod(lambda *a, **k: QUrl()))

    monkeypatch.setattr(
        QProgressDialog, "exec",
        lambda self, *a, **k: int(QDialog.Rejected))
    monkeypatch.setattr(
        QProgressDialog, "exec_",
        lambda self, *a, **k: int(QDialog.Rejected))
    monkeypatch.setattr(
        QDrag, "exec", lambda self, *a, **k: int(Qt.IgnoreAction))
    monkeypatch.setattr(
        QDrag, "exec_", lambda self, *a, **k: int(Qt.IgnoreAction))


@pytest.fixture(autouse=True)
def _destroy_top_level_widgets(_no_modal_message_boxes, qapp):
    """Destroy every top-level widget a test created, right after it.

    Leaked windows/dialogs stay alive for the whole session: each
    MainWindow leaves an event filter on the application and every
    widget is re-polished by each apply_theme/setStyleSheet call, so
    the suite slows quadratically and eventually blows the job
    timeout. Closing also stops share servers and background workers
    a bare library close never did. Depends on the message-box stub
    so a dirty dialog's discard confirmation cannot block teardown.

    Widgets that already exist before the test belong to wider-scoped
    fixtures — they are held by reference and never destroyed here.
    A test-created widget that still survives close/delete is reported
    by class/object name: a warning locally, a failure under CI.
    """
    from PySide6.QtCore import QEvent
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance()
    before = list(app.topLevelWidgets()) if app else []
    yield
    app = QApplication.instance()
    if app is None:
        return
    created = [w for w in app.topLevelWidgets()
               if not any(w is old for old in before)]
    for widget in created:
        try:
            widget.close()
        except Exception:
            pass
        widget.deleteLater()
    app.sendPostedEvents(None, QEvent.DeferredDelete)
    app.processEvents()
    survivors = leaked_widget_names(before, list(app.topLevelWidgets()))
    if survivors:
        report = ("top-level widgets survived per-test teardown: "
                  + ", ".join(survivors))
        warnings.warn(report, UserWarning, stacklevel=1)
        if os.environ.get("CI", "").lower() in ("true", "1"):
            raise AssertionError(report)


@pytest.fixture(autouse=True)
def _isolated_default_library(tmp_path, monkeypatch):
    """Keep every test away from the user's real default library: the
    settings dialog also writes the bootstrap settings.json there, and
    home/app-data lookups must not read the real per-user folders."""
    from darspack.ui import app as app_module
    monkeypatch.setattr(app_module, "DEFAULT_LIBRARY",
                        tmp_path / "default-lib")
    # The feedback queue/draft live in the per-user app-data folder;
    # point both platform env vars at tmp so tests never read or
    # write the real one (or each other's entries).
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "LocalAppData"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg-data"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    monkeypatch.setenv("APPDATA", str(tmp_path / "AppData" / "Roaming"))


@pytest.fixture()
def library(tmp_path):
    """One open Library under tmp_path/lib, closed automatically.

    The common setup of most core tests, factored out so new tests
    stay short. Existing tests keep their own setups (additive only).
    """
    with Library(tmp_path / "lib") as lib:
        yield lib
