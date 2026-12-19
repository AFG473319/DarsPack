"""LAN sync manifest + diff (سنکرون — هسته‌ی همگام‌سازی).

One job: answer "what is different between my catalog and another
DarsPack's catalog / package manifest?" as a plain dict. Used by the
web server (/api/manifest, /api/sync-manifest) and reusable later for
PC↔PC sync.

The diff is deliberately simple and explainable:
- their  = the other side's {sha256: name} map
- ours   = our {sha256: name} map
- missing_on_theirs : we have it, they don't (they can download)
- missing_on_ours   : they have it, we don't (we can request)
- same_content_different_name : R3 seen across devices

PC ↔ mobile sync (protocol v1) builds on the same idea. The transfer
unit is the SHA-256: one set of bytes per hash, however many catalog
rows share it. Metadata merges fill-blanks-only (see plan_fill), and
deletions never propagate (see sync_manifest's trashed list).
"""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path

from ..core import db
from ..core.library import safe_stored_path as _core_safe_stored_path
from ..core.normalize import (MAX_NOTE_LEN, MAX_SCHOOL_YEAR_LEN,
                              MAX_SUBJECT_LEN, MAX_TAGS_PER_FILE,
                              MAX_TAG_LEN, match_key)

SYNC_FORMAT = "darspack-sync-manifest"
SYNC_VERSION = 1

_SCALAR_FIELDS = ("subject", "chapter", "lesson", "kind", "school_year",
                  "note")

#: Protocol v1 has no tombstones or versions: deletions never propagate
#: and a cleared field cannot be told apart from a field that was never
#: set, so the merge stays fill-blanks-only. The manifest cap below is a
#: high safety bound for whole-catalog replies; the ``truncated`` flag
#: lets a peer notice it instead of silently treating a partial list as
#: the whole library.
MAX_MANIFEST_ENTRIES = 10_000

MAX_SUBJECT_CHARS = MAX_SUBJECT_LEN
MAX_SCHOOL_YEAR_CHARS = MAX_SCHOOL_YEAR_LEN
MAX_NOTE_CHARS = MAX_NOTE_LEN
MAX_TAG_CHARS = MAX_TAG_LEN
MAX_TAGS = MAX_TAGS_PER_FILE

# Bidirectional controls and zero-width formatting marks outside ZWNJ
# (U+200C is legitimate Persian orthography and is kept).
_BIDI_CONTROLS = frozenset(
    "\u200e\u200f\u202a\u202b\u202c\u202d\u202e"
    "\u2066\u2067\u2068\u2069\ufeff"
)


def clean_text(value, max_length: int, *, multiline: bool = False) -> str:
    """One wire string, made safe to store: str only, controls and bidi
    marks removed, stripped, and blank when longer than ``max_length``
    (an overlong value is unusable, never silently truncated into a
    different subject or tag)."""
    if not isinstance(value, str):
        return ""
    kept = []
    for ch in value:
        code = ord(ch)
        if ch in _BIDI_CONTROLS:
            continue
        if code < 32 or 127 <= code <= 159:
            if multiline and ch in ("\n", "\t"):
                kept.append(ch)
            continue
        kept.append(ch)
    text = "".join(kept).strip()
    return text if len(text) <= max_length else ""


def _is_plain_stored_name(name) -> bool:
    """True for a bare file name: no separators, no ``..``, no drive or
    absolute form, no NUL or control characters."""
    if not isinstance(name, str) or not name or name in (".", ".."):
        return False
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in name):
        return False
    if "/" in name or "\\" in name or ":" in name or "\x00" in name:
        return False
    return Path(name).name == name


def safe_stored_path(files_dir, stored_name) -> Path | None:
    """``files_dir / stored_name`` when the stored name is a plain name
    contained in ``files_dir``; None otherwise. Delegates to the shared
    core rule (direct-child resolved containment, symlink-safe):
    catalog rows are data, so a crafted row must never resolve to a
    path outside the library."""
    if files_dir is None:
        return None
    try:
        return _core_safe_stored_path(files_dir, stored_name)
    except (OSError, RuntimeError, ValueError):
        return None


def _stored_file_available(files_dir, stored_name, db_available,
                           size_bytes=None) -> bool:
    """Disk truth when a files directory is known: a plain stored file
    present there with the catalogued size is available even if the
    cached ``available`` flag still says 0, and a wrong-size or missing
    file is not. Without a directory the stored flag is all we have."""
    if files_dir is None:
        return bool(db_available)
    path = safe_stored_path(files_dir, stored_name)
    if path is None:
        return False
    try:
        stat = path.stat()
    except OSError:
        return False
    if size_bytes is not None:
        try:
            return stat.st_size == int(size_bytes)
        except (TypeError, ValueError):
            return False
    return path.is_file()


def catalog_manifest(conn: sqlite3.Connection,
                     max_entries: int | None = None) -> dict:
    """Our catalog as {sha256: display info} — the sync unit of exchange.

    Duplicate rows collapse deterministically: an available row wins,
    then the lowest id, so two calls over the same catalog agree. The
    distinct hashes are capped in SQL (``ORDER BY sha256 LIMIT``)
    before any row is materialised; when the cap bites, two additive
    keys carry the truth — ``truncated`` and ``total_files`` — while an
    uncapped reply keeps the exact legacy map shape.
    """
    cap = MAX_MANIFEST_ENTRIES if max_entries is None else max(0, int(max_entries))
    total = conn.execute(
        "SELECT COUNT(DISTINCT sha256) FROM files").fetchone()[0]
    manifest: dict = {}
    for row in conn.execute(
            """SELECT sha256, original_name, size_bytes, available, id
               FROM files
               WHERE sha256 IN (SELECT sha256 FROM files
                                GROUP BY sha256 ORDER BY sha256 LIMIT ?)
               ORDER BY sha256, id""", (cap,)):
        current = manifest.get(row["sha256"])
        if current is None:
            manifest[row["sha256"]] = {
                "name": row["original_name"], "size": row["size_bytes"],
                "_available": bool(row["available"])}
        elif row["available"] and not current["_available"]:
            manifest[row["sha256"]] = {
                "name": row["original_name"], "size": row["size_bytes"],
                "_available": True}
    for entry in manifest.values():
        entry.pop("_available", None)
    if total > cap:
        manifest["truncated"] = True
        manifest["total_files"] = total
    return manifest


def diff(ours: dict, theirs: dict) -> dict:
    """Compare two {sha256: {...}} manifests. Pure function, no I/O."""
    def name_of(mapping: dict, sha: str) -> str:
        value = mapping[sha]
        # the docstring's own vocabulary also allows the simpler
        # {sha256: name} shape — don't crash on it, just compare it
        return value.get("name", "") if isinstance(value, dict) else str(value)

    our_shas, their_shas = set(ours), set(theirs)
    return {
        "missing_on_theirs": sorted(our_shas - their_shas),
        "missing_on_ours": sorted(their_shas - our_shas),
        "same_content_different_name": sorted(
            sha for sha in our_shas & their_shas
            if name_of(ours, sha) != name_of(theirs, sha)),
    }


# --- sync protocol v1: manifest with metadata, fill-blanks merge -----------

def _clean_int(value) -> int | None:
    """A chapter/lesson number, or None. Mirrors the importer's bounds
    (0..999) so a sync payload can never write a value the importer
    would refuse. The wire type must be a JSON integer: bools (ints in
    Python), floats (even integral ones, which would truncate) and
    digit strings (including Persian digits) are all rejected, so a
    peer cannot smuggle a coerced value past the bounds check."""
    if type(value) is not int:
        return None
    return value if 0 <= value <= 999 else None


def _clean_sync_int(value) -> int | None:
    """A synced chapter/lesson: a JSON integer in 1..999, else None.
    0 is the editors' blank sentinel in stored data, never a synced
    value, so it cleans to a blank here."""
    if type(value) is not int:
        return None
    return value if 1 <= value <= 999 else None


def clean_sync_meta(meta) -> dict:
    """Canonical form of incoming sync metadata (untrusted wire data).

    Every field becomes its blank (None / "" / []) unless it is usable:
    subject and school_year are stripped strings, chapter/lesson pass
    _clean_int, kind is resolved to the canonical list, note is a
    string, and tags are stripped, de-duplicated by match key (first
    spelling wins). A hostile payload therefore degrades to "no
    metadata", never to a crash or a bogus catalog value.
    """
    meta = meta if isinstance(meta, dict) else {}
    subject = clean_text(meta.get("subject"), MAX_SUBJECT_CHARS)
    if subject and not match_key(subject):
        subject = ""      # diacritic-only: no match key, never stored
    year = clean_text(meta.get("school_year"), MAX_SCHOOL_YEAR_CHARS)
    note = clean_text(meta.get("note"), MAX_NOTE_CHARS, multiline=True)
    tags: list[str] = []
    seen: set[str] = set()
    raw_tags = meta.get("tags")
    if isinstance(raw_tags, (list, tuple)):
        for tag in raw_tags:
            cleaned = clean_text(tag, MAX_TAG_CHARS)
            if cleaned:
                key = match_key(cleaned)
                if key and key not in seen:
                    seen.add(key)
                    tags.append(cleaned)
            if len(tags) >= MAX_TAGS:
                break
    return {
        "subject": subject or None,
        "chapter": _clean_sync_int(meta.get("chapter")),
        "lesson": _clean_sync_int(meta.get("lesson")),
        "kind": db.resolve_kind(meta.get("kind")),
        "school_year": year or None,
        "note": note,
        "tags": tags,
    }


def _is_blank(field: str, value) -> bool:
    if field == "note":
        return not (isinstance(value, str) and value.strip())
    return value is None or value == ""


def _same_value(field: str, local_value, remote_value) -> bool:
    """True when two non-blank values say the same thing — subject and
    kind compare by match key / canonical form, so «رياضي» never
    conflicts with «ریاضی» and «نمونه سوال» never with «نمونه‌سوال»."""
    if field == "subject":
        return match_key(str(local_value)) == match_key(str(remote_value))
    if field == "kind":
        return db.resolve_kind(local_value) == db.resolve_kind(remote_value)
    if field in ("chapter", "lesson"):
        return _clean_int(local_value) == _clean_int(remote_value)
    return str(local_value).strip() == str(remote_value).strip()


def plan_fill(local: dict, remote: dict) -> dict:
    """What incoming metadata may fill on `local` — and what conflicts.

    local/remote are manifest-shaped dicts (subject as a name).
    Returns {"fill": {field: value}, "new_tags": [...],
    "conflicts": [field, ...]}:
    - a scalar field fills only when local is blank and remote is not;
    - two non-blank, different values are a conflict (local wins —
      sync never overwrites a value the owner already set);
    - tags are a set, so they merge by union: `new_tags` is every
      remote tag whose match key the local tag list lacks.
    The file name is deliberately not a mergeable field: on desktop
    `original_name` is the immutable import record, and on mobile the
    display name is a local edit — a rename must never travel.
    """
    local = local if isinstance(local, dict) else {}
    clean = clean_sync_meta(remote)
    fill: dict = {}
    conflicts: list[str] = []
    for field in _SCALAR_FIELDS:
        local_value = local.get(field)
        remote_value = clean[field]
        if _is_blank(field, local_value):
            if not _is_blank(field, remote_value):
                fill[field] = remote_value
        elif not _is_blank(field, remote_value) \
                and not _same_value(field, local_value, remote_value):
            conflicts.append(field)
    local_tag_keys = {
        match_key(t) for t in (local.get("tags") or [])
        if isinstance(t, str) and t.strip()}
    new_tags = [t for t in clean["tags"] if match_key(t) not in local_tag_keys]
    return {"fill": fill, "new_tags": new_tags, "conflicts": conflicts}


def _rows_for_sha(conn: sqlite3.Connection, sha: str,
                  files_dir=None) -> list[dict]:
    """Every catalog row carrying this content, as manifest-shaped dicts
    (subject resolved to its name, tags joined back to names)."""
    rows = []
    for row in conn.execute(
            """SELECT f.*, s.name AS subject_name FROM files f
               LEFT JOIN subjects s ON s.id = f.subject_id
               WHERE f.sha256=? ORDER BY f.id""", (sha,)):
        tags = [r[0] for r in conn.execute(
            """SELECT t.name FROM tags t JOIN file_tags ft
               ON ft.tag_id = t.id WHERE ft.file_id=? ORDER BY t.name""",
            (row["id"],))]
        rows.append({
            "id": row["id"], "name": row["original_name"],
            "size": row["size_bytes"],
            "available": _stored_file_available(
                files_dir, row["stored_name"], bool(row["available"]),
                row["size_bytes"]),
            "stored_name": row["stored_name"],
            "subject": row["subject_name"], "chapter": row["chapter"],
            "lesson": row["lesson"], "kind": row["kind"],
            "school_year": row["school_year"], "note": row["note"] or "",
            "tags": tags, "imported_at": row["imported_at"],
        })
    return rows


def _canonical_key(entry: dict):
    """Stable representative order: on-disk first, then the lowest id.

    Completeness deliberately does NOT participate: classifying a
    twin more fully must not flip which row represents the content
    between syncs (that flip re-advertised different twins'
    metadata over time and kept conflicts from converging).
    """
    return (not entry["available"], entry["id"])


def _insert_tags(conn: sqlite3.Connection, file_id: int, tags) -> None:
    for tag in tags:
        try:
            tag_id = db.get_or_create(conn, "tags", tag)
        except ValueError:
            continue          # unusable tag spelling: skip, never crash
        if tag_id is not None:
            conn.execute(
                "INSERT OR IGNORE INTO file_tags(file_id, tag_id) "
                "VALUES (?,?)", (file_id, tag_id))


@contextmanager
def _write_tx(conn: sqlite3.Connection):
    """One immediate write transaction; nested use joins the caller's."""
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


def _pick_target(rows, file_id):
    if file_id is not None:
        if type(file_id) is not int:
            return None
        return next((r for r in rows if r["id"] == file_id), None)
    return sorted(rows, key=_canonical_key)[0]


def apply_fill(conn: sqlite3.Connection, sha: str, remote: dict,
               file_id=None, files_dir=None) -> dict:
    """Apply plan_fill to ONE row with this sha256, in one transaction.

    Duplicate rows share content but not identity: two rows carrying
    the same bytes can be different logical files (different names,
    different classifications), so filling every twin would copy one
    file's metadata onto another. The fill therefore lands on a single
    target row — the caller's ``file_id`` when given (and only when
    that row carries this exact hash), otherwise the canonical row
    (available, most complete, lowest id — the same row the manifest
    represents the hash with). Returns {"rows": 1|0, "file_id": …,
    "applied": [...], "conflicts": [...]}; rows == 0 means this device
    has no such content (nothing applied). The server re-derives the
    blanks from its own row: the client's plan is never trusted, only
    its values.
    """
    clean = clean_sync_meta(remote)
    rows = _rows_for_sha(conn, sha, files_dir=files_dir)
    if not rows:
        return {"rows": 0, "applied": [], "conflicts": []}
    if _pick_target(rows, file_id) is None:
        return {"rows": 0, "applied": [], "conflicts": []}
    # First plan outside the transaction, then — under BEGIN IMMEDIATE —
    # re-read and re-plan, so a desktop edit that landed between the
    # read and the write is seen by the plan instead of overwritten.
    # Each UPDATE is also conditional on the field still being blank,
    # so even a change inside this transaction cannot be clobbered.
    plan_fill(_pick_target(rows, file_id), clean)
    applied: set[str] = set()
    conflicts: list[str] = []
    target_id = None
    with _write_tx(conn):
        fresh = _rows_for_sha(conn, sha, files_dir=files_dir)
        if not fresh:
            return {"rows": 0, "applied": [], "conflicts": []}
        target = _pick_target(fresh, file_id)
        if target is None:
            return {"rows": 0, "applied": [], "conflicts": []}
        target_id = target["id"]
        plan = plan_fill(target, clean)
        conflicts = list(plan["conflicts"])
        for field, value in plan["fill"].items():
            if field == "subject":
                try:
                    subject_id = db.get_or_create(conn, "subjects", value)
                except ValueError:
                    subject_id = None
                if subject_id is None:
                    continue       # unresolved: never write NULL, never claim it
                cur = conn.execute(
                    "UPDATE files SET subject_id=? WHERE id=?"
                    " AND subject_id IS NULL",
                    (subject_id, target["id"]))
            elif field == "note":
                cur = conn.execute(
                    "UPDATE files SET note=? WHERE id=?"
                    " AND (note IS NULL OR note='')",
                    (value, target["id"]))
            else:
                cur = conn.execute(
                    f"UPDATE files SET {field}=? WHERE id=?"
                    f" AND {field} IS NULL",
                    (value, target["id"]))
            if cur.rowcount:
                applied.add(field)
            elif field not in conflicts:
                conflicts.append(field)
        if plan["new_tags"]:
            _insert_tags(conn, target["id"], plan["new_tags"])
            applied.add("tags")
    return {"rows": 1, "file_id": target_id,
            "applied": sorted(applied),
            "conflicts": sorted(set(conflicts))}


def apply_full_meta(conn: sqlite3.Connection, file_id: int,
                    remote: dict) -> dict:
    """Store a sync sender's confirmed metadata on a just-imported row.

    This is the sync path's one deliberate difference from a normal
    import: the importer never stores a subject (classification-first),
    but a sync payload's subject/tags/note were already confirmed by
    the owner on their other device — they arrive as data, not as a
    guess. chapter/lesson/kind/school_year are the importer's job
    (it stored them from the same meta); here we add subject, note
    and tags. Returns {"applied": [fields]}.
    """
    clean = clean_sync_meta(remote)
    applied: list[str] = []
    with conn:
        if clean["subject"]:
            try:
                subject_id = db.get_or_create(conn, "subjects",
                                              clean["subject"])
            except ValueError:
                subject_id = None
            if subject_id is not None:
                conn.execute("UPDATE files SET subject_id=? WHERE id=?",
                             (subject_id, file_id))
                applied.append("subject")
        if clean["note"].strip():
            conn.execute("UPDATE files SET note=? WHERE id=?",
                         (clean["note"], file_id))
            applied.append("note")
        if clean["tags"]:
            _insert_tags(conn, file_id, clean["tags"])
            applied.append("tags")
    return {"applied": applied}


def _filled_count(entry: dict) -> int:
    count = sum(1 for f in _SCALAR_FIELDS if not _is_blank(f, entry.get(f)))
    return count + (1 if entry.get("tags") else 0)


def sync_manifest(conn: sqlite3.Connection, trashed=None, files_dir=None,
                  max_entries: int | None = None) -> dict:
    """The full sync manifest: one entry per distinct content (sha256),
    with the metadata a peer needs to merge or to catalog a download.

    Duplicates (same sha, several rows) collapse to ONE canonical row:
    an available one when any exists, then the lowest id — stable
    across calls while nothing changes. Every advertised
    field (scalars and tags alike) comes from that single row; fields
    are never borrowed across twins, which would fabricate a hybrid
    record that exists in no catalog. ``available`` reflects the disk
    when ``files_dir`` is given (a row whose stored file is gone, or
    whose stored name is not a plain contained name, is advertised
    unavailable instead of inviting a download that 404s).

    The file list is capped at ``max_entries`` (default
    MAX_MANIFEST_ENTRIES); ``truncated``/``total_files`` say so plainly
    so a peer never mistakes a partial list for the whole library.

    `trashed` is the caller's list of {sha256, ...} dicts for content
    this device deleted (desktop .trash sidecars). It travels flagged
    so a peer suppresses re-downloading a file the owner trashed
    here — without propagating the deletion itself: the peer's own
    copy is untouched. A sha that is also active wins over trashed.
    """
    if max_entries is None:
        max_entries = MAX_MANIFEST_ENTRIES
    cap = max(0, int(max_entries))
    total_files = conn.execute(
        "SELECT COUNT(DISTINCT sha256) FROM files").fetchone()[0]
    # SQL LIMIT on the distinct hashes BEFORE materialising entries:
    # ordering by sha256 makes the capped subset (and therefore the
    # canonical representative, tie-broken by id) identical on every
    # call while nothing changes, and the true total still comes from
    # the COUNT above.
    cap_sql = """(SELECT sha256 FROM files GROUP BY sha256
                  ORDER BY sha256 LIMIT ?)"""
    by_sha: dict[str, list[dict]] = {}
    for row in conn.execute(
            f"""SELECT f.*, s.name AS subject_name FROM files f
                LEFT JOIN subjects s ON s.id = f.subject_id
                WHERE f.sha256 IN {cap_sql}
                ORDER BY f.sha256, f.id""", (cap,)):
        by_sha.setdefault(row["sha256"], []).append(row)
    tag_rows: dict[int, list[str]] = {}
    for tag in conn.execute(
            f"""SELECT ft.file_id, t.name FROM tags t
                JOIN file_tags ft ON ft.tag_id = t.id
                JOIN files f ON f.id = ft.file_id
                WHERE f.sha256 IN {cap_sql} ORDER BY t.name""", (cap,)):
        tag_rows.setdefault(tag["file_id"], []).append(tag["name"])

    def entry_of(row, tags):
        return {
            "id": row["id"], "name": row["original_name"],
            "size": row["size_bytes"],
            "available": _stored_file_available(
                files_dir, row["stored_name"], bool(row["available"]),
                row["size_bytes"]),
            "subject": row["subject_name"], "chapter": row["chapter"],
            "lesson": row["lesson"], "kind": row["kind"],
            "school_year": row["school_year"], "note": row["note"] or "",
            "tags": list(tags), "imported_at": row["imported_at"],
        }

    files: list[dict] = []
    for sha, group in by_sha.items():
        entries = [entry_of(r, tag_rows.get(r["id"], [])) for r in group]
        entries.sort(key=_canonical_key)
        rep = entries[0]
        files.append({
            "sha256": sha, "id": rep["id"], "name": rep["name"],
            "size": rep["size"], "available": rep["available"],
            "subject": rep["subject"], "chapter": rep["chapter"],
            "lesson": rep["lesson"], "kind": rep["kind"],
            "school_year": rep["school_year"], "note": rep["note"],
            "imported_at": rep["imported_at"], "tags": list(rep["tags"]),
        })
    files.sort(key=lambda e: ((e["name"] or "").casefold(), e["sha256"]))

    trashed_entries: list[dict] = []
    seen_shas: set[str] = set(by_sha)
    for item in trashed or []:
        if not isinstance(item, dict):
            continue
        sha = item.get("sha256")
        if not isinstance(sha, str) or not sha or sha in seen_shas:
            continue
        if conn.execute("SELECT 1 FROM files WHERE sha256=? LIMIT 1",
                        (sha,)).fetchone() is not None:
            seen_shas.add(sha)      # an active hash always wins
            continue
        seen_shas.add(sha)
        raw_name = item.get("name") or item.get("original_name") or ""
        raw_size = item.get("size")
        raw_deleted = item.get("deleted_at")
        trashed_entries.append({
            "sha256": sha[:128],
            # Only bounded, picked fields travel — never a raw sidecar
            # dict a caller may have attached to the item.
            "name": (str(raw_name)[:500] if isinstance(raw_name, str)
                     else ""),
            "size": (raw_size if type(raw_size) is int and raw_size >= 0
                     else 0),
            "deleted_at": (str(raw_deleted)[:64]
                           if isinstance(raw_deleted, str) else "")})
    trashed_entries.sort(
        key=lambda e: ((e["name"] or "").casefold(), e["sha256"]))
    truncated = total_files > cap or len(trashed_entries) > cap
    return {"format": SYNC_FORMAT, "version": SYNC_VERSION,
            "files": files[:cap],
            "trashed": trashed_entries[:cap],
            "truncated": truncated, "total_files": total_files}
