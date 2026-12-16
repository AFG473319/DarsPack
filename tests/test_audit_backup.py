"""Audit regressions for backup destinations and catalog verification."""
import zipfile
from datetime import date

import pytest

from darspack.core.backup import backup_filename, backup_library
from darspack.core.importer import import_file
from darspack.core.library import Library
from darspack.core.manifest import verify_package


def _tamper_member(pkg_path, member, new_data, out_path):
    with zipfile.ZipFile(pkg_path) as zin, \
            zipfile.ZipFile(out_path, "w", zipfile.ZIP_DEFLATED) as zout:
        for info in zin.infolist():
            data = new_data if info.filename == member else zin.read(info.filename)
            zout.writestr(info.filename, data)
    return out_path


# --- M7 / N20: backup catalog verification and destination guards -----------


def test_verify_rejects_backup_with_garbage_catalog(tmp_path):
    with Library(tmp_path / "lib") as lib:
        src = tmp_path / "b.pdf"
        src.write_bytes(b"b-content")
        import_file(lib, src)
        backup = tmp_path / "backup.zip"
        backup_library(lib, backup)
    assert verify_package(backup).ok
    broken = _tamper_member(backup, "catalog.db", b"not a database",
                            tmp_path / "garbage-catalog.zip")
    report = verify_package(broken)
    assert not report.ok


def test_backup_rejects_destination_inside_library(tmp_path):
    with Library(tmp_path / "lib") as lib:
        src = tmp_path / "c.pdf"
        src.write_bytes(b"c-content")
        import_file(lib, src)
        with pytest.raises(ValueError):
            backup_library(lib, lib.files_dir / "backup.zip")
        with pytest.raises(ValueError):
            backup_library(lib, lib.db_path)
        with pytest.raises(ValueError):
            backup_library(lib, lib.root / "backup.zip")


def test_backup_same_explicit_name_never_overwrites(tmp_path):
    with Library(tmp_path / "lib") as lib:
        src = tmp_path / "d.pdf"
        src.write_bytes(b"d-content")
        import_file(lib, src)
        day = date(2026, 10, 25)
        first = tmp_path / backup_filename(day, directory=tmp_path)
        backup_library(lib, first)
        first_bytes = first.read_bytes()
        backup_library(lib, first)          # same requested name again
        second = tmp_path / "darspack-backup-1405-08-03-2.zip"
        assert second.is_file() and second != first
        assert first.read_bytes() == first_bytes
        assert verify_package(first).ok
