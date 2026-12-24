"""Portable learning packages (بسته‌ی درس‌پک).

A package is a plain ZIP with three parts:

    manifest.json   machine-readable list: every file's original name,
                    subject/chapter/kind, size and SHA-256
    files/…         the files themselves
    index.html      a Persian RTL list that opens in any browser —
                    the package explains itself without DarsPack

verify_package() re-hashes every member and reports exactly what is
missing or changed. It never repairs anything — the recipient decides
what to do.

Importing a package must not trust an earlier verify verdict: the ZIP
may have changed since it was checked. import_package() therefore
re-verifies the archive, stages its members, re-hashes the staged
copies against the manifest, and only then hands files to the importer.
Any mismatch aborts the whole import before anything reaches the
library, and the staged copies are discarded.
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import html
import json
import os
import re
import shutil
import sqlite3
import tempfile
import zipfile
import zlib
from dataclasses import dataclass, field
from pathlib import Path

from .content_safety import has_dangerous_suffix
from .library import safe_stored_path, stored_name_problem
from .normalize import (MAX_NAME_LEN, MAX_NOTE_LEN, MAX_SCHOOL_YEAR_LEN,
                        MAX_SUBJECT_LEN, MAX_TAGS_PER_FILE, MAX_TAG_LEN,
                        MAX_TEACHER_LEN, strip_controls)

FORMAT = "darspack-package"
VERSION = 1
SUPPORTED_VERSIONS = {1}

# Bounds for untrusted packages, shared by verify/import and by callers
# enforcing limits of their own: a package outside them is refused
# before any member is extracted or hashed in full.
MAX_PACKAGE_MEMBERS = 10_000
MAX_PACKAGE_TOTAL_BYTES = 2 * 1024 ** 3
MAX_PACKAGE_MEMBER_BYTES = 2 * 1024 ** 3
MAX_MANIFEST_ENTRIES = 10_000
MAX_VERIFY_PROBLEMS = 200

# Members that belong to a full-library backup, not to a plain درس‌پک —
# verify ignores them instead of reporting them as extras (additive: a
# backup therefore verifies as a package too).
KNOWN_EXTRA_MEMBERS = {"catalog.db", "RESTORE-راهنما.txt", "settings.json"}

# A catalog larger than this is not a school library catalog; refusing
# it keeps verify from streaming an unbounded member to temp storage.
MAX_CATALOG_BYTES = 64 * 1024 * 1024

_UNSAFE_CHARS = re.compile(r'[\\/:*?"<>|\r\n]+')

# Windows reserved device names, matched on the part before the first
# dot (CON, con.txt and CON .log are all the same device to Windows).
_RESERVED_NAMES = (
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)
# Characters Windows forbids in a file name. The colon entry also covers
# drive separators and NTFS alternate data streams (file.txt:stream).
_WINDOWS_ILLEGAL = set('<>:"|?*')
_DRIVE_PREFIX = re.compile(r"^[A-Za-z]:")


def safe_name(name: str) -> str:
    """Turn a filename into a safe ZIP member name (Persian kept).

    The result always passes member_path_problem(): unsafe characters
    become underscores, trailing dots/spaces are stripped, and a long
    name is truncated keeping its extension, so an exported arc can
    both verify and extract on Windows.
    """
    cleaned = _UNSAFE_CHARS.sub("_", str(name)).strip().rstrip(". ")
    if not cleaned:
        return "file"
    if len(cleaned) > 200:
        stem, dot, ext = cleaned.rpartition(".")
        if dot and stem and len(ext) <= 10 and "/" not in ext:
            cleaned = stem[:200 - len(ext) - 1].rstrip(". ") + dot + ext
        else:
            cleaned = cleaned[:200].rstrip(". ")
    return cleaned or "file"


def normalize_member_path(path) -> str:
    """Posix form of a ZIP member path: forward slashes everywhere.

    ZIP member names are defined with '/' separators, but a package
    built by hand on Windows may carry '\\' instead. Both the manifest
    side and the extracted-file side are normalized through here before
    they are compared, so a nested member's metadata cannot be lost to
    a separator mismatch.
    """
    if not isinstance(path, str):
        return ""
    return path.replace("\\", "/")


def member_path_problem(path) -> str | None:
    """Why `path` cannot be extracted/created on Windows, or None.

    Rejects absolute, drive and UNC paths, '..' traversal, backslash
    separators, control and Windows-illegal characters (including the
    ADS colon), reserved device names, and components ending in a dot
    or a space (which Windows silently strips, breaking the round
    trip to the manifest's own spelling).
    """
    if not isinstance(path, str) or not path:
        return "مسیر خالی است"
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in path):
        return "نویسه‌ی کنترلی دارد"
    if "\\" in path:
        return "جداکننده‌ی بک‌اسلش دارد"
    if path.startswith("/"):
        return "مسیر مطلق است"
    if _DRIVE_PREFIX.match(path):
        return "مسیر درایو دارد"
    if _WINDOWS_ILLEGAL & set(path):
        return "نویسه‌ی نامعتبر در نام فایل دارد"
    if len(path) > 1024:
        return "مسیر بیش از حد طولانی است"
    for part in path.split("/"):
        if part in ("", ".", ".."):
            return "بخش خالی یا نقطه‌ای در مسیر دارد"
        if len(part) > 255:
            return "بخشی از مسیر بیش از حد طولانی است"
        if part.endswith(".") or part.endswith(" "):
            return "بخش مسیر با نقطه یا فاصله تمام می‌شود"
        stem = part.split(".", 1)[0].rstrip(" .").upper()
        if stem in _RESERVED_NAMES:
            return "نام دستگاه رزرو ویندوز است"
    return None


def _now() -> str:
    return _dt.datetime.now().isoformat(timespec="seconds")


def _has_column(conn, table: str, column: str) -> bool:
    return column in {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def _fetch_entries(conn, file_ids) -> list[dict]:
    """Manifest entries for `file_ids`, in the order given (B13).

    Chunked IN queries stay well below SQLite's variable limit even when
    exporting thousands of files at once. Duplicate ids in the input are
    collapsed (order preserved) so the manifest can never carry the
    same file twice under two member names.
    """
    ids = list(dict.fromkeys(file_ids))
    if not ids:
        return []
    rows = {}
    tags: dict[int, list[str]] = {}
    # Older catalogs may lack the newer columns; export what exists
    # instead of failing the whole package over a missing optional one.
    has_note = _has_column(conn, "files", "note")
    has_imported = _has_column(conn, "files", "imported_at")
    has_teacher = _has_column(conn, "files", "teacher_id")
    has_teachers = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='teachers'"
    ).fetchone()
    note_expr = "f.note" if has_note else "''"
    imported_expr = "f.imported_at" if has_imported else "''"
    teacher_expr = "f.teacher_id" if has_teacher else "NULL"
    teacher_name_expr = (
        "t.name" if has_teachers and has_teacher else "NULL")
    teacher_join = (
        "LEFT JOIN teachers t ON t.id = f.teacher_id"
        if has_teachers and has_teacher else "")
    chunk_size = 500
    for start in range(0, len(ids), chunk_size):
        chunk = ids[start:start + chunk_size]
        marks = ",".join("?" * len(chunk))
        for row in conn.execute(
                f"""SELECT f.*, s.name AS subject_name,
                           {note_expr} AS note_value,
                           {imported_expr} AS imported_value,
                           {teacher_expr} AS teacher_value,
                           {teacher_name_expr} AS teacher_name_value
                    FROM files f LEFT JOIN subjects s ON s.id = f.subject_id
                    {teacher_join}
                    WHERE f.id IN ({marks})""", chunk):
            rows[row["id"]] = row
        for tag in conn.execute(
                f"""SELECT ft.file_id, t.name FROM tags t
                    JOIN file_tags ft ON ft.tag_id = t.id
                    WHERE ft.file_id IN ({marks})""", chunk):
            tags.setdefault(tag["file_id"], []).append(tag["name"])
    entries = []
    for file_id in ids:
        row = rows.get(file_id)
        if row is None:
            raise KeyError(f"file id {file_id} not found in catalog")
        entries.append({
            "name": row["original_name"],
            "sha256": row["sha256"],
            "size": row["size_bytes"],
            "subject": row["subject_name"],
            "chapter": row["chapter"],
            "lesson": row["lesson"],
            "school_year": row["school_year"],
            "kind": row["kind"],
            "tags": tags.get(file_id, []),
            # Additive reader-compatible fields (older readers ignore
            # unknown keys; the version stays 1).
            "note": row["note_value"] or "",
            "imported_at": row["imported_value"] or "",
            "teacher_id": row["teacher_value"],
            "teacher": row["teacher_name_value"],
            "stored_name": row["stored_name"],   # internal; removed from manifest
        })
    return entries


def _verify_written_zip(path, required) -> bool:
    """Reopen a just-written ZIP: CRC self-test plus required members.

    An export must not report success for an archive it never read
    back — a full disk or a dying USB stick can leave a file whose
    directory looks fine but whose members decompress to garbage.
    """
    try:
        with zipfile.ZipFile(path) as zf:
            if zf.testzip() is not None:
                return False
            return set(required) <= set(zf.namelist())
    except (zipfile.BadZipFile, OSError, zlib.error, EOFError, RuntimeError):
        return False


def export_package(conn, files_dir, file_ids, out_path, progress=None,
                   stored_names: bool = False, skip_missing: bool = False,
                   cancel=None, extra_manifest: dict | None = None) -> dict:
    """Write a درس‌پک ZIP for the given catalog ids. Returns package info.

    With skip_missing=True (the backup path), a catalogued file whose disk
    copy is gone is skipped instead of aborting the whole export: it is
    left out of the manifest and reported in the returned ``missing`` list
    (with ``missing_count``), so the ZIP that comes out is complete and
    verifiable. With skip_missing=False (the default, plain package
    export) a missing file still raises FileNotFoundError as before.

    The ZIP is staged into a temporary file next to ``out_path`` and moved
    into place atomically only on success, so an interrupted export never
    destroys an existing file or leaves a half-written archive behind.
    The staged file is reopened and CRC-checked before the move; a file
    that fails the check raises and the destination is left untouched.
    """
    # By default each member is filed under a friendly «NNN - name» label,
    # which keeps a shipped package browsable. A full-library backup passes
    # stored_names=True: it keeps the catalog's own internal names
    # (files/000001.pdf) instead. That matters because the backup ALSO carries
    # a catalog.db snapshot whose rows point at those stored names — with
    # friendly labels a restore leaves the copied files unreferenced, and the
    # next startup's orphan sweep deletes them (data loss). Fixed 2026-11-17.
    out_path = Path(out_path)
    files_root = Path(files_dir).resolve()
    resolved_out = out_path.resolve()
    # The whole library root is off limits as a destination: writing
    # over settings.json or feedback data there would destroy app
    # files just as surely as overwriting catalog.db would.
    if resolved_out.is_relative_to(files_root.parent):
        raise ValueError(
            "مقصد بسته داخل پوشه‌ی کتابخانه است و "
            "نمی‌تواند جای کاتالوگ یا فایل‌های آن باشد")
    entries = _fetch_entries(conn, file_ids)
    manifest = {"format": FORMAT, "version": VERSION, "created": _now(),
                "files": []}
    if extra_manifest:
        manifest.update(extra_manifest)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    missing: list[str] = []
    invalid: list[str] = []
    seen_stored: set[str] = set()
    kept = 0
    manifest_bytes = b""
    fd, tmp_name = tempfile.mkstemp(
        prefix=out_path.stem + ".", suffix=".tmp.zip",
        dir=str(out_path.parent))
    os.close(fd)
    tmp_path: Path | None = Path(tmp_name)
    try:
        with zipfile.ZipFile(tmp_path, "w", zipfile.ZIP_DEFLATED) as zf:
            for entry in entries:
                if cancel is not None and cancel():
                    raise InterruptedError("لغو شد — بسته ساخته نشد")
                stored = entry.pop("stored_name")
                # Stored names are catalog data, not authority: a
                # crafted row must never leak bytes from outside
                # files/. Such rows are treated exactly like missing
                # files — reported and skipped on the backup path,
                # a loud failure on a plain export — and their bytes
                # are never read either way.
                def _unusable():
                    if skip_missing:
                        missing.append(entry["name"])
                        invalid.append(entry["name"])
                        return True
                    raise FileNotFoundError(
                        f"stored file unusable or missing: "
                        f"{entry['name']!r} (stored_name={stored!r})")

                if not stored or stored_name_problem(stored) is not None \
                        or stored in seen_stored:
                    if _unusable():
                        continue
                seen_stored.add(stored)
                try:
                    src = safe_stored_path(files_dir, stored)
                except ValueError:
                    if _unusable():
                        continue
                    raise
                if not src.is_file():
                    if skip_missing:
                        missing.append(entry["name"])
                        continue
                    raise FileNotFoundError(
                        f"file missing on disk: {src} "
                        f"(catalogued as {entry['name']!r})")
                # Hash the bytes about to be written and compare with
                # the catalog: same-size corruption or a swapped file
                # must be reported here, never exported as success
                # that only fails verification at the recipient.
                digest = hashlib.sha256()
                size = 0
                try:
                    with open(src, "rb") as fh:
                        for chunk in iter(lambda: fh.read(1 << 20), b""):
                            digest.update(chunk)
                            size += len(chunk)
                except OSError:
                    if skip_missing:
                        missing.append(entry["name"])
                        continue
                    raise
                if digest.hexdigest() != str(entry.get("sha256") or "").lower() \
                        or size != entry.get("size"):
                    if skip_missing:
                        missing.append(entry["name"])
                        invalid.append(entry["name"])
                        continue
                    raise RuntimeError(
                        "محتوای یک فایل با کاتالوگ هم‌خوانی ندارد و "
                        f"بسته ساخته نشد: {entry['name']}")
                kept += 1
                if stored_names:
                    arc = f"files/{stored}"
                else:
                    arc = f"files/{kept:03d} - {safe_name(entry['name'])}"
                try:
                    zf.write(src, arc)
                except OSError:
                    # The file was deleted (a trash move) or locked
                    # between the is_file() check and this write — a
                    # mid-backup abort used to lose the whole ZIP. With
                    # skip_missing=True (the backup path) it is reported
                    # like any other missing file; a plain package export
                    # still fails loudly, as before.
                    if skip_missing:
                        missing.append(entry["name"])
                        continue
                    raise
                entry["path"] = arc
                manifest["files"].append(entry)
                if progress is not None:
                    progress(kept, len(entries))
            manifest_bytes = json.dumps(
                manifest, ensure_ascii=False, indent=2).encode("utf-8")
            zf.writestr("manifest.json", manifest_bytes)
            zf.writestr("index.html", make_index_html(manifest).encode("utf-8"))
        required = {"manifest.json", "index.html"} | {
            e["path"] for e in manifest["files"]}
        if not _verify_written_zip(tmp_path, required):
            raise RuntimeError(
                "بسته‌ی نوشته‌شده سالم نیست و تحویل داده نشد؛ "
                "دیسک یا رسانه‌ی مقصد را بررسی کنید")
        os.replace(tmp_path, out_path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
    return {
        "path": str(out_path),
        "count": len(manifest["files"]),
        "manifest_sha256": hashlib.sha256(manifest_bytes).hexdigest(),
        "missing": missing,
        "missing_count": len(missing),
        "invalid": invalid,
    }


def _index_text(value) -> str:
    """Text for the HTML index: a hostile manifest value can never crash
    html.escape, which requires a real string."""
    return "" if value is None else str(value)


def make_index_html(manifest: dict) -> str:
    """Small RTL HTML table so any browser can list the package contents."""
    rows = []
    for e in manifest["files"]:
        chapter = f"فصل {e['chapter']}" if e.get("chapter") else "—"
        rows.append(
            "<tr><td>{}</td><td>{}</td><td>{}</td><td>{}</td></tr>".format(
                html.escape(_index_text(e.get("name"))),
                html.escape(_index_text(e.get("subject")) or "—"),
                html.escape(_index_text(chapter)),
                html.escape(_index_text(e.get("kind")) or "—")))
    return f"""<!doctype html>
<html lang="fa" dir="rtl"><head><meta charset="utf-8">
<title>درس‌پک — فهرست بسته</title>
<style>
 body {{ font-family: Tahoma, sans-serif; direction: rtl; margin: 2rem; }}
 table {{ border-collapse: collapse; width: 100%; }}
 td, th {{ border: 1px solid #ccc; padding: 0.4rem 0.6rem; text-align: right; }}
</style></head><body>
<h1>درس‌پک</h1>
<p>{len(rows)} فایل — ساخته‌شده در {html.escape(_index_text(manifest.get('created')))}</p>
<table><tr><th>نام فایل</th><th>درس</th><th>فصل</th><th>نوع</th></tr>
{''.join(rows)}</table></body></html>"""


def _clean_text(value) -> str | None:
    """A manifest text field: real strings pass; other scalars become
    their text form; containers (dict/list) become None — a crafted
    manifest must never hand the UI a value it cannot render."""
    if value is None or isinstance(value, (dict, list, tuple, set)):
        return None
    if isinstance(value, bool):
        return None
    text = value if isinstance(value, str) else str(value)
    return text


def _clean_int(value) -> int | None:
    """An int-coerced manifest number: ints and digit strings only."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and re.fullmatch(r"-?\d+", value.strip()):
        try:
            return int(value.strip())
        except ValueError:
            return None
    return None


_KNOWN_KINDS = {"جزوه", "نمونه‌سوال", "کاربرگ", "تکلیف", "سایر"}


def _capped_text(value, cap: int, *, allow_newline: bool = False):
    """A text field within its core length cap, else None (blanked).

    Overlong values are rejected at this boundary — never stored and
    never allowed to fail later, deep inside the importer.
    """
    text = _clean_text(value)
    if text is None:
        return None
    text = strip_controls(text, allow_newline=allow_newline).strip()
    if not text or len(text) > cap:
        return None
    return text


def _valid_sha256(value) -> str | None:
    if not isinstance(value, str):
        return None
    sha = value.strip().lower()
    return sha if re.fullmatch(r"[0-9a-f]{64}", sha) else None


def _sanitize_entry(raw) -> dict | None:
    """One manifest entry with every field type-checked at the boundary.

    Returns None for entries that cannot be used safely (no usable
    path or hash). Text fields accept only scalars within the core
    length caps (overlong values blank instead of leaking through),
    numbers accept only ints/digit strings, chapter/lesson accept
    only None or 1..999, tags become a capped flat list of strings,
    so nothing downstream — the classify dialog included — ever
    sees a dict where a name was promised, and no value can fail
    deep inside the importer.
    """
    if not isinstance(raw, dict):
        return None
    arc_raw = raw.get("path")
    if not isinstance(arc_raw, str) or not arc_raw.strip():
        return None
    arc = normalize_member_path(arc_raw.strip())
    if member_path_problem(arc) is not None:
        return None
    sha = _valid_sha256(raw.get("sha256"))
    if sha is None:
        return None
    name = _capped_text(raw.get("name"), MAX_NAME_LEN)
    if not name:
        name = arc.rsplit("/", 1)[-1] or "file"
    size = _clean_int(raw.get("size"))
    tags_raw = raw.get("tags")
    tags: list[str] = []
    if isinstance(tags_raw, (list, tuple)):
        for tag in tags_raw:
            text = _capped_text(tag, MAX_TAG_LEN)
            if text and text not in tags:
                tags.append(text)
            if len(tags) >= MAX_TAGS_PER_FILE:
                break
    chapter = _clean_int(raw.get("chapter"))
    lesson = _clean_int(raw.get("lesson"))
    teacher_id = _clean_int(raw.get("teacher_id"))
    kind = _capped_text(raw.get("kind"), 32)
    return {
        "name": name,
        "path": arc,
        "sha256": sha,
        "size": size if size is not None and size >= 0 else 0,
        "subject": _capped_text(raw.get("subject"), MAX_SUBJECT_LEN),
        "chapter": chapter if chapter is not None and 1 <= chapter <= 999 else None,
        "lesson": lesson if lesson is not None and 1 <= lesson <= 999 else None,
        "school_year": _capped_text(raw.get("school_year"),
                                     MAX_SCHOOL_YEAR_LEN),
        "kind": kind if kind in _KNOWN_KINDS else None,
        "tags": tags,
        "note": _capped_text(raw.get("note"), MAX_NOTE_LEN,
                             allow_newline=True) or "",
        "imported_at": _capped_text(raw.get("imported_at"), 64) or "",
        "teacher": _capped_text(raw.get("teacher"), MAX_TEACHER_LEN),
        "teacher_id": teacher_id if teacher_id is not None and teacher_id > 0 else None,
    }


def _sanitize_entries(raw_files):
    """(usable entries, dropped raw entries) with duplicate paths and
    case-collisions removed — the one predicate verify and import
    both judge a manifest by."""
    entries: list[dict] = []
    dropped: list = []
    seen: set[str] = set()
    seen_lower: set[str] = set()
    for raw in raw_files:
        entry = _sanitize_entry(raw)
        if entry is None or entry["path"] in seen \
                or entry["path"].lower() in seen_lower:
            dropped.append(raw)
            continue
        seen.add(entry["path"])
        seen_lower.add(entry["path"].lower())
        entries.append(entry)
    return entries, dropped


def read_manifest(zip_path) -> list[dict]:
    """Parse a package's manifest.json back into its entry list (A5).

    Every entry is type-sanitized at this boundary (see
    _sanitize_entry): unusable entries are dropped, duplicate member
    paths keep only their first occurrence, and member paths are
    normalized to posix form. Pure function: it touches nothing
    outside the ZIP and does not hash members — callers that import
    must use import_package(), which re-verifies before committing.
    Raises KeyError on a ZIP without a usable manifest.
    """
    with zipfile.ZipFile(zip_path) as zf:
        info = zf.getinfo("manifest.json")
        if info.file_size > 10 * 1024 * 1024:
            raise KeyError("manifest.json is abnormally large")
        try:
            manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
        except (ValueError, RecursionError) as exc:
            # Includes hostile numbers (a 10000-digit int trips the
            # int-conversion limit as a plain ValueError) and deeply
            # nested JSON (RecursionError).
            raise KeyError("corrupt manifest.json") from exc
    if not isinstance(manifest, dict) or manifest.get("format") != FORMAT:
        raise KeyError("not a darspack package manifest")
    files = manifest.get("files")
    if not isinstance(files, list):
        raise KeyError("invalid darspack manifest file list")
    if len(files) > MAX_MANIFEST_ENTRIES:
        raise KeyError("manifest entry count is abnormally large")
    entries, _dropped = _sanitize_entries(files)
    return entries


@dataclass
class VerifyReport:
    ok: bool
    problems: list = field(default_factory=list)   # Persian messages


def _catalog_db_problems(zf, manifest=None) -> list[str]:
    """Sanity-check a backup's catalog.db member (M7).

    The member is streamed to a temp file and opened read-only: it
    must pass SQLite's integrity_check and carry a readable files
    table. Garbage bytes in place of a database are a problem, not a
    pass — a restore built on them would fail at the worst moment.

    The copy is bounded: an oversized declared member is refused
    before a byte is written, the temp volume must have room for the
    declared size, and the stream itself stops at the cap. When the
    manifest carries a catalog_sha256 (backups written by this
    version), the copied bytes must hash to it, so a catalog swapped
    in from a different backup cannot pass.
    """
    try:
        declared = zf.getinfo("catalog.db").file_size
    except KeyError:
        return ["catalog.db خراب است — پایگاه داده‌ی داخل بسته خوانا نیست"]
    if declared > MAX_CATALOG_BYTES:
        return ["catalog.db بیش از حد بزرگ است — بسته معتبر نیست"]
    try:
        free = shutil.disk_usage(tempfile.gettempdir()).free
    except OSError:
        free = None
    if free is not None and free < declared:
        return ["برای بررسی catalog.db فضای خالی کافی نیست"]
    try:
        with tempfile.TemporaryDirectory(prefix="darspack-catalog-") as td:
            target = Path(td) / "catalog.db"
            digest = hashlib.sha256()
            written = 0
            with zf.open("catalog.db") as src, open(target, "wb") as dst:
                for chunk in iter(lambda: src.read(1 << 20), b""):
                    written += len(chunk)
                    if written > MAX_CATALOG_BYTES:
                        return ["catalog.db بیش از حد بزرگ است — "
                                "بسته معتبر نیست"]
                    digest.update(chunk)
                    dst.write(chunk)
            expected_sha = ""
            if isinstance(manifest, dict):
                expected_sha = str(manifest.get("catalog_sha256")
                                   or "").strip().lower()
            if expected_sha and digest.hexdigest() != expected_sha:
                return ["catalog.db با فهرست بسته هم‌خوانی ندارد"]
            conn = sqlite3.connect(f"{target.as_uri()}?mode=ro", uri=True)
            try:
                rows = conn.execute("PRAGMA integrity_check").fetchall()
                if rows != [("ok",)]:
                    return ["catalog.db خراب است — پایگاه داده‌ی داخل بسته سالم نیست"]
                has_files = conn.execute(
                    "SELECT 1 FROM sqlite_master "
                    "WHERE type='table' AND name='files'").fetchone()
                if has_files is None:
                    return ["catalog.db خراب است — جدول فایل‌ها در پایگاه داده نیست"]
                conn.execute("SELECT COUNT(*) FROM files").fetchone()
            finally:
                conn.close()
    except (sqlite3.Error, OSError, zipfile.BadZipFile, zlib.error,
            EOFError, RuntimeError):
        return ["catalog.db خراب است — پایگاه داده‌ی داخل بسته خوانا نیست"]
    return []


def verify_package(zip_path, progress=None, cancel=None) -> VerifyReport:
    """Check a package against its manifest: missing / size / SHA-256.

    Also rejects members whose names cannot exist on Windows
    (reserved device names, trailing dot/space, illegal characters,
    absolute/drive/UNC paths, backslash separators), duplicate
    members (exact or case-insensitive) and duplicate manifest
    entries, and — for backups — an unreadable catalog.db.
    """
    problems: list[str] = []
    try:
        zf_cm = zipfile.ZipFile(zip_path)
    except (zipfile.BadZipFile, OSError):
        return VerifyReport(False, ["فایل بسته معتبر نیست یا باز نشد"])
    with zf_cm as zf:
        try:
            member_names = zf.namelist()
        except (zipfile.BadZipFile, OSError):
            # a truncated central directory can surface here instead of
            # at construction time
            return VerifyReport(False, ["فایل بسته معتبر نیست یا باز نشد"])
        names = set(member_names)
        try:
            info = zf.getinfo("manifest.json")
            if info.file_size > 10 * 1024 * 1024:
                # a hostile package whose manifest member claims to be
                # huge would otherwise be decompressed into RAM whole
                return VerifyReport(
                    False, ["manifest.json غیرعادی بزرگ است — بسته معتبر نیست"])
            manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
        except KeyError:
            return VerifyReport(False, ["manifest.json در بسته نیست — بسته معتبر نیست"])
        except (ValueError, UnicodeDecodeError, RecursionError,
                zipfile.BadZipFile, zlib.error, EOFError, RuntimeError, OSError):
            return VerifyReport(False, ["manifest.json مخدوش است — بسته معتبر نیست"])

        if not isinstance(manifest, dict):
            return VerifyReport(False, ["ساختار manifest.json معتبر نیست"])
        if manifest.get("format") != FORMAT:
            return VerifyReport(False, ["این فایل یک بسته‌ی معتبر درس‌پک نیست"])
        if manifest.get("version") not in SUPPORTED_VERSIONS:
            problems.append("نسخه‌ی این بسته پشتیبانی نمی‌شود")
        files = manifest.get("files")
        if not isinstance(files, list):
            return VerifyReport(False, ["فهرست فایل‌ها در manifest.json معتبر نیست"])
        # Hard bounds before any member is extracted or hashed in
        # full: verify is what a user runs on an untrusted package to
        # decide whether it is safe, so it must itself be safe.
        if len(member_names) > MAX_PACKAGE_MEMBERS:
            return VerifyReport(
                False, ["تعداد فایل‌های بسته بیش از حد مجاز است"])
        if len(files) > MAX_MANIFEST_ENTRIES:
            return VerifyReport(
                False, ["تعداد رکوردهای بسته بیش از حد مجاز است"])
        try:
            infos = zf.infolist()
        except (zipfile.BadZipFile, OSError):
            return VerifyReport(False, ["فایل بسته معتبر نیست یا باز نشد"])
        if any(i.file_size > MAX_PACKAGE_MEMBER_BYTES for i in infos):
            return VerifyReport(
                False, ["یک فایل در بسته بیش از حد مجاز بزرگ است"])
        if sum(i.file_size for i in infos) > MAX_PACKAGE_TOTAL_BYTES:
            return VerifyReport(
                False, ["حجم کل بسته بیش از حد مجاز است"])

        # Member-name hygiene over the archive itself (M2): duplicates
        # are ambiguous on case-insensitive filesystems, and a name
        # Windows cannot represent can never round-trip.
        invalid_members: set[str] = set()
        seen_lower: dict[str, str] = {}
        seen_exact: set[str] = set()
        for member in member_names:
            probe = member[:-1] if member.endswith("/") else member
            reason = member_path_problem(probe)
            if reason is not None:
                problems.append(
                    f"نام فایل در ویندوز معتبر نیست: {member} ({reason})")
                invalid_members.add(member)
            elif member.startswith("files/") \
                    and has_dangerous_suffix(member):
                # Only payload members count: the package's own
                # index.html is a generated listing, not a payload.
                problems.append(
                    f"فایل اجرایی یا اسکریپتی در بسته است: {member}")
                invalid_members.add(member)
            if member in seen_exact:
                problems.append(f"عضو تکراری در بسته: {member}")
                invalid_members.add(member)
            seen_exact.add(member)
            lowered = member.lower()
            if lowered in seen_lower and seen_lower[lowered] != member:
                problems.append(f"عضو تکراری (بدون حساسیت به حروف) در بسته: {member}")
                invalid_members.add(member)
            else:
                seen_lower[lowered] = member

        listed = set(invalid_members)
        seen_entries: set[str] = set()
        seen_arc_lower: set[str] = set()
        cancelled = False
        for entry in files:
            if cancel is not None and cancel():
                cancelled = True
                break
            if not isinstance(entry, dict):
                problems.append("رکورد نامعتبر در فهرست بسته")
                continue
            arc = entry.get("path")
            name = str(entry.get("name") or arc or "؟")
            if progress is not None:
                progress(name, arc if isinstance(arc, str) else "")
            if not isinstance(arc, str) or not arc or arc not in names:
                problems.append(f"گم‌شده: {name} ({arc})")
                continue
            if arc in seen_entries or arc.lower() in seen_arc_lower:
                problems.append(f"رکورد تکراری در فهرست بسته: {name}")
                continue
            seen_entries.add(arc)
            seen_arc_lower.add(arc.lower())
            # One sanitised-entry predicate for verify and import:
            # what fails here can never import under a green report.
            clean = _sanitize_entry(entry)
            if clean is None:
                problems.append(f"رکورد نامعتبر در فهرست بسته: {name}")
                listed.add(arc)
                continue
            # The display name in the manifest sets the stored file's
            # extension on import, so a safe member path with a dangerous
            # display name (files/safe.pdf + name «evil.exe») must be
            # refused here as well as on the member path.
            if has_dangerous_suffix(clean["name"]):
                problems.append(
                    f"فایل اجرایی یا اسکریپتی در بسته است: {clean['name']}")
                listed.add(arc)
                continue
            reason = member_path_problem(arc)
            if reason is not None:
                problems.append(
                    f"نام فایل در ویندوز معتبر نیست: {arc} ({reason})")
                listed.add(arc)
                continue
            if not arc.startswith("files/"):
                problems.append(
                    f"مسیر فایل خارج از پوشه‌ی files/ است: {name}")
                listed.add(arc)
                continue
            listed.add(arc)
            if zf.getinfo(arc).file_size != clean["size"]:
                problems.append(f"اندازه‌ی فایل متفاوت است: {name}")
                continue
            digest = hashlib.sha256()
            try:
                with zf.open(arc) as f:
                    for chunk in iter(lambda: f.read(1 << 20), b""):
                        if cancel is not None and cancel():
                            cancelled = True
                            break
                        digest.update(chunk)
            except (zipfile.BadZipFile, zlib.error, EOFError, RuntimeError, OSError):
                problems.append(f"خراب یا ناخوانا: {name}")
                continue
            if cancelled:
                break
            if digest.hexdigest() != clean["sha256"]:
                problems.append(f"خراب یا تغییرکرده: {name}")
        if cancelled:
            problems.append("بررسی بسته لغو شد")

        if not cancelled and "catalog.db" in names:
            problems.extend(_catalog_db_problems(zf, manifest))

        if not cancelled:
            for extra in sorted(names - listed
                                - {"manifest.json", "index.html"}
                                - KNOWN_EXTRA_MEMBERS):
                if extra.startswith("trash/") \
                        or extra.startswith("trash_meta/"):
                    continue
                problems.append(f"فایل اضافه در بسته: {extra}")
    if len(problems) > MAX_VERIFY_PROBLEMS:
        overflow = len(problems) - MAX_VERIFY_PROBLEMS
        problems = problems[:MAX_VERIFY_PROBLEMS] + [
            f"... و {overflow} مشکل دیگر هم هست"]
    return VerifyReport(ok=not problems, problems=problems)


def verify_extracted(entries, base_dir) -> VerifyReport:
    """Re-hash staged (extracted) files against sanitized manifest entries.

    `base_dir` is the extraction root; each entry's posix `path`
    (including its files/ prefix) is resolved under it component by
    component, so the lookup is identical on every OS. This is the
    check that closes the verify-then-import gap for files that were
    extracted by a caller: a staged copy that no longer matches the
    manifest is reported here, before any of it reaches the library.
    """
    problems: list[str] = []
    base = Path(base_dir)
    for entry in entries:
        if not isinstance(entry, dict):
            problems.append("رکورد نامعتبر در فهرست بسته")
            continue
        arc = normalize_member_path(entry.get("path") or "")
        name = str(entry.get("name") or arc or "؟")
        reason = member_path_problem(arc)
        if reason is not None:
            problems.append(f"نام فایل در ویندوز معتبر نیست: {arc}")
            continue
        if not arc.startswith("files/"):
            problems.append(f"مسیر فایل خارج از پوشه‌ی files/ است: {name}")
            continue
        if has_dangerous_suffix(arc) or has_dangerous_suffix(
                str(entry.get("name") or "")):
            problems.append(f"فایل اجرایی یا اسکریپتی در بسته است: {name}")
            continue
        staged = base.joinpath(*arc.split("/"))
        try:
            if not staged.is_file():
                problems.append(f"گم‌شده: {name} ({arc})")
                continue
            expected_size = entry.get("size")
            if expected_size is not None and staged.stat().st_size != expected_size:
                problems.append(f"اندازه‌ی فایل متفاوت است: {name}")
                continue
            digest = hashlib.sha256()
            with open(staged, "rb") as f:
                for chunk in iter(lambda: f.read(1 << 20), b""):
                    digest.update(chunk)
        except OSError:
            problems.append(f"خراب یا ناخوانا: {name}")
            continue
        if digest.hexdigest() != entry.get("sha256"):
            problems.append(f"خراب یا تغییرکرده: {name}")
    return VerifyReport(ok=not problems, problems=problems)


def _restore_package_fields(conn, entry: dict, file_id: int) -> None:
    """Write a freshly imported row's package-only fields (note, the
    sender's import date, teacher by name). The importer itself never
    stores these; the package import applies them after the insert."""
    from . import db as dbmod
    if _has_column(conn, "files", "note") and entry.get("note"):
        conn.execute("UPDATE files SET note=? WHERE id=?",
                     (entry["note"], file_id))
    if _has_column(conn, "files", "imported_at") and entry.get("imported_at"):
        conn.execute("UPDATE files SET imported_at=? WHERE id=?",
                     (entry["imported_at"], file_id))
    teacher = entry.get("teacher")
    if teacher and _has_column(conn, "files", "teacher_id"):
        teacher_id = dbmod.get_or_create(conn, "teachers", teacher)
        if teacher_id is not None:
            conn.execute("UPDATE files SET teacher_id=? WHERE id=?",
                         (teacher_id, file_id))
    conn.commit()


def _fill_blank_fields(conn, entry: dict, file_id: int) -> None:
    """Fill only a duplicate row's blank note and legacy teacher.

    Subject and tags stay pre-fill only, exactly as on a fresh import:
    categorizing belongs to the user, so re-importing a package must
    never silently classify a file the user left in «بدون درس»."""
    from . import db as dbmod
    row = conn.execute(
        "SELECT teacher_id FROM files WHERE id=?",
        (file_id,)).fetchone()
    if row is None:
        return
    if _has_column(conn, "files", "note") and entry.get("note"):
        current = conn.execute("SELECT note FROM files WHERE id=?",
                               (file_id,)).fetchone()
        if current is not None and not (current["note"] or "").strip():
            conn.execute("UPDATE files SET note=? WHERE id=?",
                         (entry["note"], file_id))
    teacher = entry.get("teacher")
    if teacher and row["teacher_id"] is None \
            and _has_column(conn, "files", "teacher_id"):
        teacher_id = dbmod.get_or_create(conn, "teachers", teacher)
        if teacher_id is not None:
            conn.execute("UPDATE files SET teacher_id=? WHERE id=?",
                         (teacher_id, file_id))
    conn.commit()


def _check_import_space(lib, total_bytes: int) -> None:
    """Refuse an import the disks cannot hold — before staging.

    Importing needs the declared total twice over on the staging
    volume (extract, then copy into the library) and once on the
    library volume, plus a reserve so a disk is never filled to
    exactly zero. When both live on the same volume the two needs
    add up on that volume.
    """
    reserve = 64 * 1024 * 1024 + total_bytes // 10
    try:
        temp_free = shutil.disk_usage(tempfile.gettempdir()).free
        library_free = shutil.disk_usage(Path(lib.root)).free
        same_volume = \
            os.path.splitdrive(tempfile.gettempdir())[0].lower() == \
            os.path.splitdrive(str(Path(lib.root).resolve()))[0].lower()
    except OSError:
        return
    if same_volume:
        if library_free < total_bytes * 2 + reserve:
            raise ValueError(
                "فضای خالی دیسک برای وارد کردن این بسته کافی نیست")
    elif temp_free < total_bytes + reserve \
            or library_free < total_bytes + reserve:
        raise ValueError(
            "فضای خالی دیسک برای وارد کردن این بسته کافی نیست")


def import_package(lib, zip_path, keep_duplicate: bool = False,
                   progress=None, detect: bool = False, cancel=None) -> list:
    """Import a verified درس‌پک into `lib` in one safe pass.

    Steps, in order: re-verify the archive against its manifest
    (Windows member names included); stage each manifest member into
    a temp folder keyed by its normalized posix path; re-hash every
    staged file and compare it with the manifest — a mismatch aborts
    the whole import (ValueError) with nothing imported and the
    staging folder discarded; then import each staged file through
    the normal importer with its manifest metadata (subject/tags as
    pre-fill only, never auto-stored; note/import date/teacher restored).
    A file whose content is already in the library is reported as a
    duplicate and only its blank fields are filled from the package.
    A healed file (bytes restored into a row that already existed)
    likewise only fills blanks — local metadata is never overwritten
    with the sender's. One bad entry is reported and skipped; it
    never aborts the rest of the batch without results.
    """
    from .importer import ImportResult, import_file
    report = verify_package(zip_path, cancel=cancel)
    if not report.ok:
        raise ValueError(
            "بسته معتبر نیست و وارد نشد: " + "؛ ".join(report.problems))
    entries = read_manifest(zip_path)
    # Entries the sanitiser dropped (unsafe path/hash) are reported
    # as error results instead of aborting — or silently vanishing.
    dropped_results = []
    try:
        with zipfile.ZipFile(zip_path) as zf:
            raw_manifest = json.loads(
                zf.read("manifest.json").decode("utf-8"))
        _kept, dropped = _sanitize_entries(raw_manifest.get("files") or [])
    except Exception:
        dropped = []
    for raw in dropped:
        label = "؟"
        if isinstance(raw, dict):
            label = str(raw.get("name") or raw.get("path") or "؟")
        dropped_results.append(ImportResult(
            status="error",
            message_fa=f"رکورد نامعتبر در بسته رد شد: {label}"))
    if not entries and not dropped_results:
        return []
    _check_import_space(lib, sum(e.get("size") or 0 for e in entries))
    results = []
    with tempfile.TemporaryDirectory(prefix="darspack-pkg-") as td:
        root = Path(td)
        with zipfile.ZipFile(zip_path) as zf:
            actual = {normalize_member_path(n): n for n in zf.namelist()}
            for position, entry in enumerate(entries, start=1):
                if cancel is not None and cancel():
                    raise InterruptedError("لغو شد — بسته وارد نشد")
                member = actual.get(entry["path"])
                if member is None:
                    raise ValueError(
                        f"بسته معتبر نیست و وارد نشد: گم‌شده: "
                        f"{entry['name']} ({entry['path']})")
                staged = root.joinpath(*entry["path"].split("/"))
                staged.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(member) as src, open(staged, "wb") as dst:
                    # Chunked staging: cancel and progress land inside
                    # one huge member too, not just between members.
                    while True:
                        if cancel is not None and cancel():
                            raise InterruptedError(
                                "لغو شد — بسته وارد نشد")
                        chunk = src.read(1 << 20)
                        if not chunk:
                            break
                        dst.write(chunk)
                        if progress is not None:
                            progress(position, len(entries),
                                     entry["name"])
        staged_report = verify_extracted(entries, root)
        if not staged_report.ok:
            raise ValueError(
                "بسته معتبر نیست و وارد نشد: "
                + "؛ ".join(staged_report.problems))
        for entry in entries:
            if cancel is not None and cancel():
                raise InterruptedError("لغو شد — بسته وارد نشد")
            staged = root.joinpath(*entry["path"].split("/"))
            if has_dangerous_suffix(entry["name"]) or \
                    has_dangerous_suffix(entry["path"]):
                results.append(ImportResult(
                    status="error",
                    message_fa=f"فایل اجرایی یا اسکریپتی رد شد: {entry['name']}",
                    path=staged))
                continue
            meta = {"kind": entry.get("kind"), "chapter": entry.get("chapter"),
                    "lesson": entry.get("lesson"),
                    "school_year": entry.get("school_year"),
                    "subject": entry.get("subject"), "tags": entry.get("tags")}
            try:
                result = import_file(lib, staged, meta=meta,
                                     keep_duplicate=keep_duplicate,
                                     progress=progress,
                                     display_name=entry["name"],
                                     detect=detect)
                if result.status == "imported" \
                        and result.file_id is not None \
                        and not getattr(result, "healed", False):
                    _restore_package_fields(lib.conn, entry,
                                            result.file_id)
                elif (result.status in ("imported", "duplicate")
                        and (getattr(result, "healed", False)
                             or result.existing_id is not None)):
                    target_id = result.file_id or result.existing_id
                    if target_id is not None:
                        _fill_blank_fields(lib.conn, entry, target_id)
            except Exception as exc:  # one bad entry must not abort the rest
                result = ImportResult(
                    status="error",
                    message_fa=f"{entry['name']}: {exc}",
                    path=staged)
            results.append(result)
    results.extend(dropped_results)
    return results
