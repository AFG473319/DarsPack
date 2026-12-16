"""Background workers (نخ‌های پس‌زمینه).

Hashing and copying big files can take seconds — running them on the UI
thread would freeze the window. Each worker is a plain QObject moved
onto its own QThread (Qt's recommended worker pattern — a Python
QThread subclass raced in the C++ layer and crashed the Windows
Python 3.14 CI job with an access violation), does the work, and
reports back via Qt signals. `start_worker` owns the lifecycle:
thread.started runs the worker, the worker's `done` quits the thread,
and both objects delete themselves when the thread finishes.

Each worker opens its OWN connection to the catalog (one connection
per thread, WAL mode).

Error rule: a bad file (locked by another program, unreadable, deleted
mid-import) is counted and reported — it must never kill the worker
thread, because a dead worker means the UI waits for a `done` signal
that never comes (the "stuck on importing" bug, 2026-10-24).
"""
from __future__ import annotations

import shutil
import tempfile
import traceback
import zipfile
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QObject, QThread, Signal, Slot

from .user_errors import (
    NotEnoughSpaceError, check_package_space, not_enough_space_text,
    strip_package_prefix, user_error_text,
)

from .. import __version__          # for the FeedbackPoster User-Agent
from ..core.dedup import duplicate_groups, rename_hints, version_conflicts
from ..core.importer import import_file, iter_files
from ..core.library import Library
from ..core.stats import library_stats


# Threads that outlived their owner's shutdown wait are unparented and
# parked here. Destroying a running QThread aborts the whole process
# (Qt qFatal "QThread: Destroyed while thread is still running"), so a
# closing window must not own one that is still mid-file. The park keeps
# a Python reference alive until run() returns and the
# finished→deleteLater wiring in start_worker cleans the object up; if
# the process exits first, the OS reclaims it.
LINGERING_THREADS: list[QThread] = []


def start_worker(worker, parent=None):
    """Run a worker QObject on a fresh QThread; return the thread.

    The worker object must have no parent (an object with a parent
    cannot be moved to another thread) and must expose a `run` slot
    and a `done` signal. Wiring: thread.started calls run on the new
    thread; done quits the thread; thread.finished deletes both
    objects. Callers keep the returned QThread to wait on it at
    shutdown — the worker itself is deleted by the thread, so never
    touch it after `done` fires.
    """
    thread = QThread(parent)
    worker.moveToThread(thread)
    thread.started.connect(worker.run)
    # NOTE: this stays a plain (queued) connection on purpose. A
    # DirectConnection here made the thread quit and delete the worker
    # while a test still held a QSignalSpy on its `done` signal, and
    # PySide6 segfaulted on the deleted sender. The thread still exits
    # promptly: callers that block in thread.wait() must call
    # thread.quit() first (see MainWindow._stop_background_workers),
    # because a queued quit cannot be delivered while the main thread
    # is blocked in wait().
    worker.done.connect(thread.quit)
    thread.finished.connect(worker.deleteLater)
    thread.finished.connect(thread.deleteLater)
    thread.start()
    return thread


class ImportWorker(QObject):
    """Import a list of files/folders in the background.

    `done` also carries the ids of the freshly imported files so the UI
    can open the classification review dialog — entering the file info
    is the app's main job, not a side effect.

    A5 (package import): `metas` maps a path relative to `meta_base` to
    a درس‌پک manifest entry; matching files are imported with
    meta={kind, chapter, lesson, school_year} applied like filename
    suggestions, and the manifest's subject/tags come back (pre-fill
    only, never stored) as `result_prefills` for the classify dialog.
    `cleanup_dir` (the extracted package's temp folder) is removed by
    the worker after `done` — the dialog that extracted it returns
    immediately, so someone who outlives it must own the cleanup.

    `detect` (opt-in setting, default off): let the importer read the
    first pages of each new file and add its guesses to the same
    pre-fill. Off unless settings.json says otherwise.
    """

    progress = Signal(int, int, str)          # done, total, current name
    done = Signal(int, int, int, list, list)  # imported, dups, errors, messages, new ids

    def __init__(self, library_root, paths, keep_duplicates=False,
                 metas=None, meta_base=None, cleanup_dir=None,
                 detect=False):
        super().__init__()
        self.library_root = library_root
        self.paths = list(paths)
        self.keep_duplicates = keep_duplicates
        self.metas = metas
        self.meta_base = Path(meta_base) if meta_base else None
        self.cleanup_dir = Path(cleanup_dir) if cleanup_dir else None
        self.detect = bool(detect)
        self.result_prefills: dict = {}      # file_id → {"subject", "tags", …}
        self._cancelled = False

    def cancel(self) -> None:
        """Ask the worker to stop after the file it is currently on.

        Closing the window while an import runs must never destroy a
        running thread (Qt aborts the process). The flag is checked
        between files; `done` still fires, so the UI never hangs.
        """
        self._cancelled = True

    @Slot()
    def run(self) -> None:
        imported = duplicates = errors = 0
        messages: list[str] = []
        new_ids: list[int] = []
        lib = None
        try:
            lib = Library.for_background(self.library_root)
            files = list(iter_files(self.paths))
            for i, path in enumerate(files, start=1):
                if self._cancelled:
                    break
                self.progress.emit(i, len(files), path.name)
                try:
                    result = import_file(lib, path,
                                         meta=self._meta_for(path),
                                         keep_duplicate=self.keep_duplicates,
                                         detect=self.detect)
                except Exception as exc:      # one bad file ≠ a dead batch
                    errors += 1
                    messages.append(f"{path.name}: {user_error_text(exc)}")
                    continue
                if result.status == "imported":
                    imported += 1
                    new_ids.append(result.file_id)
                    if result.prefill:
                        self.result_prefills[result.file_id] = result.prefill
                elif result.status == "duplicate":
                    duplicates += 1
                else:
                    errors += 1
                    messages.append(result.message_fa)
        except Exception as exc:              # catastrophic — still report
            errors += 1
            messages.append(user_error_text(exc))
            self._write_error_log()
        finally:
            if lib is not None:
                try:
                    lib.close()
                except Exception:
                    pass
            self.done.emit(imported, duplicates, errors, messages, new_ids)
            if self.cleanup_dir is not None:
                shutil.rmtree(self.cleanup_dir, ignore_errors=True)

    def _meta_for(self, path: Path) -> dict | None:
        """The manifest entry for this extracted file, keyed by its path
        relative to the extracted files/ folder (A5)."""
        if self.metas is None:
            return None
        try:
            key = str(path.relative_to(self.meta_base))
        except (ValueError, TypeError):
            key = path.name
        return self.metas.get(key)

    def _write_error_log(self) -> None:
        """The windowed exe has no console — keep the traceback somewhere."""
        try:
            with open(Path(self.library_root) / "error.log", "a",
                      encoding="utf-8") as f:
                f.write(f"{datetime.now().isoformat(timespec='seconds')} "
                        f"import crashed\n{traceback.format_exc()}\n")
        except OSError:
            pass


class _PackageCancelled(Exception):
    """Raised from the progress callback to stop verify/export cleanly."""


class PackageWorker(QObject):
    """Verify or export a درس‌پک off the UI thread (M24).

    manifest's verify/export already accept a `progress` callback —
    this worker drives it from the callback, so Cancel works without
    terminating the thread: the callback raises _PackageCancelled, the
    ZIP context manager closes cleanly, and a partial export ZIP is
    deleted before `done` fires. `done` carries one dict:
    {"kind", "report"} for a verify, {"kind", "info"} for an export,
    {"cancelled": True}, or {"error": str}.
    """

    progress = Signal(int, int, str)   # done, total, current file name
    done = Signal(object)

    def __init__(self, library_root, kind: str, path, file_ids=None):
        super().__init__()
        self.library_root = library_root
        self.kind = kind
        self.path = str(path)
        self.file_ids = list(file_ids or [])
        self._cancelled = False

    def cancel(self) -> None:
        self._cancelled = True

    def _check_cancelled(self) -> None:
        if self._cancelled:
            raise _PackageCancelled()

    def _verify_progress(self, name: str, _arc: str = "") -> None:
        # verify_package calls progress(name, arc) per manifest entry
        self._check_cancelled()
        self.progress.emit(0, 0, name)   # total unknown → indeterminate bar

    def _export_progress(self, done: int, total: int) -> None:
        self._check_cancelled()
        self.progress.emit(done, total, "")

    @Slot()
    def run(self) -> None:
        from ..core import manifest as manifest_core

        lib = None
        try:
            if self.kind == "verify":
                report = manifest_core.verify_package(
                    self.path, progress=self._verify_progress)
                self.done.emit({"kind": "verify", "report": report})
            else:
                lib = Library.for_background(self.library_root)
                info = manifest_core.export_package(
                    lib.conn, lib.files_dir, self.file_ids, self.path,
                    progress=self._export_progress)
                self.done.emit({"kind": "export", "info": info})
        except _PackageCancelled:
            self._discard_partial()
            self.done.emit({"cancelled": True})
        except Exception as exc:
            self._discard_partial()
            self.done.emit({"error": user_error_text(exc)})
        finally:
            if lib is not None:
                try:
                    lib.close()
                except Exception:
                    pass

    def _discard_partial(self) -> None:
        """export_package writes atomically to a sibling temp file, so an
        aborted/failed export never modifies or creates `self.path`."""
        # Deliberately keep any pre-existing file at self.path untouched.


class StatsWorker(QObject):
    """Compute library stats off the UI thread (the «آمار» dialog).

    Opens its OWN Library (one connection per thread), runs the indexed
    stats queries, emits the dict — or None if the user cancelled.
    """

    done = Signal(object)                     # stats dict, or None on cancel

    def __init__(self, library_root):
        super().__init__()
        self.library_root = library_root
        self._cancelled = False

    def cancel(self) -> None:
        self._cancelled = True

    @Slot()
    def run(self) -> None:
        stats = None
        lib = None
        try:
            lib = Library.for_background(self.library_root)
            if not self._cancelled:
                stats = library_stats(lib.conn)
        except Exception as exc:
            if not self._cancelled:
                # A failure is not a cancellation: the UI shows the
                # localized error instead of silently closing.
                stats = {"error": user_error_text(exc)}
        finally:
            if lib is not None:
                try:
                    lib.close()
                except Exception:
                    pass
            self.done.emit(stats if not self._cancelled else None)


class DuplicatesWorker(QObject):
    """Scan for duplicates/conflicts off the UI thread (B17).

    The three reports are full-library scans; on a large catalog they
    blocked the window long enough to feel frozen. Same contract as
    StatsWorker: opens its OWN Library, emits one dict — or None when
    the user cancelled (or the scan failed).
    """

    done = Signal(object)                     # report dict, or None on cancel

    def __init__(self, library_root):
        super().__init__()
        self.library_root = library_root
        self._cancelled = False

    def cancel(self) -> None:
        self._cancelled = True

    @Slot()
    def run(self) -> None:
        report = None
        lib = None
        try:
            lib = Library.for_background(self.library_root)
            if not self._cancelled:
                report = {
                    "groups": duplicate_groups(lib.conn),
                    "conflicts": version_conflicts(lib.conn),
                    "renames": rename_hints(lib.conn),
                }
        except Exception as exc:
            if not self._cancelled:
                report = {"error": user_error_text(exc)}
        finally:
            if lib is not None:
                try:
                    lib.close()
                except Exception:
                    pass
            self.done.emit(report if not self._cancelled else None)


class FeedbackPoster(QObject):
    """POST one feedback payload to the configured endpoint (background).

    Network must never run on the UI thread. done(ok: bool) — True only
    on a 2xx answer within the timeout; anything else (dead Wi-Fi, a
    captive portal, a 4xx/5xx answer, a too-large body) is the same
    False the dialog turns into a «ارسال دوباره» prompt on the UI
    thread. The payload is queued on the device BEFORE this thread
    starts, so a failure never loses feedback — the dialog (not this
    class) drives re-sending. A firmer timeout than a desktop would
    need, because students often are on phone hotspots. The dialog
    runs this on a thread parented to the main window, so closing the
    form never deletes a running thread.
    """

    done = Signal(bool)

    def __init__(self, endpoint: str, payload: dict, timeout: float = 8):
        super().__init__()
        self.endpoint = endpoint
        self.payload = payload
        self.timeout = timeout

    @Slot()
    def run(self) -> None:
        import json as _json
        import urllib.request
        try:
            req = urllib.request.Request(
                self.endpoint,
                data=_json.dumps(self.payload, ensure_ascii=False).encode("utf-8"),
                headers={
                    "Content-Type": "application/json; charset=utf-8",
                    "User-Agent": "DarsPack/" + __version__,
                },
                method="POST")
            with urllib.request.urlopen(req, timeout=self.timeout) as res:
                ok = 200 <= res.status < 300
        except Exception:
            ok = False
        self.done.emit(ok)


class PackageExtractWorker(QObject):
    """Extract a درس‌پک ZIP off the UI thread, with a space check first.

    `done` carries {"tmp": str, "metas": {...}} on success (ownership
    of the temp folder passes to the caller/import worker),
    {"cancelled": True}, or {"error": localized text}. The total
    uncompressed size is compared with the free disk space BEFORE any
    member is written, and members that would land outside the temp
    folder are refused. Extracted files lose their ``NNN - `` package
    numbering (metas keys are remapped to match).
    """

    progress = Signal(int, int, str)   # done, total, current name
    done = Signal(object)

    def __init__(self, zip_path, metas=None):
        super().__init__()
        self.zip_path = str(zip_path)
        self.metas = dict(metas or {})
        self._cancelled = False

    def cancel(self) -> None:
        self._cancelled = True

    @Slot()
    def run(self) -> None:
        tmp = None
        try:
            tmp = tempfile.mkdtemp(prefix="darspack-pkg-")
            try:
                check_package_space(self.zip_path, tmp)
            except NotEnoughSpaceError as exc:
                shutil.rmtree(tmp, ignore_errors=True)
                self.done.emit({"error": not_enough_space_text(exc)})
                return
            root = Path(tmp).resolve()
            with zipfile.ZipFile(self.zip_path) as zf:
                members = zf.infolist()
                for i, info in enumerate(members, start=1):
                    if self._cancelled:
                        shutil.rmtree(tmp, ignore_errors=True)
                        self.done.emit({"cancelled": True})
                        return
                    dest = (root / info.filename).resolve()
                    if not dest.is_relative_to(root):
                        raise zipfile.BadZipFile(info.filename)
                    self.progress.emit(i, len(members), info.filename)
                    zf.extract(info, tmp)
            metas = self._strip_numbering(Path(tmp))
            self.done.emit({"tmp": tmp, "metas": metas})
        except Exception as exc:
            if tmp is not None:
                shutil.rmtree(tmp, ignore_errors=True)
            self.done.emit({"error": user_error_text(exc)})

    def _strip_numbering(self, tmp: Path) -> dict:
        """Rename extracted files without their ``NNN - `` prefix and
        remap the manifest meta keys to the new relative paths."""
        files_dir = tmp / "files"
        remapped: dict = {}
        if not files_dir.is_dir():
            return dict(self.metas)
        # Deepest paths first so renamed parents cannot stale children.
        paths = sorted(files_dir.rglob("*"), key=lambda p: len(str(p)),
                       reverse=True)
        rename_map: dict[Path, Path] = {}
        for path in paths:
            if not path.is_file():
                continue
            clean = strip_package_prefix(path.name)
            if clean == path.name:
                continue
            target = path.with_name(clean)
            if target.exists():
                continue          # collision: keep the numbered name
            try:
                path.rename(target)
            except OSError:
                continue
            rename_map[path] = target
        for key, meta in self.metas.items():
            old = files_dir / key
            new_path = rename_map.get(old, old)
            try:
                new_key = str(new_path.relative_to(files_dir))
            except ValueError:
                new_key = key
            remapped[new_key] = meta
        return remapped


class BackupWorker(QObject):
    """Write the full-library backup ZIP off the UI thread.

    `done` carries {"info": {...}} on success, {"cancelled": True}
    (checked between progress callbacks), or {"error": localized}.
    """

    progress = Signal(int, int, str)
    done = Signal(object)

    def __init__(self, library_root, out_path):
        super().__init__()
        self.library_root = str(library_root)
        self.out_path = str(out_path)
        self._cancelled = False

    def cancel(self) -> None:
        self._cancelled = True

    def _progress(self, done: int, total: int) -> None:
        if self._cancelled:
            raise _PackageCancelled()
        self.progress.emit(done, total, "")

    @Slot()
    def run(self) -> None:
        from ..core.backup import backup_library

        lib = None
        try:
            lib = Library.for_background(self.library_root)
            info = backup_library(lib, self.out_path,
                                  progress=self._progress)
            self.done.emit({"info": info})
        except _PackageCancelled:
            self.done.emit({"cancelled": True})
        except Exception as exc:
            self.done.emit({"error": user_error_text(exc)})
        finally:
            if lib is not None:
                try:
                    lib.close()
                except Exception:
                    pass


class SearchWorker(QObject):
    """Run the catalog search off the UI thread for refresh().

    `done` carries (rows, total, generation): rows as plain dicts
    (safe to read after the worker connection closes) and the full
    filtered total from search_total, so the status bar can say when
    the displayed list hit its cap. The generation echoes the
    caller's snapshot counter so stale results can be dropped.
    """

    done = Signal(object, int, int)    # rows, total, generation

    def __init__(self, library_root, generation: int, query: str = "",
                 subject_id=None, kind=None, school_year=None,
                 unclassified_only: bool = False, limit: int = 2000):
        super().__init__()
        self.library_root = str(library_root)
        self.generation = generation
        self.query = query
        self.subject_id = subject_id
        self.kind = kind
        self.school_year = school_year
        self.unclassified_only = unclassified_only
        self.limit = limit

    @Slot()
    def run(self) -> None:
        from ..core.search import search, search_total

        lib = None
        rows: list = []
        total = 0
        try:
            lib = Library.for_background(self.library_root)
            kwargs = dict(
                subject_id=self.subject_id, kind=self.kind,
                school_year=self.school_year,
                unclassified_only=self.unclassified_only)
            total = search_total(lib.conn, self.query, **kwargs)
            rows = [dict(r) for r in search(
                lib.conn, self.query, limit=self.limit, **kwargs)]
        except Exception:
            rows, total = [], 0
        finally:
            if lib is not None:
                try:
                    lib.close()
                except Exception:
                    pass
            self.done.emit(rows, total, self.generation)
