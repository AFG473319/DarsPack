"""The DarsPack library: one folder holding catalog.db + files/ (کتابخانه).

Files are *copied* in at import time; originals are never touched. The
files/ folder is deliberately flat (files/000123.pdf): the database is
the organizer, so no folder tree can drift out of sync with the
metadata, and renaming a subject never moves a byte on disk.
"""
from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime
from pathlib import Path, PureWindowsPath

from . import db
from .hashing import sha256_file
from .normalize import (MAX_NAME_LEN, MAX_NOTE_LEN, MAX_SCHOOL_YEAR_LEN,
                        MAX_SUBJECT_LEN, MAX_TAGS_PER_FILE, MAX_TAG_LEN,
                        clean_int_value, normalize, sanitize_text,
                        strip_controls)

# Windows device names, matched on the part before the first dot: CON,
# con.txt and "CON .log" all reach the same device.
_RESERVED_STEMS = (
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)


def stored_name_problem(stored_name) -> str | None:
    """Why `stored_name` cannot be a plain file name in files/, or None.

    Catalog rows are untrusted input (a restored backup, a copied
    library folder): a crafted stored_name such as "../../x",
    "C:\\x", a name with a separator, a trailing dot or space, an
    NTFS stream suffix ("x.txt:stream"), a reserved device stem, or
    one of the internal ".trash*" names must never be honoured as a
    path. This is the single rule every reader of stored files
    (export, backup, health, trash, restore, LAN, agent tools) uses.
    """
    if not isinstance(stored_name, str):
        return "stored_name must be text"
    if not stored_name.strip():
        return "stored_name is empty"
    name = stored_name
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in name):
        return "stored_name has control characters"
    if (name in {".", ".."} or "/" in name or "\\" in name or ":" in name
            or PureWindowsPath(name).drive or Path(name).is_absolute()):
        return "stored_name is not a plain file name"
    if name != name.strip() or name.endswith(".") or name.endswith(" "):
        return "stored_name ends with a dot or space"
    if name.split(".", 1)[0].rstrip(" .").upper() in _RESERVED_STEMS:
        return "stored_name is a reserved device name"
    if name.lower().startswith(".trash"):
        return "stored_name is an internal trash name"
    return None


def safe_stored_path(files_dir, stored_name) -> Path:
    """The path of `stored_name` inside `files_dir`, or ValueError.

    Beyond the plain-name rule, the resolved path must stay directly
    inside the resolved files/ folder, so a symlink planted in
    files/ that points outside is rejected exactly like a crafted
    name.
    """
    problem = stored_name_problem(stored_name)
    if problem is not None:
        raise ValueError(f"unsafe stored_name {stored_name!r}: {problem}")
    base = Path(files_dir).resolve()
    resolved = (base / stored_name).resolve()
    if resolved.parent != base:
        raise ValueError(f"unsafe stored_name: {stored_name!r}")
    return resolved


def safe_member_path(base, stored_name) -> Path:
    """Resolve `stored_name` as a plain file name inside `base`."""
    return safe_stored_path(base, stored_name)


def _row_file_present(files_dir, row) -> bool:
    """True if the row's file really is in files/ with the catalogued size."""
    try:
        path = safe_member_path(files_dir, row["stored_name"])
        return path.is_file() and path.stat().st_size == row["size_bytes"]
    except (OSError, ValueError, TypeError, KeyError, IndexError):
        return False


def _sidecar_text(value, fallback: str = "", max_len: int = MAX_NAME_LEN) -> str:
    """Tolerant text from a trash sidecar: strings only, controls stripped."""
    if not isinstance(value, str):
        return fallback
    cleaned = strip_controls(value).strip()
    return cleaned[:max_len] if cleaned else fallback


class Library:
    def __init__(self, root, maintain: bool = True):
        self.root = Path(root)
        self.maintain = maintain
        self.db_path = self.root / "catalog.db"
        self.files_dir = self.root / "files"
        self.conn = None
        # Serializes filesystem moves (trash/restore/sweep) between
        # threads sharing this Library instance; destinations are
        # re-checked under the lock so a move never clobbers a file
        # another thread just placed there.
        self._move_lock = threading.RLock()

    def open(self) -> "Library":
        self.root.mkdir(parents=True, exist_ok=True)
        self.files_dir.mkdir(exist_ok=True)
        self.conn = db.connect(self.db_path)
        if self.maintain:
            db.init_schema(self.conn)      # creates tables + runs migrations
            self.seed_subjects()
            self.sweep_orphans()
            self.health_check()
        return self

    @classmethod
    def for_background(cls, root) -> "Library":
        """Open a library for a worker thread without the startup passes.

        The desktop window opens the library — seeding, orphan sweep,
        health check — before any worker starts, so re-running those on
        every import/export/stats batch is pure repeated work (the health
        check alone stats every file in the library). A folder with no
        catalog yet (a test, a script, a first run) still gets the full
        one-time setup, so a worker never lands on a missing schema.

        Returns an ALREADY OPENED library: call it instead of
        `Library(root).open()`, not in addition to it (a second open()
        would make a second connection and leak the first).
        """
        fresh = not (Path(root) / "catalog.db").exists()
        return cls(root, maintain=fresh).open()

    def seed_subjects(self) -> None:
        """No-op: presets are no longer seeded (subjects appear once used)."""
        return

    def used_subjects(self) -> list:
        """Subjects with at least one file, ordered by name (rows: id, name)."""
        return self.conn.execute(
            "SELECT s.id, s.name FROM subjects s "
            "WHERE EXISTS (SELECT 1 FROM files f WHERE f.subject_id = s.id) "
            "ORDER BY s.name").fetchall()

    def health_check(self) -> int:
        """Verify every stored file is still on disk (B1) — return how many are not.

        DarsPack's headline promise is «یک بار ذخیره کن، برای همیشه نگه
        دار», but a file can vanish behind the catalog's back (bad USB
        sync, antivirus, an over-eager cleaner). A row whose file is
        missing or whose size no longer matches gets available=0; a row
        whose file is fine gets reset to 1 (heals the flag after the file
        is re-imported). One stat per file — milliseconds even for
        thousands; the full re-hash stays in package verify, on demand.
        """
        rows = self.conn.execute(
            "SELECT id, stored_name, size_bytes, available FROM files").fetchall()
        missing = []
        healed = []
        for row in rows:
            # Fresh disk truth, never the stored flag alone: an unsafe
            # stored_name or an unreadable stat counts as missing.
            ok = _row_file_present(self.files_dir, row)
            if not ok:
                missing.append(row["id"])
            elif row["available"] != 1:
                healed.append(row["id"])
        if not missing and not healed:
            return 0
        with self.conn:                # single transaction for the whole pass
            for file_id in missing:
                self.conn.execute(
                    "UPDATE files SET available=0 WHERE id=?", (file_id,))
            for file_id in healed:
                self.conn.execute(
                    "UPDATE files SET available=1 WHERE id=?", (file_id,))
            db.log(self.conn, "healthcheck",
                   f"missing={len(missing)} healed={len(healed)}")
        # Only files actually absent from disk count as problems; a
        # healed flag is good news, not a missing file.
        return len(missing)

    def close(self) -> None:
        if self.conn is not None:
            self.conn.close()
            self.conn = None

    def __enter__(self) -> "Library":
        return self.open()

    def __exit__(self, *exc) -> None:
        self.close()

    # A tmp_* copy younger than this may be an in-flight import from
    # another process (desktop import, phone upload, MCP): the sweep
    # must leave it alone (H4).
    TMP_FRESH_SECONDS = 300

    def _is_fresh_tmp(self, p: Path) -> bool:
        """True if `p` is a tmp_* copy younger than TMP_FRESH_SECONDS."""
        if not p.name.startswith("tmp_"):
            return False
        try:
            age = time.time() - p.stat().st_mtime
        except OSError:
            return False
        return age < self.TMP_FRESH_SECONDS

    def _log_sweep(self, action: str, detail: str) -> None:
        """Best-effort activity-log entry; a logging failure must never
        break the sweep itself."""
        if self.conn is None:
            return
        try:
            with self.conn:
                db.log(self.conn, action, detail)
        except Exception:
            pass

    def _trash_dest_for(self, name: str) -> Path:
        """A non-colliding path inside .trash for `name`."""
        self.trash_dir.mkdir(exist_ok=True)
        dest = self.trash_dir / name
        stem, suffix = Path(name).stem, Path(name).suffix
        n = 0
        while dest.exists():
            n += 1
            dest = self.trash_dir / f"{stem}~{n}{suffix}"
        return dest

    def _sweep_one(self, p: Path) -> None:
        """Deal with one leftover file from the sweep.

        A tmp_* partial import is deleted (and logged). Anything else
        is a file the user dropped into files/ by hand — it is moved
        to .trash, logged with name, size and SHA, and never deleted
        silently (M5). A file that cannot be removed or moved — locked
        by another program, antivirus holding a just-copied file — is
        skipped and logged instead of stopping the app from starting
        (H4).
        """
        name = p.name
        if name.startswith("tmp_"):
            try:
                size = p.stat().st_size
                p.unlink(missing_ok=True)
            except OSError:
                self._log_sweep("sweep_skip", f"{name} (locked, left in place)")
                return
            self._log_sweep("sweep", f"{name} ({size} bytes, partial import)")
            return
        try:
            size = p.stat().st_size
            digest = sha256_file(p)
        except OSError:
            self._log_sweep("sweep_skip", f"{name} (unreadable, left in place)")
            return
        dest = self._trash_dest_for(name)
        while dest.exists():
            dest = self._trash_dest_for(name)
        try:
            os.replace(p, dest)
        except OSError:
            self._log_sweep("sweep_skip", f"{name} (locked, left in place)")
            return
        self._log_sweep(
            "sweep", f"{name} → .trash ({size} bytes, sha256={digest})")

    def sweep_orphans(self) -> None:
        """Sweep orphans under the move lock (see _sweep_orphans_unlocked)."""
        with self._move_lock:
            self._sweep_orphans_unlocked()

    def _sweep_orphans_unlocked(self) -> None:
        """Reconcile files/ with the catalog after an interrupted import.

        Two kinds of leftovers can exist after a crash: tmp_* copies made
        before the atomic rename, and a numbered file whose row rolled
        back. Both are safe to delete — the catalog is the source of truth.

        Nothing is deleted before a rescue pass (see _rescue_unknowns):
        an unknown file whose SHA-256 matches a catalog row that lost its
        own file is renamed into place instead of swept. This is what
        makes a backup made before 2026-11-17 (members filed under
        friendly «NNN - name» labels) safe to restore with the guide's
        manual steps.

        Robustness (H4, M5): a file that cannot be removed, renamed or
        moved is skipped and logged instead of raising out of open();
        a tmp_* copy younger than a few minutes is left alone because
        it may be an in-flight import from another process; and files
        the user dropped into files/ by hand are moved to .trash (with
        a log record) instead of being deleted silently.
        """
        if self.conn is None:
            for p in self.files_dir.glob("tmp_*"):
                if self._is_fresh_tmp(p):
                    continue
                try:
                    p.unlink(missing_ok=True)
                except OSError:
                    continue  # locked: leave it for the next open
            return
        known = {r["stored_name"] for r in self.conn.execute(
            "SELECT stored_name FROM files")}
        try:
            entries = list(self.files_dir.iterdir())
        except OSError:
            # An unreadable files/ folder (ACL, pulled drive) must not
            # abort Library.open() — skip the sweep, the next open tries
            # again.
            return
        unknown = []
        for p in entries:
            try:
                is_f = p.is_file()
            except OSError:
                continue
            if is_f and p.name not in known:
                unknown.append(p)
        if unknown:
            self._rescue_unknowns(unknown)
            still = []
            for p in unknown:
                try:
                    if p.is_file():
                        still.append(p)
                except OSError:
                    continue
            unknown = still
        for p in unknown:
            if self._is_fresh_tmp(p):
                continue
            self._sweep_one(p)

    def _rescue_unknowns(self, paths) -> int:
        """Rename files the catalog doesn't know into rows that lost their file.

        A full-library backup made before 2026-11-17 filed its members
        under friendly display labels («001 - جزوه.pdf»), while the
        catalog.db snapshot inside the same ZIP still points at the
        internal stored names (files/000001.pdf). Restoring such a backup
        per its own guide copies files no row knows by name — and this
        sweep then erased every one of them on the next open (data loss).
        The fix for NEW backups (stored_names=True in export_package)
        shipped the same day; this pass makes the OLD backups safe too.

        Match by SHA-256 — the content's fingerprint, not the name. An
        unknown file whose hash equals a catalog row whose own file is
        missing is renamed to that row's stored name; anything with no
        such row is left for the sweep. One hash rescues at most one row,
        so duplicate rows (identical content) each need their own copy.
        """
        missing: dict[str, list[str]] = {}
        for row in self.conn.execute(
                "SELECT stored_name, sha256 FROM files"):
            try:
                dest = safe_member_path(self.files_dir, row["stored_name"])
            except ValueError:
                continue        # crafted name: never rescue outside files/
            if dest.exists():
                continue
            missing.setdefault(row["sha256"], []).append(row["stored_name"])
        if not missing:
            return 0                        # nothing is lost → nothing to rescue
        rescued = 0
        for p in paths:
            try:
                digest = sha256_file(p)
            except OSError:                 # unreadable: not rescuable today
                continue
            stored_names = missing.get(digest)
            if not stored_names:
                continue                    # nobody is waiting for this content
            stored_name = stored_names[0]
            try:
                dest = safe_member_path(self.files_dir, stored_name)
            except ValueError:
                continue
            if dest.exists():
                continue        # never clobber a file that appeared meanwhile
            try:
                p.rename(dest)   # same folder: atomic
            except OSError:
                continue  # locked: the sweep leaves it in place, logged
            stored_names.pop(0)
            if not stored_names:
                del missing[digest]
            rescued += 1
            with self.conn:
                db.log(self.conn, "rescue", f"{p.name} → {stored_name}")
        return rescued

    def stored_path(self, row) -> Path:
        """Absolute path of a catalog row's file inside the library.

        Raises ValueError for a stored_name that is not a plain file
        name (see safe_member_path) — catalog data never resolves
        outside files/.
        """
        return safe_member_path(self.files_dir, row["stored_name"])

    # --- metadata reads/writes with optimistic concurrency ----------------

    _METADATA_FIELDS = frozenset(
        {"subject_id", "chapter", "lesson", "kind", "school_year", "note"})

    def file_metadata(self, file_id: int) -> dict | None:
        """The catalog row for `file_id` as a dict, or None if absent."""
        row = self.conn.execute(
            "SELECT * FROM files WHERE id=?", (file_id,)).fetchone()
        return dict(row) if row is not None else None

    @staticmethod
    def _clean_metadata_value(field: str, value):
        """Validate one metadata value; ValueError on junk input."""
        if field in ("chapter", "lesson"):
            if value is None:
                return None
            number = clean_int_value(value)
            if number is None:
                raise ValueError(f"{field} must be a whole number 1-40")
            # 0 is the editors' "none" sentinel: it saves back as NULL,
            # never as a stored chapter/lesson 0.
            return number or None
        if field == "subject_id":
            if value is None:
                return None
            number = clean_int_value(value, lo=1, hi=2 ** 63 - 1)
            if number is None:
                raise ValueError("subject_id must be a positive integer")
            return number
        if field == "kind":
            if value is None:
                return None
            kind = db.resolve_kind(value)
            if kind is None:
                raise ValueError(f"unknown kind: {value!r}")
            return kind
        if field == "school_year":
            if value is None:
                return None
            if not isinstance(value, str):
                raise ValueError("school_year must be text")
            cleaned = sanitize_text(value, MAX_SCHOOL_YEAR_LEN,
                                    field="school_year").strip()
            return cleaned or None
        if field == "note":
            if value is None:
                return ""
            if not isinstance(value, str):
                raise ValueError("note must be text")
            return sanitize_text(value, MAX_NOTE_LEN, allow_newline=True,
                                 field="note")
        raise ValueError(f"unknown metadata field: {field!r}")

    @staticmethod
    def _clean_tag_names(tags) -> list:
        """Validate a tag list before anything is written.

        Names are control-stripped and length-capped (ValueError when
        overlong — never a deep failure later), empties drop out, and
        duplicates collapse keeping first-seen order.
        """
        if tags is None:
            return None
        if not isinstance(tags, (list, tuple)):
            raise ValueError("tags must be a list of names")
        cleaned = []
        seen = set()
        for tag in tags:
            if not isinstance(tag, str):
                raise ValueError("tag names must be text")
            name = strip_controls(tag).strip()
            if not name:
                continue
            if len(name) > MAX_TAG_LEN:
                raise ValueError("tag is too long")
            if name not in seen:
                seen.add(name)
                cleaned.append(name)
        if len(cleaned) > MAX_TAGS_PER_FILE:
            raise ValueError("too many tags for one file")
        return cleaned

    @staticmethod
    def _clean_subject_name(name) -> str:
        """Validate a subject *name* (length/control sanitizer)."""
        if not isinstance(name, str):
            raise ValueError("subject must be text")
        return sanitize_text(name, MAX_SUBJECT_LEN,
                             field="subject").strip()

    @staticmethod
    def _tag_names(conn, file_id: int) -> list:
        rows = conn.execute(
            "SELECT t.name FROM tags t JOIN file_tags ft"
            " ON ft.tag_id=t.id WHERE ft.file_id=? ORDER BY t.name",
            (file_id,)).fetchall()
        return [row[0] for row in rows]

    def _check_drift(self, row, cleaned: dict, expected) -> None:
        if not expected:
            return
        for field, expected_value in expected.items():
            if field not in cleaned:
                continue
            try:
                wanted = self._clean_metadata_value(field, expected_value)
            except ValueError:
                wanted = object()     # junk never matches
            if row[field] != wanted:
                raise ValueError(
                    "این رکورد از وقتی خوانده شد تغییر کرده است؛"
                    " دوباره بخوانید و ذخیره کنید")

    def _apply_metadata_entry(self, file_id: int, cleaned: dict,
                              subject_name, tags, expected,
                              expected_tags) -> None:
        """Write one already-validated entry inside the caller's txn."""
        conn = self.conn
        row = conn.execute(
            "SELECT * FROM files WHERE id=?", (file_id,)).fetchone()
        if row is None:
            raise KeyError(f"File id {file_id} not found in catalog")
        self._check_drift(row, cleaned, expected)
        if expected_tags is not None:
            if set(self._tag_names(conn, file_id)) != set(expected_tags):
                raise ValueError(
                    "این رکورد از وقتی خوانده شد تغییر کرده است؛"
                    " دوباره بخوانید و ذخیره کنید")
        if cleaned.get("subject_id") is not None:
            found = conn.execute(
                "SELECT 1 FROM subjects WHERE id=?",
                (cleaned["subject_id"],)).fetchone()
            if found is None:
                raise ValueError("درس پیدا نشد")
        # A subject given by name resolves here, inside the transaction:
        # "" clears the subject; a name whose match key is empty (a
        # diacritic-only name) resolves to nothing and changes nothing.
        if subject_name is not None:
            if subject_name == "":
                cleaned["subject_id"] = None
            else:
                found_id = db.get_or_create(conn, "subjects", subject_name)
                if found_id is not None:
                    cleaned["subject_id"] = found_id
                else:
                    cleaned.pop("subject_id", None)
        if cleaned:
            sets = ", ".join(f"{field}=?" for field in cleaned)
            conn.execute(
                f"UPDATE files SET {sets} WHERE id=?",
                (*cleaned.values(), file_id))
        if tags is not None:
            conn.execute("DELETE FROM file_tags WHERE file_id=?",
                         (file_id,))
            for name in tags:
                tag_id = db.get_or_create(conn, "tags", name)
                if tag_id is not None:
                    conn.execute(
                        "INSERT OR IGNORE INTO file_tags(file_id, tag_id)"
                        " VALUES (?,?)", (file_id, tag_id))
        if cleaned or tags is not None:
            db.log(conn, "update", f"file id={file_id}")

    def update_file_metadata(self, file_id: int, expected: dict | None = None,
                             tags=None, expected_tags=None,
                             subject_name: str | None = None,
                             **fields) -> dict:
        """Update catalog metadata for one file; return the updated row.

        Fields: subject_id, chapter, lesson, kind, school_year, note.
        Values are cleaned strictly (digit strings accepted, floats and
        junk rejected) and string fields pass the length/control
        sanitizer. When `expected` is given, entries for fields being
        changed must still match the stored values — a concurrent edit
        since the caller read the row raises ValueError instead of
        being silently overwritten.

        `tags` (a list) replaces the file's tags in the same
        transaction; None leaves them, [] clears them. `expected_tags`
        guards a tag replacement the same way `expected` guards fields.
        `subject_name` gives the subject by name instead of by id
        (pass one or the other, not both): it is resolved inside the
        transaction, "" clears the subject, and a name that matches
        nothing after normalization changes nothing.
        """
        unknown = set(fields) - self._METADATA_FIELDS
        if unknown:
            raise ValueError(
                f"unknown metadata field(s): {', '.join(sorted(unknown))}")
        if subject_name is not None and "subject_id" in fields:
            raise ValueError("pass subject by id or by name, not both")
        cleaned = {field: self._clean_metadata_value(field, value)
                   for field, value in fields.items()}
        if expected is not None and not isinstance(expected, dict):
            raise ValueError("expected must be a dict of field values")
        clean_tags = self._clean_tag_names(tags)
        clean_expected_tags = (None if expected_tags is None else
                               [str(t).strip() for t in expected_tags])
        clean_subject = (None if subject_name is None
                         else self._clean_subject_name(subject_name))
        with self.conn:
            self._apply_metadata_entry(file_id, cleaned, clean_subject,
                                       clean_tags, expected,
                                       clean_expected_tags)
        return self.file_metadata(file_id)

    def update_files_metadata_atomic(self, entries) -> list:
        """Apply metadata entries for many files in ONE transaction.

        Each entry is a dict: `file_id` (required), `values` (metadata
        fields as in update_file_metadata), `subject_name` (optional
        alternative to values["subject_id"]), `expected` (optional
        drift snapshot), `tags` (optional replacement list; absent or
        None leaves tags, [] clears), `expected_tags` (optional drift
        guard for tags). Every entry is validated before anything is
        written, and subject/tag creation happens inside the same
        transaction, so an invalid or drifted entry anywhere leaves
        the whole batch unwritten. Returns the updated rows.
        """
        prepared = []
        for index, entry in enumerate(entries):
            if not isinstance(entry, dict) or "file_id" not in entry:
                raise ValueError(f"entry {index}: file_id is required")
            file_id = entry["file_id"]
            if isinstance(file_id, bool) or not isinstance(file_id, int):
                raise ValueError(f"entry {index}: file_id must be an int")
            values = entry.get("values") or {}
            if not isinstance(values, dict):
                raise ValueError(f"entry {index}: values must be a dict")
            unknown = set(values) - self._METADATA_FIELDS
            if unknown:
                raise ValueError(
                    f"entry {index}: unknown metadata field(s): "
                    f"{', '.join(sorted(unknown))}")
            subject_name = entry.get("subject_name")
            if subject_name is not None and "subject_id" in values:
                raise ValueError(
                    f"entry {index}: pass subject by id or by name, "
                    "not both")
            expected = entry.get("expected")
            if expected is not None and not isinstance(expected, dict):
                raise ValueError(
                    f"entry {index}: expected must be a dict of values")
            try:
                cleaned = {field: self._clean_metadata_value(field, value)
                           for field, value in values.items()}
                clean_tags = self._clean_tag_names(entry.get("tags"))
                clean_subject = (None if subject_name is None else
                                 self._clean_subject_name(subject_name))
            except ValueError as exc:
                raise ValueError(f"entry {index} (file {file_id}): {exc}") \
                    from exc
            raw_expected_tags = entry.get("expected_tags")
            clean_expected_tags = (
                None if raw_expected_tags is None
                else [str(t).strip() for t in raw_expected_tags])
            prepared.append((file_id, cleaned, clean_subject, clean_tags,
                             expected, clean_expected_tags))
        with self.conn:
            # Phase 1: every row exists and no snapshot has drifted.
            for file_id, cleaned, _sn, _tags, expected, exp_tags \
                    in prepared:
                row = self.conn.execute(
                    "SELECT * FROM files WHERE id=?",
                    (file_id,)).fetchone()
                if row is None:
                    raise KeyError(
                        f"File id {file_id} not found in catalog")
                self._check_drift(row, cleaned, expected)
                if exp_tags is not None and \
                        set(self._tag_names(self.conn, file_id)) != \
                        set(exp_tags):
                    raise ValueError(
                        "این رکورد از وقتی خوانده شد تغییر کرده است؛"
                        " دوباره بخوانید و ذخیره کنید")
            # Phase 2: write everything.
            for file_id, cleaned, clean_subject, clean_tags, expected, \
                    clean_expected_tags in prepared:
                self._apply_metadata_entry(
                    file_id, cleaned, clean_subject, clean_tags,
                    expected, clean_expected_tags)
        return [self.file_metadata(file_id) for file_id, *_ in prepared]

    @property
    def trash_dir(self) -> Path:
        return self.files_dir / ".trash"

    @property
    def trash_meta_dir(self) -> Path:
        return self.files_dir / ".trash_meta"

    def list_trash(self) -> list[dict]:
        """List files currently in files/.trash/ with metadata."""
        if not self.trash_dir.exists():
            return []
        items = []
        for p in self.trash_dir.iterdir():
            try:
                if not p.is_file():
                    continue
            except OSError:
                continue
            meta_path = self.trash_meta_dir / f"{p.name}.json"
            meta: dict = {}
            if meta_path.exists():
                try:
                    loaded = json.loads(meta_path.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        meta = loaded
                except Exception:
                    pass
            # Antivirus scans / concurrent moves on Windows can make stat()
            # fail for a moment; list the item with safe defaults instead.
            try:
                stat = p.stat()
                size, mtime = stat.st_size, stat.st_mtime
            except OSError:
                size, mtime = 0, None
            raw_deleted = meta.get("deleted_at")
            if isinstance(raw_deleted, bool) or raw_deleted is None:
                deleted_at = ""
            elif isinstance(raw_deleted, (str, int, float)):
                deleted_at = strip_controls(str(raw_deleted))[:64]
            else:
                deleted_at = ""
            if not deleted_at and mtime is not None:
                try:
                    deleted_at = datetime.fromtimestamp(mtime).isoformat()
                except (OSError, ValueError, OverflowError):
                    # a negative / extreme mtime (clock corruption) must
                    # not stop the trash from being listed
                    deleted_at = ""
            # Sidecar values are untrusted data: coerce every field the
            # UI formats so a hand-edited sidecar cannot crash listing.
            syear = meta.get("school_year")
            sha = meta.get("sha256")
            note = meta.get("note")
            items.append({
                "trash_name": p.name,
                "original_name": _sidecar_text(
                    meta.get("original_name"), p.name),
                "stored_name": _sidecar_text(
                    meta.get("stored_name"), p.name),
                "size": size,
                "deleted_at": deleted_at,
                "subject_name": _sidecar_text(
                    meta.get("subject_name"), "?", MAX_SUBJECT_LEN),
                "kind": _sidecar_text(meta.get("kind"), ""),
                "chapter": clean_int_value(meta.get("chapter")),
                "lesson": clean_int_value(meta.get("lesson")),
                "school_year": (strip_controls(syear).strip()[:64]
                                if isinstance(syear, str) else None),
                "sha256": (strip_controls(sha).strip()[:128]
                           if isinstance(sha, str) else None),
                "note": (strip_controls(note, allow_newline=True)[:MAX_NOTE_LEN]
                         if isinstance(note, str) else ""),
                "meta": meta,
            })
        items.sort(key=lambda x: x["deleted_at"], reverse=True)
        return items

    def move_to_trash(self, file_id: int) -> dict:
        """Move to trash under the move lock (see _move_to_trash)."""
        with self._move_lock:
            return self._move_to_trash(file_id)

    def _move_to_trash(self, file_id: int) -> dict:
        """Safely move a file from files/ to files/.trash/ and remove its catalog row."""
        row = self.conn.execute(
            """SELECT f.*, s.name AS subject_name FROM files f
               LEFT JOIN subjects s ON s.id=f.subject_id WHERE f.id=?""",
            (file_id,)).fetchone()
        if row is None:
            raise KeyError(f"File id {file_id} not found in catalog")

        self.trash_dir.mkdir(exist_ok=True)
        self.trash_meta_dir.mkdir(exist_ok=True)

        stored_name = (row["stored_name"] or "").strip()
        if stored_name:
            stored_p = Path(stored_name)
            dest = self.trash_dir / stored_p.name
            n = 0
            while dest.exists():
                n += 1
                dest = self.trash_dir / f"{stored_p.stem}~{n}{stored_p.suffix}"

            src_file = self.stored_path(row)
            meta_dest = self.trash_meta_dir / f"{dest.name}.json"
            try:
                # The sidecar is written BEFORE the move: if the disk
                # fills (or the meta write fails) the file has not moved
                # yet, so the catalog row and files/ stay consistent and
                # no orphan sidecar is left behind.
                tag_rows = self.conn.execute(
                    "SELECT t.name FROM tags t JOIN file_tags ft ON ft.tag_id=t.id WHERE ft.file_id=?",
                    (file_id,)
                ).fetchall()
                file_tags = [r[0] for r in tag_rows]
                meta = {
                    "original_name": row["original_name"],
                    "stored_name": stored_name,
                    "subject_id": row["subject_id"],
                    "subject_name": row["subject_name"],
                    "chapter": row["chapter"],
                    "lesson": row["lesson"] if "lesson" in row.keys() else None,
                    "kind": row["kind"],
                    "school_year": row["school_year"],
                    "sha256": row["sha256"],
                    "size": row["size_bytes"],
                    "imported_at": row["imported_at"] if "imported_at" in row.keys() else None,
                    "deleted_at": datetime.now().isoformat(),
                    "note": row["note"] if "note" in row.keys() else "",
                    "tags": file_tags,
                }
                meta_dest.write_text(
                    json.dumps(meta, ensure_ascii=False), encoding="utf-8")
                # Final collision re-check under the lock, immediately
                # before the move: os.replace must never clobber a
                # destination that appeared since it was chosen. The
                # sidecar follows the destination if it has to move.
                while dest.exists():
                    n += 1
                    new_dest = self.trash_dir / f"{stored_p.stem}~{n}{stored_p.suffix}"
                    new_meta = self.trash_meta_dir / f"{new_dest.name}.json"
                    os.replace(meta_dest, new_meta)
                    dest, meta_dest = new_dest, new_meta
                os.replace(src_file, dest)
            except FileNotFoundError:
                # the file was already gone — the catalog row still goes
                meta_dest.unlink(missing_ok=True)
            except OSError:
                # Locked by another program / disk full: leave the file
                # and the catalog untouched, drop the sidecar we already
                # wrote, and let the caller count this file as failed.
                meta_dest.unlink(missing_ok=True)
                raise
            trash_name = dest.name
        else:
            trash_name = ""

        with self.conn:
            self.conn.execute("DELETE FROM files WHERE id=?", (file_id,))
            db.log(self.conn, "delete", row["original_name"])

        return {
            "id": file_id,
            "original_name": row["original_name"],
            "trash_name": trash_name,
        }

    def restore_trash_file(self, trash_filename: str) -> dict:
        """Restore under the move lock (see _restore_trash_file)."""
        with self._move_lock:
            return self._restore_trash_file(trash_filename)

    def _restore_trash_file(self, trash_filename: str) -> dict:
        """Restore a single file from .trash back into files/ and catalog."""
        clean_name = Path(trash_filename or "").name
        src = self.trash_dir / clean_name
        try:
            is_src_file = bool(clean_name and clean_name not in {".", ".."}
                               and src.is_file())
        except OSError:
            is_src_file = False
        if not is_src_file:
            raise FileNotFoundError(f"Trash file not found: {trash_filename}")

        meta_path = self.trash_meta_dir / f"{clean_name}.json"
        meta: dict = {}
        if meta_path.exists():
            try:
                loaded = json.loads(meta_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    meta = loaded
            except Exception:
                pass

        # Every sidecar field is untyped data (hand-edited/truncated
        # JSON): strings are accepted only as strings, ids/numbers go
        # through the strict integer cleaner, and anything suspect
        # falls back to the plain-restore defaults instead of crashing.
        original_name = _sidecar_text(meta.get("original_name"), clean_name)
        raw_stored = meta.get("stored_name")
        base_stored = Path(
            strip_controls(raw_stored)).name if isinstance(
                raw_stored, str) else ""
        if not base_stored or base_stored in {".", ".."}:
            base_stored = clean_name
        try:
            safe_member_path(self.files_dir, base_stored)
        except ValueError:
            base_stored = clean_name
        p_base = Path(base_stored)

        # Always re-hash the actual file (M7): a trashed file may have
        # been altered while in trash, and the saved hash would then lie
        # about its content. A file that cannot be read fails loudly
        # here instead of being restored with a wrong hash.
        size = src.stat().st_size
        sha = sha256_file(src)

        raw_imported = meta.get("imported_at")
        imported_at = (strip_controls(raw_imported).strip()[:64]
                       if isinstance(raw_imported, str)
                       and strip_controls(raw_imported).strip()
                       else datetime.now().isoformat())
        raw_tags = meta.get("tags")
        tags = ([t for t in raw_tags if isinstance(t, str)]
                if isinstance(raw_tags, (list, tuple)) else [])
        kind = db.resolve_kind(meta.get("kind"))

        # clean_int_value rejects bools/floats/junk (json 1e400 arrives
        # as float inf; int(inf) would raise OverflowError) instead of
        # truncating them into plausible-looking numbers.
        chapter = clean_int_value(meta.get("chapter"))
        lesson = clean_int_value(meta.get("lesson"))
        school_year = meta.get("school_year")
        school_year = (strip_controls(school_year).strip()[:64]
                       if isinstance(school_year, str)
                       and strip_controls(school_year).strip()
                       else None)
        note = meta.get("note", "")
        note = (strip_controls(note, allow_newline=True)[:MAX_NOTE_LEN]
                if isinstance(note, str) else "")
        subject_name = meta.get("subject_name")
        subject_name = (_sidecar_text(subject_name, "", MAX_SUBJECT_LEN)
                        if isinstance(subject_name, str) else None)
        subject_name = subject_name or None

        # Atomic restore: file move is performed inside the DB transaction.
        # If filesystem move fails, SQLite transaction rolls back.
        # If DB insert fails, the file has not been moved from .trash/ yet.
        with self.conn:
            # Find a non-colliding stored name in files/ and the catalog.
            dest = self.files_dir / base_stored
            n = 0
            while dest.exists() or self.conn.execute(
                "SELECT 1 FROM files WHERE stored_name=?", (dest.name,)
            ).fetchone():
                n += 1
                dest = self.files_dir / f"{p_base.stem}~{n}{p_base.suffix}"

            # Resolve the subject now, inside the transaction (M7): the
            # saved subject_id may point at a subject deleted since the
            # file was trashed, and the saved name may differ in spelling
            # from the current one. Matching by normalized name finds it;
            # a missing subject is recreated instead of silently leaving
            # the file as «بدون درس» or failing on the foreign key.
            subject_id = clean_int_value(
                meta.get("subject_id"), lo=1, hi=2 ** 63 - 1)
            if subject_id is not None:
                row = self.conn.execute(
                    "SELECT id FROM subjects WHERE id=?",
                    (subject_id,)).fetchone()
                if row is None:
                    subject_id = None
            if subject_id is None and subject_name:
                subject_id = db.get_or_create(
                    self.conn, "subjects", subject_name)

            # A file with this exact content may already be back in the
            # library (re-imported while it sat in trash): restoring it
            # again would create a duplicate row, so flag it instead.
            existing = self.conn.execute(
                "SELECT id FROM files WHERE sha256=?", (sha,)).fetchone()
            if existing is not None:
                raise ValueError(
                    "already in the library "
                    f"(same content as file id {existing['id']})")

            cur = self.conn.execute(
                """INSERT INTO files
                   (stored_name, original_name, name_norm, sha256, size_bytes,
                    imported_at, subject_id, chapter, lesson, kind,
                    school_year, available, note)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?)""",
                (dest.name, original_name, normalize(original_name), sha, size,
                 imported_at, subject_id, chapter, lesson, kind,
                 school_year, note))
            new_id = cur.lastrowid

            for t in tags:
                cleaned_tag = strip_controls(t).strip()
                if not cleaned_tag:
                    continue
                try:
                    tag_id = db.get_or_create(self.conn, "tags", cleaned_tag)
                except ValueError:
                    continue        # overlong sidecar tag: skip it, restore the file
                if tag_id is not None:
                    self.conn.execute(
                        "INSERT OR IGNORE INTO file_tags (file_id, tag_id) VALUES (?, ?)",
                        (new_id, tag_id))

            db.log(self.conn, "restore", f"{original_name} (id={new_id})")

            # Re-check the destination under the lock right before the
            # move; if it appeared meanwhile, pick the next free name
            # and fix the just-inserted row in the same transaction.
            while dest.exists() or self.conn.execute(
                "SELECT 1 FROM files WHERE stored_name=? AND id<>?",
                (dest.name, new_id),
            ).fetchone():
                n += 1
                dest = self.files_dir / f"{p_base.stem}~{n}{p_base.suffix}"
                self.conn.execute(
                    "UPDATE files SET stored_name=? WHERE id=?",
                    (dest.name, new_id))
            os.replace(src, dest)

        # Clean metadata outside the committed transaction so an AV lock on
        # the .json never rolls back a file that was already moved out of trash.
        try:
            meta_path.unlink(missing_ok=True)
        except OSError:
            pass

        return {"id": new_id, "original_name": original_name, "stored_name": dest.name}

    def _purge_trash_names(self, trash_names) -> dict:
        """Unlink the named trash files and their metadata sidecars.

        Returns {"deleted": n, "failed": m, "failed_names": [...]}. A
        file that is open in another program (Windows locks it) is
        skipped instead of aborting the whole purge halfway — the user
        gets the honest count of what went and what stayed (M6). A
        file that could not be deleted keeps its metadata, so it stays
        listed in the trash instead of vanishing from the record.
        Names are sanitized to basenames (same traversal guard as
        restore_trash_file), duplicates are purged once, and a name
        whose file already vanished behind the app's back just loses
        its orphan sidecar without being counted either way.
        """
        deleted = 0
        failed_names: list[str] = []
        seen: set[str] = set()
        for raw in trash_names or []:
            clean_name = Path(str(raw or "")).name
            if (not clean_name or clean_name in {".", ".."}
                    or clean_name in seen):
                continue
            seen.add(clean_name)
            p = self.trash_dir / clean_name
            try:
                if p.is_dir():
                    continue        # directories are not trash content
                is_file = p.is_file()
            except OSError:
                continue
            if not is_file:
                # already gone: drop its orphan sidecar, count nothing
                try:
                    (self.trash_meta_dir / f"{clean_name}.json").unlink(
                        missing_ok=True)
                except OSError:
                    pass
                continue
            try:
                p.unlink()
            except OSError:
                failed_names.append(clean_name)
                continue
            deleted += 1
            try:
                (self.trash_meta_dir / f"{clean_name}.json").unlink(
                    missing_ok=True)
            except OSError:
                pass        # a stale sidecar is harmless; leave it
        return {"deleted": deleted, "failed": len(failed_names),
                "failed_names": failed_names}

    def delete_trash_files(self, trash_names) -> dict:
        """Purge named trash files under the move lock."""
        with self._move_lock:
            return self._delete_trash_files(trash_names)

    def _delete_trash_files(self, trash_names) -> dict:
        """Permanently delete only the named files from files/.trash/.

        Same return shape and locked-file honesty as empty_trash(),
        but the rest of the trash is left untouched. The purge is
        logged as one "delete_trash" activity row (only when something
        was attempted) and committed, so a backup right after it does
        not deadlock on an open transaction.
        """
        result = self._purge_trash_names(trash_names)
        if self.conn and (result["deleted"] or result["failed"]):
            detail = f"{result['deleted']} files permanently deleted"
            if result["failed_names"]:
                detail += f", {result['failed']} could not be deleted"
            with self.conn:
                db.log(self.conn, "delete_trash", detail)
        return result

    def empty_trash(self) -> dict:
        """Empty the trash under the move lock."""
        with self._move_lock:
            return self._empty_trash()

    def _empty_trash(self) -> dict:
        """Permanently delete all files currently in files/.trash/.

        Returns {"deleted": n, "failed": m, "failed_names": [...]}. A
        file that is open in another program (Windows locks it) is
        skipped instead of aborting the whole clear halfway — the user
        gets the honest count of what went and what stayed (M6). A
        file that could not be deleted keeps its metadata, so it stays
        listed in the trash instead of vanishing from the record.
        """
        trash_names: list[str] = []
        if self.trash_dir.exists():
            try:
                trash_entries = list(self.trash_dir.iterdir())
            except OSError:
                trash_entries = []      # unreadable folder: nothing to clear
            for p in trash_entries:
                try:
                    if p.is_file():
                        trash_names.append(p.name)
                except OSError:
                    continue
        purged = self._purge_trash_names(trash_names)
        deleted = purged["deleted"]
        failed_names = purged["failed_names"]
        if self.trash_meta_dir.exists():
            try:
                meta_entries = list(self.trash_meta_dir.iterdir())
            except OSError:
                meta_entries = []
            for m in meta_entries:
                try:
                    if not m.is_file():
                        continue
                except OSError:
                    continue
                # keep the metadata of any file that survived (failed
                # delete): it must stay listed in the trash. Drop the
                # metadata of files that are gone — just deleted, or
                # removed behind the app's back earlier. Only *.json
                # names are trash metadata: the old blind m.name[:-5]
                # slicing once matched stray non-json names against
                # wrong paths (a 5-char name even matched the trash dir
                # itself and was kept forever — fixed 2026-11-28).
                if m.name.endswith(".json") and (
                        self.trash_dir / m.name[:-5]).exists():
                    continue
                try:
                    m.unlink()
                except OSError:
                    continue  # a stale meta file is harmless; leave it
        if self.conn:
            detail = f"{deleted} files permanently deleted"
            if failed_names:
                detail += f", {len(failed_names)} could not be deleted"
            with self.conn:
                db.log(self.conn, "empty_trash", detail)
        return {"deleted": deleted, "failed": len(failed_names),
                "failed_names": failed_names}
