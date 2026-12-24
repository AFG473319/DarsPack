"""Tests for درس‌پک packages: export → verify round-trip, tamper detection."""
import json
import zipfile
from pathlib import Path

import pytest

from darspack.core import db
from darspack.core.importer import import_file
from darspack.core.library import Library
from darspack.core.manifest import (
    export_package, make_index_html, read_manifest, safe_name, verify_package,
)


@pytest.fixture(scope="module")
def package(tmp_path_factory):
    root = tmp_path_factory.mktemp("manifest-pkg")
    with Library(root / "lib") as lib:
        for name in ("نمونه سوال ریاضی فصل 3.pdf", "جزوه علوم.pdf"):
            p = root / name
            p.write_bytes(f"content of {name}".encode("utf-8"))
            import_file(lib, p)
        ids = [r["id"] for r in lib.conn.execute("SELECT id FROM files")]
        out = root / "ch3.darspack.zip"
        info = export_package(lib.conn, lib.files_dir, ids, out)
        yield out, info, lib


def test_export_shape_and_index(package):
    out, info, _ = package
    with zipfile.ZipFile(out) as zf:
        names = zf.namelist()
        assert "manifest.json" in names and "index.html" in names
        assert sum(n.startswith("files/") for n in names) == 2
        assert 'dir="rtl"' in zf.read("index.html").decode("utf-8")
        manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
        assert manifest["format"] == "darspack-package"
        assert {e["name"] for e in manifest["files"]} == {
            "نمونه سوال ریاضی فصل 3.pdf", "جزوه علوم.pdf"}
        assert all(e.get("path") and e.get("sha256") for e in manifest["files"])
    assert info["count"] == 2 and len(info["manifest_sha256"]) == 64


def test_verify_ok_on_intact_copy(package, tmp_path):
    out, _, _ = package
    copy = tmp_path / "copied-to-usb.darspack.zip"
    copy.write_bytes(out.read_bytes())        # like copying to a USB stick
    report = verify_package(copy)
    assert report.ok and report.problems == []


def _rewrite(zip_path, mutate):
    """Copy a ZIP, letting `mutate(member_name, data)` change members."""
    out = zip_path.with_suffix(".tampered.zip")
    with zipfile.ZipFile(zip_path) as zin, \
            zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zout:
        for info in zin.infolist():
            data = zin.read(info.filename)
            data = mutate(info.filename, data)
            if data is None:                  # member removed
                continue
            zout.writestr(info.filename, data)
    return out


def test_verify_detects_corrupted_byte(package):
    out, _, _ = package
    victim = next(n for n in zipfile.ZipFile(out).namelist()
                  if n.startswith("files/"))
    def mutate(name, data):
        if name == victim:
            b = bytearray(data)
            b[0] ^= 0xFF                      # flip one byte
            return bytes(b)
        return data
    report = verify_package(_rewrite(out, mutate))
    assert not report.ok
    assert len(report.problems) == 1
    assert "خراب یا تغییرکرده" in report.problems[0]


def test_verify_detects_missing_member(package):
    out, _, _ = package
    victim = next(n for n in zipfile.ZipFile(out).namelist()
                  if n.startswith("files/"))
    report = verify_package(_rewrite(out, lambda n, d: None if n == victim else d))
    assert not report.ok
    assert any("گم‌شده" in p for p in report.problems)


def test_verify_flags_extra_files(package):
    out, _, _ = package
    def mutate(name, data):
        return data
    extra = out.with_suffix(".extra.zip")
    with zipfile.ZipFile(out) as zin, \
            zipfile.ZipFile(extra, "w", zipfile.ZIP_DEFLATED) as zout:
        for info in zin.infolist():
            zout.writestr(info.filename, zin.read(info.filename))
        zout.writestr("files/999 - extra.pdf", b"sneaked in")
    report = verify_package(extra)
    assert not report.ok
    assert any("فایل اضافه" in p for p in report.problems)


# --- safe_name, more verify branches, and the manifest format contract ---

def test_safe_name_replaces_every_unsafe_character():
    for bad in ("\\", "/", ":", "*", "?", '"', "<", ">", "|", "\n"):
        assert safe_name(f"a{bad}b") == "a_b", f"safe_name with {bad!r}"
    assert safe_name("نمونه سوال.pdf") == "نمونه سوال.pdf"   # Persian kept


def test_safe_name_blank_becomes_file():
    # a name with nothing left after replacing/stripping still needs a
    # ZIP member name — the fallback is literally "file"
    assert safe_name("") == "file"
    assert safe_name("   ") == "file"


def test_verify_detects_truncated_member(package):
    # a half-copied file (interrupted USB copy) has the right hash table
    # entry but the wrong size — the size check must catch it
    out, _, _ = package
    victim = next(n for n in zipfile.ZipFile(out).namelist()
                  if n.startswith("files/"))
    report = verify_package(_rewrite(out, lambda n, d: d[:-5] if n == victim else d))
    assert not report.ok
    assert any("اندازه‌ی فایل متفاوت است" in p for p in report.problems)


def test_verify_rejects_zip_without_manifest(tmp_path):
    # files but no manifest: the package explains nothing — invalid
    bare = tmp_path / "bare.zip"
    with zipfile.ZipFile(bare, "w") as zf:
        zf.writestr("files/001 - x.pdf", b"data")
    report = verify_package(bare)
    assert report.ok is False
    assert report.problems == ["manifest.json در بسته نیست — بسته معتبر نیست"]


def test_verify_returns_report_on_non_zip_input(tmp_path):
    # A corrupt or non-zip file returns a Persian VerifyReport cleanly
    # instead of raising BadZipFile straight into the global crash dialog.
    not_a_zip = tmp_path / "not-a-zip.zip"
    not_a_zip.write_bytes(b"just some bytes")
    report = verify_package(not_a_zip)
    assert report.ok is False
    assert report.problems


def test_verify_handles_corrupt_member_stream_and_bad_shapes(tmp_path):
    with Library(tmp_path / "lib") as lib:
        src = tmp_path / "جزوه بلند.txt"
        src.write_bytes(b"hello darspack " * 400)
        import_file(lib, src)
        fid = lib.conn.execute("SELECT id FROM files").fetchone()["id"]
        pkg = tmp_path / "stream.zip"
        export_package(lib.conn, lib.files_dir, [fid], pkg)

    raw = bytearray(pkg.read_bytes())
    with zipfile.ZipFile(pkg) as zf:
        victim = next(i for i in zf.infolist() if i.filename.startswith("files/"))
    # Flip bytes inside the deflated member payload (after local header + filename)
    pos = victim.header_offset + 40 + len(victim.filename.encode("utf-8"))
    for k in range(pos, min(pos + 24, len(raw))):
        raw[k] ^= 0xFF
    bad_stream = tmp_path / "bad_stream.zip"
    bad_stream.write_bytes(bytes(raw))
    report = verify_package(bad_stream)
    assert report.ok is False
    assert any("خراب یا ناخوانا" in p or "خراب یا تغییرکرده" in p for p in report.problems)

    for bad_manifest in ("[]", json.dumps({"files": []}), json.dumps({"format": "darspack-package", "files": "oops"})):
        z = tmp_path / "badshape.zip"
        with zipfile.ZipFile(z, "w") as zf:
            zf.writestr("manifest.json", bad_manifest)
        r = verify_package(z)
        assert r.ok is False
        assert r.problems


def test_export_package_failure_preserves_existing_file(tmp_path):
    with Library(tmp_path / "lib") as lib:
        out = tmp_path / "existing.zip"
        out.write_bytes(b"pre-existing-content")
        with pytest.raises(KeyError):
            export_package(lib.conn, lib.files_dir, [999999], out)
        assert out.read_bytes() == b"pre-existing-content"
        assert list(tmp_path.glob("*.tmp.zip")) == []


def test_manifest_entry_carries_classification(tmp_path):
    # the package must carry the whole catalog row — not just name/sha —
    # so the recipient's library keeps subject/chapter/kind/tags
    with Library(tmp_path / "lib") as lib:
        src = tmp_path / "نمونه سوال ریاضی فصل 3.pdf"
        src.write_bytes(b"classified content")
        import_file(lib, src)
        fid = lib.conn.execute("SELECT id FROM files").fetchone()["id"]
        sid = db.get_or_create(lib.conn, "subjects", "ریاضی")
        tid = db.get_or_create(lib.conn, "tags", "امتحان")
        lib.conn.execute(
            "UPDATE files SET subject_id=?, chapter=3, kind='نمونه‌سوال' WHERE id=?",
            (sid, fid))
        lib.conn.execute(
            "INSERT INTO file_tags(file_id, tag_id) VALUES (?,?)", (fid, tid))
        lib.conn.commit()

        out = tmp_path / "ch3.darspack.zip"
        export_package(lib.conn, lib.files_dir, [fid], out)

    manifest = json.loads(
        zipfile.ZipFile(out).read("manifest.json").decode("utf-8"))
    assert manifest["format"] == "darspack-package"
    assert manifest["version"] == 1
    entry, = manifest["files"]
    assert entry["subject"] == "ریاضی"
    assert entry["chapter"] == 3
    assert entry["kind"] == "نمونه‌سوال"
    assert entry["tags"] == ["امتحان"]


def test_export_of_empty_selection_makes_valid_package(tmp_path):
    with Library(tmp_path / "lib") as lib:
        out = tmp_path / "empty.darspack.zip"
        info = export_package(lib.conn, lib.files_dir, [], out)
    assert info["count"] == 0
    report = verify_package(out)
    assert report.ok and report.problems == []


def test_export_unknown_id_raises(tmp_path):
    # callers must filter ids first (the UI passes selection ids only) —
    # a bad id is a programming error, not a reportable package problem
    with Library(tmp_path / "lib") as lib:
        with pytest.raises(KeyError):
            export_package(lib.conn, lib.files_dir, [424242],
                           tmp_path / "x.zip")


def test_index_html_escapes_file_names():
    # the index opens in any browser; a file named like HTML must render
    # as text, never as markup
    manifest = {"created": "2026-10-24T10:00:00",
                "files": [{"name": "<b>x</b>", "subject": None,
                           "chapter": None, "kind": None}]}
    page = make_index_html(manifest)
    assert "&lt;b&gt;x&lt;/b&gt;" in page
    assert "<b>x</b>" not in page


# --- A5: package import round-trips the manifest metadata -------------------

def test_export_manifest_carries_school_year_and_lesson(tmp_path):
    with Library(tmp_path / "lib") as lib:
        src = tmp_path / "فارسی درس 3.pdf"
        src.write_bytes(b"lesson content")
        # a confirmed lesson (a filename guess alone is never stored)
        import_file(lib, src, meta={"school_year": "1404-1405",
                                    "lesson": 3})
        fid = lib.conn.execute("SELECT id FROM files").fetchone()["id"]
        out = tmp_path / "pk.zip"
        export_package(lib.conn, lib.files_dir, [fid], out)
    entries = read_manifest(out)
    assert entries[0]["lesson"] == 3 and entries[0]["chapter"] is None
    assert entries[0]["school_year"] == "1404-1405"


def test_package_import_round_trips_metadata(tmp_path):
    # the A5 story: a classmate imports an organized package and the
    # sender's chapter/lesson/kind/school_year survive — while subject/
    # tags come back as PRE-FILL, never stored
    with Library(tmp_path / "sender") as sender:
        src = tmp_path / "جزوه ریاضی درس 2.pdf"
        src.write_bytes(b"first")
        r = import_file(sender, src,
                        meta={"kind": "جزوه", "chapter": 4, "lesson": 2,
                              "school_year": "1404-1405"})
        sid = db.get_or_create(sender.conn, "subjects", "ریاضی")
        sender.conn.execute(
            "UPDATE files SET subject_id=? WHERE id=?", (sid, r.file_id))
        tid = db.get_or_create(sender.conn, "tags", "امتحانی")
        sender.conn.execute(
            "INSERT INTO file_tags(file_id, tag_id) VALUES (?,?)",
            (r.file_id, tid))
        sender.conn.commit()
        ids = [row["id"] for row in sender.conn.execute("SELECT id FROM files")]
        out = tmp_path / "pack.zip"
        export_package(sender.conn, sender.files_dir, ids, out)

    metas = {e["path"]: e for e in read_manifest(out)}

    # the receiver extracts files/ to a temp dir and imports with metas —
    # exactly what the package-import dialog will do
    with Library(tmp_path / "receiver") as receiver:
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            with zipfile.ZipFile(out) as zf:
                zf.extractall(td)
            for entry in metas.values():
                extracted = Path(td) / entry["path"]
                res = import_file(
                    receiver, extracted,
                    meta={"kind": entry.get("kind"),
                          "chapter": entry.get("chapter"),
                          "lesson": entry.get("lesson"),
                          "school_year": entry.get("school_year"),
                          "subject": entry.get("subject"),
                          "tags": entry.get("tags")},
                    display_name=entry["name"])
                assert res.status == "imported"
                assert res.prefill == {"subject": "ریاضی",
                                       "tags": ["امتحانی"]}
        row = receiver.conn.execute(
            "SELECT kind, chapter, lesson, school_year, subject_id"
            " FROM files").fetchone()
        assert row["kind"] == "جزوه" and row["chapter"] == 4
        assert row["lesson"] == 2 and row["school_year"] == "1404-1405"
        assert row["subject_id"] is None          # pre-fill only, stored never


def test_duplicate_display_names_disambiguated_by_arc_key(tmp_path):
    # two DIFFERENT files both named «test.pdf»: the metas map is keyed
    # by the arc path (001 - test.pdf / 002 - test.pdf), never the name
    with Library(tmp_path / "sender") as sender:
        for i, data in enumerate((b"one", b"two")):
            src = tmp_path / f"src{i}.pdf"
            src.write_bytes(data)
            import_file(sender, src, display_name="test.pdf",
                        meta={"chapter": i + 1})
        ids = [row["id"] for row in sender.conn.execute("SELECT id FROM files")]
        out = tmp_path / "pack.zip"
        export_package(sender.conn, sender.files_dir, ids, out)

    entries = read_manifest(out)
    assert len(entries) == 2
    assert len({e["path"] for e in entries}) == 2          # unique arc keys
    assert {e["chapter"] for e in entries} == {1, 2}       # each keeps its own


def test_read_manifest_rejects_non_darspack_manifest(tmp_path):
    z = tmp_path / "fake.zip"
    with zipfile.ZipFile(z, "w") as zf:
        zf.writestr("manifest.json", json.dumps({"format": "other"}))
    with pytest.raises(KeyError):
        read_manifest(z)


def test_verify_detects_corrupted_manifest_json(tmp_path):
    # A damaged or truncated manifest.json must not crash verify_package
    bad_zip = tmp_path / "corrupt_manifest.zip"
    with zipfile.ZipFile(bad_zip, "w") as zf:
        zf.writestr("manifest.json", "{not-valid-json")
    report = verify_package(bad_zip)
    assert not report.ok
    assert any("مخدوش است" in p for p in report.problems)


def test_safe_name_path_traversal():
    assert safe_name("../../secret/file.pdf") == ".._.._secret_file.pdf"
    assert safe_name("..\\..\\secret\\file.pdf") == ".._.._secret_file.pdf"
    assert safe_name("   //::*   ") == "_"


# --- crash-audit regressions (2026-11-28) -----------------------------------

def test_verify_rejects_an_oversized_manifest(tmp_path):
    """A hostile package whose manifest.json member claims to decompress
    to gigabytes must be refused before it is read into RAM."""
    import zipfile as zf
    bomb = tmp_path / "bomb.darspack"
    with zf.ZipFile(bomb, "w", zf.ZIP_DEFLATED) as z:
        z.writestr("manifest.json", "0" * (11 * 1024 * 1024))
    report = verify_package(bomb)
    assert not report.ok
    assert any("غیرعادی بزرگ" in p for p in report.problems)


def test_backup_skips_files_that_vanish_mid_backup(tmp_path, monkeypatch):
    """A file moved to trash (os.replace out of files/) while a large
    backup is still zipping used to abort the whole backup with
    FileNotFoundError. With skip_missing=True it is reported like any
    other missing file and the ZIP still comes out complete."""
    from darspack.core.manifest import export_package

    with Library(tmp_path / "lib") as lib:
        for i in range(3):
            p = tmp_path / f"vanish-{i}.pdf"
            p.write_bytes(f"content-{i}".encode())
            import_file(lib, p)
        ids = [r["id"] for r in lib.conn.execute("SELECT id FROM files")]

        real_write = __import__("zipfile").ZipFile.write

        def write_then_vanish(zf_self, filename, arcname=None, **kw):
            # the SECOND member vanishes between its is_file() check and
            # the write, simulating a trash move mid-backup
            if "000002" in Path(filename).name:
                Path(filename).unlink()
            return real_write(zf_self, filename, arcname, **kw)

        monkeypatch.setattr("zipfile.ZipFile.write", write_then_vanish)
        info = export_package(lib.conn, lib.files_dir, ids,
                              tmp_path / "out.zip", stored_names=True,
                              skip_missing=True)
        assert info["missing_count"] == 1
        report = verify_package(tmp_path / "out.zip")
        assert report.ok          # the ZIP is complete against its manifest


# --- edges: chunking, progress, malformed manifests ---------------------------

def test_export_chunking_beyond_500_ids(tmp_path):
    """_fetch_entries chunks its IN queries at 500 so an export of
    thousands of files stays under SQLite's variable limit — only real
    with >500 ids, which no smaller fixture ever reaches. Rows with an
    empty stored_name (the pre-rename state) are skipped too."""
    with Library(tmp_path / "lib") as lib:
        src = tmp_path / "real.pdf"
        src.write_bytes(b"real")
        import_file(lib, src)
        real_id = lib.conn.execute("SELECT id FROM files").fetchone()["id"]
        phantom_ids = []
        for i in range(600):                     # forces 2 chunks
            cur = lib.conn.execute(
                """INSERT INTO files(stored_name, original_name, name_norm,
                   size_bytes, sha256, imported_at)
                   VALUES ('', ?, ?, 1, ?, 't')""",
                (f"phantom {i}.pdf", f"phantom {i}.pdf", f"sha-{i}"))
            phantom_ids.append(cur.lastrowid)
        lib.conn.commit()
        out = tmp_path / "big.zip"
        info = export_package(lib.conn, lib.files_dir,
                              [real_id] + phantom_ids, out, skip_missing=True)
    assert info["count"] == 1                    # only the real file shipped
    assert info["missing_count"] == 600          # 600 empty-stored_name rows skipped
    assert info["missing"][0] == "phantom 0.pdf"


def test_export_without_skip_missing_raises_on_empty_stored_name(tmp_path):
    # the plain-package path still fails loudly on a row it cannot ship
    with Library(tmp_path / "lib") as lib:
        lib.conn.execute(
            """INSERT INTO files(stored_name, original_name, name_norm,
               size_bytes, sha256, imported_at)
               VALUES ('', 'ghost.pdf', 'ghost.pdf', 1, 'sha-g', 't')""")
        lib.conn.commit()
        fid = lib.conn.execute("SELECT id FROM files").fetchone()["id"]
        with pytest.raises(FileNotFoundError):
            export_package(lib.conn, lib.files_dir, [fid],
                           tmp_path / "x.zip")


def test_export_progress_callback(tmp_path):
    # progress is (kept, total) per written file — the export dialog bar
    with Library(tmp_path / "lib") as lib:
        for i in range(2):
            src = tmp_path / f"p{i}.pdf"
            src.write_bytes(f"content {i}".encode())
            import_file(lib, src)
        ids = [r["id"] for r in lib.conn.execute("SELECT id FROM files")]
        seen = []
        export_package(lib.conn, lib.files_dir, ids, tmp_path / "p.zip",
                       progress=lambda kept, total: seen.append((kept, total)))
    assert seen == [(1, 2), (2, 2)]


def test_verify_progress_callback(tmp_path):
    # verify reports (name, arc) per manifest entry — the package dialog
    # shows which file is being checked
    with Library(tmp_path / "lib") as lib:
        src = tmp_path / "v.pdf"
        src.write_bytes(b"verify me")
        import_file(lib, src)
        fid = lib.conn.execute("SELECT id FROM files").fetchone()["id"]
        pkg = tmp_path / "v.zip"
        export_package(lib.conn, lib.files_dir, [fid], pkg)
    seen = []
    report = verify_package(pkg, progress=lambda name, arc: seen.append((name, arc)))
    assert report.ok
    assert seen and seen[0][0] == "v.pdf"
    assert seen[0][1].startswith("files/")


def test_verify_non_dict_entry_reported(tmp_path):
    # a manifest whose files list contains a bare string (corruption) is a
    # named problem, not a crash
    z = tmp_path / "badentry.zip"
    with zipfile.ZipFile(z, "w") as zf:
        zf.writestr("manifest.json", json.dumps(
            {"format": "darspack-package", "files": ["junk-not-a-dict"]}))
    report = verify_package(z)
    assert not report.ok
    assert any("رکورد نامعتبر" in p for p in report.problems)


def test_read_manifest_rejects_non_dict_and_bad_file_list(tmp_path):
    # read_manifest's OWN guards (verify_package has parallel checks; these
    # are the ones the package-import dialog actually hits)
    for payload in ("[]",
                    json.dumps({"format": "darspack-package", "files": "oops"})):
        z = tmp_path / "shape.zip"
        with zipfile.ZipFile(z, "w") as zf:
            zf.writestr("manifest.json", payload)
        with pytest.raises(KeyError):
            read_manifest(z)


def test_index_html_renders_chapter_and_empty_list():
    # the فصل N branch renders the number; an empty package still renders
    # a valid «0 فایل» page
    page = make_index_html({"created": "2026-10-24T10:00:00",
                            "files": [{"name": "جزوه.pdf", "subject": "ریاضی",
                                       "chapter": 5, "kind": "جزوه"}]})
    assert "فصل 5" in page and "ریاضی" in page
    empty = make_index_html({"created": "2026-10-24T10:00:00", "files": []})
    assert "0 فایل" in empty


# --- Regression tests: untrusted catalog rows and hostile packages ---

def _insert_row(lib, stored, original, data=b"x"):
    import hashlib as _hl
    lib.conn.execute(
        "INSERT INTO files(stored_name, original_name, name_norm,"
        " size_bytes, sha256, imported_at) VALUES (?,?,?,?,?,?)",
        (stored, original, original, len(data),
         _hl.sha256(data).hexdigest(), "2026-01-01T00:00:00"))
    lib.conn.commit()
    return lib.conn.execute("SELECT last_insert_rowid()").fetchone()[0]


def test_export_never_reads_outside_files(tmp_path):
    secret = tmp_path / "secret.txt"
    secret.write_bytes(b"top secret bytes")
    with Library(tmp_path / "lib") as lib:
        good = tmp_path / "good.pdf"
        good.write_bytes(b"good content")
        import_file(lib, good)
        _insert_row(lib, "../../secret.txt", "innocent.pdf")
        ids = [r["id"] for r in lib.conn.execute("SELECT id FROM files")]
        out = tmp_path / "out.zip"
        info = export_package(lib.conn, lib.files_dir, ids, out,
                              skip_missing=True)
        assert info["count"] == 1
        assert "innocent.pdf" in info["missing"]
        assert "innocent.pdf" in info["invalid"]
        with zipfile.ZipFile(out) as zf:
            payload = b"".join(zf.read(n) for n in zf.namelist()
                               if n.startswith("files/"))
        assert b"top secret" not in payload
        assert verify_package(out).ok


def test_export_reports_swapped_bytes_same_size(tmp_path):
    with Library(tmp_path / "lib") as lib:
        src = tmp_path / "a.pdf"
        src.write_bytes(b"original-bytes")
        result = import_file(lib, src)
        stored = lib.conn.execute(
            "SELECT stored_name FROM files WHERE id=?",
            (result.file_id,)).fetchone()[0]
        (lib.files_dir / stored).write_bytes(b"swapped--bytes")
        out = tmp_path / "out.zip"
        info = export_package(lib.conn, lib.files_dir, [result.file_id],
                              out, skip_missing=True)
        assert info["count"] == 0
        assert info["invalid"] == ["a.pdf"]
        with pytest.raises(RuntimeError):
            export_package(lib.conn, lib.files_dir, [result.file_id],
                           tmp_path / "out2.zip")


def test_export_refuses_destination_inside_library_root(tmp_path):
    with Library(tmp_path / "lib") as lib:
        src = tmp_path / "a.pdf"
        src.write_bytes(b"data")
        result = import_file(lib, src)
        with pytest.raises(ValueError):
            export_package(lib.conn, lib.files_dir, [result.file_id],
                           lib.root / "settings.json")


def _write_raw_package(path, members, manifest):
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in members.items():
            zf.writestr(name, data)
        zf.writestr("manifest.json", json.dumps(manifest,
                                                 ensure_ascii=False))
        zf.writestr("index.html", "<html></html>")
    return path


def _manifest(entries, version=1):
    return {"format": "darspack-package", "version": version,
            "created": "2026-01-01T00:00:00", "files": entries}


def _entry(path, data, name="a.pdf", sha=None, size=None, **extra):
    import hashlib as _hl
    entry = {"path": path, "name": name,
             "sha256": sha if sha is not None else _hl.sha256(data).hexdigest(),
             "size": len(data) if size is None else size}
    entry.update(extra)
    return entry


def test_verify_rejects_unsupported_version(tmp_path):
    data = b"payload"
    pkg = _write_raw_package(tmp_path / "v999.zip",
                             {"files/a.pdf": data},
                             _manifest([_entry("files/a.pdf", data)],
                                       version=999))
    report = verify_package(pkg)
    assert not report.ok
    assert any("نسخه" in p for p in report.problems)


def test_verify_rejects_entry_outside_files(tmp_path):
    data = b"payload"
    pkg = _write_raw_package(tmp_path / "evil.zip", {"evil.pdf": data},
                             _manifest([_entry("evil.pdf", data)]))
    report = verify_package(pkg)
    assert not report.ok
    assert any("files/" in p for p in report.problems)


def test_verify_rejects_dangerous_member_and_long_paths(tmp_path):
    data = b"MZ payload"
    long_arc = "files/" + "a" * 300 + ".pdf"
    pkg = _write_raw_package(
        tmp_path / "exe.zip",
        {"files/001 - جزوه.exe": data, long_arc: data},
        _manifest([_entry("files/001 - جزوه.exe", data, name="جزوه.exe"),
                   _entry(long_arc, data, name="long.pdf")]))
    report = verify_package(pkg)
    assert not report.ok
    assert any("اجرایی" in p for p in report.problems)
    assert any("طولانی" in p for p in report.problems)


def test_verify_refuses_oversized_catalog_without_extracting(tmp_path,
                                                             monkeypatch):
    import darspack.core.manifest as manifest_mod
    monkeypatch.setattr(manifest_mod, "MAX_CATALOG_BYTES", 1024)
    data = b"x"
    pkg = _write_raw_package(
        tmp_path / "bigcat.zip",
        {"files/a.pdf": data, "catalog.db": b"\0" * 4096},
        _manifest([_entry("files/a.pdf", data)]))
    report = verify_package(pkg)
    assert not report.ok
    assert any("بزرگ" in p for p in report.problems)


def test_verify_survives_hostile_manifest_numbers(tmp_path):
    sha = "a" * 64
    raw = ('{"format":"darspack-package","version":1,"files":['
           '{"path":"files/a.pdf","name":"a.pdf",'
           '"sha256":"' + sha + '","size":1' + "9" * 5000 + "}]}")
    pkg = tmp_path / "hostile.zip"
    with zipfile.ZipFile(pkg, "w") as zf:
        zf.writestr("files/a.pdf", b"x")
        zf.writestr("manifest.json", raw)
        zf.writestr("index.html", "<html></html>")
    report = verify_package(pkg)   # must report, never raise
    assert not report.ok


def test_verify_cancel_stops_promptly(tmp_path):
    data = b"z" * (2 * 1024 * 1024)
    pkg = _write_raw_package(tmp_path / "big.zip", {"files/a.pdf": data},
                             _manifest([_entry("files/a.pdf", data)]))
    calls = {"n": 0}

    def cancel():
        calls["n"] += 1
        return calls["n"] > 2

    report = verify_package(pkg, cancel=cancel)
    assert not report.ok
    assert any("لغو" in p for p in report.problems)


def test_export_long_and_dotted_names_verify_ok(tmp_path):
    with Library(tmp_path / "lib") as lib:
        for index, name in enumerate(("الف" * 160 + ".pdf", "notes...")):
            src = tmp_path / f"src-{index}.pdf"
            src.write_bytes(b"content-" + name.encode()[:8])
            import_file(lib, src, display_name=name)
        ids = [r["id"] for r in lib.conn.execute("SELECT id FROM files")]
        out = tmp_path / "names.zip"
        info = export_package(lib.conn, lib.files_dir, ids, out)
        assert info["count"] == 2
        assert verify_package(out).ok


def test_import_package_blank_overlong_fields_keeps_rest(tmp_path):
    from darspack.core.manifest import import_package
    data1, data2 = b"first", b"second"
    entries = [
        _entry("files/a.pdf", data1, name="a.pdf",
               teacher="معلم" * 200, note="یادداشت" * 3000,
               subject="ریاضی"),
        _entry("files/b.pdf", data2, name="b.pdf", subject="علوم"),
    ]
    pkg = _write_raw_package(tmp_path / "overlong.zip",
                             {"files/a.pdf": data1, "files/b.pdf": data2},
                             _manifest(entries))
    with Library(tmp_path / "receiver") as lib:
        results = import_package(lib, pkg)
        assert [r.status for r in results] == ["imported", "imported"]
        row = lib.conn.execute(
            "SELECT teacher_id, note FROM files WHERE original_name='a.pdf'"
        ).fetchone()
        assert row["teacher_id"] is None
        assert row["note"] == ""


def test_backup_catalog_swapped_from_other_backup_fails_verify(tmp_path):
    from darspack.core.backup import backup_library
    backups = []
    for tag in ("one", "two"):
        with Library(tmp_path / tag) as lib:
            src = tmp_path / f"{tag}.pdf"
            src.write_bytes(f"content-{tag}".encode())
            import_file(lib, src)
            out = tmp_path / f"backup-{tag}.zip"
            backup_library(lib, out)
            backups.append(out)
    assert verify_package(backups[0]).ok
    # Splice the other backup's catalog.db into the first backup.
    forged = tmp_path / "forged.zip"
    with zipfile.ZipFile(backups[1]) as zin:
        other_catalog = zin.read("catalog.db")
    with zipfile.ZipFile(backups[0]) as zin, \
            zipfile.ZipFile(forged, "w", zipfile.ZIP_DEFLATED) as zout:
        for info in zin.infolist():
            data = other_catalog if info.filename == "catalog.db" \
                else zin.read(info.filename)
            zout.writestr(info.filename, data)
    report = verify_package(forged)
    assert not report.ok
    assert any("هم‌خوانی" in p for p in report.problems)


def test_import_package_refuses_when_disk_cannot_hold_it(tmp_path,
                                                         monkeypatch):
    import darspack.core.manifest as manifest_mod
    from darspack.core.manifest import import_package

    class _Usage:
        total = 10 ** 12
        used = 0
        free = 1024 * 1024  # 1 MiB free everywhere

    monkeypatch.setattr(manifest_mod.shutil, "disk_usage",
                        lambda _p: _Usage())
    data = b"x" * (2 * 1024 * 1024)
    pkg = _write_raw_package(tmp_path / "big.zip", {"files/a.pdf": data},
                             _manifest([_entry("files/a.pdf", data)]))
    with Library(tmp_path / "receiver") as lib:
        with pytest.raises(ValueError, match="فضای خالی"):
            import_package(lib, pkg)


def test_deeply_nested_manifest_is_refused_without_crashing(tmp_path):
    from darspack.core.manifest import read_manifest, verify_package

    pkg = tmp_path / "nested.zip"
    payload = ("[" * 2000 + "]" * 2000).encode("ascii")
    with zipfile.ZipFile(pkg, "w") as zf:
        zf.writestr("manifest.json", payload)
    with pytest.raises(KeyError):
        read_manifest(pkg)
    assert not verify_package(pkg).ok


def test_dangerous_suffix_catches_windows_trailing_dot_and_space():
    from darspack.core.content_safety import has_dangerous_suffix

    for name in ("evil.exe", "evil.exe.", "evil.exe...", "evil.exe ",
                 "notes.pdf.exe", "run.BAT.", "a.ps1 "):
        assert has_dangerous_suffix(name), name
    assert not has_dangerous_suffix("notes.exe.pdf")
    assert not has_dangerous_suffix("...")


def test_verify_refuses_dangerous_display_name_despite_safe_member(tmp_path):
    """A manifest can set «name» independently of «path»; the importer
    derives the stored file's suffix from «name», so verify must refuse
    a safe member (files/safe.pdf) paired with «evil.exe»."""
    from darspack.core.manifest import import_package, verify_package

    data = b"MZ executable bytes"
    pkg = _write_raw_package(
        tmp_path / " disguised.zip", {"files/safe.pdf": data},
        _manifest([_entry("files/safe.pdf", data, name="evil.exe")]))
    report = verify_package(pkg)
    assert not report.ok
    with Library(tmp_path / "receiver") as lib:
        with pytest.raises(ValueError):
            import_package(lib, pkg)
        assert lib.conn.execute("SELECT COUNT(*) c FROM files").fetchone()[
            "c"] == 0


def test_package_reimport_does_not_auto_apply_subject(tmp_path):
    """Classification-first: importing the same package twice must not
    silently fill the subject of a file the user left unclassified."""
    from darspack.core.manifest import import_package

    data = b"lesson content"
    pkg = _write_raw_package(
        tmp_path / "subject.zip", {"files/a.pdf": data},
        _manifest([_entry("files/a.pdf", data, name="a.pdf",
                          subject="ریاضی", tags=["امتحان"])]))
    with Library(tmp_path / "receiver") as lib:
        first = import_package(lib, pkg)
        assert first[0].status == "imported"
        assert lib.conn.execute("SELECT subject_id FROM files").fetchone()[
            "subject_id"] is None
        second = import_package(lib, pkg)
        assert second[0].status == "duplicate"
        assert lib.conn.execute("SELECT subject_id FROM files").fetchone()[
            "subject_id"] is None
