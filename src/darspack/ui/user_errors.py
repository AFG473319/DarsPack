"""User-facing error text and small file helpers (متن خطای کاربر).

Dialogs must never show a Python class name, an English exception
string, or a traceback: the user gets one short sentence in the UI
language, and the full detail stays in the crash/log path. This module
is the single mapping from exception types to those sentences, plus
the few pure helpers the dialogs share (executable-suffix detection,
atomic JSON writes, package size checks, ``.zip`` suffix handling).
"""
from __future__ import annotations

import os
import re
import shutil
import sqlite3
import tempfile
import zipfile
from pathlib import Path

from ..core.content_safety import DANGEROUS_SUFFIXES, has_dangerous_suffix
from ..i18n import tr

# Suffixes that run code when opened with the OS default handler: the
# one shared set from core.content_safety (network/package ingress and
# the open confirmation all judge by the same list).
EXECUTABLE_SUFFIXES = DANGEROUS_SUFFIXES

# Free-space reserve every package space check keeps spare on each
# volume it examines, on top of the bytes the work itself needs.
SPACE_RESERVE_BYTES = 64 * 1024 * 1024


def user_error_text(exc) -> str:
    """Map an exception (or a worker error string) to UI-language text.

    Only the exception TYPE is inspected; its message is never shown,
    so English library strings and class names cannot leak into a
    dialog. Unknown failures get the generic sentence.
    """
    if isinstance(exc, str):
        return tr("err_unexpected")
    if isinstance(exc, NotEnoughSpaceError):
        return tr("err_disk_full")
    if isinstance(exc, TooManyMembersError):
        return too_many_members_text(exc)
    if isinstance(exc, PermissionError):
        return tr("err_permission")
    if isinstance(exc, FileNotFoundError):
        return tr("err_file_not_found")
    if isinstance(exc, TimeoutError):
        return tr("err_timeout")
    if isinstance(exc, zipfile.BadZipFile):
        return tr("err_bad_package")
    if isinstance(exc, sqlite3.OperationalError):
        return tr("err_db_busy")
    if isinstance(exc, sqlite3.IntegrityError):
        return tr("err_invalid_value")
    if isinstance(exc, ValueError):
        return tr("err_invalid_value")
    if isinstance(exc, OSError):
        if exc.errno == 28:      # ENOSPC
            return tr("err_disk_full")
        return tr("err_permission")
    return tr("err_unexpected")


def needs_open_confirmation(*names) -> bool:
    """True when opening any of `names` would run code on this machine.

    Accepts one name (the historical call shape) or several — callers
    pass the display name and, when available, the stored name; either
    one ending in a dangerous suffix is enough to ask first.
    """
    return has_dangerous_suffix(
        *[str(name) for name in names if name is not None])


def atomic_write_text(path, text: str) -> None:
    """Write `text` to `path` via a sibling temp file + os.replace.

    A crash or a full disk mid-write leaves the previous file intact
    instead of a truncated one. Raises OSError on failure (the temp
    file is removed first).
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


_PACKAGE_PREFIX_RE = re.compile(r"^\d+\s*-\s*")


def strip_package_prefix(name: str) -> str:
    """Drop the ``NNN - `` numbering a package adds to stored names."""
    return _PACKAGE_PREFIX_RE.sub("", name, count=1)


def ensure_zip_suffix(path) -> str:
    """Return `path` with a .zip suffix, appending it when missing."""
    text = str(path)
    if Path(text).suffix.lower() == ".zip":
        return text
    return text + ".zip"


def package_uncompressed_size(zip_path) -> int:
    """Total uncompressed size of a ZIP's members (cheap header read)."""
    with zipfile.ZipFile(zip_path) as zf:
        return sum(info.file_size for info in zf.infolist())


class NotEnoughSpaceError(OSError):
    """The package needs more free disk space than is available."""

    def __init__(self, needed: int, free: int):
        super().__init__(needed, free)
        self.needed = needed
        self.free = free


def _volume_key(path):
    """Identity of the volume holding `path` (its nearest existing ancestor)."""
    candidate = Path(path)
    try:
        candidate = candidate.resolve()
    except OSError:
        pass
    if candidate.drive:
        return candidate.drive.upper()
    current = candidate
    while not current.exists() and current != current.parent:
        current = current.parent
    try:
        return f"dev{os.stat(current).st_dev}"
    except OSError:
        return str(candidate.anchor)


def _free_bytes(path) -> int:
    candidate = Path(path)
    while not candidate.exists() and candidate != candidate.parent:
        candidate = candidate.parent
    return shutil.disk_usage(candidate).free


def check_space_for_sizes(declared: int, dest_dir, library_dir=None,
                          reserve: int | None = None) -> int:
    """Refuse unless both volumes can hold the whole operation.

    `declared` is the package's total uncompressed size. The extraction
    volume must hold twice that plus the reserve (the extracted copies
    and the copies the import then makes of them); the library volume
    must hold the declared size plus the reserve. When both dirs are on
    the same volume the reserve is counted once and the extraction
    requirement (which already includes the imported copies) decides.
    Returns `declared`; raises NotEnoughSpaceError otherwise.
    """
    if reserve is None:
        reserve = SPACE_RESERVE_BYTES
    declared = max(0, int(declared))
    extraction_needed = 2 * declared + reserve
    free_extract = _free_bytes(dest_dir)
    if library_dir is not None \
            and _volume_key(dest_dir) != _volume_key(library_dir):
        library_needed = declared + reserve
        free_library = _free_bytes(library_dir)
        if free_library < library_needed:
            raise NotEnoughSpaceError(library_needed, free_library)
        if free_extract < extraction_needed:
            raise NotEnoughSpaceError(extraction_needed, free_extract)
        return declared
    if free_extract < extraction_needed:
        raise NotEnoughSpaceError(extraction_needed, free_extract)
    return declared


class TooManyMembersError(ValueError):
    """The package carries more members than the core cap allows."""

    def __init__(self, count: int, cap: int):
        super().__init__(count, cap)
        self.count = count
        self.cap = cap


def too_many_members_text(exc: TooManyMembersError) -> str:
    """Localized refusal text for a member-count overflow."""
    from ..i18n import num
    return tr("pkg_too_many_members").format(
        count=num(exc.count), cap=num(exc.cap))


def check_package_space(zip_path, dest_dir, library_dir=None,
                        reserve: int | None = None) -> int:
    """Refuse a package that does not fit, before anything is extracted.

    Returns the total uncompressed size when it fits. Raises
    TooManyMembersError past the core member cap and
    NotEnoughSpaceError when either volume is short (see
    check_space_for_sizes). `dest_dir`/`library_dir` only need an
    existing ancestor on their volume — the nearest one is measured.
    """
    from ..core import manifest as manifest_core

    with zipfile.ZipFile(zip_path) as zf:
        infos = zf.infolist()
    cap = manifest_core.MAX_PACKAGE_MEMBERS
    if len(infos) > cap:
        raise TooManyMembersError(len(infos), cap)
    declared = sum(info.file_size for info in infos)
    return check_space_for_sizes(
        declared, dest_dir, library_dir=library_dir, reserve=reserve)


def not_enough_space_text(exc: NotEnoughSpaceError, format_size=None) -> str:
    """Localized refusal text; `format_size` renders byte counts."""
    from ..i18n import num
    fmt = format_size or (lambda n: num(n))
    return tr("pkg_not_enough_space").format(
        need=fmt(exc.needed), free=fmt(exc.free))


def cap_size_to_screen(width: int, height: int, min_width: int,
                       min_height: int, avail_width: int,
                       avail_height: int) -> tuple[int, int, int, int]:
    """Cap a dialog size/minimum to the available screen size.

    Returns (width, height, min_width, min_height): a minimum larger
    than the screen makes a dialog unusable on small displays, so the
    minimum is lowered to the cap when they collide.
    """
    max_w = max(280, int(avail_width * 0.95))
    max_h = max(240, int(avail_height * 0.92))
    return (min(width, max_w), min(height, max_h),
            min(min_width, max_w), min(min_height, max_h))
