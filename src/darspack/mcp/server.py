"""JSON-RPC 2.0 / Model Context Protocol (MCP) server implementation for DarsPack.

Zero third-party dependencies: runs over stdio using Python's standard library.
Compatible with OpenCode, Claude Desktop, Cursor, and any MCP client.

The process is deliberately headless: nothing here imports Qt or the UI
package, so an agent gets a small stdio process instead of a desktop window.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import zipfile
from pathlib import Path

from ..core import db
from ..core.backup import backup_library, backup_filename
from ..core.content_safety import dangerous_suffix_of
from ..core.dedup import duplicate_groups, version_conflicts
from ..core.importer import import_file
from ..core.library import Library, safe_stored_path
from ..core.manifest import (
    MAX_PACKAGE_MEMBERS,
    MAX_PACKAGE_TOTAL_BYTES, export_package,
    verify_package,
)
from ..core.normalize import MAX_TAGS_PER_FILE, match_key
from ..core.search import search
from ..core.stats import library_stats
from ..core.suggest import suggest, learn_hint, load_hints
from ..paths import default_library_path, user_documents_dir
from .extractor import extract_preview

DEFAULT_LIBRARY_PATH = default_library_path()

#: Protocol revisions this server understands, newest first.  During
#: ``initialize`` we echo the client's revision when we support it and
#: answer with :attr:`DarsPackMcpServer.PROTOCOL_VERSION` otherwise.
SUPPORTED_PROTOCOL_VERSIONS = (
    "2025-11-25",
    "2025-06-18",
    "2025-03-26",
    "2024-11-05",
)

#: Tools that only read.  Advertised as ``readOnlyHint`` so clients can
#: auto-approve them and so callers know they are safe to call freely.
READ_ONLY_TOOLS = frozenset({
    "darspack_list_subjects",
    "darspack_get_unclassified_files",
    "darspack_search_files",
    "darspack_preview_file",
    "darspack_list_trash",
    "darspack_check_duplicates",
    "darspack_verify_package",
    "darspack_get_stats",
})

#: Tools that can replace or add files/packages on disk.  Advertised as
#: ``destructiveHint`` so clients can ask before running them.
DESTRUCTIVE_TOOLS = frozenset({
    "darspack_import_file",
    "darspack_trash_file",
    "darspack_export_package",
    "darspack_backup_library",
})


#: Bounds for agent-supplied pagination/preview sizes.  A negative SQLite
#: ``LIMIT`` means "unlimited", so an unclamped value can dump the whole
#: catalog into one reply; a huge ``max_chars`` can spike RAM on an 8 GB
#: laptop while a big PDF is read into memory.
LIMIT_MIN, LIMIT_MAX = 1, 200
MAX_CHARS_MIN, MAX_CHARS_MAX = 100, 10_000

#: Work bounds for the expensive/write tools. An agent-supplied batch or
#: export list is untrusted input size; verify hashes every member of a
#: zip before answering, so its package size/member count are bounded
#: before the core verifier starts.
MAX_BATCH_ITEMS = 200
MAX_EXPORT_FILES = 200
MAX_EXPORT_BYTES = 512 * 1024 * 1024
MAX_BACKUP_FILES = MAX_PACKAGE_MEMBERS
MAX_BACKUP_BYTES = MAX_PACKAGE_TOTAL_BYTES
MAX_VERIFY_PACKAGE_BYTES = 1024 * 1024 * 1024
MAX_VERIFY_MEMBERS = MAX_PACKAGE_MEMBERS
MAX_VERIFY_TOTAL_UNCOMPRESSED = MAX_PACKAGE_TOTAL_BYTES
MAX_STDIO_LINE_BYTES = 1_000_000
MAX_BATCH_REQUESTS = 100
#: Aggregate cap on tools/call entries inside one JSON-RPC batch.  A batch
#: must not multiply the per-tool bounds: read-only calls are capped in
#: total here, and a write call is only allowed as the batch's single
#: tools/call entry (see handle_request).
MAX_BATCH_TOOL_CALLS = 20
MAX_BATCH_DEPTH = 3
# Boundary caps advertised to agents. The core enforces its own,
# stricter caps inside the write transaction, so a value that passes
# here can still be refused there — never the reverse.
MAX_SUBJECT_CHARS = 200
MAX_TAG_CHARS = 100
MAX_TAGS = MAX_TAGS_PER_FILE
MAX_NOTE_CHARS = 2_000
MAX_SCHOOL_YEAR_CHARS = 50
MAX_QUERY_CHARS = 500
MAX_PATH_CHARS = 4_096
MAX_LISTED_ITEMS = 1_000

_SQLITE_INT_MAX = (1 << 63) - 1
_BIDI_CONTROLS = frozenset(
    "\u200e\u200f\u202a\u202b\u202c\u202d\u202e"
    "\u2066\u2067\u2068\u2069\ufeff"
)


def _clamp_int(value, default: int, lo: int, hi: int) -> int:
    """Coerce an agent-supplied int into [lo, hi]; fall back to default."""
    if isinstance(value, bool) or isinstance(value, float):
        return default
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return max(lo, min(hi, number))


def _strict_int_id(value) -> int | None:
    """A file id exactly as JSON integers arrive: type int (never bool,
    float or digit-string), within SQLite's range, non-negative."""
    if type(value) is not int:
        return None
    return value if 0 <= value <= _SQLITE_INT_MAX else None


def _strip_controls(text: str, *, multiline: bool = False) -> str:
    kept = []
    for ch in text:
        code = ord(ch)
        if ch in _BIDI_CONTROLS:
            continue
        if code < 32 or 127 <= code <= 159:
            if multiline and ch in ("\n", "\t"):
                kept.append(ch)
            continue
        kept.append(ch)
    return "".join(kept)


def _batch_depth_exceeds(req) -> bool:
    """True when lists nest (a batch inside a batch…) deeper than
    MAX_BATCH_DEPTH. Iterative: the check itself must not recurse."""
    stack = [(req, 0)]
    while stack:
        node, depth = stack.pop()
        if isinstance(node, list):
            if depth > MAX_BATCH_DEPTH:
                return True
            stack.extend((item, depth + 1) for item in node)
    return False


def _bounded_text(value, max_chars: int, *,
                  multiline: bool = False) -> str | None:
    """Cleaned text, or None when the value is not a string or the
    cleaned text exceeds ``max_chars``."""
    if not isinstance(value, str):
        return None
    cleaned = _strip_controls(value, multiline=multiline).strip()
    return cleaned if len(cleaned) <= max_chars else None


def _is_valid_chapter_lesson(value) -> bool:
    """None means "keep the current value"; otherwise an int in 1..999,
    the same range every editor accepts."""
    if value is None:
        return True
    return (
        isinstance(value, int)
        and not isinstance(value, bool)
        and 1 <= value <= 999
    )


class LibraryNotInitialisedError(RuntimeError):
    """The library folder has no catalog yet.

    The desktop app creates and maintains the catalog on first open;
    this headless server must never create, seed or sweep one itself.
    """


#: US spelling alias for the same error.
LibraryNotInitializedError = LibraryNotInitialisedError


class DarsPackMcpServer:
    """Core handler for MCP protocol methods."""

    PROTOCOL_VERSION = "2025-06-18"

    #: Sent to the client during ``initialize``; most clients (OpenCode,
    #: Claude) inject this into the system prompt, which is the cheapest way
    #: to stop an agent from guessing how the catalog works.
    INSTRUCTIONS = (
        "DarsPack is the user's local, offline Persian library of school materials. "
        "Start with darspack_get_stats, then use darspack_get_unclassified_files as the "
        "work queue. Read darspack_preview_file before choosing a subject; never invent "
        "one, and call darspack_add_subject first if it is missing. Duplicates and "
        "conflicts are flagged, never merged or deleted; trash is reversible and "
        "permanent deletion stays in the GUI. Persian text is normalized "
        "automatically (ي/ی, ك/ک, ZWNJ, Persian and Latin digits). Reply in Persian."
    )

    def __init__(self, library_path: Path | str | None = None):
        self.library_path = Path(library_path) if library_path else self._resolve_library_path()
        self._lib: Library | None = None
        self.tools: dict[str, dict] = {}
        self._register_tools()

    def _resolve_library_path(self) -> Path:
        """Resolve library path from settings.json or fallback to default."""
        env_path = os.environ.get("DARSPACK_LIBRARY")
        if env_path:
            return Path(env_path)

        settings_file = DEFAULT_LIBRARY_PATH / "settings.json"
        if settings_file.exists():
            try:
                data = json.loads(settings_file.read_text(encoding="utf-8"))
                if "library" in data:
                    return Path(data["library"])
            except Exception:
                pass
        return DEFAULT_LIBRARY_PATH

    def _not_initialised(self) -> LibraryNotInitialisedError:
        return LibraryNotInitialisedError(
            "Library not initialised: open it in the desktop app first "
            f"(library folder: {self.library_path})")

    def _open_library(self) -> Library:
        """Open the existing catalog without any maintenance passes.

        Mirrors the LAN server: schema creation, seeding, orphan sweep
        and the health check belong to the desktop app's open.  A folder
        with no catalog (or a catalog file with no schema) is a clear
        error here and is left exactly as found — nothing is created.
        """
        if self._lib is not None:
            return self._lib
        root = Path(self.library_path)
        catalog = root / "catalog.db"
        if not catalog.is_file():
            raise self._not_initialised()
        lib = Library(root, maintain=False)
        try:
            lib.open()
            db.check_compatibility(lib.conn)
        except (db.ForeignCatalogError, db.CatalogNotInitialisedError) as exc:
            lib.close()
            raise self._not_initialised() from exc
        except ValueError as exc:
            lib.close()
            raise LibraryNotInitialisedError(
                f"catalog incompatible: {exc}; open the library in the "
                f"desktop app first (library folder: {self.library_path})"
            ) from exc
        except Exception as exc:
            lib.close()
            raise self._not_initialised() from exc
        self._lib = lib
        return self._lib

    @property
    def lib(self) -> Library:
        return self._open_library()

    def close(self) -> None:
        if self._lib is not None:
            self._lib.close()
            self._lib = None

    def _register_tools(self) -> None:
        self.tools = {
            "darspack_list_subjects": {
                "description": "Get all school subjects (درس‌ها) currently registered in DarsPack.",
                "inputSchema": {
                    "type": "object",
                    "properties": {},
                },
                "handler": self.tool_list_subjects,
            },
            "darspack_add_subject": {
                "description": "Add a new school subject to the catalog if it does not already exist.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "name": {
                            "type": "string",
                            "description": "Subject name in Persian (e.g. «هندسه», «فیزیک»)",
                        }
                    },
                    "required": ["name"],
                },
                "handler": self.tool_add_subject,
            },
            "darspack_get_unclassified_files": {
                "description": "List files in DarsPack that are still unclassified (missing subject) and need categorization.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "limit": {
                            "type": "integer",
                            "description": "Maximum number of files to return (default 50)",
                            "default": 50,
                        }
                    },
                },
                "handler": self.tool_get_unclassified_files,
            },
            "darspack_search_files": {
                "description": "Search files in DarsPack catalog using Persian-normalized queries and optional filters.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "description": "Search query text"},
                        "subject": {"type": "string", "description": "Filter by subject name"},
                        "kind": {
                            "type": "string",
                            "enum": ["جزوه", "نمونه‌سوال", "کاربرگ", "تکلیف", "سایر"],
                            "description": "Material kind",
                        },
                        "limit": {"type": "integer", "default": 20},
                    },
                },
                "handler": self.tool_search_files,
            },
            "darspack_preview_file": {
                "description": "Extract text snippet and metadata preview from a stored DarsPack file to determine its subject/chapter/kind.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "file_id": {"type": "integer", "description": "The file ID in DarsPack"},
                        "max_chars": {"type": "integer", "default": 1500},
                    },
                    "required": ["file_id"],
                },
                "handler": self.tool_preview_file,
            },
            "darspack_classify_file": {
                "description": "Classify or update metadata for a file in DarsPack (subject, chapter, lesson, kind, school_year, tags, note).",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "file_id": {"type": "integer", "description": "The file ID to classify"},
                        "subject": {"type": "string", "description": "Subject name in Persian (e.g. «ریاضی»)"},
                        "chapter": {"type": ["integer", "null"], "description": "Chapter number (فصل, 1..999)"},
                        "lesson": {"type": ["integer", "null"], "description": "Lesson number (درس, 1..999)"},
                        "kind": {
                            "type": "string",
                            "enum": ["جزوه", "نمونه‌سوال", "کاربرگ", "تکلیف", "سایر"],
                            "description": "Material type",
                        },
                        "school_year": {"type": ["string", "null"], "description": "Jalali school year, e.g. «1405-1406»"},
                        "tags": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "Tags list (e.g. ['نوبت اول', 'نهایی'])",
                        },
                        "note": {"type": ["string", "null"], "description": "Additional note"},
                    },
                    "required": ["file_id"],
                },
                "handler": self.tool_classify_file,
            },
            "darspack_batch_classify": {
                "description": "Classify multiple files at once.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "items": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "file_id": {"type": "integer"},
                                    "subject": {"type": "string"},
                                    "chapter": {"type": ["integer", "null"]},
                                    "lesson": {"type": ["integer", "null"]},
                                    "kind": {"type": "string"},
                                    "school_year": {"type": ["string", "null"]},
                                    "tags": {"type": "array", "items": {"type": "string"}},
                                },
                                "required": ["file_id"],
                            },
                        }
                    },
                    "required": ["items"],
                },
                "handler": self.tool_batch_classify,
            },
            "darspack_import_file": {
                "description": "Import an external file from disk into DarsPack's managed library.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "description": "Absolute path to source file"},
                        "keep_duplicate": {
                            "type": "boolean",
                            "default": False,
                            "description": "If true, imports even if hash is duplicate",
                        },
                    },
                    "required": ["path"],
                },
                "handler": self.tool_import_file,
            },
            "darspack_trash_file": {
                "description": "Move a file from active catalog to .trash (safe delete, preserves original and sidecar metadata).",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "file_id": {"type": "integer", "description": "The file ID in DarsPack"}
                    },
                    "required": ["file_id"],
                },
                "handler": self.tool_trash_file,
            },
            "darspack_list_trash": {
                "description": "List all files currently in the .trash folder with their preserved metadata.",
                "inputSchema": {
                    "type": "object",
                    "properties": {},
                },
                "handler": self.tool_list_trash,
            },
            "darspack_restore_trash_file": {
                "description": "Restore a deleted file from .trash back into the active catalog with its tags and metadata.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "trash_name": {"type": "string", "description": "The trash filename (from darspack_list_trash)"}
                    },
                    "required": ["trash_name"],
                },
                "handler": self.tool_restore_trash_file,
            },
            "darspack_check_duplicates": {
                "description": "Detect exact duplicate groups (R1) and version conflicts (R2: same name, different content).",
                "inputSchema": {
                    "type": "object",
                    "properties": {},
                },
                "handler": self.tool_check_duplicates,
            },
            "darspack_export_package": {
                "description": "Export selected files as a portable, standalone .zip درس‌پک package with manifest.json and offline index.html.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "file_ids": {
                            "type": "array",
                            "items": {"type": "integer"},
                            "description": "List of file IDs to include in the package",
                        },
                        "output_path": {
                            "type": "string",
                            "description": "Absolute output path for the .zip file",
                        },
                        "overwrite": {
                            "type": "boolean",
                            "default": False,
                            "description": "Replace an existing non-ZIP file at output_path",
                        },
                    },
                    "required": ["file_ids", "output_path"],
                },
                "handler": self.tool_export_package,
            },
            "darspack_verify_package": {
                "description": "Verify integrity and completeness of a .zip درس‌پک package against its manifest.json.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "package_path": {
                            "type": "string",
                            "description": "Absolute path to the .zip package",
                        }
                    },
                    "required": ["package_path"],
                },
                "handler": self.tool_verify_package,
            },
            "darspack_backup_library": {
                "description": "Create a full library backup ZIP containing the database snapshot (catalog.db) and all stored files.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "output_dir": {
                            "type": "string",
                            "description": "Directory to save the backup ZIP. If omitted, uses Desktop/user home.",
                        }
                    },
                },
                "handler": self.tool_backup_library,
            },
            "darspack_get_stats": {
                "description": "Get overall library statistics: file counts, total size, dedup bytes saved, breakdown by subject and kind.",
                "inputSchema": {
                    "type": "object",
                    "properties": {},
                },
                "handler": self.tool_get_stats,
            },
        }

    # --- Tool handlers ---

    def tool_list_subjects(self, args: dict) -> dict:
        rows = self.lib.conn.execute(
            "SELECT id, name FROM subjects ORDER BY name LIMIT ?",
            (MAX_LISTED_ITEMS + 1,)).fetchall()
        return {"subjects": [{"id": r["id"], "name": r["name"]}
                             for r in rows[:MAX_LISTED_ITEMS]],
                "truncated": len(rows) > MAX_LISTED_ITEMS}

    def tool_add_subject(self, args: dict) -> dict:
        raw = args.get("name")
        name = _bounded_text(raw, MAX_SUBJECT_CHARS) if \
            isinstance(raw, str) else None
        if raw is not None and not isinstance(raw, str):
            return {"error": "Subject name must be a string"}
        if not name:
            if isinstance(raw, str) and \
                    len(_strip_controls(raw).strip()) > MAX_SUBJECT_CHARS:
                return {"error": "Subject name is too long "
                                 f"(max {MAX_SUBJECT_CHARS} characters)"}
            return {"error": "Subject name cannot be empty"}
        if not match_key(name):
            return {"error": "Subject name cannot be empty"}
        try:
            with self.lib.conn:
                sid = db.get_or_create(self.lib.conn, "subjects", name)
        except ValueError:
            # The core's stricter sanitizer refused the name; surface
            # that as a tool error, never as an agent-facing exception.
            return {"error": "Subject name is too long or unusable"}
        if sid is None:
            return {"error": "Subject name cannot be empty"}
        return {"id": sid, "name": name, "status": "ok"}

    def tool_get_unclassified_files(self, args: dict) -> dict:
        limit = _clamp_int(args.get("limit", 50), 50, LIMIT_MIN, LIMIT_MAX)
        rows = search(self.lib.conn, unclassified_only=True, limit=limit)
        items = []
        # Same vocabulary and learned hints as the classify dialog, so the
        # LLM sees the suggestion a teacher would see.
        from ..core.suggest import active_subjects
        vocab = active_subjects([row["name"] for row in self.lib.conn.execute(
            "SELECT name FROM subjects ORDER BY name")])
        hints = load_hints(self.lib.conn)
        for r in rows:
            # Suggestion based on filename
            sug = suggest(Path(r["original_name"]).stem,
                          subjects=vocab, learned=hints)
            items.append({
                "id": r["id"],
                "original_name": r["original_name"],
                "size_bytes": r["size_bytes"],
                "imported_at": r["imported_at"],
                "suggested_kind": sug.get("kind"),
                "suggested_chapter": sug.get("chapter"),
                "suggested_lesson": sug.get("lesson"),
                "suggested_subject": sug.get("subject"),
            })
        return {"count": len(items), "files": items}

    def tool_search_files(self, args: dict) -> dict:
        query = args.get("query", "")
        if query is not None and not isinstance(query, str):
            return {"error": "query must be a string"}
        if isinstance(query, str):
            query = _bounded_text(query, MAX_QUERY_CHARS)
            if query is None:
                return {"error": "query is too long"}
        subject_name = args.get("subject")
        kind = args.get("kind")
        if kind is not None:
            if not isinstance(kind, str):
                return {"error": "kind must be a string"}
            kind = _bounded_text(kind, 100)
            if kind is None:
                return {"error": "kind is too long"}
            kind = kind or None
        limit = _clamp_int(args.get("limit", 20), 20, LIMIT_MIN, LIMIT_MAX)

        subject_id = None
        if subject_name:
            if not isinstance(subject_name, str):
                return {"error": "subject must be a string"}
            subject_name = _bounded_text(subject_name, MAX_SUBJECT_CHARS)
            if subject_name is None:
                return {"error": "subject is too long"}
            s_row = self.lib.conn.execute(
                "SELECT id FROM subjects WHERE normalized=?", (match_key(subject_name),)
            ).fetchone()
            if s_row:
                subject_id = s_row["id"]
            else:
                # A requested filter that matches nothing must not fall
                # through to an unfiltered search of the whole catalog.
                return {"results": [], "note": "subject not found"}

        rows = search(self.lib.conn, query=str(query or ""), subject_id=subject_id, kind=kind, limit=limit)
        items = []
        for r in rows:
            items.append({
                "id": r["id"],
                "original_name": r["original_name"],
                "subject_name": r["subject_name"],
                "chapter": r["chapter"],
                "lesson": r["lesson"],
                "kind": r["kind"],
                "school_year": r["school_year"],
                "note": r["note"],
            })
        return {"results": items}

    def tool_preview_file(self, args: dict) -> dict:
        fid = _strict_int_id(args.get("file_id"))
        if fid is None:
            return {"error": "file_id is required and must be an integer"}
        row = self.lib.conn.execute("SELECT * FROM files WHERE id=?", (fid,)).fetchone()
        if not row:
            return {"error": f"File with id {fid} not found"}

        # A crafted catalog row must not turn the preview into a read
        # of a file outside the library's files/ folder.
        try:
            stored_file = safe_stored_path(self.lib.files_dir,
                                           row["stored_name"])
        except (ValueError, TypeError, OSError):
            return {"error": "stored file is unavailable"}
        max_chars = _clamp_int(
            args.get("max_chars", 1500), 1500, MAX_CHARS_MIN, MAX_CHARS_MAX
        )
        preview_text = extract_preview(stored_file, max_chars=max_chars)

        return {
            "id": fid,
            "original_name": row["original_name"],
            "size_bytes": row["size_bytes"],
            "sha256": row["sha256"],
            "preview": preview_text,
        }

    def tool_classify_file(self, args: dict) -> dict:
        fid = _strict_int_id(args.get("file_id"))
        if fid is None:
            return {"error": "file_id is required and must be an integer"}
        # Subject is optional: absent or null leaves it unchanged.  A
        # present but empty subject is rejected outright; a present name
        # with no searchable text (diacritics only) is passed through and
        # reported below as not applied, changing nothing.
        subject_requested = "subject" in args and args.get("subject") is not None
        subject = None
        subject_applied = False
        if subject_requested:
            raw_subject = args.get("subject")
            if not isinstance(raw_subject, str):
                return {"error": "Subject name cannot be empty"}
            subject = _bounded_text(raw_subject, MAX_SUBJECT_CHARS)
            if subject is None:
                return {"error": "Subject name is too long "
                                 f"(max {MAX_SUBJECT_CHARS} characters)"}
            if not subject:
                return {"error": "Subject name cannot be empty"}
            subject_applied = bool(match_key(subject))
        chapter = args.get("chapter")
        lesson = args.get("lesson")
        if not _is_valid_chapter_lesson(chapter):
            return {"error": "Chapter must be an integer between 1 and 999"}
        if not _is_valid_chapter_lesson(lesson):
            return {"error": "Lesson must be an integer between 1 and 999"}
        kind = args.get("kind")
        resolved_kind = None
        if kind is not None and not isinstance(kind, str):
            return {"error": "kind must be a string"}
        if kind is not None and kind != "":
            resolved_kind = db.resolve_kind(kind)
            if resolved_kind is None:
                return {
                    "error": (
                        f"Invalid kind {kind!r}; expected one of: "
                        + ", ".join(db.ALLOWED_KINDS)
                    )
                }
        school_year = args.get("school_year")
        if school_year is not None:
            if not isinstance(school_year, str):
                return {"error": "school_year must be a string"}
            school_year = _bounded_text(school_year, MAX_SCHOOL_YEAR_CHARS)
            if school_year is None:
                return {"error": "school_year is too long"}
        # Tags absent or null leaves them; [] clears them; a list replaces.
        raw_tags = args.get("tags")
        tags = None
        if raw_tags is not None:
            if not isinstance(raw_tags, list):
                return {"error": "tags must be a list of strings"}
            if len(raw_tags) > MAX_TAGS:
                return {"error": f"tags exceeds the maximum of {MAX_TAGS}"}
            tags = []
            for raw_t in raw_tags:
                if not isinstance(raw_t, str):
                    return {"error": "tags must be a list of strings"}
                cleaned_tag = _bounded_text(raw_t, MAX_TAG_CHARS)
                if cleaned_tag is None:
                    return {"error": "tag is too long"}
                tags.append(cleaned_tag)
        note = args.get("note")
        if note is not None:
            if not isinstance(note, str):
                return {"error": "note must be a string"}
            note = _bounded_text(note, MAX_NOTE_CHARS, multiline=True)
            if note is None:
                return {"error": "note is too long"}

        # Only fields the caller actually specified are handed to the
        # core; unspecified (or null) fields keep their current values
        # because the core update touches nothing else.  The core reads
        # the row inside its own transaction, so a concurrent edit to an
        # unspecified field is never reverted from a stale snapshot here.
        fields: dict = {}
        applied: list[str] = []
        if subject_requested and subject_applied:
            applied.append("subject")
        if chapter is not None:
            fields["chapter"] = chapter
            applied.append("chapter")
        if lesson is not None:
            fields["lesson"] = lesson
            applied.append("lesson")
        if resolved_kind is not None:
            fields["kind"] = resolved_kind
            applied.append("kind")
        if school_year is not None:
            fields["school_year"] = school_year
            applied.append("school_year")
        if note is not None:
            fields["note"] = note
            applied.append("note")
        if tags is not None:
            applied.append("tags")

        try:
            updated = self.lib.update_file_metadata(
                fid, tags=tags,
                subject_name=subject if subject_requested else None,
                **fields)
        except KeyError:
            return {"error": f"File with id {fid} not found"}
        except ValueError as exc:
            return {"error": str(exc)}

        # The stored subject name (not the caller's spelling) is reported,
        # so a name that resolved to nothing plainly shows as not applied.
        row = self.lib.conn.execute(
            "SELECT s.name FROM files f LEFT JOIN subjects s "
            "ON s.id=f.subject_id WHERE f.id=?", (fid,)).fetchone()
        actual_subject = row[0] if row is not None else None

        if subject_requested and subject_applied and actual_subject:
            try:
                with self.lib.conn:
                    for token in match_key(
                            Path(updated["original_name"]).stem).split():
                        if len(token) >= 3:
                            learn_hint(self.lib.conn, token, actual_subject)
                    db.log(self.lib.conn, "mcp_classify",
                           f"file {fid} → {actual_subject}")
            except Exception:
                pass

        result = {
            "status": "success",
            "file_id": fid,
            "subject": actual_subject,
            "subject_applied": bool(subject_requested and subject_applied),
            "applied": applied,
            "chapter": updated["chapter"],
            "lesson": updated["lesson"],
            "kind": updated["kind"],
            "school_year": updated.get("school_year"),
            "note": updated.get("note"),
        }
        if subject_requested and not subject_applied:
            result["not_applied"] = ["subject"]
            result["warnings"] = [
                "subject was not applied: no searchable text after "
                "normalization"]
        return result

    def tool_batch_classify(self, args: dict) -> dict:
        items = args.get("items")
        if items is None:
            items = []
        if not isinstance(items, list):
            return {"error": "items must be a list"}
        if len(items) > MAX_BATCH_ITEMS:
            return {"error": f"items exceeds the maximum batch size "
                             f"of {MAX_BATCH_ITEMS}"}
        results = []
        for it in items:
            if not isinstance(it, dict):
                results.append({"file_id": None, "error": "Each batch item must be an object"})
                continue
            try:
                res = self.tool_classify_file(it)
            except Exception as e:
                # One bad item must not abort the whole batch.
                res = {"file_id": it.get("file_id"), "error": str(e)}
            results.append(res)
        return {"processed": len(results), "results": results}

    def tool_import_file(self, args: dict) -> dict:
        src_path = args.get("path")
        if not isinstance(src_path, str) or not src_path.strip() or \
                len(src_path) > MAX_PATH_CHARS:
            return {"error": "path is required and must be a string"}
        keep_dup = args.get("keep_duplicate", False)
        if not isinstance(keep_dup, bool):
            return {"error": "keep_duplicate must be a boolean"}
        # Network/agent ingress never stores code-running files: the
        # same suffix list the LAN upload and package import refuse.
        if dangerous_suffix_of(src_path):
            return {"error": "refusing to import a dangerous file "
                             "type that runs code when opened"}
        res = import_file(self.lib, src_path, keep_duplicate=keep_dup)
        return {
            "status": res.status,
            "message": res.message_fa,
            "file_id": res.file_id,
            "existing_id": res.existing_id,
        }

    def tool_trash_file(self, args: dict) -> dict:
        file_id = _strict_int_id(args.get("file_id"))
        if file_id is None:
            return {"error": "file_id is required and must be an integer"}
        res = self.lib.move_to_trash(file_id)
        return {
            "status": "success",
            "message": f"File {res['original_name']} moved to trash",
            "trash_name": res["trash_name"],
        }

    def tool_list_trash(self, args: dict) -> dict:
        # Typed, bounded fields only: the internal stored name and the
        # raw sidecar dict are library internals, never disclosed.
        fields = ("trash_name", "original_name", "size", "deleted_at",
                  "subject_name", "kind", "chapter", "lesson",
                  "school_year", "sha256", "note")
        items = self.lib.list_trash()
        projected = [
            {key: item.get(key) for key in fields
             if key in item} for item in items
        ]
        return {"count": len(items),
                "items": projected[:MAX_LISTED_ITEMS],
                "truncated": len(items) > MAX_LISTED_ITEMS}

    def tool_restore_trash_file(self, args: dict) -> dict:
        raw_name = args.get("trash_name")
        if not isinstance(raw_name, str) or not raw_name.strip():
            return {"error": "trash_name is required and must be a non-empty string"}
        trash_name = _bounded_text(raw_name, 255)
        if not trash_name or "/" in trash_name or "\\" in trash_name or \
                trash_name in (".", ".."):
            return {"error": "trash_name must be a plain file name"}
        res = self.lib.restore_trash_file(trash_name)
        return {
            "status": "success",
            "message": f"File {res['original_name']} restored to catalog",
            "file_id": res["id"],
        }

    def tool_check_duplicates(self, args: dict) -> dict:
        conn = self.lib.conn
        r1_groups = duplicate_groups(conn)
        r2_groups = version_conflicts(conn)

        def serialize_group(g):
            return {
                "label": g.label_fa,
                "detail": g.detail_fa,
                "files": [
                    {
                        "id": r["id"],
                        "original_name": r["original_name"],
                        "size_bytes": r["size_bytes"],
                        "sha256": r["sha256"],
                        "imported_at": r["imported_at"],
                    }
                    for r in g.rows
                ],
            }

        return {
            "exact_duplicates": [serialize_group(g) for g in
                                 r1_groups[:MAX_LISTED_ITEMS]],
            "version_conflicts": [serialize_group(g) for g in
                                  r2_groups[:MAX_LISTED_ITEMS]],
            "truncated": len(r1_groups) > MAX_LISTED_ITEMS
            or len(r2_groups) > MAX_LISTED_ITEMS,
        }

    def tool_export_package(self, args: dict) -> dict:
        raw_ids = args.get("file_ids")
        if not isinstance(raw_ids, list):
            return {"error": "file_ids must be a list of integers"}
        if len(raw_ids) > MAX_EXPORT_FILES:
            return {"error": f"file_ids exceeds the maximum of "
                             f"{MAX_EXPORT_FILES}"}
        file_ids = []
        for fid in raw_ids:
            strict = _strict_int_id(fid)
            if strict is None:
                return {"error": "file_ids must contain integers"}
            file_ids.append(strict)
        raw_out = args.get("output_path")
        if not isinstance(raw_out, str) or not raw_out.strip() or \
                len(raw_out) > MAX_PATH_CHARS:
            return {"error": "output_path is required"}
        out_path = Path(raw_out)
        if not file_ids:
            return {"error": "file_ids cannot be empty"}
        overwrite = args.get("overwrite", False)
        if not isinstance(overwrite, bool):
            return {"error": "overwrite must be a boolean"}
        # Never silently destroy a non-archive file that happens to
        # sit at the output path; replacing an existing package ZIP
        # is the normal re-export workflow and stays allowed.
        try:
            if out_path.is_file() and not overwrite \
                    and not zipfile.is_zipfile(out_path):
                return {"error": "output_path already exists and is "
                                 "not a ZIP package; pass "
                                 "overwrite=true to replace it"}
        except OSError:
            return {"error": "output_path cannot be checked"}
        # Bounds before any zip is written, measured on the bytes
        # actually on disk: a catalogued size that lies small must
        # not smuggle an unbounded export past the cap.
        marks = ",".join("?" * len(file_ids))
        total_bytes = 0
        for row in self.lib.conn.execute(
                f"SELECT stored_name, size_bytes FROM files "
                f"WHERE id IN ({marks})", file_ids):
            try:
                stored_file = safe_stored_path(self.lib.files_dir,
                                               row["stored_name"])
                actual_bytes = stored_file.stat().st_size
            except (ValueError, TypeError, OSError):
                return {"error": "a selected file is unavailable"}
            total_bytes += actual_bytes
        if total_bytes > MAX_EXPORT_BYTES:
            return {"error": f"export exceeds the maximum of "
                             f"{MAX_EXPORT_BYTES} bytes"}

        out_path.parent.mkdir(parents=True, exist_ok=True)
        info = export_package(self.lib.conn, self.lib.files_dir, file_ids, out_path)
        with self.lib.conn:
            db.log(self.lib.conn, "mcp_export", f"{info['count']} files -> {out_path.name}")
        return {
            "status": "success",
            "path": info["path"],
            "count": info["count"],
            "manifest_sha256": info["manifest_sha256"],
        }

    def tool_verify_package(self, args: dict) -> dict:
        raw_pkg = args.get("package_path")
        if not isinstance(raw_pkg, str) or not raw_pkg.strip() or \
                len(raw_pkg) > MAX_PATH_CHARS:
            return {"error": "package_path is required"}
        pkg_path = Path(raw_pkg)
        if not pkg_path.is_file():
            return {"error": f"Package file not found: {pkg_path}"}
        try:
            if pkg_path.stat().st_size > MAX_VERIFY_PACKAGE_BYTES:
                return {"error": "package exceeds the maximum size "
                                 f"of {MAX_VERIFY_PACKAGE_BYTES} bytes"}
        except OSError:
            return {"error": f"Package file not found: {pkg_path}"}
        # Cheap central-directory bounds before the core verifier
        # hashes every member: a crafted zip must not turn one
        # auto-approved read-only call into unbounded work.
        try:
            with zipfile.ZipFile(pkg_path) as zf:
                infos = zf.infolist()
        except (zipfile.BadZipFile, OSError, RuntimeError):
            infos = None          # the core verifier reports it
        if infos is not None:
            if len(infos) > MAX_VERIFY_MEMBERS:
                return {"error": "package has too many members "
                                 f"(max {MAX_VERIFY_MEMBERS})"}
            if sum(i.file_size for i in infos) > \
                    MAX_VERIFY_TOTAL_UNCOMPRESSED:
                return {"error": "package expands beyond the maximum "
                                 f"of {MAX_VERIFY_TOTAL_UNCOMPRESSED} bytes"}
        report = verify_package(pkg_path)
        return {
            "ok": report.ok,
            "problems": report.problems,
        }

    def tool_backup_library(self, args: dict) -> dict:
        raw_dir = args.get("output_dir")
        if raw_dir is not None and (not isinstance(raw_dir, str)
                                    or len(raw_dir) > MAX_PATH_CHARS):
            return {"error": "output_dir must be a string path"}
        out_dir = Path(raw_dir or user_documents_dir())
        # Bound the snapshot by the bytes actually on disk before
        # writing anything: a backup is a full unencrypted copy of the
        # library, so its size/count limits are enforced here just
        # like the export limits.
        total_bytes = 0
        file_count = 0
        for row in self.lib.conn.execute(
                "SELECT stored_name FROM files"):
            file_count += 1
            try:
                stored_file = safe_stored_path(self.lib.files_dir,
                                               row["stored_name"])
                total_bytes += stored_file.stat().st_size
            except (ValueError, TypeError, OSError):
                continue        # missing bytes are reported by the backup
        if file_count > MAX_BACKUP_FILES:
            return {"error": f"backup exceeds the maximum of "
                             f"{MAX_BACKUP_FILES} files"}
        if total_bytes > MAX_BACKUP_BYTES:
            return {"error": f"backup exceeds the maximum of "
                             f"{MAX_BACKUP_BYTES} bytes"}
        out_dir.mkdir(parents=True, exist_ok=True)
        out_file = out_dir / backup_filename(directory=out_dir)
        info = backup_library(self.lib, out_file)
        claimed_path = info.get("path") or str(out_file)
        with self.lib.conn:
            db.log(self.lib.conn, "mcp_backup",
                   f"snapshot saved to {Path(claimed_path).name}")
        return {
            "status": "success",
            "path": claimed_path,
            "file_count": info["count"],
            "missing_count": info.get("missing_count", 0),
            "missing": info.get("missing", []),
        }

    def tool_get_stats(self, args: dict) -> dict:
        # Same queries the desktop «آمار» dialog runs (B16) — one
        # definition of the numbers, two presentations.
        stats = library_stats(self.lib.conn)
        return {
            "file_count": stats["file_count"],
            "total_bytes": stats["total_bytes"],
            "dedup_bytes_saved": stats["dedup_bytes"],
            "unclassified_count": stats["unclassified"],
            "per_subject": [{"subject": name, "count": count}
                            for name, count in stats["per_subject"]],
            "per_kind": [{"kind": kind, "count": count}
                         for kind, count in stats["per_kind"]],
        }

    # --- Dispatch JSON-RPC methods ---

    def handle_request(self, req: dict | list,
                       _depth: int = 0) -> dict | list | None:
        """Handle one JSON-RPC message (or a batch array) and return a reply."""
        if isinstance(req, list):
            # Bounded batches: item count capped, and list nesting
            # measured iteratively at the top level so a recursively
            # nested array is one error reply instead of recursion.
            if len(req) > MAX_BATCH_REQUESTS or _depth > MAX_BATCH_DEPTH \
                    or (_depth == 0 and _batch_depth_exceeds(req)):
                return {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32600, "message": "Invalid Request"},
                }
            # Aggregate work budget across the batch: per-tool bounds
            # assume one call per approval, so a batch must not
            # multiply them. Read-only calls are capped in total, and
            # a write call may ride in a batch only as its single
            # entry — anything else is refused before anything runs.
            tool_calls = [
                item for item in req
                if isinstance(item, dict)
                and item.get("method") == "tools/call"
            ]
            def _called_tool(item):
                params = item.get("params")
                return params.get("name") if isinstance(params, dict) \
                    else None
            if len(tool_calls) > MAX_BATCH_TOOL_CALLS or (
                    len(req) > 1 and any(
                        _called_tool(item) not in READ_ONLY_TOOLS
                        for item in tool_calls)):
                return {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32600, "message": "Invalid Request"},
                }
            # JSON-RPC 2.0 batches are rare but legal; answer them in order.
            replies = [self.handle_request(item, _depth + 1) for item in req]
            non_null = [r for r in replies if r is not None]
            return non_null or None

        if not isinstance(req, dict):
            return {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32600, "message": "Invalid Request"},
            }

        msg_id = req.get("id")
        method = req.get("method")
        raw_params = req.get("params")
        if raw_params is None:
            params: dict = {}
        elif isinstance(raw_params, dict):
            params = raw_params
        else:
            if msg_id is None:
                return None
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "error": {"code": -32602, "message": "Invalid params"},
            }

        # Notifications (no id) never get a reply.
        if msg_id is None:
            return None

        if method == "initialize":
            requested = params.get("protocolVersion")
            version = (
                requested
                if requested in SUPPORTED_PROTOCOL_VERSIONS
                else self.PROTOCOL_VERSION
            )
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "protocolVersion": version,
                    "capabilities": {
                        "tools": {"listChanged": False},
                    },
                    "serverInfo": {
                        "name": "darspack-mcp",
                        "version": _server_version(),
                    },
                    "instructions": self.INSTRUCTIONS,
                },
            }

        elif method == "tools/list":
            tools_list = []
            for name, meta in self.tools.items():
                entry = {
                    "name": name,
                    "description": meta["description"],
                    "inputSchema": meta["inputSchema"],
                }
                if name in READ_ONLY_TOOLS:
                    entry["annotations"] = {"readOnlyHint": True}
                else:
                    entry["annotations"] = {
                        "readOnlyHint": False,
                        "destructiveHint": name in DESTRUCTIVE_TOOLS,
                    }
                tools_list.append(entry)
            return {"jsonrpc": "2.0", "id": msg_id, "result": {"tools": tools_list}}

        elif method == "tools/call":
            tool_name = params.get("name")
            raw_args = params.get("arguments")
            if raw_args is None:
                arguments: dict = {}
            elif isinstance(raw_args, dict):
                arguments = raw_args
            else:
                return {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "error": {"code": -32602, "message": "Invalid params"},
                }
            # A non-str name (a client bug sending {"name": ["x"]}) would
            # raise TypeError on the dict membership below — OUTSIDE every
            # per-tool guard — and kill the whole server process, i.e.
            # the agent connection. Validate the type first.
            if not isinstance(tool_name, str) or tool_name not in self.tools:
                return {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "error": {"code": -32601, "message": f"Unknown tool: {tool_name}"},
                }
            try:
                result_data = self.tools[tool_name]["handler"](arguments)
                return {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "result": {
                        "content": [
                            {"type": "text", "text": json.dumps(result_data, ensure_ascii=False, indent=2)}
                        ]
                    },
                }
            except Exception as e:
                return {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "result": {
                        "content": [
                            {"type": "text", "text": json.dumps({"error": str(e)}, ensure_ascii=False)}
                        ],
                        "isError": True,
                    },
                }

        elif method == "resources/list":
            # We declare no resources; an empty list is friendlier than an
            # error because some clients probe this unconditionally.
            return {"jsonrpc": "2.0", "id": msg_id, "result": {"resources": []}}

        elif method == "resources/templates/list":
            return {"jsonrpc": "2.0", "id": msg_id, "result": {"resourceTemplates": []}}

        elif method == "prompts/list":
            return {"jsonrpc": "2.0", "id": msg_id, "result": {"prompts": []}}

        elif method == "logging/setLevel":
            return {"jsonrpc": "2.0", "id": msg_id, "result": {}}

        elif method == "ping":
            return {"jsonrpc": "2.0", "id": msg_id, "result": {}}

        else:
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "error": {"code": -32601, "message": f"Method not found: {method}"},
            }


def _server_version() -> str:
    """Report the app version so logs match the installed build."""
    try:
        from .. import __version__

        return __version__
    except Exception:
        return "0.0.0"


class _StderrOnlyStream:
    """Stand-in for ``sys.stdout`` that sends text to stderr.

    Only ``sys.stdout.buffer`` carries JSON-RPC.  A stray ``print()``
    anywhere in the core code would otherwise land in that stream, and a
    single non-JSON line makes most clients drop the connection.  Routing
    text to stderr keeps the protocol stream clean and still lets the agent
    (and the user) see the message as a log line.
    """

    encoding = "utf-8"
    errors = "replace"

    def __init__(self, target) -> None:
        self._target = target

    def write(self, text: str) -> int:
        try:
            self._target.write(text)
        except Exception:
            pass
        return len(text)

    def flush(self) -> None:
        try:
            self._target.flush()
        except Exception:
            pass

    def isatty(self) -> bool:
        return False


def build_selftest_report(library_path: Path | str | None = None) -> tuple[dict, int]:
    """Answer "does this command work?" without opening the library.

    Agents are told to run this before writing any configuration, so it must
    be side-effect free: it reports the library it *would* open, but never
    creates or migrates anything.
    """
    from .launch import resolve_launch

    launch = resolve_launch(library_path)
    library = Path(launch.args[-1]) if launch.args else DEFAULT_LIBRARY_PATH

    server = DarsPackMcpServer(library)
    listed = server.handle_request(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
    )
    tool_names = [tool["name"] for tool in listed["result"]["tools"]]
    pinged = server.handle_request({"jsonrpc": "2.0", "id": 2, "method": "ping"})
    server.close()

    checks = [
        {"check": "json_rpc", "ok": pinged.get("result") == {}},
        {"check": "tools_registered", "ok": len(tool_names) > 0},
        {"check": "launch_mode", "ok": launch.available, "mode": launch.mode},
        {
            "check": "library_present",
            "ok": library.is_dir(),
            "path": str(library),
            "note": "not required for connecting; the app creates it on first run",
        },
    ]
    ok = all(item["ok"] for item in checks if item["check"] != "library_present")

    report = {
        "ok": ok,
        "server": "darspack-mcp",
        "version": _server_version(),
        "protocol_versions": list(SUPPORTED_PROTOCOL_VERSIONS),
        "launch_mode": launch.mode,
        "command": launch.command_line(),
        "library": str(library),
        "library_exists": library.is_dir(),
        "tool_count": len(tool_names),
        "tools": tool_names,
        "checks": checks,
        "note": launch.note,
    }
    return report, (0 if ok else 1)


def _write_json_line(payload: dict) -> None:
    """Write one UTF-8 JSON line to the real stdout (used by --selftest)."""
    data = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode(
        "utf-8", "replace"
    )
    buffer = getattr(sys.stdout, "buffer", None)
    if buffer is not None:
        buffer.write(data)
        buffer.flush()
    else:  # pragma: no cover - only when stdout was replaced by a test harness
        sys.stdout.write(data.decode("utf-8", "replace"))
        sys.stdout.flush()


def _read_limited_line(stream, limit: int) -> tuple[bytes, bool]:
    """One line from a binary stream, bounded: returns (line, False),
    (b"", True) when the line exceeds ``limit`` bytes (the rest of the
    line is discarded so the next read starts at a line boundary), or
    (b"", False) at EOF."""
    first = stream.readline(limit + 1)
    if not first:
        return b"", False
    if len(first) > limit:
        # No newline within the limit: drain to the newline (or EOF).
        while first and not first.endswith(b"\n"):
            first = stream.readline(65536)
        return b"", True
    return first, False


def run_stdio_server(library_path: Path | str | None = None) -> None:
    """Run MCP server over standard input/output (line-delimited JSON-RPC)."""
    # Either stream can be None (launched under pythonw or with closed
    # pipes) — the process would then die with a bare AttributeError that
    # the connecting agent can only see as "process exited", so bail out
    # with a stderr line before anything is opened.
    if sys.stdin is None or sys.stdout is None:
        print("darspack.mcp: stdin/stdout are not connected to pipes",
              file=sys.stderr)
        return 2
    server = DarsPackMcpServer(library_path)
    # Binary stdio for clean UTF-8 JSON streaming.  Grab the real streams
    # *before* guarding sys.stdout.
    stdin = sys.stdin.buffer
    stdout = sys.stdout.buffer
    sys.stdout = _StderrOnlyStream(sys.stderr)

    try:
        while True:
            line, oversized = _read_limited_line(stdin, MAX_STDIO_LINE_BYTES)
            if oversized:
                resp = {"jsonrpc": "2.0", "id": None, "error": {
                    "code": -32700, "message": "Parse error"}}
                out_data = (json.dumps(resp) + "\n").encode("utf-8")
                stdout.write(out_data)
                stdout.flush()
                continue
            if not line:
                break
            # A client writing with an utf-8-sig codec prefixes the first
            # line with a BOM, which json.loads rejects; the request
            # would then be dropped silently and the client would wait
            # forever for a reply that never comes.
            line_str = line.decode("utf-8", "replace").lstrip("\ufeff").strip()
            if not line_str:
                continue

            try:
                req = json.loads(line_str)
            except Exception:
                # A corrupted line must still be answered: JSON-RPC's
                # -32700 parse error tells the client something went
                # wrong instead of hanging it on a request it thinks it
                # already sent.
                resp = {"jsonrpc": "2.0", "id": None, "error": {
                    "code": -32700, "message": "Parse error"}}
                out_data = (json.dumps(resp) + "\n").encode("utf-8")
                stdout.write(out_data)
                stdout.flush()
                continue

            resp = server.handle_request(req)
            if resp is None:
                continue
            out_data = (json.dumps(resp, ensure_ascii=False) + "\n").encode("utf-8")
            stdout.write(out_data)
            stdout.flush()
    except (KeyboardInterrupt, BrokenPipeError, OSError):
        pass
    finally:
        server.close()


def main(argv: list[str] | None = None) -> int:
    """CLI entry point: run the server, or ``--selftest`` and exit."""
    parser = argparse.ArgumentParser(
        prog="darspack.mcp",
        description=(
            "DarsPack MCP server (JSON-RPC 2.0 over stdio). "
            "Headless: it never opens the DarsPack window."
        ),
    )
    parser.add_argument(
        "library",
        nargs="?",
        help=(
            "DarsPack library folder (defaults to settings.json or "
            f"{default_library_path()})"
        ),
    )
    parser.add_argument(
        "--library",
        dest="library_flag",
        metavar="PATH",
        help="DarsPack library folder (preferred over the positional form)",
    )
    parser.add_argument(
        "--selftest",
        action="store_true",
        help="print a JSON health report and exit 0 when the server is usable",
    )
    parser.add_argument(
        "--print-config",
        action="store_true",
        help="print a ready-to-paste MCP config block for this machine and exit",
    )
    parser.add_argument(
        "--format",
        choices=("mcp", "opencode"),
        default="mcp",
        help="config flavour for --print-config (default: mcp -> mcpServers block)",
    )
    parser.add_argument(
        "--version", action="version", version=f"darspack-mcp {_server_version()}"
    )
    args = parser.parse_args(argv)

    library = args.library_flag or args.library
    if args.print_config:
        from .launch import build_mcp_config, build_opencode_config

        config = (
            build_opencode_config(library)
            if args.format == "opencode"
            else build_mcp_config(library)
        )
        _write_json_line(config)
        return 0

    if args.selftest:
        report, code = build_selftest_report(library)
        _write_json_line(report)
        return code

    run_stdio_server(library)
    return 0

