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

import inspect
import shutil
import tempfile
import traceback
import urllib.request
import zipfile
from datetime import datetime
from pathlib import Path
from urllib.parse import urljoin, urlsplit

from PySide6.QtCore import QObject, QThread, Signal, Slot

from .user_errors import (
    NotEnoughSpaceError, TooManyMembersError, check_space_for_sizes,
    not_enough_space_text, strip_package_prefix, too_many_members_text,
    user_error_text,
)

from .. import __version__          # for the FeedbackPoster User-Agent
from ..i18n import language, tr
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

# Every thread handed out by start_worker stays referenced here until
# it finishes. A caller that starts a worker fire-and-forget (the
# module-level run_import_worker does exactly that) would otherwise
# drop the only Python reference to a still-running QThread, and
# destroying it mid-run aborts the process.
_STARTED_THREADS: set[QThread] = set()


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
    _STARTED_THREADS.add(thread)
    thread.finished.connect(
        lambda: _STARTED_THREADS.discard(thread))
    try:
        worker._qthread = thread
    except Exception:
        pass
    thread.start()
    return thread


def run_import_worker(worker, parent=None) -> bool:
    """Start an import worker on its thread.

    Returns True when the worker started, False when there is nothing
    to start (worker is None). Callers that hand a temp folder's
    ownership to the worker must only do so on a True return, so a
    rejected start never strands the folder with nobody to clean it.
    """
    if worker is None:
        return False
    start_worker(worker, parent=parent)
    return True


def _supported_kwargs(func, kwargs: dict) -> dict:
    """The subset of `kwargs` that `func`'s signature accepts.

    Core entry points grow optional progress/cancel parameters over
    time; filtering by signature lets this layer pass them whenever
    the installed core supports them and omit them otherwise, without
    ever calling a function twice.
    """
    try:
        params = inspect.signature(func).parameters
    except (TypeError, ValueError):
        return {}
    if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return dict(kwargs)
    return {k: v for k, v in kwargs.items() if k in params}


def _call_core(func, *args, **kwargs):
    """Call a core function, passing only the kwargs it accepts.

    A TypeError that names an unexpected keyword (a signature that
    changed underneath the filter) retries once with positional args
    only; any other TypeError propagates unchanged.
    """
    chosen = _supported_kwargs(func, kwargs)
    try:
        return func(*args, **chosen)
    except TypeError as exc:
        message = str(exc)
        if not chosen or ("unexpected keyword" not in message
                          and "got an unexpected" not in message):
            raise
        return func(*args)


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

    `package_path`: import a درس‌پک through the core package path
    (re-verify, stage the manifest members only, re-hash the staged
    copies, then import under the manifest display names). The bytes
    imported are the bytes verified — a package file changed after
    verification is refused by the core before anything is imported.
    When `package_path` is given, `paths` is ignored.
    """

    progress = Signal(int, int, str)          # done, total, current name
    done = Signal(int, int, int, list, list)  # imported, dups, errors, messages, new ids

    def __init__(self, library_root, paths, keep_duplicates=False,
                 metas=None, meta_base=None, cleanup_dir=None,
                 detect=False, package_path=None, zip_path=None):
        super().__init__()
        self.library_root = library_root
        self.paths = list(paths)
        self.keep_duplicates = keep_duplicates
        self.metas = metas
        self.meta_base = Path(meta_base) if meta_base else None
        self.cleanup_dir = Path(cleanup_dir) if cleanup_dir else None
        self.detect = bool(detect)
        chosen = package_path if package_path is not None else zip_path
        self.package_path = str(chosen) if chosen is not None else None
        self.result_prefills: dict = {}      # file_id → {"subject", "tags", …}
        self._cancelled = False

    def cancel(self) -> None:
        """Ask the worker to stop as soon as the current step allows.

        Closing the window while an import runs must never destroy a
        running thread (Qt aborts the process). The flag is checked
        between files and handed to the importer for long files;
        `done` still fires, so the UI never hangs.
        """
        self._cancelled = True

    def _is_cancelled(self) -> bool:
        return self._cancelled

    @Slot()
    def run(self) -> None:
        tally = {"imported": 0, "duplicates": 0, "errors": 0,
                 "messages": [], "new_ids": []}
        lib = None
        try:
            lib = Library.for_background(self.library_root)
            if self.package_path is not None:
                self._run_package_import(lib, tally)
            else:
                self._run_batch_import(lib, tally)
        except _ImportCancelled:
            pass                    # cancelled mid-hash: stop cleanly
        except Exception as exc:              # catastrophic — still report
            tally["errors"] += 1
            tally["messages"].append(user_error_text(exc))
            self._write_error_log()
        finally:
            if lib is not None:
                try:
                    lib.close()
                except Exception:
                    pass
            self.done.emit(tally["imported"], tally["duplicates"],
                           tally["errors"], tally["messages"],
                           tally["new_ids"])
            if self.cleanup_dir is not None:
                shutil.rmtree(self.cleanup_dir, ignore_errors=True)

    def _iter_paths(self, lib):
        """Lazy file iterator with library pruning where supported."""
        try:
            return iter_files(self.paths, lib=lib)
        except TypeError:
            return iter_files(self.paths)

    def _subject_vocabulary(self, lib):
        """The library's subject list, read once for the whole batch."""
        try:
            from ..core.importer import _subject_names
            return _subject_names(lib.conn)
        except Exception:
            return None

    def _hash_progress(self, index: int, path: Path):
        """Importer progress adapter: polls cancel during the hash.

        The per-file progress line itself is emitted once by
        _run_batch_import before the import starts; re-emitting it at
        hash completion would only duplicate that line.
        """
        def _progress(done_bytes: int, total_bytes: int) -> None:
            if self._cancelled:
                raise _ImportCancelled()
        return _progress

    def _run_batch_import(self, lib, tally: dict) -> None:
        subject_names = self._subject_vocabulary(lib)
        for index, path in enumerate(self._iter_paths(lib), start=1):
            if self._cancelled:
                break
            self.progress.emit(index, 0, path.name)
            kwargs = dict(
                meta=self._meta_for(path),
                keep_duplicate=self.keep_duplicates,
                detect=self.detect,
                progress=self._hash_progress(index, path),
                cancel=self._is_cancelled)
            if subject_names is not None:
                kwargs["subject_names"] = subject_names
            try:
                result = _call_core(import_file, lib, path, **kwargs)
            except _ImportCancelled:
                break
            except Exception as exc:      # one bad file ≠ a dead batch
                tally["errors"] += 1
                tally["messages"].append(
                    f"{path.name}: {user_error_text(exc)}")
                continue
            self._absorb_result(result, path, tally)
            if self._cancelled:
                break

    def _run_package_import(self, lib, tally: dict) -> None:
        """Import a package through the core path (see class docstring)."""
        from ..core import manifest as manifest_core

        try:
            results = _call_core(
                manifest_core.import_package, lib, self.package_path,
                keep_duplicate=self.keep_duplicates,
                progress=self._package_progress,
                detect=self.detect,
                cancel=self._is_cancelled)
        except _PackageCancelled:
            return                  # cancelled: tally what finished
        except InterruptedError:
            return                  # core cancel signal: tally what finished
        except ValueError as exc:
            # The core refused the archive (changed bytes, extra or
            # missing members, …) before importing anything.
            tally["errors"] += 1
            tally["messages"].append(self._package_refusal_text(exc))
            return
        for result in results:
            shown = getattr(result, "path", None) or self.package_path
            self._absorb_result(result, Path(shown), tally)
            if self._cancelled:
                break

    def _package_progress(self, *args) -> None:
        """Accept the core's progress shapes and re-emit (done, total, name)."""
        if self._cancelled:
            raise _PackageCancelled()
        if len(args) == 3:
            done, total, name = args
            self.progress.emit(int(done or 0), int(total or 0), str(name or ""))
        elif len(args) == 2 and all(isinstance(a, int) for a in args):
            self.progress.emit(args[0], args[1], "")
        elif args:
            self.progress.emit(0, 0, str(args[0]))

    def _package_refusal_text(self, exc: ValueError) -> str:
        """The refusal line: full core detail in Persian, generic in English."""
        if language() == "fa":
            detail = str(exc).strip()
            if detail:
                return detail
        return tr("pkg_import_refused")

    def _absorb_result(self, result, path: Path, tally: dict) -> None:
        if result.status == "imported":
            tally["imported"] += 1
            tally["new_ids"].append(result.file_id)
            if getattr(result, "prefill", None):
                self.result_prefills[result.file_id] = result.prefill
        elif result.status == "duplicate":
            tally["duplicates"] += 1
        elif not self._cancelled:
            tally["errors"] += 1
            tally["messages"].append(self._result_error_text(result, path))

    @staticmethod
    def _result_error_text(result, path: Path) -> str:
        """Per-file error line in the UI language.

        English mode uses the result's English message when it carries
        one, else a generic localized line naming the file — a Persian
        core message must never surface in English mode.
        """
        if language() == "en":
            message_en = getattr(result, "message_en", None)
            if message_en:
                return message_en
            return tr("err_import_file").format(name=path.name)
        message_fa = getattr(result, "message_fa", None)
        if message_fa:
            return message_fa
        return tr("err_import_file").format(name=path.name)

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


class _ImportCancelled(Exception):
    """Raised from the hash-progress callback to stop a batch import."""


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
                report = _call_core(
                    manifest_core.verify_package, self.path,
                    progress=self._verify_progress,
                    cancel=lambda: self._cancelled)
                self.done.emit({"kind": "verify", "report": report})
            else:
                lib = Library.for_background(self.library_root)
                info = _call_core(
                    manifest_core.export_package,
                    lib.conn, lib.files_dir, self.file_ids, self.path,
                    progress=self._export_progress,
                    cancel=lambda: self._cancelled)
                self.done.emit({"kind": "export", "info": info})
        except _PackageCancelled:
            self._discard_partial()
            self.done.emit({"cancelled": True})
        except InterruptedError as exc:
            # The core raises this when its cancel callable fires;
            # it is a cancellation, not a file-access failure.
            self._discard_partial()
            if self._cancelled:
                self.done.emit({"cancelled": True})
            else:
                self.done.emit({"error": user_error_text(exc)})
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


_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


def _feedback_redirect_allowed(original: str, new: str) -> bool:
    """Whether a redirect from `original` to `new` may be followed.

    Same host (including port) only; https either way, except that a
    configured http loopback endpoint may stay on http to the same
    loopback host. Cross-host redirects and https→http downgrades are
    refused, so a hijacked or captive-portal answer can never steer
    the payload to another machine.
    """
    try:
        src = urlsplit(original)
        dst = urlsplit(new)
        src_port = src.port
        dst_port = dst.port
    except ValueError:
        return False
    if dst.scheme not in ("http", "https") or not dst.hostname:
        return False

    def _effective(parts, port) -> int:
        if port is not None:
            return port
        return 443 if parts.scheme == "https" else 80

    if not src.hostname or dst.hostname.lower() != src.hostname.lower():
        return False
    if _effective(dst, dst_port) != _effective(src, src_port):
        return False
    if src.scheme == "https":
        return dst.scheme == "https"
    if src.scheme == "http":
        return (src.hostname.lower() in _LOOPBACK_HOSTS
                and dst.scheme in ("http", "https"))
    return False


class _FeedbackRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Follow only same-host, non-downgrading redirects (see above)."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # A relative Location inherits the request's own host by
        # construction; absolute targets are judged on their own.
        target = urljoin(req.full_url, newurl)
        if not _feedback_redirect_allowed(req.full_url, target):
            return None
        if req.get_method() in ("GET", "HEAD"):
            return super().redirect_request(
                req, fp, code, msg, headers, target)
        # urllib refuses to re-POST after a redirect by default. The
        # same-host, non-downgrading check above is what makes
        # carrying the payload to the target acceptable at all, so
        # rebuild the request explicitly instead of dropping to GET.
        kept = {
            key: value for key, value in req.headers.items()
            if key.lower() not in ("host", "content-length")
        }
        return urllib.request.Request(
            target, data=req.data, headers=kept, method=req.get_method())


class FeedbackPoster(QObject):
    """POST one feedback payload to the configured endpoint (background).

    Network must never run on the UI thread. done(ok: bool) — True only
    on a 2xx answer within the timeout; anything else (dead Wi-Fi, a
    captive portal, a 4xx/5xx answer, a too-large body, a refused
    redirect) is the same False the dialog turns into a retry prompt
    on the UI thread. The payload is queued on the device BEFORE this
    thread starts, so a failure never loses feedback — the dialog (not
    this class) drives re-sending. A firmer timeout than a desktop
    would need, because students often are on phone hotspots. The
    dialog runs this on a thread parented to the main window, so
    closing the form never deletes a running thread.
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

        from ..feedback_config import validate_feedback_endpoint

        if not validate_feedback_endpoint(self.endpoint):
            self.done.emit(False)
            return
        try:
            req = urllib.request.Request(
                self.endpoint,
                data=_json.dumps(self.payload, ensure_ascii=False).encode("utf-8"),
                headers={
                    "Content-Type": "application/json; charset=utf-8",
                    "User-Agent": "DarsPack/" + __version__,
                },
                method="POST")
            opener = urllib.request.build_opener(_FeedbackRedirectHandler())
            with opener.open(req, timeout=self.timeout) as res:
                ok = 200 <= res.status < 300
        except Exception:
            ok = False
        self.done.emit(ok)


class _ExtractCancelled(Exception):
    """Raised mid-member to stop a streaming extraction cleanly."""


_EXTRACT_CHUNK = 1024 * 1024


class PackageExtractWorker(QObject):
    """Extract a درس‌پک ZIP off the UI thread, with checks first.

    Everything the dialog used to do on the UI thread happens here:
    the member-count cap, the dual-volume space verdict (extraction
    volume and, when `library_root` is given, the library volume), and
    reading the manifest metas. Members are then stream-copied in
    chunks — progress is byte-level and cancel lands inside a member,
    not just between members — and each member must land inside the
    temp folder. Members under ``files/`` lose their ``NNN - ``
    package numbering on extraction (a name that would collide
    keeps its number instead of overwriting); `metas` keys are the
    posix paths relative to the extracted ``files/`` folder, remapped
    to the extracted names.

    `done` carries {"tmp": str, "metas": {...}, "declared_bytes": int,
    "space_ok": True} on success (ownership of the temp folder passes
    to the caller), {"cancelled": True}, or {"error": localized text}
    (with "needed"/"free"/"declared_bytes" or "count"/"cap" details
    where relevant).
    """

    progress = Signal(int, int, str)   # done bytes, total bytes, current name
    done = Signal(object)

    def __init__(self, zip_path, metas=None, library_root=None):
        super().__init__()
        self.zip_path = str(zip_path)
        self.metas = metas
        self.library_root = str(library_root) if library_root else None
        self._cancelled = False

    def cancel(self) -> None:
        self._cancelled = True

    def _metas_for(self) -> dict:
        """Metas keyed by posix path under ``files/``.

        Caller-supplied metas (keyed the same way) pass through with
        normalized keys; otherwise the manifest is read here, in the
        worker. A ZIP without a readable manifest extracts with no
        metas rather than failing the whole extraction.
        """
        if self.metas is not None:
            return {str(key).replace("\\", "/"): meta
                    for key, meta in dict(self.metas).items()}
        try:
            from ..core.manifest import read_manifest
            entries = read_manifest(self.zip_path)
        except Exception:
            return {}
        return {entry["path"].removeprefix("files/"): entry
                for entry in entries}

    @Slot()
    def run(self) -> None:
        tmp = None
        try:
            from ..core import manifest as manifest_core

            tmp = tempfile.mkdtemp(prefix="darspack-pkg-")
            root = Path(tmp).resolve()
            with zipfile.ZipFile(self.zip_path) as zf:
                infos = zf.infolist()
                cap = manifest_core.MAX_PACKAGE_MEMBERS
                if len(infos) > cap:
                    exc = TooManyMembersError(len(infos), cap)
                    shutil.rmtree(tmp, ignore_errors=True)
                    self.done.emit({
                        "error": too_many_members_text(exc),
                        "count": len(infos), "cap": cap})
                    return
                declared = sum(info.file_size for info in infos)
                try:
                    check_space_for_sizes(
                        declared, tmp, library_dir=self.library_root)
                except NotEnoughSpaceError as exc:
                    shutil.rmtree(tmp, ignore_errors=True)
                    self.done.emit({
                        "error": not_enough_space_text(exc),
                        "needed": exc.needed, "free": exc.free,
                        "declared_bytes": declared})
                    return
                metas = self._metas_for()
                done_bytes = 0
                extracted_keys: dict[str, str] = {}
                used_dests: set[str] = set()
                for info in infos:
                    if self._cancelled:
                        raise _ExtractCancelled()
                    dest_rel = info.filename.replace("\\", "/")
                    rel_parts = dest_rel.split("/")
                    member_key = "/".join(rel_parts[1:]) \
                        if len(rel_parts) > 1 and rel_parts[0] == "files" \
                        else None
                    # Members under files/ lose their ``NNN - ``
                    # package numbering on extraction (the manifest
                    # name is the display name); a stripped name that
                    # would collide keeps its numbered name instead
                    # of overwriting the earlier member.
                    if member_key is not None:
                        stripped = strip_package_prefix(rel_parts[-1])
                        if stripped and stripped != rel_parts[-1]:
                            candidate = "/".join(
                                rel_parts[:-1] + [stripped])
                            if candidate not in used_dests:
                                dest_rel = candidate
                    dest = (root / dest_rel).resolve()
                    if not dest.is_relative_to(root):
                        raise zipfile.BadZipFile(info.filename)
                    used_dests.add(dest_rel)
                    if info.is_dir():
                        dest.mkdir(parents=True, exist_ok=True)
                        continue
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    if member_key is not None:
                        actual_rel = dest.relative_to(root).as_posix()
                        extracted_keys[member_key] = \
                            actual_rel.removeprefix("files/")
                    with zf.open(info) as src, open(dest, "wb") as dst:
                        while True:
                            if self._cancelled:
                                raise _ExtractCancelled()
                            chunk = src.read(_EXTRACT_CHUNK)
                            if not chunk:
                                break
                            dst.write(chunk)
                            done_bytes += len(chunk)
                            self.progress.emit(
                                done_bytes, declared, info.filename)
                    self.progress.emit(done_bytes, declared, info.filename)
                metas = {
                    extracted_keys.get(str(key).replace("\\", "/"),
                                       str(key).replace("\\", "/")): meta
                    for key, meta in metas.items()
                }
            self.done.emit({"tmp": tmp, "metas": metas,
                            "declared_bytes": declared, "space_ok": True})
        except _ExtractCancelled:
            if tmp is not None:
                shutil.rmtree(tmp, ignore_errors=True)
            self.done.emit({"cancelled": True})
        except Exception as exc:
            if tmp is not None:
                shutil.rmtree(tmp, ignore_errors=True)
            self.done.emit({"error": user_error_text(exc)})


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
            info = _call_core(backup_library, lib, self.out_path,
                              progress=self._progress,
                              cancel=lambda: self._cancelled)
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


class IntegrityWorker(QObject):
    """Deep (SHA-256) library integrity check off the UI thread.

    `done` carries {"problems": int, "count": int} or {"error": localized}.
    """

    done = Signal(object)

    def __init__(self, library_root):
        super().__init__()
        self.library_root = str(library_root)

    @Slot()
    def run(self) -> None:
        lib = None
        try:
            lib = Library.for_background(self.library_root)
            count = lib.conn.execute("SELECT COUNT(*) c FROM files").fetchone()["c"]
            problems = _call_core(lib.health_check, deep=True)
            self.done.emit({"problems": problems, "count": count})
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

    On any failure `failed` carries a user-facing message instead and
    no (empty) rows result is emitted — an empty list would look
    exactly like "no matches" and clear a healthy table.
    """

    done = Signal(object, int, int)    # rows, total, generation
    failed = Signal(str)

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
        failed_message = None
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
            failed_message = tr("err_search_failed")
        finally:
            if lib is not None:
                try:
                    lib.close()
                except Exception:
                    pass
        if failed_message is not None:
            self.failed.emit(failed_message)
        else:
            self.done.emit(rows, total, self.generation)
