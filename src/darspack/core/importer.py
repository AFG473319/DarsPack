"""Import pipeline (وارد کردن فایل): copy into the library and catalog it.

Per file: hash the source → duplicate check (one short transaction) →
copy to a tmp name (outside any transaction) → one short transaction
that re-checks the duplicate, inserts the row, renames atomically and
updates stored_name. The slow work — hashing and copying — never holds
SQLite's write lock, so a big import can no longer starve a concurrent
phone upload (H1). If anything fails before the commit, the row rolls
back and the leftover tmp file is swept the next time the library
opens. An identical hash already in the library is *reported and
skipped* — the user can override with keep_duplicate
(«با وجود این نگه دار»); nothing is ever overwritten.
"""
from __future__ import annotations

import datetime as _dt
import os
import shutil
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from . import db
from . import detect as detect_mod
from .hashing import sha256_file
from .normalize import match_key
from .suggest import suggest
from .schoolyear import current_school_year


@dataclass
class ImportResult:
    status: str            # "imported" | "duplicate" | "error"
    message_fa: str
    path: Path | None = None
    file_id: int | None = None
    existing_id: int | None = None
    # Contract for the classify dialog: imports may carry pre-fill metadata,
    # {"subject": str, "tags": [str]} carried back from a package manifest.
    # The importer NEVER stores them itself — pre-fill only.
    prefill: dict | None = None


def _now() -> str:
    return _dt.datetime.now().isoformat(timespec="seconds")


@contextmanager
def _write_tx(conn):
    """One short write transaction that takes the lock up front.

    BEGIN IMMEDIATE (not the default deferred BEGIN) so the duplicate
    re-check and the INSERT that follows it are atomic against other
    writers — a second importer can no longer slip between the check
    and the insert (M2). If the caller already holds a transaction the
    lock is already held, so the block just runs inside it — a nested
    BEGIN would raise.
    """
    if conn.in_transaction:
        yield
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def _duplicate_result(conn, sha, size, shown_name, prefill, src):
    """The duplicate path, run inside the caller's short transaction:
    record the skip (E5 stats) and report the twin by name (C4)."""
    dup = conn.execute(
        "SELECT id, original_name FROM files WHERE sha256=?", (sha,)
    ).fetchone()
    if not dup:
        return None
    conn.execute(
        """INSERT INTO import_skips(ts, sha256, size_bytes, original_name)
           VALUES (?,?,?,?)""", (_now(), sha, size, shown_name))
    return ImportResult(
        "duplicate",
        f"«{shown_name}» تکرارِ «{dup['original_name']}» است",
        path=src, existing_id=dup["id"], prefill=prefill)


def _clean_meta(meta: dict) -> dict:
    """Validate manifest-supplied metadata before it reaches SQLite.

    A hostile or hand-edited manifest can carry values whose mere binding
    raises: a dict/list in an INTEGER column → sqlite3.ProgrammingError,
    an int beyond 64 bits → OverflowError, a non-iterable "tags" →
    TypeError. Everything suspect becomes None; nothing crashes.
    """
    clean: dict = {}
    for key in ("chapter", "lesson"):
        value = meta.get(key)
        if isinstance(value, bool) or value is None:
            continue          # bools are ints in Python; never a chapter
        try:
            number = int(value)
        except (TypeError, ValueError, OverflowError):
            # OverflowError: json turns 1e400 into float("inf") and
            # int(inf) raises it, like the font-size settings bug.
            continue
        if 0 <= number <= 40:             # school books have ≤ 40 فصل/درس
            clean[key] = number
    year = meta.get("school_year")
    if isinstance(year, str) and year.strip():
        clean["school_year"] = year.strip()
    tags = meta.get("tags")
    if isinstance(tags, (list, tuple)):
        clean["tags"] = list(tags)
    return clean


def _build_prefill(meta: dict, clean: dict, detected: dict | None) -> dict | None:
    """The classify dialog's pre-fill: manifest values, then detection.

    Nothing here is stored. A package manifest is authored data and
    wins; content detection only fills what the manifest left empty.
    `confidence` / `source` let the dialog say where a value came from
    and how sure the detector was.
    """
    subject = meta.get("subject")
    tags = [str(t) for t in clean.get("tags", [])]
    # A detection that found nothing ("none") is not evidence: keep the
    # manifest-only prefill (or None) instead of an empty shell.
    found = detected if detected and detected.get("source") != "none" else None
    if not (subject or tags or found):
        return None
    prefill: dict = {"subject": subject, "tags": tags}
    if found:
        for field in ("chapter", "lesson", "kind"):
            if found.get(field) is not None:
                prefill[field] = found[field]
        if not subject and found.get("subject"):
            prefill["subject"] = found["subject"]
        prefill["confidence"] = found.get("field_confidence") or {}
        prefill["source"] = found.get("source", "none")
    return prefill


# Detected chapter/lesson/kind at or above this score are stored at
# import. Only content matches clear it (text 0.75 / 0.65); filename-only
# hits (0.50 / 0.45) stay suggestions — the filename heuristic already
# fills those columns.
STORE_CONFIDENCE = 0.60


def _confident_fields(detected: dict | None) -> dict:
    """chapter/lesson/kind values sure enough to write to the catalog."""
    if not detected or detected.get("source") == "none":
        return {}
    scores = detected.get("field_confidence") or {}
    return {field: detected[field]
            for field in ("chapter", "lesson", "kind")
            if detected.get(field) is not None
            and scores.get(field, 0.0) >= STORE_CONFIDENCE}


def _subject_names(conn) -> list[str] | None:
    """The library's own subject vocabulary, or None for the defaults.

    A fresh library has no subjects yet; detect() then falls back to
    the junior-high default list, exactly like the filename heuristic.
    """
    from .suggest import active_subjects
    rows = conn.execute("SELECT name FROM subjects ORDER BY name").fetchall()
    return active_subjects([row["name"] for row in rows])


def import_file(lib, src, meta: dict | None = None,
                keep_duplicate: bool = False, progress=None,
                display_name: str | None = None,
                detect: bool = False) -> ImportResult:
    """Import one file into the library. See the module docstring.

    display_name: what the file should be called in the catalog. It
    differs from src.name for web uploads, which arrive as temporary
    files with a random prefix.

    meta (A5): may carry "kind", "chapter", "lesson", "school_year" —
    applied like the filename suggestions — plus "subject" and "tags"
    from a درس‌پک manifest. Those two are NEVER stored (the subject is
    never auto-applied); they travel back on the result as `prefill`
    so the classify dialog can offer them for review.

    detect: opt-in content detection (off by default, enabled by the
    «تشخیص خودکار از متن فایل» setting). It reads the first pages of
    the source and adds the guessed subject/chapter/lesson/kind to
    `prefill`. Content-confirmed chapter/lesson/kind (score >=
    STORE_CONFIDENCE) are also stored; the subject never is.
    """
    if src is None or (isinstance(src, str) and not src.strip()):
        return ImportResult("error", "فایل پیدا نشد: —")
    src = Path(src)
    try:
        is_file = src.is_file()
    except OSError as exc:
        return ImportResult("error", f"{src.name}: {exc.__class__.__name__}", path=src)
    if not is_file:
        return ImportResult("error", f"فایل پیدا نشد: {src}")
    conn = lib.conn
    try:
        # the ONLY stat: hashing reuses it — but the file can vanish or
        # be locked in the instant between is_file() and here (USB
        # pulled, antivirus), and an unhandled OSError would climb into
        # whichever caller forgot to guard.
        size = src.stat().st_size
        sha = sha256_file(src, progress, size=size)
    except OSError as exc:
        return ImportResult("error", f"{src.name}: {exc.__class__.__name__}",
                            path=src)

    shown_name = display_name or src.name
    # Same vocabulary as detect() below, so the two paths agree on what a
    # subject is (the subject itself is still never stored here).
    suggestion = suggest(Path(shown_name).stem, subjects=_subject_names(conn))
    meta = meta if isinstance(meta, dict) else {}
    clean = _clean_meta(meta)
    # Resolve any incoming kind through the canonical CHECK list so an
    # external package manifest with an unknown kind cannot trigger
    # sqlite3.IntegrityError.
    raw_kind = meta.get("kind")
    kind = db.resolve_kind(raw_kind) or suggestion["kind"]
    # The SUBJECT is deliberately NOT auto-applied: categorizing is the
    # app's main job and belongs to the user. Suggestions only pre-fill
    # the classification dialog; until then the file counts as
    # unclassified («بدون درس») so the app keeps asking.
    subject_id = None
    prefill = _build_prefill(meta, clean, None)

    # H1: the copy used to run INSIDE the write transaction, so a big
    # file held the lock for the whole copy and a concurrent phone
    # upload failed with "database is locked". The slow work is now
    # split around two short transactions; only the second one —
    # insert + rename + stored_name update — runs next to the copy.
    if not keep_duplicate:
        # Fast pre-check: skip copying a file we already have. The
        # check inside the transaction below is the authoritative one
        # — this only avoids wasted copies.
        with _write_tx(conn):
            dup_result = _duplicate_result(
                conn, sha, size, shown_name, prefill, src)
            if dup_result is not None:
                return dup_result

    # Content detection runs only for files that are really new (the
    # duplicate pre-check above already returned), and only when the
    # user opted in. A parser bug must never block an import, so any
    # failure just leaves the filename suggestion in charge.
    if detect:
        try:
            detected = detect_mod.detect(
                detect_mod.sample_text(src), Path(shown_name).stem,
                subjects=_subject_names(conn))
        except Exception:
            detected = None
        else:
            prefill = _build_prefill(meta, clean, detected)
            # P0.3: a content-confirmed chapter/lesson/kind is stored, not
            # just offered. Manifest values still win; the subject never
            # auto-applies (see above).
            for field, value in _confident_fields(detected).items():
                if field == "kind":
                    if not db.resolve_kind(raw_kind):
                        kind = db.resolve_kind(value) or kind
                elif field not in clean:
                    clean[field] = value

    # Copy outside any transaction. The name is random — the file id
    # only exists after the INSERT — and a crash leaves a tmp_* file
    # the next library open sweeps, exactly as before.
    tmp = lib.files_dir / f"tmp_{uuid.uuid4().hex}{src.suffix}"
    try:
        shutil.copy2(src, tmp)
    except OSError as exc:
        # Disk filled mid-copy, the source vanished between hashing and
        # copying, antivirus locked it — a batch caller converts this to
        # an error row itself, but the direct callers (web upload, MCP)
        # must not see a raw OSError either.
        return ImportResult("error", f"{shown_name}: {exc.__class__.__name__}",
                            path=src)
    try:
        with _write_tx(conn):
            # Authoritative re-check (M2): another importer may have
            # landed the same content while we were copying.
            if not keep_duplicate:
                dup_result = _duplicate_result(
                    conn, sha, size, shown_name, prefill, src)
                if dup_result is not None:
                    return dup_result

            cur = conn.execute(
                """INSERT INTO files(stored_name, original_name, name_norm,
                   size_bytes, sha256, imported_at, subject_id, chapter,
                   lesson, school_year, kind)
                   VALUES ('', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (shown_name, match_key(shown_name), size, sha, _now(),
                 subject_id,
                 clean.get("chapter", suggestion["chapter"]),
                 clean.get("lesson", suggestion["lesson"]),
                 clean.get("school_year", current_school_year()),
                 kind))
            file_id = cur.lastrowid

            # Restored trash files keep their historic stored_name, so a
            # newly assigned rowid could collide with an existing filename
            # in files/. Never overwrite an occupied stored_name.
            stem = f"{file_id:06d}"
            final = lib.files_dir / f"{stem}{src.suffix}"
            n = 0
            while final.exists() or conn.execute(
                "SELECT 1 FROM files WHERE stored_name=?", (final.name,)
            ).fetchone():
                n += 1
                final = lib.files_dir / f"{stem}~{n}{src.suffix}"
            os.replace(tmp, final)  # atomic rename on the same volume
            conn.execute("UPDATE files SET stored_name=? WHERE id=?",
                         (final.name, file_id))
            db.log(conn, "import", f"{shown_name} → {final.name}")
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            # Windows: antivirus/indexer can hold the fresh copy for a
            # moment. Swallow it — the next open's sweep removes strays —
            # and never mask the clean result this finally belongs to.
            pass
    return ImportResult("imported", f"«{shown_name}» وارد شد",
                        path=src, file_id=file_id, prefill=prefill)


def _walk_dir_files(folder: Path) -> list[Path]:
    """Collect regular files inside `folder`, skipping unreadable folders."""
    found: list[Path] = []
    for root, _dirs, names in os.walk(folder, onerror=lambda _exc: None):
        root_p = Path(root)
        for name in names:
            candidate = root_p / name
            try:
                if candidate.is_file():
                    found.append(candidate)
            except OSError:
                continue
    found.sort()
    return found


def iter_files(paths):
    """Expand a mix of files and folders into individual files (sorted)."""
    for raw in paths:
        if raw is None:
            continue
        if isinstance(raw, str) and not raw.strip():
            # a blank string normalizes to Path('.'), which would silently
            # walk the WHOLE current directory into the import (found by
            # the 2026-11-28 test audit); skip it like a None
            continue
        p = Path(raw)
        try:
            is_dir = p.is_dir()
        except OSError:
            yield p
            continue
        if is_dir:
            yield from _walk_dir_files(p)
        else:
            yield p


def import_paths(lib, paths, keep_duplicates=False, progress=None,
                 detect: bool = False) -> list[ImportResult]:
    """Import many files/folders; one ImportResult per file.

    A file that raises (locked by another program, unreadable) becomes
    an 'error' result — one bad file must not abort the whole batch.
    """
    results: list[ImportResult] = []
    for p in iter_files(paths):
        try:
            results.append(import_file(lib, p, keep_duplicate=keep_duplicates,
                                       progress=progress, detect=detect))
        except Exception as exc:   # report and keep going — never crash the batch
            results.append(ImportResult(
                "error", f"{p.name}: {exc.__class__.__name__}", path=p))
    return results
