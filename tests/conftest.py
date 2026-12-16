"""Shared test setup for the whole suite.

- Puts src/ on sys.path so the package imports without installation
  (pytest stays the only requirement for running the tests).
- Sets Qt's offscreen platform BEFORE any test module can import
  PySide6 or create a QApplication — a widget test without a display
  would otherwise crash Qt silently, with no error message anywhere
  (that exact failure mode cost a debugging session on 2026-10-24).
- One session-scoped QApplication shared by every Qt test: creating a
  second QApplication in the same process is a classic source of
  order-dependent crashes.
"""
import os
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

SRC = Path(__file__).resolve().parent.parent / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

import pytest

from darspack.core.library import Library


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
    removes the whole crash class.
    """
    import gc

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
    for thread in [o for o in gc.get_objects() if isinstance(o, QThread)]:
        if thread is QThread.currentThread():
            continue
        try:
            running = shiboken6.isValid(thread) and thread.isRunning()
        except RuntimeError:
            running = False
        if running:
            thread.wait(5000)
    shiboken6.delete(app)


@pytest.fixture(autouse=True)
def _no_modal_message_boxes(monkeypatch):
    """A real QMessageBox modal blocks forever under the offscreen
    platform — there is no user to click it, so any code path that
    reaches one hangs the whole suite until the CI job times out.
    Stub the static helpers (and instance exec) to answer at once;
    tests that care about a specific answer monkeypatch their own,
    which replaces these stubs for that test."""
    from PySide6.QtWidgets import QMessageBox
    monkeypatch.setattr(QMessageBox, "question",
                        staticmethod(lambda *a, **k: QMessageBox.Yes))
    for name in ("information", "warning", "critical", "about"):
        monkeypatch.setattr(QMessageBox, name,
                            staticmethod(lambda *a, **k: QMessageBox.Ok))
    monkeypatch.setattr(QMessageBox, "exec",
                        lambda self, *a, **k: QMessageBox.Ok)


@pytest.fixture(autouse=True)
def _destroy_top_level_widgets(_no_modal_message_boxes):
    """Destroy every top-level widget a test created, right after it.

    Leaked windows/dialogs stay alive for the whole session: each
    MainWindow leaves an event filter on the application and every
    widget is re-polished by each apply_theme/setStyleSheet call, so
    the suite slows quadratically and eventually blows the CI job
    timeout. Closing also stops share servers and background workers
    a bare library close never did. Depends on the message-box stub
    so a dirty dialog's discard confirmation cannot block teardown.
    """
    from PySide6.QtWidgets import QApplication
    app = QApplication.instance()
    # Widgets that already exist belong to wider-scoped fixtures
    # (e.g. a module-scoped driver window) — only destroy the ones
    # this test itself created.
    before = {id(w) for w in app.topLevelWidgets()} if app else set()
    yield
    from PySide6.QtCore import QEvent
    app = QApplication.instance()
    if app is None:
        return
    for widget in list(app.topLevelWidgets()):
        if id(widget) in before:
            continue
        try:
            widget.close()
        except Exception:
            pass
        widget.deleteLater()
    app.sendPostedEvents(None, QEvent.DeferredDelete)
    app.processEvents()


@pytest.fixture(autouse=True)
def _isolated_default_library(tmp_path, monkeypatch):
    """Keep every test away from the user's real default library: the
    settings dialog also writes the bootstrap settings.json there."""
    from darspack.ui import app as app_module
    monkeypatch.setattr(app_module, "DEFAULT_LIBRARY",
                        tmp_path / "default-lib")
    # The feedback queue/draft live in the per-user app-data folder;
    # point both platform env vars at tmp so tests never read or
    # write the real one (or each other's entries).
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "LocalAppData"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg-data"))


@pytest.fixture()
def library(tmp_path):
    """One open Library under tmp_path/lib, closed automatically.

    The common setup of most core tests, factored out so new tests
    stay short. Existing tests keep their own setups (additive only).
    """
    with Library(tmp_path / "lib") as lib:
        yield lib
