"""Full-library backup (پشتیبان‌گیری کامل کتابخانه).

The permanence pitch needs an affordance: one ZIP a student can drop on
a flash drive at the end of the month. The backup is BOTH things at
once — a browsable درس‌پک (manifest + files + index.html via the normal
export path) AND the catalog itself (a `conn.backup()` snapshot, which
is the WAL-safe way to copy a live SQLite database, plus a short
restore guide). Restore in v1 is the documented manual steps; an
in-app restore button is a decision the user owns.

CRITICAL: the ZIP's files/ keeps the catalog's own stored names
(files/000001.pdf), NOT friendly display labels. The catalog.db
snapshot points at those names, so a restore must replace catalog.db
AND the whole files/ folder together. An earlier build filed members
as 'NNN - name'; a restore then left every copied file unreferenced,
and the next startup's orphan sweep deleted them - total data loss.
Fixed 2026-11-17 for NEW backups (stored_names=True); for backups made
BEFORE that day, Library.sweep_orphans()'s rescue pass re-homes the
friendly-labelled copies by SHA-256 on the next open, so the manual
restore below is safe for them too. See tests/test_backup.py.

The ZIP is NOT encrypted: anyone who can read the file can read the
catalog and every backed-up lesson. Keep the backup media somewhere
trusted (the flash drive the restore guide recommends), not in a
shared folder.
"""
from __future__ import annotations

import hashlib
import os
import sqlite3
import tempfile
import zipfile
from pathlib import Path

import jdatetime

from .manifest import _verify_written_zip, export_package

_RESTORE_GUIDE = """بازگردانی پشتیبان درس‌پک — راهنما
=================================

این فایل یک پشتیبانِ کامل کتابخانه است:
  - manifest.json + پوشه‌ی files/ + index.html : فایل‌ها و فهرست قابل مرور آن‌ها
  - catalog.db : پایگاه داده (فراداده، درس‌ها، برچسب‌ها، تاریخچه)
  - settings.json در ریشه‌ی پشتیبان، و پوشه‌های trash/ و trash_meta/ در ریشه‌ی پشتیبان: اگر وجود داشته باشند، تنظیمات و سطل زباله هم همین‌جا هستند و هنگام بازگردانی به ترتیب به ریشه‌ی کتابخانه، files/.trash/ و files/.trash_meta/ منتقل می‌شوند
  - RESTORE-راهنما.txt : همین راهنما

توجه: صف و پیش‌نویس بازخورد داخل این پشتیبان نیست؛ آن‌ها در پوشه‌ی داده‌ی کاربرِ هر دستگاه نگه داشته می‌شوند، نه در پوشه‌ی کتابخانه.

نکته‌ی مهم: نام فایل‌های داخل پوشه‌ی files/ این پشتیبان، همان نام‌های داخلی
کاتالوگ‌اند (مثل 000001.pdf)، نه نام‌های نمایشی. catalog.db داخل پشتیبان به
همین نام‌ها اشاره می‌کند. بنابراین باید catalog.db و کل پوشه‌ی files/ را با هم
جایگزین کنید. اگر فایل‌ها را با نام دیگری کپی کنید، کاتالوگ آنها را نمی‌شناسد.
هیچ‌چیز پاک نمی‌شود: در نخستین باز شدن برنامه، هر فایلی که محتوای آن (اثر
انگشت SHA-256) با ردیفی از کاتالوگ که فایلش گم شده هم‌خوانی دارد، سر جای خود
برمی‌گردد؛ فایل ناشناس غیر از tmp_* به files/.trash/ منتقل می‌شود و فقط
بقایای ناقص tmp_* پاک می‌شوند. بررسی سلامت نیز ردیف‌های
گم‌شده را علامت‌گذاری می‌کند.

بازگردانی (گام‌به‌گام) — به همین ترتیب، و نیمی از کار را رها نکنید:
  1. برنامه‌ی DarsPack را کاملاً ببندید.
  2. از پوشه‌ی کتابخانه‌ی فعلی یک کپی امن در جای دیگری بگیرید.
  3. محتوای پشتیبان را در یک پوشه‌ی مرحله‌ای جدا باز کنید و مطمئن شوید
     catalog.db و پوشه‌ی files/ کامل کنار هم هستند (مرحله‌بندی، نه جابه‌جایی
     مستقیم وسط کتابخانه‌ی فعلی).
  4. catalog.db و catalog.db-wal و catalog.db-shm را از کتابخانه پاک کنید
     (ماندن -wal / -shm قدیمی، تراکنش‌های کهنه را روی کاتالوگ بازگردانی‌شده
     اعمال می‌کند). سپس از پوشه‌ی مرحله‌ای به ترتیب جابه‌جا کنید:
     catalog.db، کل پوشه‌ی files/، و اگر در پشتیبان هستند settings.json
     (در ریشه‌ی کتابخانه) را جایگزین کنید. محتوای trash/ از ریشه‌ی پشتیبان
     را به files/.trash/ و محتوای trash_meta/ را به files/.trash_meta/
     کپی کنید؛ سطل زباله فقط در این دو مسیر خوانده می‌شود.
  5. اگر کتابخانه را روی رایانه یا حساب کاربری دیگری بازگردانی می‌کنید،
     کلید «library» در settings.json را به مسیر جدید کتابخانه تغییر دهید؛
     در غیر این صورت برنامه در مسیر قدیم یک کتابخانه‌ی خالی می‌سازد.
  6. برنامه را دوباره باز کنید؛ «بررسی سلامت» در شروع، هر problem را نشان می‌دهد
     و «بررسی عمیق سلامت» در منوی بسته‌ها، اثر انگشت SHA-256 تک‌تک فایل‌ها را هم
     بازبینی می‌کند.

هشدار: بسته‌ی پشتیبان رمزگذاری نشده است و روی همان دیسک نگه داشتن آن،
در برابر خرابی دیسک کمکی نمی‌کند — فلش یا مسیر دیگری بهتر است.
"""


def _safe_trash_files(base: Path):
    """Yield plain files under `base`, never following symlinks/junctions."""
    base = Path(base)
    try:
        resolved_base = base.resolve()
        for dirpath, dirnames, filenames in os.walk(base, followlinks=False):
            dirnames[:] = [name for name in dirnames
                           if not (Path(dirpath) / name).is_symlink()]
            for filename in sorted(filenames):
                p = Path(dirpath) / filename
                try:
                    if p.is_symlink() or not p.is_file():
                        continue
                    if not p.resolve().is_relative_to(resolved_base):
                        continue
                except OSError:
                    continue
                yield p
    except OSError:
        return


def backup_filename(today=None, directory=None) -> str:
    """Jalali-dated name for the backup ZIP: darspack-backup-1405-08-02.zip.

    If `directory` is given and that name is already taken there, a counter
    suffix is added (-2, -3, ...) so a second backup on the same day never
    silently overwrites the first one.
    """
    if today is None:
        import datetime as _dt
        today = _dt.date.today()
    jalali = jdatetime.date.fromgregorian(date=today)
    base = f"darspack-backup-{jalali.strftime('%Y-%m-%d')}"
    if directory is None:
        return f"{base}.zip"
    directory = Path(directory)
    name = f"{base}.zip"
    n = 2
    while (directory / name).exists():
        name = f"{base}-{n}.zip"
        n += 1
    return name


def _claim_backup_path(out_path):
    """Atomically reserve a backup destination with O_EXCL.

    Returns (placeholder, final_path): the placeholder is a
    ``.partial`` sibling claimed with O_EXCL (suffixing -2, -3, …
    until one is free, with the matching final ``.zip`` name), so
    two backups started at the same moment can never claim the same
    destination, and a crash mid-backup leaves an obviously partial
    file — never an empty ``*.zip`` that looks like a finished
    backup. The caller replaces the placeholder on success (the
    finished ZIP moves onto final_path, the placeholder is removed)
    and removes it on failure."""
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    stem = out_path.stem
    suffix = out_path.suffix or ".zip"
    n = 1
    while True:
        if n == 1:
            final_path = out_path
            placeholder = out_path.with_name(f"{stem}.partial{suffix}")
        else:
            final_path = out_path.with_name(f"{stem}-{n}{suffix}")
            placeholder = out_path.with_name(
                f"{stem}-{n}.partial{suffix}")
        if final_path.exists():
            n += 1
            continue
        try:
            fd = os.open(placeholder,
                         os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            n += 1
            continue
        os.close(fd)
        return placeholder, final_path


def backup_library(lib, out_path, progress=None) -> dict:
    """Write the one-click backup ZIP; returns the export info dict.

    Order matters: the snapshot is taken FIRST (a consistent point-in-time
    copy of the catalog), then the files are exported from the snapshot's
    connection — never from the live one. Both parts therefore describe
    the same moment, even if an import or a phone upload lands mid-backup.

    The ZIP is built as a temp file next to the destination and moved into
    place only on success, so a failed backup never leaves a half-written
    ZIP with a valid-looking name, and a file that already sits at
    out_path is never destroyed by a failed run. The destination name is
    claimed atomically (O_EXCL, with a counter suffix when taken), so a
    second backup can never overwrite the first — including a same-day
    retry racing the first run. The destination may not live inside the
    library itself or on top of catalog.db. The finished ZIP is reopened
    and CRC-checked before success is reported. Files the catalog lists
    but whose disk copy is gone are skipped (reported as ``missing`` in
    the returned info) instead of aborting the whole backup.
    """
    out_path = Path(out_path)
    resolved_out = out_path.resolve()
    root = Path(lib.root).resolve()
    if resolved_out == Path(lib.db_path).resolve() \
            or resolved_out.is_relative_to(root):
        raise ValueError(
            "مقصد پشتیبان داخل پوشه‌ی کتابخانه است؛ یک جای دیگر "
            "(مثلاً فلش) برای فایل پشتیبان انتخاب کنید")
    claimed_placeholder, claimed = _claim_backup_path(out_path)
    out_path = claimed
    tmp_zip: Path | None = None
    try:
        with tempfile.TemporaryDirectory() as td:
            snapshot = Path(td) / "catalog.db"
            # conn.backup() copies the database INCLUDING committed WAL
            # content — never zip catalog.db directly, a live WAL file is
            # not a snapshot. The destination is closed BEFORE the temp dir
            # cleanup: an open handle would make Windows refuse to delete
            # the folder. A locked or unreadable catalog raises from the
            # backup API; it is re-raised with a self-explanatory message
            # instead of a bare OperationalError.
            dst = sqlite3.connect(snapshot)
            src_conn = None
            try:
                # If the caller left an uncommitted transaction open on
                # lib.conn, calling lib.conn.backup(dst) directly can hang in
                # SQLite; in WAL mode a fresh connection snapshots the last
                # committed state without blocking.
                if lib.conn.in_transaction and lib.db_path.exists():
                    src_conn = sqlite3.connect(lib.db_path, timeout=5.0)
                    src_conn.backup(dst)
                else:
                    lib.conn.backup(dst)
            except sqlite3.Error as exc:
                raise RuntimeError(
                    f"backup failed: catalog busy or unreadable ({exc})")
            finally:
                if src_conn is not None:
                    src_conn.close()
                dst.close()
            # Read the file list from the snapshot, not the live DB: the
            # manifest and the catalog inside one ZIP are one point in time.
            _digest = hashlib.sha256()
            with open(snapshot, "rb") as _fh:
                for _chunk in iter(lambda: _fh.read(1 << 20), b""):
                    _digest.update(_chunk)
            catalog_sha = _digest.hexdigest()
            snap_conn = sqlite3.connect(snapshot)
            snap_conn.row_factory = sqlite3.Row
            try:
                ids = [r["id"] for r in snap_conn.execute(
                    "SELECT id FROM files ORDER BY id")]
                fd, tmp_name = tempfile.mkstemp(
                    prefix=out_path.stem + ".", suffix=".tmp.zip",
                    dir=str(out_path.parent))
                os.close(fd)
                tmp_zip = Path(tmp_name)
                info = export_package(
                    snap_conn, lib.files_dir, ids, tmp_zip,
                    progress=progress, stored_names=True, skip_missing=True,
                    extra_manifest={"catalog_sha256": catalog_sha})
                with zipfile.ZipFile(tmp_zip, "a",
                                     zipfile.ZIP_DEFLATED) as zf:
                    zf.write(snapshot, "catalog.db")
                    zf.writestr("RESTORE-راهنما.txt", _RESTORE_GUIDE)
                    settings = Path(lib.root) / "settings.json"
                    if settings.is_file():
                        zf.write(settings, "settings.json")
                    trash_dir = Path(lib.files_dir) / ".trash"
                    if trash_dir.is_dir():
                        for trashed in _safe_trash_files(trash_dir):
                            arc = "trash/" + trashed.relative_to(
                                trash_dir).as_posix()
                            zf.write(trashed, arc)
                    # Trash sidecars ride along so restored trash
                    # keeps its metadata; without them a restored
                    # file would list with blank metadata. Symlinks
                    # are never followed: a planted link must not pull
                    # an outside file into the backup.
                    trash_meta_dir = Path(lib.files_dir) / ".trash_meta"
                    if trash_meta_dir.is_dir():
                        for sidecar in _safe_trash_files(trash_meta_dir):
                            arc = "trash_meta/" + \
                                sidecar.relative_to(
                                    trash_meta_dir).as_posix()
                            zf.write(sidecar, arc)
            finally:
                snap_conn.close()
        # Reopen the finished archive (both halves included) before
        # reporting success: a backup that cannot be read back is a
        # failure, however good the first half looked.
        if not _verify_written_zip(
                tmp_zip, {"manifest.json", "index.html", "catalog.db",
                          "RESTORE-راهنما.txt"}):
            raise RuntimeError(
                "پشتیبان نوشته‌شده سالم نیست و تحویل داده نشد؛ "
                "دیسک یا رسانه‌ی مقصد را بررسی کنید")
        os.replace(tmp_zip, out_path)
        tmp_zip = None
        claimed_placeholder.unlink(missing_ok=True)
        claimed_placeholder = None
        info["path"] = str(out_path)
        return info
    finally:
        # Only ever remove files this run created; a pre-existing
        # file at the requested destination is left exactly as it was.
        if tmp_zip is not None and tmp_zip.exists():
            tmp_zip.unlink(missing_ok=True)
        if claimed_placeholder is not None \
                and claimed_placeholder.exists():
            claimed_placeholder.unlink(missing_ok=True)
