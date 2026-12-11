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

from ..core import db
from ..core.normalize import match_key

SYNC_FORMAT = "darspack-sync-manifest"
SYNC_VERSION = 1

_SCALAR_FIELDS = ("subject", "chapter", "lesson", "kind", "school_year",
                  "note")


def catalog_manifest(conn: sqlite3.Connection) -> dict:
    """Our catalog as {sha256: display info} — the sync unit of exchange."""
    manifest: dict = {}
    for row in conn.execute(
            """SELECT sha256, original_name, size_bytes FROM files
               GROUP BY sha256"""):
        manifest[row["sha256"]] = {
            "name": row["original_name"], "size": row["size_bytes"]}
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
    (0..40) so a sync payload can never write a value the importer
    would refuse; bools are ints in Python, never a chapter."""
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if 0 <= number <= 40 else None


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
    subject = meta.get("subject")
    subject = subject.strip() if isinstance(subject, str) else ""
    year = meta.get("school_year")
    year = year.strip() if isinstance(year, str) else ""
    note = meta.get("note")
    note = note if isinstance(note, str) else ""
    tags: list[str] = []
    seen: set[str] = set()
    raw_tags = meta.get("tags")
    if isinstance(raw_tags, (list, tuple)):
        for tag in raw_tags:
            if isinstance(tag, str) and tag.strip():
                key = match_key(tag)
                if key and key not in seen:
                    seen.add(key)
                    tags.append(tag.strip())
    return {
        "subject": subject or None,
        "chapter": _clean_int(meta.get("chapter")),
        "lesson": _clean_int(meta.get("lesson")),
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


def _rows_for_sha(conn: sqlite3.Connection, sha: str) -> list[dict]:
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
            "size": row["size_bytes"], "available": bool(row["available"]),
            "subject": row["subject_name"], "chapter": row["chapter"],
            "lesson": row["lesson"], "kind": row["kind"],
            "school_year": row["school_year"], "note": row["note"] or "",
            "tags": tags, "imported_at": row["imported_at"],
        })
    return rows


def _insert_tags(conn: sqlite3.Connection, file_id: int, tags) -> None:
    for tag in tags:
        tag_id = db.get_or_create(conn, "tags", tag)
        if tag_id is not None:
            conn.execute(
                "INSERT OR IGNORE INTO file_tags(file_id, tag_id) "
                "VALUES (?,?)", (file_id, tag_id))


def apply_fill(conn: sqlite3.Connection, sha: str, remote: dict) -> dict:
    """Apply plan_fill to EVERY row with this sha256, in one transaction.

    Sync is content-addressed, and duplicate rows are the same content
    wearing different names — completing one and not its twin would
    leave the catalog half-merged, so the fill lands on all of them.
    Returns {"rows": n, "applied": [fields], "conflicts": [fields]};
    rows == 0 means this device has no such content (nothing applied).
    The server re-derives the blanks from its own rows: the client's
    plan is never trusted, only its values.
    """
    clean = clean_sync_meta(remote)
    rows = _rows_for_sha(conn, sha)
    if not rows:
        return {"rows": 0, "applied": [], "conflicts": []}
    applied: set[str] = set()
    conflicts: set[str] = set()
    with conn:
        for entry in rows:
            plan = plan_fill(entry, clean)
            conflicts.update(plan["conflicts"])
            file_id = entry["id"]
            for field, value in plan["fill"].items():
                applied.add(field)
                if field == "subject":
                    subject_id = db.get_or_create(conn, "subjects", value)
                    conn.execute(
                        "UPDATE files SET subject_id=? WHERE id=?",
                        (subject_id, file_id))
                else:
                    conn.execute(
                        f"UPDATE files SET {field}=? WHERE id=?",
                        (value, file_id))
            if plan["new_tags"]:
                applied.add("tags")
                _insert_tags(conn, file_id, plan["new_tags"])
    return {"rows": len(rows), "applied": sorted(applied),
            "conflicts": sorted(conflicts)}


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
            subject_id = db.get_or_create(conn, "subjects",
                                          clean["subject"])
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


def sync_manifest(conn: sqlite3.Connection, trashed=None) -> dict:
    """The full sync manifest: one entry per distinct content (sha256),
    with the metadata a peer needs to merge or to catalog a download.

    Duplicates (same sha, several rows) collapse to the single copy a
    sync transfers: the representative row is an available one when
    any exists, then the most completely classified, then the lowest
    id — deterministic, unlike catalog_manifest's GROUP BY pick.
    Scalar metadata is best-of-rows (first non-blank in that order)
    and tags are the union, so a twin row's classification is not
    lost just because the representative row lacks it.

    `trashed` is the caller's list of {sha256, ...} dicts for content
    this device deleted (desktop .trash sidecars). It travels flagged
    so a peer suppresses re-downloading a file the owner trashed
    here — without propagating the deletion itself: the peer's own
    copy is untouched. A sha that is also active wins over trashed.
    """
    by_sha: dict[str, list[dict]] = {}
    for row in conn.execute(
            """SELECT f.*, s.name AS subject_name FROM files f
               LEFT JOIN subjects s ON s.id = f.subject_id"""):
        by_sha.setdefault(row["sha256"], []).append(row)
    tag_rows: dict[int, list[str]] = {}
    for tag in conn.execute(
            """SELECT ft.file_id, t.name FROM tags t
               JOIN file_tags ft ON ft.tag_id = t.id ORDER BY t.name"""):
        tag_rows.setdefault(tag["file_id"], []).append(tag["name"])

    def entry_of(row, tags):
        return {
            "id": row["id"], "name": row["original_name"],
            "size": row["size_bytes"], "available": bool(row["available"]),
            "subject": row["subject_name"], "chapter": row["chapter"],
            "lesson": row["lesson"], "kind": row["kind"],
            "school_year": row["school_year"], "note": row["note"] or "",
            "tags": list(tags), "imported_at": row["imported_at"],
        }

    files: list[dict] = []
    for sha, group in by_sha.items():
        entries = [entry_of(r, tag_rows.get(r["id"], [])) for r in group]
        entries.sort(key=lambda e: (not e["available"],
                                    -_filled_count(e), e["id"]))
        rep = entries[0]
        merged_tags: list[str] = []
        seen_keys: set[str] = set()
        for entry in entries:
            for tag in entry["tags"]:
                key = match_key(tag)
                if key not in seen_keys:
                    seen_keys.add(key)
                    merged_tags.append(tag)
        best = {"sha256": sha, "id": rep["id"], "name": rep["name"],
                "size": rep["size"], "available": rep["available"],
                "imported_at": rep["imported_at"], "tags": merged_tags}
        for field in _SCALAR_FIELDS:
            best[field] = next(
                (e[field] for e in entries if not _is_blank(field, e[field])),
                "" if field == "note" else None)
        files.append(best)
    files.sort(key=lambda e: (e["name"] or "").casefold())

    trashed_entries: list[dict] = []
    seen_shas: set[str] = set(by_sha)
    for item in trashed or []:
        if not isinstance(item, dict):
            continue
        sha = item.get("sha256")
        if not sha or sha in seen_shas:
            continue
        seen_shas.add(sha)
        trashed_entries.append({
            "sha256": sha,
            # callers pass either sync-shaped dicts or list_trash()
            # items (which call the same field original_name)
            "name": item.get("name") or item.get("original_name") or "",
            "size": item.get("size") or 0,
            "deleted_at": item.get("deleted_at") or ""})
    trashed_entries.sort(key=lambda e: (e["name"] or "").casefold())
    return {"format": SYNC_FORMAT, "version": SYNC_VERSION,
            "files": files, "trashed": trashed_entries}
