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

from ..i18n import tr

# Suffixes that run code when opened with the OS default handler.
EXECUTABLE_SUFFIXES = frozenset({
    ".exe", ".msi", ".bat", ".cmd", ".ps1", ".com", ".scr", ".jar",
    ".hta", ".lnk",
})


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


def needs_open_confirmation(name) -> bool:
    """True when opening `name` would run code on this machine."""
    suffix = Path(str(name)).suffix.lower()
    return suffix in EXECUTABLE_SUFFIXES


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


def check_package_space(zip_path, dest_dir) -> int:
    """Refuse a package whose contents do not fit on the target disk.

    Returns the uncompressed total when it fits. Raises
    NotEnoughSpaceError before anything is extracted. `dest_dir` only
    needs to exist on the target volume (its parent is fine too) —
    shutil.disk_usage resolves the volume either way.
    """
    needed = package_uncompressed_size(zip_path)
    free = shutil.disk_usage(dest_dir).free
    if needed > free:
        raise NotEnoughSpaceError(needed, free)
    return needed


def not_enough_space_text(exc: NotEnoughSpaceError, format_size=None) -> str:
    """Localized refusal text; `format_size` renders byte counts."""
    from ..i18n import num
    fmt = format_size or (lambda n: num(n))
    return tr("pkg_not_enough_space").format(
        need=fmt(exc.needed), free=fmt(exc.free))


_PACKAGE_PREFIX_RE = re.compile(r"^\d+\s*-\s*")


def strip_package_prefix(name: str) -> str:
    """Drop the ``NNN - `` numbering a package adds to stored names."""
    return _PACKAGE_PREFIX_RE.sub("", name, count=1)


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
