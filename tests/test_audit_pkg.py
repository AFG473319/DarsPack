"""Audit regressions for درس‌پک packages.

Each test pins one externally visible defect: a package that verifies
but cannot be imported on Windows, an import that trusts an earlier
verify instead of re-hashing, an export that reports success for a
ZIP it never reopened, and hostile manifest types reaching the UI.
"""
import hashlib
import json
import warnings
import zipfile
from pathlib import Path

import pytest

from darspack.core.importer import import_file
from darspack.core.library import Library
from darspack.core.manifest import (
    export_package,
    import_package,
    read_manifest,
    verify_package,
)

def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _write_package(path, members, entries):
    """Write a ZIP whose manifest matches `members` unless told otherwise."""
    manifest = {"format": "darspack-package", "version": 1,
                "created": "2026-01-01T00:00:00", "files": entries}
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in members.items():
            zf.writestr(name, data)
        zf.writestr("manifest.json",
                    json.dumps(manifest, ensure_ascii=False).encode("utf-8"))
        zf.writestr("index.html", b"<html></html>")
    return path


def _entry(member, data, **extra):
    entry = {"name": Path(member).name, "path": member,
             "sha256": _sha(data), "size": len(data)}
    entry.update(extra)
    return entry


def _tamper_member(pkg_path, member, new_data, out_path):
    with zipfile.ZipFile(pkg_path) as zin, \
            zipfile.ZipFile(out_path, "w", zipfile.ZIP_DEFLATED) as zout:
        for info in zin.infolist():
            data = new_data if info.filename == member else zin.read(info.filename)
            zout.writestr(info.filename, data)
    return out_path


@pytest.fixture()
def sender_pkg(tmp_path):
    with Library(tmp_path / "sender") as lib:
        src = tmp_path / "جزوه ریاضی.pdf"
        src.write_bytes(b"sender content")
        result = import_file(lib, src, meta={"kind": "جزوه", "chapter": 2,
                                             "school_year": "1404-1405"})
        lib.conn.execute("UPDATE files SET note=? WHERE id=?",
                         ("یادداشت مهم", result.file_id))
        lib.conn.commit()
        out = tmp_path / "pack.zip"
        export_package(lib.conn, lib.files_dir, [result.file_id], out)
    return out


# --- M1: verify-then-import must re-verify --------------------------------


def test_import_package_rejects_tamper_after_verify(sender_pkg, tmp_path):
    member = next(n for n in zipfile.ZipFile(sender_pkg).namelist()
                  if n.startswith("files/"))
    tampered = _tamper_member(sender_pkg, member, b"sender contXnt",
                              tmp_path / "tampered.zip")
    # The standalone verify step ran earlier on the good copy; the import
    # path itself must not trust that earlier verdict.
    with Library(tmp_path / "receiver") as receiver:
        with pytest.raises(ValueError):
            import_package(receiver, tampered)
        count = receiver.conn.execute(
            "SELECT COUNT(*) FROM files").fetchone()[0]
    assert count == 0


def test_import_package_round_trips_note_and_date(sender_pkg, tmp_path):
    with Library(tmp_path / "receiver") as receiver:
        results = import_package(receiver, sender_pkg)
        assert results and results[0].status == "imported"
        row = receiver.conn.execute(
            "SELECT note, imported_at, chapter, kind FROM files").fetchone()
    assert row["note"] == "یادداشت مهم"
    assert row["imported_at"]            # sender's import date carried over
    assert row["chapter"] == 2 and row["kind"] == "جزوه"


def test_import_package_fills_blank_note_for_existing_file(sender_pkg, tmp_path):
    with Library(tmp_path / "receiver") as receiver:
        first = import_package(receiver, sender_pkg)
        assert first[0].status == "imported"
        # Blank the note, then re-import: the package fills the blank only.
        receiver.conn.execute("UPDATE files SET note=''")
        receiver.conn.commit()
        second = import_package(receiver, sender_pkg)
        assert second[0].status == "duplicate"
        row = receiver.conn.execute("SELECT note FROM files").fetchone()
        assert row["note"] == "یادداشت مهم"
        # A non-blank local note is never overwritten by the package.
        receiver.conn.execute("UPDATE files SET note='محلی'")
        receiver.conn.commit()
        import_package(receiver, sender_pkg)
        row = receiver.conn.execute("SELECT note FROM files").fetchone()
        assert row["note"] == "محلی"


# --- M2: Windows-invalid member names --------------------------------------

WINDOWS_BAD = [
    ("reserved CON", "files/CON.pdf"),
    ("reserved aux with ext", "files/aux.txt"),
    ("reserved COM1", "files/COM1.log"),
    ("reserved lpt9 lower", "files/lpt9.dat"),
    ("trailing dot", "files/name."),
    ("trailing space", "files/name "),
    ("illegal <", "files/a<b>.pdf"),
    ("illegal >", "files/a>b.pdf"),
    ("illegal quote", 'files/a"b.pdf'),
    ("illegal pipe", "files/a|b.pdf"),
    ("illegal ?", "files/a?b.pdf"),
    ("illegal *", "files/a*b.pdf"),
    ("ADS colon", "files/a.pdf:hidden"),
    ("control char", "files/a\x01b.pdf"),
    ("absolute posix", "/files/a.pdf"),
    ("drive path", "C:/files/a.pdf"),
    ("drive backslash", "C:\\files\\a.pdf"),
    ("UNC path", "//server/share/a.pdf"),
    ("backslash separators", "files\\sub\\a.pdf"),
    ("parent traversal", "files/../secret.pdf"),
]


@pytest.mark.parametrize("member", [m for _, m in WINDOWS_BAD],
                         ids=[label for label, _ in WINDOWS_BAD])
def test_verify_rejects_windows_invalid_member(tmp_path, member):
    data = b"payload"
    pkg = _write_package(tmp_path / "bad.zip", {member: data},
                         [_entry(member, data)])
    report = verify_package(pkg)
    assert not report.ok, member


def test_verify_rejects_case_insensitive_duplicate_members(tmp_path):
    data = b"payload"
    members = {"files/A.pdf": data, "files/a.pdf": data}
    entries = [_entry("files/A.pdf", data), _entry("files/a.pdf", data)]
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        pkg = _write_package(tmp_path / "dup.zip", members, entries)
    report = verify_package(pkg)
    assert not report.ok


def test_verify_rejects_duplicate_manifest_entries(tmp_path):
    data = b"payload"
    pkg = _write_package(tmp_path / "dupentry.zip", {"files/a.pdf": data},
                         [_entry("files/a.pdf", data),
                          _entry("files/a.pdf", data)])
    assert not verify_package(pkg).ok


# --- M11 / L2: hostile manifest types, nested posix paths ------------------


def test_read_manifest_sanitizes_hostile_types(tmp_path):
    data = b"payload"
    hostile = _entry("files/a.pdf", data, name={"x": 1}, subject=123,
                     chapter="3", lesson=["not", "a", "number"],
                     school_year=1405, kind=["جزوه"],
                     tags=[{"bad": 1}, "ok-tag", 7], size="8")
    pkg = _write_package(tmp_path / "hostile.zip", {"files/a.pdf": data},
                         [hostile, "not-a-dict", 42])
    entries = read_manifest(pkg)
    assert len(entries) == 1
    entry = entries[0]
    assert isinstance(entry["name"], str) and entry["name"]
    assert entry["subject"] == "123"
    assert entry["chapter"] == 3
    assert entry["lesson"] is None
    assert entry["school_year"] == "1405"
    assert entry["kind"] is None
    assert entry["tags"] == ["ok-tag", "7"]
    assert entry["size"] == 8


def test_import_package_hostile_manifest_does_not_crash(tmp_path):
    data = b"payload"
    hostile = _entry("files/sub/a.pdf", data, name={"x": 1}, subject=123,
                     chapter="3", tags="not-a-list", school_year={"y": 2})
    pkg = _write_package(tmp_path / "hostile2.zip",
                         {"files/sub/a.pdf": data}, [hostile])
    with Library(tmp_path / "receiver") as receiver:
        results = import_package(receiver, pkg)
        assert results and results[0].status == "imported"
        row = receiver.conn.execute(
            "SELECT chapter, subject_id FROM files").fetchone()
    assert row["chapter"] == 3
    assert row["subject_id"] is None      # subject is still pre-fill only


def test_nested_posix_member_keeps_metadata_on_windows(tmp_path):
    data = b"nested content"
    entry = _entry("files/deep/nested/lesson.pdf", data, name="lesson.pdf",
                   chapter=5, kind="جزوه", school_year="1404-1405")
    pkg = _write_package(tmp_path / "nested.zip",
                         {"files/deep/nested/lesson.pdf": data}, [entry])
    with Library(tmp_path / "receiver") as receiver:
        results = import_package(receiver, pkg)
        assert results[0].status == "imported"
        row = receiver.conn.execute(
            "SELECT chapter, kind FROM files").fetchone()
    assert row["chapter"] == 5 and row["kind"] == "جزوه"


def test_member_path_normalization_helper():
    from darspack.core.manifest import normalize_member_path
    assert normalize_member_path("files\\sub\\a.pdf") == "files/sub/a.pdf"
    assert normalize_member_path("files/sub/a.pdf") == "files/sub/a.pdf"


# --- L3: duplicate ids -------------------------------------------------------


def test_export_dedupes_duplicate_file_ids(tmp_path):
    with Library(tmp_path / "lib") as lib:
        src = tmp_path / "x.pdf"
        src.write_bytes(b"x-content")
        result = import_file(lib, src)
        out = tmp_path / "dedup.zip"
        info = export_package(lib.conn, lib.files_dir,
                              [result.file_id] * 3, out)
    assert info["count"] == 1
    assert verify_package(out).ok


# --- M8: written ZIP is reopened before success is reported -----------------


def test_written_zip_self_check_detects_truncation(tmp_path, sender_pkg):
    from darspack.core.manifest import _verify_written_zip
    broken = tmp_path / "broken.zip"
    broken.write_bytes(sender_pkg.read_bytes()[:64])
    assert _verify_written_zip(broken, {"manifest.json"}) is False
    assert _verify_written_zip(sender_pkg, {"manifest.json"}) is True
    assert _verify_written_zip(sender_pkg, {"nope.txt"}) is False


def test_export_failure_keeps_existing_destination(tmp_path, monkeypatch):
    import darspack.core.manifest as manifest_mod
    with Library(tmp_path / "lib") as lib:
        src = tmp_path / "y.pdf"
        src.write_bytes(b"y-content")
        fid = import_file(lib, src).file_id
        out = tmp_path / "dest.zip"
        out.write_bytes(b"previous")
        monkeypatch.setattr(manifest_mod, "_verify_written_zip",
                            lambda *a, **k: False)
        with pytest.raises((RuntimeError, OSError)):
            export_package(lib.conn, lib.files_dir, [fid], out)
        assert out.read_bytes() == b"previous"
