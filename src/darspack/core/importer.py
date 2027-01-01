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
from .library import safe_member_path
from .normalize import (MAX_NAME_LEN, MAX_SCHOOL_YEAR_LEN, MAX_SUBJECT_LEN,
                        MAX_TAG_LEN, clean_int_value, match_key,
                        sanitize_text, strip_controls)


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
    # Metadata fields this import filled into blanks on an existing
    # duplicate row (chapter/lesson/school_year/kind), so callers that
    # report applied metadata do not under-report them.
    filled: list | None = None
    # True when the bytes already existed as a row whose file was
    # missing, so the import restored the file into that row. Callers
    # must treat such rows as existing local data: fill blanks only,
    # never overwrite local metadata with the sender's.
    healed: bool = False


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


def _fill_blank_metadata(conn, row, fill) -> list:
    """Fill blank metadata fields on an existing row from package data.

    Fill-blanks only: a non-blank stored value is never overwritten and
    the original name never merges. Subject/tags are not in `fill` —
    classification stays with the user.
    """
    filled = []
    if not fill:
        return filled
    for field in ("chapter", "lesson", "school_year", "kind"):
        value = fill.get(field)
        if value is None:
            continue
        current = row[field]
        if current is None or current == "":
            # Conditional per field: a concurrent edit that landed
            # after the row was read (same transaction or not) is
            # never overwritten — the blank check rides along in the
            # UPDATE itself, not just in this Python-side snapshot.
            if field == "school_year":
                where = f"{field} IS NULL OR {field}=''"
            else:
                where = f"{field} IS NULL"
            cur = conn.execute(
                f"UPDATE files SET {field}=? WHERE id=? AND ({where})",
                (value, row["id"]))
            if cur.rowcount:
                filled.append(field)
    return filled


def _stored_bytes_match(files_dir, row, expected_sha=None) -> bool:
    """True when the row's stored file is present with the catalogued
    size AND content hash. Size alone cannot tell same-size
    corruption from a healthy file, and duplicate/heal decisions
    must not either."""
    try:
        dest = safe_member_path(files_dir, row["stored_name"])
        if not dest.is_file() or dest.stat().st_size != row["size_bytes"]:
            return False
        return sha256_file(dest) == (expected_sha or row["sha256"])
    except (OSError, ValueError, TypeError, KeyError, IndexError):
        return False


def _duplicate_result(conn, sha, size, shown_name, prefill, src,
                      files_dir=None, fill=None):
    """The duplicate path, run inside the caller's short transaction:
    record the skip (E5 stats) and report the twin by name (C4).

    Only a row whose file really is present in files/ counts as a
    duplicate. A same-hash row whose file is missing must not block
    healing — the caller proceeds and re-import restores that row.
    """
    rows = conn.execute(
        """SELECT id, original_name, stored_name, size_bytes, chapter,
                  lesson, school_year, kind
             FROM files WHERE sha256=? ORDER BY id""", (sha,)
    ).fetchall()
    if not rows:
        return None
    dup = None
    for row in rows:
        # Present means present AND intact: a same-size corrupted
        # stored file is not a duplicate to skip to — it is healed
        # by falling through to the heal path below.
        if files_dir is None or _stored_bytes_match(files_dir, row, sha):
            dup = row
            break
    if dup is None:
        return None             # every twin lost its file: heal, don't skip
    filled = _fill_blank_metadata(conn, dup, fill)
    conn.execute(
        """INSERT INTO import_skips(ts, sha256, size_bytes, original_name)
           VALUES (?,?,?,?)""", (_now(), sha, size, shown_name))
    return ImportResult(
        "duplicate",
        f"«{shown_name}» تکرارِ «{dup['original_name']}» است",
        path=src, existing_id=dup["id"], prefill=prefill, filled=filled)


def _heal_missing_row(conn, files_dir, sha, shown_name, tmp, fill):
    """Restore missing files into their same-hash catalog rows.

    Returns the first healed row id, or None when no missing row can
    take a copy. Every missing twin is healed (one stored copy per
    row — the tmp copy is renamed into the first, then copied to
    each further twin), so no twin is left available=0 behind the
    first one's back. A destination present with intact bytes is
    left alone (that row was already a duplicate, handled by the
    caller); a destination holding corrupt bytes is replaced.
    """
    rows = conn.execute(
        """SELECT id, stored_name, size_bytes, chapter, lesson,
                  school_year, kind
             FROM files WHERE sha256=? ORDER BY id""", (sha,)
    ).fetchall()
    healed_id = None
    first_dest = None
    tmp_size = None
    for row in rows:
        if _stored_bytes_match(files_dir, row, sha):
            continue
        try:
            dest = safe_member_path(files_dir, row["stored_name"])
        except ValueError:
            continue
        _fill_blank_metadata(conn, row, fill)
        if first_dest is None:
            tmp_size = tmp.stat().st_size
            conn.execute(
                "UPDATE files SET available=1, size_bytes=? WHERE id=?",
                (tmp_size, row["id"]))
            db.log(conn, "heal", f"{shown_name} → {dest.name}")
            os.replace(tmp, dest)     # last: a failure rolls the row back
            first_dest = dest
        else:
            conn.execute(
                "UPDATE files SET available=1, size_bytes=? WHERE id=?",
                (tmp_size, row["id"]))
            db.log(conn, "heal", f"{shown_name} → {dest.name}")
            # Stage the twin copy in files/ and publish it atomically: a
            # crash mid-copy used to leave a partial file under the twin's
            # stored_name while its catalog row claimed available=1.
            staged = dest.parent / f"tmp_heal-{uuid.uuid4().hex}"
            try:
                shutil.copy2(first_dest, staged)
                os.replace(staged, dest)
            except BaseException:
                try:
                    staged.unlink(missing_ok=True)
                except OSError:
                    pass
                raise
        if healed_id is None:
            healed_id = row["id"]
    return healed_id


def _clean_meta(meta: dict) -> dict:
    """Validate manifest-supplied metadata before it reaches SQLite.

    A hostile or hand-edited manifest can carry values whose mere binding
    raises: a dict/list in an INTEGER column → sqlite3.ProgrammingError,
    an int beyond 64 bits → OverflowError, a non-iterable "tags" →
    TypeError. Everything suspect becomes None; nothing crashes.
    """
    clean: dict = {}
    for key in ("chapter", "lesson"):
        # Strict: bools/floats/junk are rejected, never truncated into
        # a plausible chapter number (3.9 must not become 3). A stored
        # 0 is never valid — 0 is the editors' "none" sentinel only.
        number = clean_int_value(meta.get(key), hi=999)
        if number:
            clean[key] = number
    year = meta.get("school_year")
    if isinstance(year, str):
        try:
            cleaned_year = sanitize_text(
                year, MAX_SCHOOL_YEAR_LEN, field="school_year").strip()
        except ValueError:
            cleaned_year = ""
        if cleaned_year:
            clean["school_year"] = cleaned_year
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
    raw_subject = meta.get("subject")
    subject = (strip_controls(raw_subject).strip()[:MAX_SUBJECT_LEN]
               if isinstance(raw_subject, str) else None) or None
    tags = []
    for t in clean.get("tags", []):
        if isinstance(t, str):
            cleaned_tag = strip_controls(t).strip()
            if cleaned_tag and len(cleaned_tag) <= MAX_TAG_LEN:
                tags.append(cleaned_tag)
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


def _stored_suffix(shown_name: str, src: Path) -> str:
    """Extension for the stored file, following the display name.

    Web/MCP uploads arrive under random temp names; the catalogued
    name's suffix is the real one. Only a short, plain suffix (letters,
    digits, '_', '-') is kept — anything exotic falls back to the
    source suffix, then to no suffix.
    """
    for candidate in (Path(shown_name).suffix, src.suffix):
        if not candidate:
            continue
        tail = candidate[1:] if candidate.startswith(".") else ""
        if (tail and len(candidate) <= 17
                and all(ch.isalnum() or ch in "._-" for ch in tail)):
            return candidate
    return ""


def _is_library_internal(lib, src: Path) -> bool:
    """True when `src` resolves inside the library's own files/ store
    or is the catalog database itself (incl. WAL/SHM sidecars)."""
    try:
        resolved = src.resolve()
    except OSError:
        return False
    files_dir = getattr(lib, "files_dir", None)
    if files_dir is not None:
        try:
            if resolved.is_relative_to(Path(files_dir).resolve()):
                return True
        except (OSError, ValueError):
            pass
    root = getattr(lib, "root", None)
    if root is not None:
        root_p = Path(root).resolve()
        if resolved.parent == root_p and resolved.name in {
                "catalog.db", "catalog.db-wal", "catalog.db-shm",
                "settings.json", "feedback.jsonl", "error.log"}:
            return True
    return False


def _subject_names(conn) -> list[str] | None:
    """The library's own subject vocabulary, or None for the defaults.

    A fresh library has no subjects yet; detect() then falls back to
    the junior-high default list, exactly like the filename heuristic.
    """
    if conn is None:
        return None
    from .suggest import active_subjects
    rows = conn.execute("SELECT name FROM subjects ORDER BY name").fetchall()
    return active_subjects([row["name"] for row in rows])


def import_file(lib, src, meta: dict | None = None,
                keep_duplicate: bool = False, progress=None,
                display_name: str | None = None,
                detect: bool = False, subject_names=None,
                cancel=None) -> ImportResult:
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
    if _is_library_internal(lib, src):
        # The library folder itself is never import material: its
        # catalog, trash and stored files would poison the catalog.
        return ImportResult(
            "error",
            f"«{src.name}» داخل پوشه‌ی کتابخانه است و وارد نمی‌شود",
            path=src)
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

    raw_shown = display_name or src.name
    try:
        shown_name = sanitize_text(
            raw_shown, MAX_NAME_LEN, field="file name").strip()
    except ValueError:
        return ImportResult(
            "error", "نام فایل بیش از حد طولانی است", path=src)
    if not shown_name:
        shown_name = sanitize_text(
            src.name, MAX_NAME_LEN, field="file name").strip() or "file"
    meta = meta if isinstance(meta, dict) else {}
    clean = _clean_meta(meta)
    # Resolve any incoming kind through the canonical CHECK list so an
    # external package manifest with an unknown kind cannot trigger
    # sqlite3.IntegrityError.
    raw_kind = meta.get("kind")
    meta_kind = db.resolve_kind(raw_kind)
    # Filename guesses are suggestions only (the classify dialog
    # pre-fills from them); they are never stored, so a peer's
    # confirmed values can still fill the blanks later.
    kind = meta_kind
    # Package metadata for an already-present twin: blanks on the
    # existing row are filled from the manifest (never overwritten,
    # names never merge, subject/tags stay pre-fill only).
    fill_meta = {field: clean[field] for field in
                 ("chapter", "lesson", "school_year") if field in clean}
    if meta_kind:
        fill_meta["kind"] = meta_kind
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
                conn, sha, size, shown_name, prefill, src,
                files_dir=lib.files_dir, fill=fill_meta)
            if dup_result is not None:
                return dup_result

    # Content detection runs only for files that are really new (the
    # duplicate pre-check above already returned), and only when the
    # user opted in. A parser bug must never block an import, so any
    # failure just leaves the filename suggestion in charge.
    if detect:
        # Same vocabulary as the rest of the import flow; detect()
        # uses it only to make its guesses agree with the dialog.
        subjects_vocab = (subject_names if subject_names is not None
                          else _subject_names(conn))
        try:
            detected = detect_mod.detect(
                detect_mod.sample_text(src), Path(shown_name).stem,
                subjects=subjects_vocab)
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

    if cancel is not None:
        try:
            cancelled = bool(cancel())
        except Exception:
            cancelled = False
        if cancelled:
            return ImportResult("error", f"{shown_name}: لغو شد", path=src)

    # Copy outside any transaction. The name is random — the file id
    # only exists after the INSERT — and a crash leaves a tmp_* file
    # the next library open sweeps, exactly as before.
    suffix = _stored_suffix(shown_name, src)
    tmp = lib.files_dir / f"tmp_{uuid.uuid4().hex}{suffix}"
    try:
        shutil.copy2(src, tmp)
        # copy2 preserves the SOURCE's timestamps, which would defeat
        # the sweep's in-flight freshness guard (an old source file
        # would make its fresh copy look stale and sweepable mid-import).
        # Stamp the copy with its completion time, and flush it to disk
        # before the atomic rename that publishes it.
        try:
            fd = os.open(tmp, os.O_RDWR)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        except OSError:
            pass            # durability is best-effort here; the copy is complete
        try:
            os.utime(tmp, None)
        except OSError:
            pass
    except OSError as exc:
        # Disk filled mid-copy, the source vanished between hashing and
        # copying, antivirus locked it — a batch caller converts this to
        # an error row itself, but the direct callers (web upload, MCP)
        # must not see a raw OSError either. Remove the partial copy so
        # a failed import never leaves a tmp_* behind.
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        return ImportResult("error", f"{shown_name}: {exc.__class__.__name__}",
                            path=src)
    # Catalogue the bytes actually stored, not the pre-copy source
    # hash: if the source changed between hashing and copying, the
    # catalogued sha/size would forever describe bytes the library
    # does not hold. A mismatch aborts this file cleanly — no row,
    # no leftover copy — instead of writing a lying catalog entry.
    try:
        stored_sha = sha256_file(tmp)
        stored_size = tmp.stat().st_size
    except OSError as exc:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        return ImportResult("error",
                            f"{shown_name}: {exc.__class__.__name__}",
                            path=src)
    if stored_sha != sha or stored_size != size:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        return ImportResult(
            "error",
            f"«{shown_name}» هنگام کپی تغییر کرد و وارد نشد",
            path=src)
    healed = False
    try:
        with _write_tx(conn):
            # Authoritative re-check (M2): another importer may have
            # landed the same content while we were copying.
            if not keep_duplicate:
                dup_result = _duplicate_result(
                    conn, sha, size, shown_name, prefill, src,
                    files_dir=lib.files_dir, fill=fill_meta)
                if dup_result is not None:
                    return dup_result
                # No present twin — but a same-hash row may have lost
                # its file. Re-importing then heals that row (restores
                # the file in place) instead of reporting a duplicate
                # that could never be opened.
                healed_id = _heal_missing_row(
                    conn, lib.files_dir, sha, shown_name, tmp, fill_meta)
                if healed_id is not None:
                    file_id = healed_id
                    healed = True
            if not healed:
                cur = conn.execute(
                    """INSERT INTO files(stored_name, original_name, name_norm,
                       size_bytes, sha256, imported_at, subject_id, chapter,
                       lesson, school_year, kind)
                       VALUES ('', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (shown_name, match_key(shown_name), size, sha, _now(),
                     subject_id,
                     clean.get("chapter"),
                     clean.get("lesson"),
                     clean.get("school_year"),
                     kind))
                file_id = cur.lastrowid

                # Restored trash files keep their historic stored_name, so a
                # newly assigned rowid could collide with an existing filename
                # in files/. Never overwrite an occupied stored_name.
                stem = f"{file_id:06d}"
                final = lib.files_dir / f"{stem}{suffix}"
                n = 0
                while final.exists() or conn.execute(
                    "SELECT 1 FROM files WHERE stored_name=?", (final.name,)
                ).fetchone():
                    n += 1
                    final = lib.files_dir / f"{stem}~{n}{suffix}"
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
    if healed:
        return ImportResult(
            "imported",
            f"«{shown_name}» دوباره وارد شد (فایلِ گم‌شده بازیابی شد)",
            path=src, file_id=file_id, prefill=prefill, healed=True)
    return ImportResult("imported", f"«{shown_name}» وارد شد",
                        path=src, file_id=file_id, prefill=prefill)


def _walk_dir_files(folder: Path, lib=None) -> list[Path]:
    """Collect regular files inside `folder`, skipping unreadable folders.

    When `lib` is given, the library's own internals are excluded from
    the walk: its files/ store (with .trash/.trash_meta inside it) is
    pruned outright, and the catalog database plus its WAL/SHM sidecars
    under the library root are skipped — importing the library folder
    itself must never ingest the catalog as content.
    """
    lib_files = None
    lib_root = None
    if lib is not None:
        try:
            lib_files = Path(lib.files_dir).resolve()
            lib_root = Path(lib.root).resolve()
        except (OSError, AttributeError, TypeError, ValueError):
            lib_files = lib_root = None
    found: list[Path] = []
    for root, dirs, names in os.walk(folder, onerror=lambda _exc: None):
        root_p = Path(root)
        if lib_files is not None:
            try:
                resolved_root = root_p.resolve()
            except OSError:
                resolved_root = None
            if resolved_root is not None and (
                    resolved_root == lib_files
                    or resolved_root.is_relative_to(lib_files)):
                dirs[:] = []
                continue
            kept_dirs = []
            for dirname in dirs:
                try:
                    resolved_dir = (root_p / dirname).resolve()
                except OSError:
                    resolved_dir = None
                if resolved_dir is not None and resolved_dir == lib_files:
                    continue
                kept_dirs.append(dirname)
            dirs[:] = kept_dirs
        else:
            resolved_root = None
        for name in names:
            if (lib_root is not None and resolved_root is not None
                    and (resolved_root == lib_root
                         or resolved_root.is_relative_to(lib_root))
                    and name in {"catalog.db", "catalog.db-wal",
                                 "catalog.db-shm", "settings.json",
                                 "feedback.jsonl", "error.log"}):
                continue
            candidate = root_p / name
            try:
                if candidate.is_file():
                    found.append(candidate)
            except OSError:
                continue
    found.sort()
    return found


def iter_files(paths, lib=None):
    """Expand a mix of files and folders into individual files (sorted).

    `lib` (optional) makes folder walks skip the library's internals;
    import_paths passes it, other callers keep the plain walk.
    """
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
            yield from _walk_dir_files(p, lib=lib)
        else:
            yield p


def import_paths(lib, paths, keep_duplicates=False, progress=None,
                 detect: bool = False, cancel=None) -> list[ImportResult]:
    """Import many files/folders; one ImportResult per file.

    A file that raises (locked by another program, unreadable) becomes
    an 'error' result — one bad file must not abort the whole batch.
    `cancel`, when given, is called before each file; a truthy return
    stops the batch with the results collected so far. The subject
    vocabulary is queried once for the whole batch, not per file.
    """
    try:
        subjects_vocab = _subject_names(lib.conn)
    except Exception:
        subjects_vocab = None
    results: list[ImportResult] = []
    for p in iter_files(paths, lib=lib):
        if cancel is not None:
            try:
                cancelled = bool(cancel())
            except Exception:
                cancelled = False
            if cancelled:
                break
        try:
            results.append(import_file(
                lib, p, keep_duplicate=keep_duplicates, progress=progress,
                detect=detect, subject_names=subjects_vocab))
        except Exception as exc:   # report and keep going — never crash the batch
            results.append(ImportResult(
                "error", f"{p.name}: {exc.__class__.__name__}", path=p))
    return results
