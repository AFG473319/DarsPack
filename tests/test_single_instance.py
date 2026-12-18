"""Single-instance guard (M20): two copies must not open one library.

The lock is a QLockFile in the library folder, so a second copy starting
on the same library sees it held and exits instead of the two processes
fighting over the same SQLite file (one writing while the other shows
stale rows — the M22 case).
"""
from darspack.ui.app import acquire_instance_lock


def test_second_lock_attempt_fails_while_first_is_held(tmp_path):
    lib_dir = tmp_path / "lib"
    lib_dir.mkdir()
    first = acquire_instance_lock(lib_dir)
    assert first is not None
    try:
        assert acquire_instance_lock(lib_dir) is None
    finally:
        first.unlock()


def test_lock_is_reacquirable_after_release(tmp_path):
    lib_dir = tmp_path / "lib"
    lib_dir.mkdir()
    first = acquire_instance_lock(lib_dir)
    assert first is not None
    first.unlock()
    second = acquire_instance_lock(lib_dir)
    assert second is not None
    second.unlock()


def test_stale_lock_from_a_dead_process_is_reacquired(tmp_path):
    """A crashed run leaves .darspack.lock behind; QLockFile must see the
    owning pid is gone and let the next start take the lock instead of
    refusing forever."""
    import socket

    from darspack.ui.app import acquire_instance_lock

    lib_dir = tmp_path / "lib"
    lib_dir.mkdir()
    # QLockFile's on-disk format: pid, hostname, app name, one per line;
    # the old mtime is what a crashed run of yesterday looks like
    lock_path = lib_dir / ".darspack.lock"
    lock_path.write_text(
        f"999999\n{socket.gethostname()}\ndarspack\n", encoding="utf-8")
    import os
    import time
    old = time.time() - 3600
    os.utime(lock_path, (old, old))
    lock = acquire_instance_lock(lib_dir)
    assert lock is not None
    lock.unlock()


def test_uncreatable_library_reports_permission_error(tmp_path, monkeypatch):
    """The lock helper's error branch: a library folder that cannot be
    created (ACL, read-only drive) is a PermissionError, not a crash and
    not a silent None."""
    from pathlib import Path

    from PySide6.QtCore import QLockFile

    from darspack.ui import app as app_module

    real_mkdir = Path.mkdir

    def denied(self, *args, **kwargs):
        if self == tmp_path / "no-access":
            raise PermissionError("denied")
        return real_mkdir(self, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", denied)
    lock, error = app_module._try_acquire_instance_lock(tmp_path / "no-access")
    assert lock is None
    assert error == QLockFile.PermissionError


def test_smoke_helper_shows_processes_and_closes_without_exec():
    """The hidden startup check: show the window, let one event pass run,
    close again and report success — never the blocking event loop (the
    fake app has no exec(), so entering it would fail here)."""
    from darspack.ui.app import _smoke_run

    order = []

    class FakeWindow:
        def show(self):
            order.append("show")

        def close(self):
            order.append("close")

    class FakeApp:
        def processEvents(self):
            order.append("process")

    assert _smoke_run(FakeWindow(), FakeApp()) == 0
    assert order == ["show", "process", "close"]


def test_smoke_flag_detection():
    from darspack.ui.app import _smoke_requested

    assert _smoke_requested(["--smoke"]) is True
    assert _smoke_requested(["-m", "darspack"]) is False
    assert _smoke_requested([]) is False
