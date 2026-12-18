"""Regression tests for the silent-import-hang bug (2026-10-24).

A file that fails mid-import (locked by another program, unreadable)
used to kill the worker thread before the `done` signal — the UI stayed
on «در حال وارد کردن» forever with no error anywhere. These tests lock
in the contract: one bad file is counted and reported; `done` always
fires; the rest of the batch still imports.
"""
import time

from pathlib import Path

import pytest

import darspack.core.importer as importer
from darspack.core.importer import import_paths
from darspack.core.library import Library


def _wait_signal(signal, timeout=30):
    """Run a nested event loop until `signal` fires or the timeout hits.

    This is what QSignalSpy.wait() does internally — but wait() itself
    times out on signals emitted from another thread in this PySide6
    build (verified on 3.12 and 3.14: it returns False even though the
    signal arrives, and the emitting thread stalls until wait returns),
    so wait on a plain loop that quits on the signal instead. The
    caller checks the spy's count to tell a real emission from a
    timeout. Never a processEvents/sleep poll: the loop wakes only
    when the signal (or the timer) fires.
    """
    from PySide6.QtCore import QEventLoop, QTimer

    loop = QEventLoop()
    timer = QTimer()
    timer.setSingleShot(True)
    timer.timeout.connect(loop.quit)
    signal.connect(loop.quit)
    timer.start(timeout * 1000)
    loop.exec()


def _run_worker(worker, timeout=30):
    """Start the worker on its own thread and wait for `done` — the
    spy records the payload; the nested loop wakes on the signal.
    Returns the `done` payloads, each as a list. The thread is joined
    before returning, so nothing outlives the test."""
    from PySide6.QtTest import QSignalSpy

    from darspack.ui.workers import start_worker

    spy = QSignalSpy(worker.done)
    thread = start_worker(worker)
    _wait_signal(worker.done, timeout)
    assert spy.count() > 0, \
        "done never emitted — the UI would hang on 'importing'"
    thread.wait(5000)
    return [list(spy.at(i)) for i in range(spy.count())]


@pytest.fixture()
def batch(tmp_path, monkeypatch):
    """A folder: two good files + one that fails like a locked file."""
    folder = tmp_path / "from-telegram"
    folder.mkdir()
    (folder / "good1.pdf").write_bytes(b"one")
    (folder / "good2.pdf").write_bytes(b"two")
    (folder / "bad.pdf").write_bytes(b"boom")
    original = importer.shutil.copy2

    def fake_copy2(src, dst, **kwargs):
        if Path(str(src)).name == "bad.pdf":
            raise PermissionError("file locked by another program")
        return original(src, dst, **kwargs)

    monkeypatch.setattr(importer.shutil, "copy2", fake_copy2)
    return folder


def test_batch_import_survives_a_bad_file(tmp_path, batch):
    with Library(tmp_path / "lib") as lib:
        results = import_paths(lib, [batch])
        statuses = {r.path.name: r.status for r in results}
        assert statuses["good1.pdf"] == "imported"
        assert statuses["good2.pdf"] == "imported"
        assert statuses["bad.pdf"] == "error"
        error = next(r for r in results if r.status == "error")
        assert "PermissionError" in error.message_fa
        count = lib.conn.execute("SELECT COUNT(*) c FROM files").fetchone()["c"]
        assert count == 2


def test_import_worker_always_emits_done(tmp_path, batch, qapp):
    from darspack.ui.workers import ImportWorker

    worker = ImportWorker(str(tmp_path / "lib"), [batch], keep_duplicates=True)
    received = _run_worker(worker)
    imported, duplicates, errors, messages, new_ids = received[0]
    assert (imported, duplicates, errors) == (2, 0, 1)
    assert any("bad.pdf" in m for m in messages)
    assert len(new_ids) == 2            # ids for the classification dialog


def test_import_worker_reports_progress(tmp_path, qapp):
    """The UI progress contract: (1, total, name) then (2, total, name)."""
    from PySide6.QtTest import QSignalSpy

    from darspack.ui.workers import ImportWorker, start_worker

    folder = tmp_path / "from"
    folder.mkdir()
    (folder / "one.pdf").write_bytes(b"1")
    (folder / "two.pdf").write_bytes(b"2")

    worker = ImportWorker(str(tmp_path / "lib"), [folder])
    progress_spy = QSignalSpy(worker.progress)
    done_spy = QSignalSpy(worker.done)
    thread = start_worker(worker)
    _wait_signal(worker.done)
    assert done_spy.count() > 0, "done never emitted"
    thread.wait(5000)
    progress = [tuple(progress_spy.at(i))
                for i in range(progress_spy.count())]
    # The walk is lazy (no whole-tree listing up front), so the total
    # is reported as 0 (indeterminate); files still arrive in order.
    assert progress[:2] == [(1, 0, "one.pdf"), (2, 0, "two.pdf")]


def test_catastrophic_failure_still_reports_and_logs(tmp_path, monkeypatch, qapp):
    """If even opening the library dies, `done` must still fire — and the
    windowed exe needs the traceback in error.log (it has no console).

    Uses the session-scoped `qapp` fixture: creating a throwaway
    QCoreApplication per test and destroying it before a QApplication
    exists in the same process corrupts the heap on Python 3.14
    (access violation in the CI 3.14 job; heap corruption under
    PYTHONMALLOC=debug locally). One shared QApplication for the
    whole run, as conftest.py prescribes.
    """
    import darspack.ui.workers as workers_mod

    from darspack.ui.workers import ImportWorker

    (tmp_path / "lib").mkdir()          # error.log's parent must exist

    def boom(self):
        raise RuntimeError("disk gone")
    monkeypatch.setattr(workers_mod.Library, "open", boom)

    worker = ImportWorker(str(tmp_path / "lib"), [tmp_path])
    received = _run_worker(worker)
    imported, duplicates, errors, messages, new_ids = received[0]
    assert (imported, duplicates, errors) == (0, 0, 1)
    assert any("خطای غیرمنتظره" in m for m in messages)
    log = (tmp_path / "lib" / "error.log").read_text(encoding="utf-8")
    assert "import crashed" in log
    assert "RuntimeError" in log


def test_import_worker_cancel_stops_the_batch(tmp_path, monkeypatch, qapp):
    """Cancel stops the batch promptly — including a file still in
    flight, whose cancel reaches the importer before its copy — and
    `done` still fires (the window relies on that to close cleanly
    mid-import)."""
    import darspack.ui.workers as workers_mod

    from darspack.ui.workers import ImportWorker

    folder = tmp_path / "from"
    folder.mkdir()
    for i in range(5):
        (folder / f"f{i}.pdf").write_bytes(b"x")

    real_import = workers_mod.import_file

    def slow_import(lib, path, **kwargs):
        time.sleep(0.4)
        return real_import(lib, path, **kwargs)

    monkeypatch.setattr(workers_mod, "import_file", slow_import)

    from PySide6.QtTest import QSignalSpy

    from darspack.ui.workers import start_worker

    worker = ImportWorker(str(tmp_path / "lib"), [folder])
    progress_spy = QSignalSpy(worker.progress)
    done_spy = QSignalSpy(worker.done)
    thread = start_worker(worker)
    _wait_signal(worker.progress)
    assert progress_spy.count() > 0, "no progress before cancel"
    worker.cancel()          # lands while the first file is still copying
    _wait_signal(worker.done)
    assert done_spy.count() > 0, "done never emitted after cancel"
    thread.wait(5000)
    imported, duplicates, errors, messages, new_ids = done_spy.at(0)
    assert imported < 5, "cancel did not stop the import"
    # The file in flight was interrupted before its copy finished, so
    # it is not counted as imported; nothing may be tallied beyond it.
    assert imported + duplicates + errors <= 1


# --- package import through the core path ------------------------------------


def _handmade_package(zip_path, entries_members):
    """Write a minimal درس‌پک ZIP from (entry dict, member bytes) pairs."""
    import hashlib
    import json
    import zipfile

    manifest = {"format": "darspack-package", "version": 1,
                "created": "2026-01-01T00:00:00", "files": []}
    with zipfile.ZipFile(zip_path, "w") as zf:
        for entry, data in entries_members:
            full = dict(entry)
            full.setdefault("sha256", hashlib.sha256(data).hexdigest())
            full.setdefault("size", len(data))
            manifest["files"].append(full)
            zf.writestr(full["path"], data)
        zf.writestr("manifest.json",
                    json.dumps(manifest, ensure_ascii=False).encode("utf-8"))
        zf.writestr("index.html", "<html></html>")
    return zip_path


def _run_import_worker(worker, timeout=30):
    from darspack.ui.workers import start_worker

    captured_prefills = {}
    worker.done.connect(
        lambda *_a: captured_prefills.update(
            getattr(worker, "result_prefills", {}) or {}))
    received = _run_worker(worker, timeout)
    return received[0], captured_prefills


def test_package_import_refuses_bytes_changed_after_verify(tmp_path, qapp):
    """Verify a package, swap different bytes in at the same path, then
    import via the worker: the core re-verifies, so nothing from the
    changed archive reaches the library under the old verdict."""
    import zipfile

    from darspack.core.manifest import verify_package
    from darspack.ui.workers import ImportWorker

    pkg = _handmade_package(tmp_path / "pkg.zip", [
        ({"name": "درس.pdf", "path": "files/001 - درس.pdf",
          "subject": "ریاضی", "kind": "جزوه"}, b"original bytes"),
    ])
    assert verify_package(str(pkg)).ok is True

    # Same member name and length, different bytes (bad SHA-256).
    swapped = tmp_path / "swapped.zip"
    with zipfile.ZipFile(pkg) as src, zipfile.ZipFile(swapped, "w") as dst:
        for item in src.infolist():
            data = src.read(item.filename)
            if item.filename.startswith("files/"):
                data = b"X" + data[1:]
            dst.writestr(item, data)
    swapped.replace(pkg)

    worker = ImportWorker(str(tmp_path / "lib"), [],
                          package_path=str(pkg))
    (imported, duplicates, errors, messages, new_ids), _pre = \
        _run_import_worker(worker)
    assert (imported, duplicates) == (0, 0)
    assert errors >= 1 and messages
    with Library(tmp_path / "lib") as lib:
        count = lib.conn.execute("SELECT COUNT(*) FROM files").fetchone()[0]
    assert count == 0


def test_package_import_refuses_extra_member_after_verify(tmp_path, qapp):
    """An archive that gains a member after verification is refused
    whole — the extra bytes are never quietly imported or ignored."""
    import zipfile

    from darspack.core.manifest import verify_package
    from darspack.ui.workers import ImportWorker

    pkg = _handmade_package(tmp_path / "pkg.zip", [
        ({"name": "درس.pdf", "path": "files/001 - درس.pdf",
          "kind": "جزوه"}, b"original bytes"),
    ])
    assert verify_package(str(pkg)).ok is True

    widened = tmp_path / "widened.zip"
    with zipfile.ZipFile(pkg) as src, zipfile.ZipFile(widened, "w") as dst:
        for item in src.infolist():
            dst.writestr(item, src.read(item.filename))
        dst.writestr("files/002 - extra.pdf", b"smuggled bytes")
    widened.replace(pkg)

    worker = ImportWorker(str(tmp_path / "lib"), [],
                          package_path=str(pkg))
    (imported, duplicates, errors, messages, new_ids), _pre = \
        _run_import_worker(worker)
    assert (imported, duplicates) == (0, 0)
    assert errors >= 1 and messages
    with Library(tmp_path / "lib") as lib:
        count = lib.conn.execute("SELECT COUNT(*) FROM files").fetchone()[0]
    assert count == 0


def test_package_import_nested_member_metadata_reaches_importer(
        tmp_path, qapp):
    """A nested member (files/sub/…) imports under its manifest display
    name with kind/chapter applied and subject/tags as pre-fill only."""
    from darspack.core.manifest import verify_package
    from darspack.ui.workers import ImportWorker

    pkg = _handmade_package(tmp_path / "pkg.zip", [
        ({"name": "جزوه‌ی تو در تو.pdf",
          "path": "files/sub/001 - جزوه‌ی تو در تو.pdf",
          "subject": "ریاضی", "tags": ["میان‌ترم"],
          "kind": "جزوه", "chapter": 3, "lesson": 2,
          "school_year": "1405-1404"}, b"nested lesson bytes"),
    ])
    assert verify_package(str(pkg)).ok is True

    worker = ImportWorker(str(tmp_path / "lib"), [],
                          package_path=str(pkg))
    (imported, duplicates, errors, messages, new_ids), prefills = \
        _run_import_worker(worker)
    assert (imported, duplicates, errors) == (1, 0, 0), messages
    assert len(new_ids) == 1
    prefill = prefills.get(new_ids[0]) or {}
    assert prefill.get("subject") == "ریاضی"
    assert prefill.get("tags") == ["میان‌ترم"]
    with Library(tmp_path / "lib") as lib:
        row = lib.conn.execute(
            "SELECT original_name, subject_id, kind, chapter, lesson "
            "FROM files").fetchone()
    assert row["original_name"] == "جزوه‌ی تو در تو.pdf"
    assert row["subject_id"] is None      # pre-fill only, never stored
    assert row["kind"] == "جزوه" and row["chapter"] == 3 and row["lesson"] == 2


# --- search failures ----------------------------------------------------------


def test_search_worker_failure_emits_failed_without_rows(
        tmp_path, monkeypatch, qapp):
    """A raising query surfaces `failed` with a user-facing message and
    emits no rows result an empty table could be mistaken for."""
    import darspack.ui.workers as workers_mod

    from darspack.i18n import tr
    from darspack.ui.workers import SearchWorker

    def boom(root):
        raise RuntimeError("catalog gone")
    monkeypatch.setattr(workers_mod.Library, "for_background",
                        staticmethod(boom))
    worker = SearchWorker(str(tmp_path / "lib"), 3, query="x")
    failed, done = [], []
    worker.failed.connect(failed.append)
    worker.done.connect(lambda *a: done.append(a))
    worker.run()
    assert done == []
    assert failed == [tr("err_search_failed")]


# --- import start honesty -----------------------------------------------------


def test_run_import_worker_reports_whether_it_started(tmp_path, qapp):
    from darspack.ui.workers import ImportWorker, run_import_worker

    assert run_import_worker(None) is False

    folder = tmp_path / "from"
    folder.mkdir()
    (folder / "one.pdf").write_bytes(b"1")
    worker = ImportWorker(str(tmp_path / "lib"), [folder])
    payloads = []
    worker.done.connect(lambda *a: payloads.append(a))
    assert run_import_worker(worker) is True
    _wait_signal(worker.done)
    assert payloads and payloads[0][0] == 1


# --- per-file error localisation ----------------------------------------------


def test_import_worker_error_text_localised_in_english(
        tmp_path, monkeypatch, qapp):
    """English mode never shows a Persian core message: the result's
    English message wins when present, otherwise a generic localized
    line naming the file."""
    import darspack.ui.workers as workers_mod

    from darspack import i18n
    from darspack.i18n import tr
    from darspack.ui.workers import ImportWorker

    folder = tmp_path / "from"
    folder.mkdir()
    (folder / "bad.pdf").write_bytes(b"x")

    class _Result:
        status = "error"
        message_fa = "خطای فارسی"
        file_id = None
        prefill = None

    monkeypatch.setattr(workers_mod, "import_file",
                        lambda lib, path, **kw: _Result())
    previous = i18n.language()
    try:
        i18n.set_language("en")
        generic = tr("err_import_file").format(name="bad.pdf")
        worker = ImportWorker(str(tmp_path / "lib"), [folder])
        got = []
        worker.done.connect(lambda *a: got.append(a))
        worker.run()
        messages = got[0][3]
        assert messages == [generic], messages
        assert not any("؀" <= ch <= "ۿ" for ch in messages[0])

        class _ResultEn(_Result):
            message_en = "could not read the file"

        monkeypatch.setattr(workers_mod, "import_file",
                            lambda lib, path, **kw: _ResultEn())
        worker2 = ImportWorker(str(tmp_path / "lib2"), [folder])
        got2 = []
        worker2.done.connect(lambda *a: got2.append(a))
        worker2.run()
        assert got2[0][3] == ["could not read the file"]
    finally:
        i18n.set_language(previous)


# --- feedback poster redirects ------------------------------------------------


def test_feedback_redirect_policy_same_host_only():
    from darspack.ui.workers import _feedback_redirect_allowed as allowed

    assert allowed("https://api.example/fb", "https://api.example/next")
    assert not allowed("https://api.example/fb", "https://other.example/x")
    assert not allowed("https://api.example/fb", "http://api.example/x")
    assert not allowed("https://api.example:8443/fb",
                       "https://api.example/fb")
    assert allowed("http://127.0.0.1:8000/fb", "http://127.0.0.1:8000/next")
    assert allowed("http://127.0.0.1:8000/fb", "https://127.0.0.1:8000/next")
    assert not allowed("http://127.0.0.1:8000/fb", "http://127.0.0.1:9000/x")
    assert not allowed("http://example.com/fb", "http://example.com/next")
    assert not allowed("https://api.example/fb", "ftp://api.example/x")


def _feedback_server(routes):
    """A throwaway HTTP server; routes maps path → (hits list, reply fn)."""
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            entry = routes.get(self.path)
            if entry is None:
                self.send_response(404)
                self.end_headers()
                return
            hits, reply = entry
            hits.append(self.path)
            reply(self)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server


def test_feedback_poster_refuses_cross_host_redirect(tmp_path, qapp):
    from darspack.ui.workers import FeedbackPoster

    evil_hits = []
    evil = _feedback_server({
        "/evil": (evil_hits, lambda h: (h.send_response(200),
                                        h.end_headers()))})

    def redirect_to_evil(handler):
        handler.send_response(302)
        handler.send_header(
            "Location", f"http://127.0.0.1:{evil.server_address[1]}/evil")
        handler.end_headers()

    front_hits = []
    front = _feedback_server({"/fb": (front_hits, redirect_to_evil)})
    try:
        poster = FeedbackPoster(
            f"http://127.0.0.1:{front.server_address[1]}/fb", {"x": 1})
        got = []
        poster.done.connect(got.append)
        poster.run()
        assert got == [False]          # refused → treated as not sent
        assert front_hits == ["/fb"]
        assert evil_hits == []         # the other host was never contacted
    finally:
        front.shutdown()
        evil.shutdown()


def test_feedback_poster_follows_same_host_redirect(tmp_path, qapp):
    from darspack.ui.workers import FeedbackPoster

    hits = []

    def redirect_same(handler):
        handler.send_response(302)
        handler.send_header("Location", "/ok")
        handler.end_headers()

    def ok(handler):
        handler.send_response(200)
        handler.end_headers()

    server = _feedback_server({"/fb": (hits, redirect_same),
                               "/ok": (hits, ok)})
    try:
        poster = FeedbackPoster(
            f"http://127.0.0.1:{server.server_address[1]}/fb", {"x": 1})
        got = []
        poster.done.connect(got.append)
        poster.run()
        assert got == [True]
        assert hits == ["/fb", "/ok"]
    finally:
        server.shutdown()
