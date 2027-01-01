"""The DarsPack library: one folder holding catalog.db + files/ (کتابخانه).

Files are *copied* in at import time; originals are never touched. The
files/ folder is deliberately flat (files/000123.pdf): the database is
the organizer, so no folder tree can drift out of sync with the
metadata, and renaming a subject never moves a byte on disk.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
import uuid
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


def _row_file_intact(files_dir, row, deep: bool = False) -> bool:
    """True if the row's file is in files/ with the catalogued size (and hash)."""
    try:
        path = safe_member_path(files_dir, row["stored_name"])
        if (files_dir / row["stored_name"]).is_symlink():
            return False
        if not path.is_file() or path.stat().st_size != row["size_bytes"]:
            return False
        if deep and sha256_file(path) != row["sha256"]:
            return False
        return True
    except (OSError, ValueError, TypeError, KeyError, IndexError):
        return False


def _row_file_present(files_dir, row) -> bool:
    """True if the row's file really is in files/ with the catalogued size."""
    return _row_file_intact(files_dir, row, deep=False)


def _sidecar_text(value, fallback: str = "", max_len: int = MAX_NAME_LEN) -> str:
    """Tolerant text from a trash sidecar: strings only, controls stripped."""
    if not isinstance(value, str):
        return fallback
    cleaned = strip_controls(value).strip()
    return cleaned[:max_len] if cleaned else fallback


#: Sidecar reads are capped: listing the trash must never parse a
#: whole hand-edited file just to show one row.
MAX_SIDECAR_BYTES = 256 * 1024
_MAX_SIDECAR_STRING = MAX_NOTE_LEN
_MAX_SIDECAR_LIST = MAX_TAGS_PER_FILE


def _sanitize_sidecar_meta(meta) -> dict:
    """Bounded top-level values from a trash sidecar.

    Strings are control-stripped and truncated, numbers and booleans
    pass through, lists keep only bounded scalars (nested values are
    dropped), and nested objects are dropped outright. The top-level
    keys existing callers read (original_name, stored_name, tags,
    imported_at, and the rest of the recorded fields) survive.
    """
    if not isinstance(meta, dict):
        return {}
    clean: dict = {}
    for key, value in meta.items():
        if not isinstance(key, str) or not key or len(key) > 128:
            continue
        if isinstance(value, str):
            clean[key] = strip_controls(value)[:_MAX_SIDECAR_STRING]
        elif isinstance(value, bool) or value is None:
            clean[key] = value
        elif isinstance(value, int):
            clean[key] = value
        elif isinstance(value, float):
            if value == value and value not in (float("inf"), float("-inf")):
                clean[key] = value
        elif isinstance(value, (list, tuple)):
            items = []
            for item in value:
                if isinstance(item, str):
                    text = strip_controls(item)[:_MAX_SIDECAR_STRING]
                    if text:
                        items.append(text)
                elif isinstance(item, bool) or item is None:
                    items.append(item)
                elif isinstance(item, int):
                    items.append(item)
                elif isinstance(item, float):
                    if item == item and item not in (
                            float("inf"), float("-inf")):
                        items.append(item)
                # nested values (dict/list) are dropped
                if len(items) >= _MAX_SIDECAR_LIST:
                    break
            clean[key] = items
        # nested objects are dropped
    return clean


def _read_sidecar_meta(meta_dir, meta_name) -> dict:
    """Bounded, sanitized sidecar read; {} for anything unusable.

    An oversized sidecar yields an empty meta rather than a
    whole-file parse, and a name that is not a plain file directly
    inside the meta folder (a symlink escaping it included) is never
    followed outside.
    """
    try:
        path = safe_stored_path(meta_dir, meta_name)
    except (OSError, ValueError):
        return {}
    try:
        with path.open("rb") as fh:
            raw = fh.read(MAX_SIDECAR_BYTES + 1)
    except OSError:
        return {}
    if len(raw) > MAX_SIDECAR_BYTES:
        return {}
    try:
        loaded = json.loads(raw.decode("utf-8"))
    except Exception:
        return {}
    return _sanitize_sidecar_meta(loaded)


def _try_claim_destination(dir_path, candidate_name: str) -> Path | None:
    """Create an empty placeholder at `candidate_name`, or None if taken.

    O_EXCL creation is the claim: whoever creates the placeholder
    owns that destination name, so a later os.replace onto it can
    never clobber a file another process placed there in between.
    """
    dir_path.mkdir(parents=True, exist_ok=True)
    candidate = dir_path / candidate_name
    try:
        fd = os.open(candidate, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o666)
    except FileExistsError:
        return None
    os.close(fd)
    return candidate


def _claim_destination(dir_path, base_name: str, is_reserved=None) -> Path:
    """Claim `base_name` (or the next ~n variant) inside `dir_path`."""
    stem, suffix = Path(base_name).stem, Path(base_name).suffix
    n = 0
    candidate_name = base_name
    while True:
        if is_reserved is None or not is_reserved(candidate_name):
            claimed = _try_claim_destination(dir_path, candidate_name)
            if claimed is not None:
                return claimed
        n += 1
        candidate_name = f"{stem}~{n}{suffix}"


def _unlink_quietly(path) -> None:
    """Best-effort removal of a file this call created or claimed."""
    try:
        Path(path).unlink(missing_ok=True)
    except OSError:
        pass


def _write_sidecar_atomic(target: Path, meta: dict) -> None:
    """Write `meta` to `target` through a temp file and os.replace."""
    payload = json.dumps(meta, ensure_ascii=False).encode("utf-8")
    tmp = target.parent / f".sidecar-{uuid.uuid4().hex}.tmp"
    fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o666)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(payload)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        os.replace(tmp, target)
    except BaseException:
        _unlink_quietly(tmp)
        raise


#: Stored names the importer publishes: 000123.pdf, 000123~2.pdf, or a
#: restored name in the same numbered shape.
_NUMBERED_FINAL_RE = re.compile(r"\d+(?:~\d+)?(?:\.[^./\\]+)?\Z")


class Library:
    def __init__(self, root, maintain: bool = True):
        self.root = Path(root)
        self.maintain = maintain
        self.db_path = self.root / "catalog.db"
        self.files_dir = self.root / "files"
        self.conn = None
        # True when an existing catalog lost its rows (truncated/zero-byte
        # file, power loss) while files/ still holds catalogued bytes.
        # Startup leaves those files in place and asks the UI to warn.
        self.catalog_empty_with_files = False
        # Serializes filesystem moves (trash/restore/sweep) between
        # threads sharing this Library instance; destinations are
        # re-checked under the lock so a move never clobbers a file
        # another thread just placed there.
        self._move_lock = threading.RLock()

    def open(self) -> "Library":
        self.root.mkdir(parents=True, exist_ok=True)
        self.files_dir.mkdir(exist_ok=True)
        # A folder that merely contains a files/ directory (a copied
        # folder, a downloaded snapshot) is not this library's
        # established store yet: the catalog is being created by this
        # very open, so its contents are foreign until a catalog row
        # says otherwise. Sweeping them into .trash on first open
        # would hide files the user never asked the app to manage.
        catalog_existed = self.db_path.exists()
        self.conn = db.connect(self.db_path)
        if self.maintain:
            # Read the ownership stamp BEFORE init_schema stamps it.
            # An existing catalog without our stamp is either a truncated
            # / zero-byte catalog or a legacy one; with 0 file rows and
            # real files in files/ we must never sweep (C1).
            established = (self.conn.execute(
                "PRAGMA application_id").fetchone()[0] == db.CATALOG_APP_ID)
            db.init_schema(self.conn)      # creates tables + runs migrations
            self.seed_subjects()
            if catalog_existed:
                if not established and self._catalog_is_empty_with_files():
                    self.catalog_empty_with_files = True
                    self._log_sweep(
                        "sweep_skip",
                        "unverified empty catalog: stored files preserved")
                else:
                    self.sweep_orphans()
            self.health_check()
        return self

    def _catalog_is_empty_with_files(self) -> bool:
        """True if the catalog has no file rows but files/ has stored bytes."""
        if self.conn is None:
            return False
        if self.conn.execute("SELECT 1 FROM files LIMIT 1").fetchone() is not None:
            return False
        try:
            entries = list(self.files_dir.iterdir())
        except OSError:
            return False
        for p in entries:
            if p.name in {".trash", ".trash_meta"} or p.name.startswith("tmp_"):
                continue
            try:
                if not p.is_symlink() and p.is_file():
                    return True
            except OSError:
                continue
        return False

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

    def health_check(self, deep: bool = False) -> int:
        """Verify every stored file is still on disk (B1) — return problems.

        The startup pass is size-only (one stat per file, milliseconds
        even for thousands). ``deep=True`` additionally re-hashes every
        file against its catalogued SHA-256, catching same-size corruption
        (bit rot, a bad copy, edited bytes) that a size check misses; the
        UI exposes it as an on-demand integrity check.

        A row whose file is missing, corrupt or whose size no longer
        matches gets available=0; a row whose file is fine gets reset to
        1 (heals the flag after the file is re-imported).
        """
        rows = self.conn.execute(
            "SELECT id, stored_name, size_bytes, sha256, available"
            " FROM files").fetchall()
        missing = []
        healed = []
        for row in rows:
            # Fresh disk truth, never the stored flag alone: an unsafe
            # stored_name or an unreadable stat counts as missing.
            ok = _row_file_intact(self.files_dir, row, deep=deep)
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
                   (f"deep=1 missing={len(missing)} healed={len(healed)}"
                    if deep else
                    f"missing={len(missing)} healed={len(healed)}"))
        # Only files actually absent or corrupt count as problems; a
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
    # another process (desktop import, phone upload, agent tools): the
    # sweep must leave it alone. The same guard covers a numbered
    # final name (000123.pdf): an import renames its copy to the final
    # name before its transaction commits, so a fresh numbered file
    # may be moments away from becoming visible to a second
    # connection — sweeping it would delete a file whose row is about
    # to appear.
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

    def _is_fresh_unknown(self, p: Path) -> bool:
        """True if `p` may still belong to an in-flight import.

        Covers tmp_* copies and freshly renamed numbered final
        names. Anything else (a file dropped in by hand) is not
        protected by freshness and is dealt with at once.
        """
        if not (p.name.startswith("tmp_")
                or _NUMBERED_FINAL_RE.match(p.name)):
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
        """A claimed non-colliding placeholder path inside .trash.

        The returned empty file is owned by this call: os.replace
        onto it replaces our own placeholder, never a file another
        process claimed in between.
        """
        return _claim_destination(self.trash_dir, name)

    def _internal_subdir_ok(self, directory: Path) -> bool:
        """True when `directory` is a real folder directly under files/.

        A symlink or junction named .trash/.trash_meta pointing elsewhere
        is never followed, and a plain file in its place is not a usable
        folder either.
        """
        try:
            base = self.files_dir.resolve()
            if directory.is_symlink():
                return False
            if directory.exists() and not directory.is_dir():
                return False
            resolved = directory.resolve()
        except OSError:
            return False
        return resolved.parent == base and resolved.name == directory.name

    def _stored_bytes_ok(self, row) -> bool:
        """True if the row's stored file exists with the catalogued size and hash."""
        try:
            stored_name = row["stored_name"]
            path = safe_member_path(self.files_dir, stored_name)
            raw = self.files_dir / stored_name
            if raw.is_symlink() or not path.is_file():
                return False
            if path.stat().st_size != row["size_bytes"]:
                return False
            return sha256_file(path) == row["sha256"]
        except (OSError, ValueError, TypeError, KeyError, IndexError):
            return False

    def _claim_free_stored_name(self, base_name: str,
                                row_id: int | None = None) -> Path:
        """Claim an unused stored file name in files/ with an O_EXCL placeholder."""
        try:
            safe_member_path(self.files_dir, base_name)
        except ValueError:
            base_name = "file"
        p = Path(base_name)
        stem, suffix = p.stem, p.suffix
        self.files_dir.mkdir(parents=True, exist_ok=True)
        n = 0
        while True:
            candidate = base_name if n == 0 else f"{stem}~{n}{suffix}"
            if row_id is None:
                used = self.conn.execute(
                    "SELECT 1 FROM files WHERE stored_name=?",
                    (candidate,)).fetchone()
            else:
                used = self.conn.execute(
                    "SELECT 1 FROM files WHERE stored_name=? AND id<>?",
                    (candidate, row_id)).fetchone()
            if used is None:
                claimed = _try_claim_destination(self.files_dir, candidate)
                if claimed is not None:
                    return claimed
            n += 1

    def _heal_destination(self, row, fallback_name: str) -> tuple[Path, bool]:
        """Return (dest, placeholder_claimed) for a row whose bytes are missing.

        A corrupt regular file already sitting at the row's own stored
        name is replaced in place; a missing destination is claimed with
        an O_EXCL placeholder, and an unsafe or occupied name falls back
        to the next free stored name.
        """
        raw = row["stored_name"]
        if isinstance(raw, str) and raw.strip():
            try:
                path = safe_member_path(self.files_dir, raw)
            except (ValueError, OSError):
                path = None
            if path is not None:
                lexical = self.files_dir / raw
                try:
                    is_link = lexical.is_symlink()
                except OSError:
                    is_link = True
                if not is_link:
                    other_use = self.conn.execute(
                        "SELECT 1 FROM files WHERE stored_name=? AND id<>?",
                        (raw, row["id"])).fetchone()
                    if other_use is None:
                        try:
                            exists = path.exists()
                            is_reg = path.is_file() if exists else False
                        except OSError:
                            exists, is_reg = True, False
                        if exists and is_reg:
                            return path, False
                        if not exists:
                            claimed = _try_claim_destination(
                                self.files_dir, raw)
                            if claimed is not None:
                                return claimed, True
        return self._claim_free_stored_name(fallback_name, row["id"]), True

    def _trash_meta_for(self, clean_name: str) -> dict:
        """Bounded sidecar read for one trash file, or {} if unusable."""
        if not self._internal_subdir_ok(self.trash_meta_dir):
            return {}
        return _read_sidecar_meta(self.trash_meta_dir, f"{clean_name}.json")

    def _planned_trash_name(self, name: str) -> str:
        """The next non-colliding name .trash would use for `name`."""
        if not self._internal_subdir_ok(self.trash_dir):
            return name
        p = Path(name)
        stem, suffix = p.stem, p.suffix
        candidate, n = name, 0
        try:
            while (self.trash_dir / candidate).exists():
                n += 1
                candidate = f"{stem}~{n}{suffix}"
        except OSError:
            return name
        return candidate

    def _sweep_one(self, p: Path, known_digest: str | None = None) -> None:
        """Deal with one leftover file from the sweep.

        A tmp_* partial import is deleted (and logged). Anything else
        is a file the user dropped into files/ by hand — it is moved
        to .trash, logged with name, size and SHA, and never deleted
        silently. A file that cannot be removed or moved — locked
        by another program, antivirus holding a just-copied file — is
        skipped and logged instead of stopping the app from starting.
        """
        name = p.name
        try:
            if p.is_symlink():
                self._log_sweep(
                    "sweep_skip", f"{name} (link, left in place)")
                return
        except OSError:
            self._log_sweep("sweep_skip", f"{name} (unreadable, left in place)")
            return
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
            # The rescue pass already hashed this file once in this
            # pass; reuse that digest instead of hashing it twice.
            digest = known_digest if known_digest is not None else sha256_file(p)
        except OSError:
            self._log_sweep("sweep_skip", f"{name} (unreadable, left in place)")
            return
        if not self._internal_subdir_ok(self.trash_dir):
            self._log_sweep(
                "sweep_skip", f"{name} (trash folder unusable, left in place)")
            return
        dest = self._trash_dest_for(name)
        claimed_meta = None
        try:
            # A swept file has no catalog row, but its original filename
            # and content hash still belong to the user. A sidecar keeps
            # that identity on restore instead of listing it as 000001.pdf
            # with "?" for the subject.
            if self._internal_subdir_ok(self.trash_meta_dir):
                self.trash_meta_dir.mkdir(parents=True, exist_ok=True)
                if not self._internal_subdir_ok(self.trash_meta_dir):
                    raise OSError("trash meta folder unusable")
                claimed_meta = _try_claim_destination(
                    self.trash_meta_dir, f"{dest.name}.json")
                if claimed_meta is not None:
                    _write_sidecar_atomic(claimed_meta, {
                        "original_name": name,
                        "stored_name": name,
                        "size": size,
                        "sha256": digest,
                        "deleted_at": datetime.now().isoformat(),
                        "swept": True,
                    })
            try:
                os.replace(p, dest)
            except OSError:
                _unlink_quietly(claimed_meta)
                raise
        except OSError:
            _unlink_quietly(dest)      # only the placeholders we claimed
            _unlink_quietly(claimed_meta)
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
            try:
                entries = list(self.files_dir.iterdir())
            except OSError:
                return
            for p in entries:
                if p.name in {".trash", ".trash_meta"}:
                    continue
                try:
                    if p.is_symlink() or p.is_dir() or not p.is_file():
                        continue
                except OSError:
                    continue
                if p.name.startswith("tmp_"):
                    if self._is_fresh_tmp(p):
                        continue
                    try:
                        p.unlink(missing_ok=True)
                    except OSError:
                        continue
                    continue
                if self._is_fresh_unknown(p):
                    continue
                self._sweep_one(p)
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
            if p.name in {".trash", ".trash_meta"}:
                continue
            try:
                if p.is_symlink():
                    # A link inside files/ is never followed, hashed
                    # or moved: its target may live outside the store.
                    self._log_sweep(
                        "sweep_skip", f"{p.name} (link, left in place)")
                    continue
                if p.is_dir():
                    # Unknown folders are reported, never swept or
                    # moved: only the two internal folders above are
                    # the store's own.
                    self._log_sweep(
                        "sweep_skip",
                        f"unknown directory {p.name} left in place")
                    continue
                is_f = p.is_file()
            except OSError:
                continue
            if is_f and p.name not in known:
                unknown.append(p)
        hashes: dict[str, str] = {}
        if unknown:
            _rescued, hashes = self._rescue_unknowns(unknown)
            still = []
            for p in unknown:
                try:
                    if p.is_file():
                        still.append(p)
                except OSError:
                    continue
            unknown = still
        for p in unknown:
            if self._is_fresh_unknown(p):
                continue
            self._sweep_one(p, known_digest=hashes.get(p.name))

    def _rescue_unknowns(self, paths) -> tuple[int, dict]:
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
        hashes: dict[str, str] = {}
        if not missing:
            return 0, hashes                # nothing is lost → nothing to rescue
        rescued = 0
        for p in paths:
            # Freshness first: a fresh tmp_* copy (an in-flight heal
            # included) or a fresh numbered final name must never be
            # hashed or renamed by this pass — its owner may still be
            # about to publish it under a catalog row.
            if self._is_fresh_unknown(p):
                continue
            try:
                if p.is_symlink():
                    continue
                digest = sha256_file(p)
            except OSError:                 # unreadable: not rescuable today
                continue
            hashes[p.name] = digest
            stored_names = missing.get(digest)
            if not stored_names:
                continue                    # nobody is waiting for this content
            stored_name = stored_names[0]
            try:
                dest = safe_member_path(self.files_dir, stored_name)
            except ValueError:
                continue
            # Claim the destination with an exclusive placeholder:
            # if it appeared meanwhile the claim fails and nothing
            # is clobbered; replacing our own placeholder is atomic.
            claimed = _try_claim_destination(dest.parent, dest.name)
            if claimed is None:
                continue
            try:
                os.replace(p, dest)
            except OSError:
                _unlink_quietly(claimed)
                continue  # locked: the sweep leaves it in place, logged
            stored_names.pop(0)
            if not stored_names:
                del missing[digest]
            rescued += 1
            with self.conn:
                db.log(self.conn, "rescue", f"{p.name} → {stored_name}")
        return rescued, hashes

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
            number = clean_int_value(value, hi=999)
            if number is None:
                raise ValueError(f"{field} must be a whole number 1-999")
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
        # A subject given by name changes subject_id too, so an
        # expected subject_id in the snapshot guards it exactly like
        # a directly-passed subject_id would.
        if subject_name is not None and expected \
                and "subject_id" in expected:
            try:
                wanted_subject = self._clean_metadata_value(
                    "subject_id", expected["subject_id"])
            except ValueError:
                wanted_subject = object()
            if row["subject_id"] != wanted_subject:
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
        # BEGIN IMMEDIATE takes the write lock before _apply_metadata_entry
        # reads the row for its drift check, so a concurrent edit cannot
        # commit between that read and the UPDATE.
        with db.immediate_tx(self.conn):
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
        # Hold the write lock across both phases: an optimistic drift
        # check that reads under a deferred transaction can be defeated
        # by another writer committing between phase 1 and phase 2.
        with db.immediate_tx(self.conn):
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
        if not self._internal_subdir_ok(self.trash_dir):
            return []
        try:
            if not self.trash_dir.is_dir():
                return []
            entries = list(self.trash_dir.iterdir())
        except OSError:
            return []
        items = []
        for p in entries:
            try:
                if p.is_symlink() or not p.is_file():
                    continue
            except OSError:
                continue
            meta = self._trash_meta_for(p.name)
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
                "chapter": clean_int_value(meta.get("chapter"), hi=999),
                "lesson": clean_int_value(meta.get("lesson"), hi=999),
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

        stored_name = row["stored_name"]
        src_file = None
        if isinstance(stored_name, str) and stored_name.strip():
            try:
                candidate_path = self.stored_path(row)
                is_link = (self.files_dir / stored_name).is_symlink()
            except (ValueError, OSError):
                candidate_path = None
                is_link = False
            if candidate_path is not None and not is_link:
                src_file = candidate_path

        trash_name = ""
        lost_meta = ""
        if src_file is not None:
            try:
                has_file = src_file.is_file()
            except OSError:
                has_file = False
            if has_file:
                if not (self._internal_subdir_ok(self.trash_dir)
                        and self._internal_subdir_ok(self.trash_meta_dir)):
                    raise OSError("trash folder is not usable")
                self.trash_dir.mkdir(parents=True, exist_ok=True)
                self.trash_meta_dir.mkdir(parents=True, exist_ok=True)
                if not (self._internal_subdir_ok(self.trash_dir)
                        and self._internal_subdir_ok(self.trash_meta_dir)):
                    raise OSError("trash folder is not usable")
                claimed_file = None
                claimed_meta = None
                try:
                    base = src_file.name
                    p_base = Path(base)
                    stem, suffix = p_base.stem, p_base.suffix
                    n = 0
                    while True:
                        candidate = base if n == 0 else f"{stem}~{n}{suffix}"
                        claimed_file = _try_claim_destination(
                            self.trash_dir, candidate)
                        if claimed_file is not None:
                            claimed_meta = _try_claim_destination(
                                self.trash_meta_dir, f"{candidate}.json")
                            if claimed_meta is not None:
                                trash_name = candidate
                                break
                            _unlink_quietly(claimed_file)
                            claimed_file = None
                        n += 1
                    tag_rows = self.conn.execute(
                        "SELECT t.name FROM tags t JOIN file_tags ft"
                        " ON ft.tag_id=t.id WHERE ft.file_id=?",
                        (file_id,)).fetchall()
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
                        "tags": [r[0] for r in tag_rows],
                    }
                    _write_sidecar_atomic(claimed_meta, meta)
                    try:
                        os.replace(src_file, claimed_file)
                    except FileNotFoundError:
                        _unlink_quietly(claimed_file)
                        _unlink_quietly(claimed_meta)
                        claimed_file = claimed_meta = None
                        src_file = None
                except BaseException:
                    _unlink_quietly(claimed_file)
                    _unlink_quietly(claimed_meta)
                    raise
            else:
                # The catalogued bytes vanished behind the app's back.
                # Keep the row removal contract, but preserve its
                # metadata in the activity log so the user can still
                # identify what was lost.
                trash_name = self._planned_trash_name(src_file.name)
                tag_names = [r[0] for r in self.conn.execute(
                    "SELECT t.name FROM tags t JOIN file_tags ft"
                    " ON ft.tag_id=t.id WHERE ft.file_id=?", (file_id,))]
                lost_meta = (
                    f" (missing on disk; subject={row['subject_name'] or ''},"
                    f" size={row['size_bytes']}, sha256={row['sha256']},"
                    f" tags={', '.join(tag_names)})")
                src_file = None

        try:
            with self.conn:
                self.conn.execute("DELETE FROM files WHERE id=?", (file_id,))
                db.log(self.conn, "delete", row["original_name"] + lost_meta)
        except BaseException:
            # The catalog transaction rolled back, so the row still points
            # at src_file. Put the bytes back and drop the sidecar; leaving
            # them in .trash/ would strand a catalogued file in the bin.
            # Never overwrite src_file: if something else claimed that name
            # meanwhile, leave the copy safely in trash with its sidecar.
            if src_file is not None and trash_name:
                trashed = self.trash_dir / trash_name
                try:
                    if not src_file.exists() and trashed.is_file() \
                            and not trashed.is_symlink():
                        os.replace(trashed, src_file)
                        _unlink_quietly(
                            self.trash_meta_dir / f"{trash_name}.json")
                except OSError:
                    pass
            raise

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
        try:
            raw_name = (os.fspath(trash_filename)
                        if trash_filename is not None else "")
        except TypeError as exc:
            raise FileNotFoundError(
                f"Trash file not found: {trash_filename}") from exc
        if not isinstance(raw_name, str):
            raise FileNotFoundError(
                f"Trash file not found: {trash_filename}")
        clean_name = Path(raw_name).name
        if (not clean_name or clean_name in {".", ".."}
                or not self._internal_subdir_ok(self.trash_dir)):
            raise FileNotFoundError(
                f"Trash file not found: {trash_filename}")
        try:
            safe_member_path(self.trash_dir, clean_name)
        except ValueError as exc:
            raise FileNotFoundError(
                f"Trash file not found: {trash_filename}") from exc
        src = self.trash_dir / clean_name
        try:
            if src.is_symlink() or not src.is_file():
                raise FileNotFoundError(
                    f"Trash file not found: {trash_filename}")
        except OSError as exc:
            if isinstance(exc, FileNotFoundError):
                raise
            raise FileNotFoundError(
                f"Trash file not found: {trash_filename}") from exc

        meta = self._trash_meta_for(clean_name)

        # Every sidecar field is untyped data (hand-edited/truncated
        # JSON): strings are accepted only as strings, ids/numbers go
        # through the strict integer cleaner, and anything suspect
        # falls back to the plain-restore defaults instead of crashing.
        original_name = _sidecar_text(meta.get("original_name"), clean_name)
        base_stored = clean_name
        raw_stored = meta.get("stored_name")
        if isinstance(raw_stored, str):
            candidate = strip_controls(raw_stored).strip()
            if candidate:
                try:
                    safe_member_path(self.files_dir, candidate)
                except ValueError:
                    pass
                else:
                    base_stored = candidate
        try:
            safe_member_path(self.files_dir, base_stored)
        except ValueError as exc:
            raise FileNotFoundError(
                f"Trash file not found: {trash_filename}") from exc

        # Always re-hash the actual file: a trashed file may have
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
        tags: list[str] = []
        seen_tags: set[str] = set()
        if isinstance(raw_tags, (list, tuple)):
            for t in raw_tags:
                if not isinstance(t, str):
                    continue
                cleaned_tag = strip_controls(t).strip()[:MAX_TAG_LEN]
                if not cleaned_tag or cleaned_tag in seen_tags:
                    continue
                seen_tags.add(cleaned_tag)
                tags.append(cleaned_tag)
                if len(tags) >= MAX_TAGS_PER_FILE:
                    break
        kind = db.resolve_kind(meta.get("kind"))

        # clean_int_value rejects bools/floats/junk (json 1e400 arrives
        # as float inf; int(inf) would raise OverflowError) instead of
        # truncating them into plausible-looking numbers.
        chapter = clean_int_value(meta.get("chapter"), hi=999) or None
        lesson = clean_int_value(meta.get("lesson"), hi=999) or None
        school_year = meta.get("school_year")
        school_year = (strip_controls(school_year).strip()[:MAX_SCHOOL_YEAR_LEN]
                       or None if isinstance(school_year, str) else None)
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
        dest = None
        placeholder_claimed = False
        moved = False
        restored_id = None
        restored_name = original_name
        try:
            with self.conn:
                # A file with this content may already be back in the
                # library. A healthy present copy is flagged; a row whose
                # own bytes are missing or corrupt is healed instead.
                existing_rows = self.conn.execute(
                    "SELECT * FROM files WHERE sha256=? ORDER BY id",
                    (sha,)).fetchall()
                unhealthy = []
                healthy = []
                for existing_row in existing_rows:
                    if self._stored_bytes_ok(existing_row):
                        healthy.append(existing_row)
                    else:
                        unhealthy.append(existing_row)
                if unhealthy:
                    row = unhealthy[0]
                    dest, placeholder_claimed = self._heal_destination(
                        row, clean_name)
                    self.conn.execute(
                        "UPDATE files SET stored_name=?, size_bytes=?,"
                        " sha256=?, available=1 WHERE id=?",
                        (dest.name, size, sha, row["id"]))
                    db.log(self.conn, "heal",
                           f"file id={row['id']} restored from trash")
                    os.replace(src, dest)
                    moved = True
                    restored_id = row["id"]
                    restored_name = row["original_name"]
                elif healthy:
                    raise ValueError(
                        "already in the library "
                        f"(same content as file id {healthy[0]['id']})")
                else:
                    dest = self._claim_free_stored_name(base_stored, None)
                    placeholder_claimed = True

                    # Resolve the subject now, inside the transaction:
                    # the saved subject_id may point at a subject deleted
                    # since the file was trashed; a missing subject is
                    # recreated by name instead of failing the foreign key.
                    subject_id = clean_int_value(
                        meta.get("subject_id"), lo=1, hi=2 ** 63 - 1)
                    if subject_id is not None:
                        found = self.conn.execute(
                            "SELECT id FROM subjects WHERE id=?",
                            (subject_id,)).fetchone()
                        if found is None:
                            subject_id = None
                    if subject_id is None and subject_name:
                        try:
                            subject_id = db.get_or_create(
                                self.conn, "subjects", subject_name)
                        except ValueError:
                            subject_id = None

                    cur = self.conn.execute(
                        """INSERT INTO files
                           (stored_name, original_name, name_norm, sha256,
                            size_bytes, imported_at, subject_id, chapter,
                            lesson, kind, school_year, available, note)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?)""",
                        (dest.name, original_name, normalize(original_name),
                         sha, size, imported_at, subject_id, chapter, lesson,
                         kind, school_year, note))
                    new_id = cur.lastrowid

                    for cleaned_tag in tags:
                        try:
                            tag_id = db.get_or_create(
                                self.conn, "tags", cleaned_tag)
                        except ValueError:
                            continue
                        if tag_id is not None:
                            self.conn.execute(
                                "INSERT OR IGNORE INTO file_tags"
                                " (file_id, tag_id) VALUES (?, ?)",
                                (new_id, tag_id))

                    db.log(self.conn, "restore",
                           f"{original_name} (id={new_id})")
                    os.replace(src, dest)
                    moved = True
                    restored_id = new_id
                    restored_name = original_name
        except BaseException:
            if placeholder_claimed and not moved and dest is not None:
                _unlink_quietly(dest)
            raise

        # Clean metadata outside the committed transaction so an AV lock on
        # the .json never rolls back a file that was already moved out of trash.
        if self._internal_subdir_ok(self.trash_meta_dir):
            try:
                (self.trash_meta_dir / f"{clean_name}.json").unlink(
                    missing_ok=True)
            except OSError:
                pass

        return {"id": restored_id, "original_name": restored_name,
                "stored_name": dest.name}

    def _purge_trash_names(self, trash_names) -> dict:
        """Unlink the named trash files and their metadata sidecars.

        Returns {"deleted": n, "failed": m, "failed_names": [...]}. A
        file that is open in another program (Windows locks it) is
        skipped instead of aborting the whole purge halfway — the user
        gets the honest count of what went and what stayed. A
        file that could not be deleted keeps its metadata, so it stays
        listed in the trash instead of vanishing from the record.
        Names are sanitized to basenames (same traversal guard as
        restore_trash_file), duplicates are purged once, and a name
        whose file already vanished behind the app's back just loses
        its orphan sidecar without being counted either way.
        """
        deleted = 0
        failed_names: list[str] = []
        result_empty = {"deleted": 0, "failed": 0, "failed_names": []}
        if not self._internal_subdir_ok(self.trash_dir):
            return result_empty
        meta_dir_ok = self._internal_subdir_ok(self.trash_meta_dir)
        seen: set[str] = set()
        for raw in trash_names or []:
            clean_name = Path(str(raw or "")).name
            if (not clean_name or clean_name in {".", ".."}
                    or clean_name in seen):
                continue
            seen.add(clean_name)
            try:
                safe_member_path(self.trash_dir, clean_name)
            except ValueError:
                continue
            p = self.trash_dir / clean_name
            try:
                if p.is_symlink() or p.is_dir():
                    continue        # links and directories are not trash content
                is_file = p.is_file()
            except OSError:
                continue
            if not is_file:
                # already gone: drop its orphan sidecar, count nothing
                if meta_dir_ok:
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
            if meta_dir_ok:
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
        gets the honest count of what went and what stayed. A
        file that could not be deleted keeps its metadata, so it stays
        listed in the trash instead of vanishing from the record.
        """
        trash_names: list[str] = []
        if self._internal_subdir_ok(self.trash_dir) and self.trash_dir.is_dir():
            try:
                trash_entries = list(self.trash_dir.iterdir())
            except OSError:
                trash_entries = []      # unreadable folder: nothing to clear
            for p in trash_entries:
                try:
                    if p.is_symlink() or not p.is_file():
                        continue
                    trash_names.append(p.name)
                except OSError:
                    continue
        purged = self._purge_trash_names(trash_names)
        deleted = purged["deleted"]
        failed_names = purged["failed_names"]
        if (self._internal_subdir_ok(self.trash_meta_dir)
                and self.trash_meta_dir.is_dir()):
            try:
                meta_entries = list(self.trash_meta_dir.iterdir())
            except OSError:
                meta_entries = []
            for m in meta_entries:
                try:
                    if m.is_symlink() or not m.is_file():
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
