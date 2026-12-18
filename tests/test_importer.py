"""Tests for the import pipeline (وارد کردن): dedup-at-import and crash safety."""
import os
import time
from pathlib import Path

import pytest

from darspack.core import importer
from darspack.core.importer import import_file, import_paths
from darspack.core.library import Library
from darspack.core.normalize import match_key


@pytest.fixture()
def lib(tmp_path):
    with Library(tmp_path / "lib") as library:
        yield library


@pytest.fixture()
def sample(tmp_path):
    def make(name: str, data: bytes = b"lesson-content") -> object:
        p = tmp_path / name
        p.write_bytes(data)
        return p
    return make


def test_import_creates_row_and_file(lib, sample):
    r = import_file(lib, sample("نمونه سوال ریاضی فصل 3.pdf"))
    assert r.status == "imported" and r.file_id == 1
    row = lib.conn.execute("SELECT * FROM files WHERE id=1").fetchone()
    assert row["original_name"] == "نمونه سوال ریاضی فصل 3.pdf"
    assert row["stored_name"] == "000001.pdf"
    assert (lib.files_dir / "000001.pdf").exists()
    # Filename guesses are suggestions for the classify dialog, never
    # stored values: kind/chapter stay blank until the user confirms.
    assert row["kind"] is None and row["chapter"] is None
    assert row["school_year"] is None


def test_identical_file_is_reported_as_duplicate(lib, sample):
    first = import_file(lib, sample("a.pdf"))
    again = import_file(lib, sample("b.pdf", data=b"lesson-content"))
    assert again.status == "duplicate"
    assert again.existing_id == first.file_id
    count = lib.conn.execute("SELECT COUNT(*) c FROM files").fetchone()["c"]
    assert count == 1                            # nothing re-stored


def test_duplicate_skip_is_recorded_for_saved_space(lib, sample):
    """E5: a skipped duplicate records the bytes the library never copied;
    a duplicate the user explicitly chose to keep records nothing."""
    import_file(lib, sample("a.pdf"))
    import_file(lib, sample("b.pdf"))                          # skipped
    import_file(lib, sample("c.pdf"), keep_duplicate=True)     # kept on purpose
    skips = lib.conn.execute(
        "SELECT size_bytes, original_name FROM import_skips").fetchall()
    assert len(skips) == 1
    assert skips[0]["size_bytes"] == len(b"lesson-content")
    assert skips[0]["original_name"] == "b.pdf"


def test_keep_duplicate_overrides(lib, sample):
    import_file(lib, sample("a.pdf"))
    kept = import_file(lib, sample("b.pdf", data=b"lesson-content"),
                       keep_duplicate=True)
    assert kept.status == "imported"
    count = lib.conn.execute("SELECT COUNT(*) c FROM files").fetchone()["c"]
    assert count == 2


def test_crash_mid_import_rolls_back(tmp_path, sample, monkeypatch):
    src = sample("crash.pdf")
    with Library(tmp_path / "lib") as lib:
        import darspack.core.importer as importer
        def boom(*args, **kwargs):
            raise OSError("simulated crash during rename")
        monkeypatch.setattr(importer.os, "replace", boom)
        with pytest.raises(OSError):
            import_file(lib, src)
        count = lib.conn.execute("SELECT COUNT(*) c FROM files").fetchone()["c"]
        assert count == 0                        # row rolled back
        monkeypatch.undo()

    # the leftover tmp copy is minutes old by the time a human reopens the
    # app; age it so the sweep treats it as stale, not in-flight
    for leftover in (tmp_path / "lib" / "files").glob("tmp_*"):
        old = time.time() - 3600
        os.utime(leftover, (old, old))

    # reopening sweeps the leftover tmp file, and the import now succeeds
    with Library(tmp_path / "lib") as lib:
        leftovers = list(lib.files_dir.glob("tmp_*"))
        assert leftovers == []
        assert import_file(lib, src).status == "imported"


def test_import_folder_recursively(lib, tmp_path):
    folder = tmp_path / "from-telegram"
    (folder / "sub").mkdir(parents=True)
    (folder / "1.pdf").write_bytes(b"one")
    (folder / "sub" / "2.pdf").write_bytes(b"two")
    results = import_paths(lib, [folder])
    assert [r.status for r in results] == ["imported", "imported"]
    assert {r.path.name for r in results} == {"1.pdf", "2.pdf"}


# --- the flag-only contract, catalog stamping, and dormant parameters ----

def test_original_file_is_never_touched(lib, sample):
    # the flagship rule: files are COPIED into the library — the source
    # keeps its exact bytes and modification time afterwards
    src = sample("قیمت‌مند.pdf", b"precious bytes")
    before = (src.stat().st_mtime_ns, src.read_bytes())
    import_file(lib, src)
    assert src.exists()
    assert (src.stat().st_mtime_ns, src.read_bytes()) == before


def test_same_batch_duplicate_is_detected(lib, tmp_path):
    # dedup works WITHIN one batch too, not only against the old catalog
    a = tmp_path / "a.pdf"
    a.write_bytes(b"same-bytes")
    b = tmp_path / "b.pdf"
    b.write_bytes(b"same-bytes")
    results = import_paths(lib, [a, b])
    assert [r.status for r in results] == ["imported", "duplicate"]


def test_batch_survives_a_missing_file(lib, tmp_path):
    a = tmp_path / "ok.pdf"
    a.write_bytes(b"data")
    results = import_paths(lib, [a, tmp_path / "gone.pdf"])
    assert [r.status for r in results] == ["imported", "error"]


def test_catalog_stamps_match_key_and_school_year(lib, sample):
    # search and dedup depend on the match-key stamp written at import
    # time — this file name is typed with Arabic ك and ي on purpose.
    # The school year is a guess until confirmed, so it stays blank.
    name = "كاربرگ فيزيك.pdf"
    import_file(lib, sample(name))
    row = lib.conn.execute("SELECT name_norm, school_year FROM files").fetchone()
    assert row["name_norm"] == match_key(name)
    assert row["school_year"] is None


def test_display_name_drives_catalog_and_suggestion(lib, tmp_path):
    # web uploads arrive as random-named temp files; the catalog name and
    # the suggestion must come from the display name, not the temp name
    tmp = tmp_path / "upload-a1b2c3"
    tmp.write_bytes(b"phone upload")
    r = import_file(lib, tmp, display_name="کاربرگ فیزیک فصل 2.pdf")
    assert r.status == "imported"
    row = lib.conn.execute(
        "SELECT original_name, name_norm, kind, chapter FROM files").fetchone()
    assert row["original_name"] == "کاربرگ فیزیک فصل 2.pdf"
    assert row["name_norm"] == match_key("کاربرگ فیزیک فصل 2.pdf")
    # the filename suggestion is not stored; the classify dialog
    # pre-fills from it and only a confirmed save writes values
    assert row["kind"] is None and row["chapter"] is None


def test_meta_overrides_suggestions(lib, sample):
    # known quirk (⚖️): the `meta` parameter is a tested-but-dormant API —
    # no caller passes it today. Kept and pinned here so a decision to
    # remove it (simpler surface to defend) is made on purpose.
    import_file(lib, sample("ناشناخته.pdf"),
                meta={"chapter": 9, "kind": "جزوه",
                      "school_year": "1400-1401"})
    row = lib.conn.execute(
        "SELECT chapter, kind, school_year FROM files").fetchone()
    assert row["chapter"] == 9 and row["kind"] == "جزوه"
    assert row["school_year"] == "1400-1401"


def test_reopen_sweeps_orphans_but_keeps_real_files(tmp_path, sample):
    # sweep_orphans reconciles files/ with the catalog after a crash: a
    # tmp_* leftover AND a numbered file whose row rolled back are both
    # deleted on purpose — the catalog is the source of truth
    src = sample("سالم.pdf")
    with Library(tmp_path / "lib") as lib:
        import_file(lib, src)
        real = lib.files_dir / "000001.pdf"
        assert real.exists()
        (lib.files_dir / "tmp_7.pdf").write_bytes(b"tmp leftover")
        (lib.files_dir / "999999.pdf").write_bytes(b"orphan of a rolled-back row")
        # both leftovers must be stale for the sweep to touch them: a
        # fresh tmp_* or numbered file may be an in-flight import from
        # another process whose row has not committed yet
        old = time.time() - 3600
        os.utime(lib.files_dir / "tmp_7.pdf", (old, old))
        os.utime(lib.files_dir / "999999.pdf", (old, old))

    with Library(tmp_path / "lib") as lib:
        assert not (lib.files_dir / "tmp_7.pdf").exists()
        # an orphaned numbered file is not deleted silently: it is
        # moved to .trash with a log record
        assert not (lib.files_dir / "999999.pdf").exists()
        assert (lib.files_dir / ".trash" / "999999.pdf").exists()
        assert real.exists() and real.read_bytes() == b"lesson-content"


# --- C4: the duplicate message names the twin ------------------------------

def test_duplicate_message_names_the_existing_file(lib, sample):
    first = import_file(lib, sample("جزوه ریاضی فصل 3.pdf"))
    again = import_file(lib, sample("دانلود (1).pdf", data=b"lesson-content"))
    assert again.status == "duplicate"
    assert first.file_id == 1
    assert "جزوه ریاضی فصل 3.pdf" in again.message_fa
    assert "تکرار" in again.message_fa


# --- lesson storage + the A5 prefill contract ------------------------------

def test_lesson_suggestion_is_stored(lib, sample):
    # «درس» is parsed like «فصل» but lands in its OWN column (design
    # decision 2026-10-24: a file may have درس, فصل, both, or neither).
    # A filename guess alone is never stored: both stay blank until
    # the user confirms in the classify dialog.
    import_file(lib, sample("فارسی درس 3.pdf"))
    row = lib.conn.execute("SELECT chapter, lesson FROM files").fetchone()
    assert row["lesson"] is None and row["chapter"] is None


def test_meta_lesson_override(lib, sample):
    import_file(lib, sample("ناشناخته.pdf"), meta={"lesson": 7})
    row = lib.conn.execute("SELECT lesson FROM files").fetchone()
    assert row["lesson"] == 7


def test_manifest_subject_tags_are_prefill_only(lib, sample):
    # A5 contract: subject/tags from a درس‌پک manifest must NEVER be
    # stored — they ride back on the result for the classify dialog
    r = import_file(lib, sample("جزوه فیزیک.pdf"),
                    meta={"kind": "جزوه", "chapter": 2, "lesson": 1,
                          "school_year": "1404-1405",
                          "subject": "فیزیک", "tags": ["امتحانی"]})
    assert r.status == "imported"
    row = lib.conn.execute(
        "SELECT subject_id, kind, chapter, lesson, school_year FROM files"
    ).fetchone()
    assert row["subject_id"] is None            # never auto-applied
    assert row["kind"] == "جزوه" and row["chapter"] == 2 and row["lesson"] == 1
    assert row["school_year"] == "1404-1405"
    assert r.prefill == {"subject": "فیزیک", "tags": ["امتحانی"]}


def test_prefill_is_none_for_ordinary_imports(lib, sample):
    r = import_file(lib, sample("فقط-نام.pdf"))
    assert r.prefill is None


def test_duplicate_of_package_file_still_carries_prefill(lib, sample):
    import_file(lib, sample("اول.pdf"),
                meta={"subject": "فیزیک", "tags": ["امتحانی"]})
    again = import_file(lib, sample("دوم.pdf", data=b"lesson-content"),
                        meta={"subject": "فیزیک", "tags": ["امتحانی"]})
    assert again.status == "duplicate"
    assert again.prefill == {"subject": "فیزیک", "tags": ["امتحانی"]}


def test_import_zero_byte_file(lib, sample):
    r = import_file(lib, sample("خالی.pdf", data=b""))
    assert r.status == "imported"
    row = lib.conn.execute("SELECT size_bytes, sha256 FROM files WHERE id=?", (r.file_id,)).fetchone()
    assert row["size_bytes"] == 0
    assert row["sha256"] == "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"


def test_import_file_without_extension(lib, sample):
    r = import_file(lib, sample("جزوه_بدون_پسوند", data=b"content"))
    assert r.status == "imported"
    row = lib.conn.execute("SELECT stored_name, original_name FROM files WHERE id=?", (r.file_id,)).fetchone()
    assert row["original_name"] == "جزوه_بدون_پسوند"
    assert row["stored_name"] == f"{r.file_id:06d}"
    assert (lib.files_dir / row["stored_name"]).exists()


def test_import_nonexistent_file_returns_error_result(lib, tmp_path):
    r = import_file(lib, tmp_path / "nonexistent.pdf")
    assert r.status == "error"
    assert "پیدا نشد" in r.message_fa


def test_import_paths_empty(lib, tmp_path):
    empty_dir = tmp_path / "empty_folder"
    empty_dir.mkdir()
    assert import_paths(lib, []) == []
    assert import_paths(lib, [empty_dir]) == []

# --- H1: the copy must not hold the write lock ---------------------------

def test_copy_does_not_hold_the_write_lock(lib, sample, monkeypatch):
    """H1: while the file copy runs, another connection can still write —
    this is the phone-upload case: a second writer used to fail with
    'database is locked' because the copy ran inside the transaction.
    The copy is faked slow (1 s); the probe connection only waits 0.5 s,
    so it only succeeds if no lock is held during the copy."""
    import sqlite3
    import time
    import darspack.core.importer as importer
    src = sample("slow.pdf", b"y" * 4096)
    real_copy2 = importer.shutil.copy2
    wrote = []

    def slow_copy(s, d, *a, **k):
        time.sleep(1.0)  # a big file's copy takes real time
        other = sqlite3.connect(str(lib.db_path), timeout=0.5)
        try:
            other.execute(
                "INSERT INTO activity_log(ts, action, detail)"
                " VALUES ('t', 'probe', 'x')")
            other.commit()
            wrote.append(True)
        finally:
            other.close()
        return real_copy2(s, d, *a, **k)

    monkeypatch.setattr(importer.shutil, "copy2", slow_copy)
    r = import_file(lib, src)
    assert r.status == "imported"
    assert wrote == [True]


def test_concurrent_same_content_imports_yield_one_row(tmp_path, monkeypatch):
    """M2: two imports of the same content at the same moment must not
    create two rows — one wins, the other reports duplicate. The copy
    is faked slow so both threads are inside the import at once."""
    import threading
    import time
    import darspack.core.importer as importer
    root = tmp_path / "lib"
    a = tmp_path / "a.pdf"
    a.write_bytes(b"same-content")
    b = tmp_path / "b.pdf"
    b.write_bytes(b"same-content")
    lib_a = Library(root).open()
    lib_b = Library(root).open()
    real_copy2 = importer.shutil.copy2

    def slow_copy(s, d, *a, **k):
        time.sleep(0.05)  # widen the race: both threads copy at once
        return real_copy2(s, d, *a, **k)

    monkeypatch.setattr(importer.shutil, "copy2", slow_copy)
    barrier = threading.Barrier(2)
    results, errors = [], []

    def worker(lib, src):
        try:
            barrier.wait(timeout=10)
            results.append(import_file(lib, src))
        except Exception as exc:  # noqa: BLE001 — collected, asserted below
            errors.append(exc)

    t1 = threading.Thread(target=worker, args=(lib_a, a))
    t2 = threading.Thread(target=worker, args=(lib_b, b))
    try:
        t1.start()
        t2.start()
        t1.join(timeout=15)
        t2.join(timeout=15)
        assert not t1.is_alive() and not t2.is_alive()
    finally:
        lib_a.close()
        lib_b.close()
    assert errors == []
    assert sorted(r.status for r in results) == ["duplicate", "imported"]
    with Library(root) as lib:
        count = lib.conn.execute("SELECT COUNT(*) c FROM files").fetchone()["c"]
    assert count == 1


def test_import_after_trash_restore_does_not_overwrite_restored_file(lib, sample):
    """Restoring 000002.pdf into an empty files table assigns it id=1,
    so the next import gets id=2 and MUST pick a non-colliding stored_name
    instead of overwriting files/000002.pdf."""
    r1 = import_file(lib, sample("first.pdf", data=b"FIRST-BYTES"))
    r2 = import_file(lib, sample("second.pdf", data=b"SECOND-BYTES"))
    t1 = lib.move_to_trash(r1.file_id)
    t2 = lib.move_to_trash(r2.file_id)
    assert t1["trash_name"] == "000001.pdf"

    restored = lib.restore_trash_file(t2["trash_name"])
    assert restored["id"] == 1
    assert restored["stored_name"] == "000002.pdf"

    r3 = import_file(lib, sample("third.pdf", data=b"THIRD-BYTES"))
    assert r3.status == "imported"
    assert r3.file_id == 2
    row3 = lib.conn.execute("SELECT stored_name FROM files WHERE id=2").fetchone()
    assert row3["stored_name"] != "000002.pdf"
    assert (lib.files_dir / "000002.pdf").read_bytes() == b"SECOND-BYTES"
    assert (lib.files_dir / row3["stored_name"]).read_bytes() == b"THIRD-BYTES"


def test_import_file_unknown_manifest_kind_and_none_path(lib, sample):
    assert import_file(lib, None).status == "error"
    res = import_file(lib, sample("جزوه جدید.pdf"), meta={"kind": "badkind"})
    assert res.status == "imported"
    row = lib.conn.execute("SELECT kind FROM files WHERE id=?", (res.file_id,)).fetchone()
    # an unknown manifest kind is dropped, and the filename guess is
    # not stored either: kind stays blank until confirmed
    assert row["kind"] is None


def test_import_paths_skips_unreadable_subdirs(lib, tmp_path, monkeypatch):
    from darspack.core import importer

    folder = tmp_path / "mixed"
    folder.mkdir()
    ok_file = folder / "ok.pdf"
    ok_file.write_bytes(b"ok")

    real_walk = importer.os.walk

    def flaky_walk(root, onerror=None, **kwargs):
        if onerror is not None:
            onerror(PermissionError("denied"))
        yield from real_walk(root, onerror=onerror, **kwargs)

    monkeypatch.setattr(importer.os, "walk", flaky_walk)
    results = import_paths(lib, [folder, None])
    assert len(results) == 1 and results[0].status == "imported"


# --- crash-audit regressions (2026-11-28) -----------------------------------

def test_hostile_manifest_meta_cannot_crash_the_import(lib, sample):
    """A hand-edited or hostile package manifest can carry any JSON
    value. None of these shapes may raise: non-iterable tags, dict/list
    chapter values, ints beyond SQLite's 64-bit range."""
    src = sample("hostile-meta.pdf", b"hostile-meta")

    r = import_file(lib, src, meta={"tags": 5, "subject": "ریاضی"})
    assert r.status == "imported"
    assert r.prefill == {"subject": "ریاضی", "tags": []}

    r = import_file(lib, sample("hostile-meta-2.pdf", b"hostile-meta-2"),
                    meta={"chapter": {"a": 1}, "lesson": [1, 2],
                          "school_year": 1405})
    assert r.status == "imported"
    row = lib.conn.execute(
        "SELECT chapter, lesson, school_year FROM files WHERE id=?",
        (r.file_id,)).fetchone()
    assert row["chapter"] is None and row["lesson"] is None
    assert row["school_year"] is None or isinstance(row["school_year"], str)

    r = import_file(lib, sample("hostile-meta-3.pdf", b"hostile-meta-3"),
                    meta={"chapter": 10 ** 30, "lesson": -5})
    assert r.status == "imported"
    row = lib.conn.execute(
        "SELECT chapter, lesson FROM files WHERE id=?",
        (r.file_id,)).fetchone()
    assert row["chapter"] is None and row["lesson"] is None


def test_copy_failure_is_an_error_result_not_a_raise(lib, sample, monkeypatch):
    """Disk full / vanished source between hashing and copying must come
    back as an 'error' ImportResult — the web upload and MCP paths call
    import_file directly and must not see a raw OSError."""
    src = sample("copy-fail.pdf", b"copy-fail")

    def no_space(src_path, dst_path):
        raise OSError("No space left on device")

    monkeypatch.setattr(importer.shutil, "copy2", no_space)
    r = import_file(lib, src)
    assert r.status == "error"
    assert "OSError" in r.message_fa
    # nothing was left behind: no tmp file, no row
    assert not list(lib.files_dir.glob("tmp_*"))
    assert lib.conn.execute("SELECT COUNT(*) c FROM files").fetchone()["c"] == 0


def test_vanishing_source_is_an_error_result(lib, sample, monkeypatch):
    """A source that vanishes (or is locked) between is_file() and the
    stat/hash used to raise out of import_file."""
    src = sample("vanish.pdf", b"vanish")
    real_stat = type(src).stat

    def gone_stat(self, *a, **kw):
        raise FileNotFoundError("vanished")

    import pathlib
    monkeypatch.setattr(pathlib.Path, "stat", gone_stat)
    try:
        r = import_file(lib, src)
    finally:
        monkeypatch.setattr(pathlib.Path, "stat", real_stat)
    assert r.status == "error"


# --- error-surface edges -------------------------------------------------------

def test_import_file_rejects_blank_string_source(lib):
    # the web/API layer can hand over "" or "   " — same treatment as None
    for bad in ("", "   "):
        r = import_file(lib, bad)
        assert r.status == "error" and r.file_id is None
    assert lib.conn.execute(
        "SELECT COUNT(*) c FROM files").fetchone()["c"] == 0


def test_import_paths_survives_a_raising_import(lib, tmp_path, monkeypatch):
    """The `except Exception` arm of import_paths: a locked source (another
    program holds it open) makes shutil.copy2 raise — one bad file must
    become an error RESULT, not abort the batch."""
    import shutil as _shutil

    from darspack.core import importer

    ok = tmp_path / "ok.pdf"
    ok.write_bytes(b"fine")
    locked = tmp_path / "locked.pdf"
    locked.write_bytes(b"locked")
    after = tmp_path / "after.pdf"
    after.write_bytes(b"after")

    real_copy2 = _shutil.copy2

    def flaky_copy2(src, dst, **kw):
        if Path(src).name == "locked.pdf":
            raise PermissionError("open in another program")
        return real_copy2(src, dst, **kw)

    monkeypatch.setattr(importer.shutil, "copy2", flaky_copy2)
    results = import_paths(lib, [ok, locked, after])
    assert [r.status for r in results] == ["imported", "error", "imported"]
    assert results[1].message_fa.endswith("PermissionError")
    assert results[1].path == locked
    assert lib.conn.execute(
        "SELECT COUNT(*) c FROM files").fetchone()["c"] == 2


def test_import_file_progress_reaches_hashing(lib, sample):
    # the import dialog bar is driven by the hashing progress pass-through
    seen = []
    r = import_file(lib, sample("progress.pdf", data=b"z" * 500),
                    progress=lambda done, total: seen.append((done, total)))
    assert r.status == "imported"
    assert seen and seen[-1] == (500, 500)
    assert seen == sorted(seen)


def test_import_file_display_name_with_path_separator(lib, sample):
    """A display_name containing «/» (a bad manifest name) is stored as the
    user gave it — the catalog keeps original text verbatim; the stored
    disk name is always the internal numbered name, so nothing escapes."""
    src = sample("tmp_src.pdf")
    r = import_file(lib, src, display_name="a/b.pdf")
    assert r.status == "imported"
    row = lib.conn.execute(
        "SELECT original_name, stored_name FROM files WHERE id=?",
        (r.file_id,)).fetchone()
    assert row["original_name"] == "a/b.pdf"
    assert row["stored_name"].startswith("0000")   # internal, no slash


# (test_import_paths_blank_string_becomes_error was removed with the
# 2026-11-28 fix: blank/whitespace strings are now SKIPPED by iter_files
# instead of erroring — see test_blank_string_in_batch_is_skipped)


def test_blank_string_in_batch_is_skipped(lib, monkeypatch):
    """A blank string used to normalize to Path('.') and silently walk the
    WHOLE current working directory into the import (found by the
    2026-11-28 audit — the quirk test once vacuumed the repo). Fixed:
    blank strings are skipped like None, in both the string and the
    stripped-whitespace sense."""
    from darspack.core import importer

    seen = []

    def fake_walk(root, onerror=None, **kwargs):
        seen.append(Path(root))
        return iter(())

    monkeypatch.setattr(importer.os, "walk", fake_walk)
    results = import_paths(lib, ["", "   ", None])
    assert results == []                     # nothing imported, nothing walked
    assert seen == []
# --- opt-in content detection (off by default) -----------------------------

def test_detection_stores_confident_fields_but_never_the_subject(lib, tmp_path):
    src = tmp_path / "IMG_0042.txt"
    src.write_text("جزوه ریاضی نهم فصل ۳", encoding="utf-8")
    result = import_file(lib, src, detect=True)
    assert result.status == "imported"
    assert result.prefill["subject"] == "ریاضی"
    assert result.prefill["chapter"] == 3
    assert result.prefill["source"] == "content"
    row = lib.conn.execute("SELECT * FROM files").fetchone()
    assert row["subject_id"] is None      # pre-fill only — the core rule
    assert row["chapter"] == 3            # P0.3: content-confirmed, stored


def test_manifest_chapter_beats_stored_detection(lib, tmp_path):
    src = tmp_path / "IMG_0046.txt"
    src.write_text("جزوه ریاضی نهم فصل ۳", encoding="utf-8")
    import_file(lib, src, meta={"chapter": 5}, detect=True)
    row = lib.conn.execute("SELECT * FROM files").fetchone()
    assert row["chapter"] == 5


def test_filename_only_detection_is_not_promoted(lib, tmp_path):
    from darspack.core import importer

    detected = {"chapter": 4, "lesson": None, "kind": None,
                "source": "filename",
                "field_confidence": {"chapter": 0.50}}
    assert importer._confident_fields(detected) == {}
    detected["field_confidence"]["chapter"] = 0.75
    assert importer._confident_fields(detected) == {"chapter": 4}


def test_detection_is_off_unless_asked(lib, tmp_path):
    src = tmp_path / "IMG_0043.txt"
    src.write_text("جزوه ریاضی نهم فصل ۳", encoding="utf-8")
    result = import_file(lib, src)
    assert result.prefill is None


def test_detection_with_no_match_leaves_no_prefill(lib, tmp_path):
    src = tmp_path / "IMG_0044.txt"
    src.write_text("این یک یادداشت کوتاه است", encoding="utf-8")
    result = import_file(lib, src, detect=True)
    assert result.prefill is None


def test_manifest_subject_beats_detection(lib, tmp_path):
    """Authored package data wins; detection only fills the gaps."""
    src = tmp_path / "IMG_0045.txt"
    src.write_text("جزوه ریاضی نهم فصل ۳", encoding="utf-8")
    result = import_file(lib, src, meta={"subject": "فیزیک"}, detect=True)
    assert result.prefill["subject"] == "فیزیک"
    assert result.prefill["chapter"] == 3


def test_detection_failure_never_fails_the_import(lib, tmp_path, monkeypatch):
    from darspack.core import detect as detect_mod

    def boom(_path):
        raise RuntimeError("parser exploded")

    monkeypatch.setattr(detect_mod, "sample_text", boom)
    src = tmp_path / "safe.txt"
    src.write_text("جزوه ریاضی", encoding="utf-8")
    result = import_file(lib, src, detect=True)
    assert result.status == "imported"
    assert result.prefill is None


def test_first_file_of_a_default_subject_is_recognised_in_a_used_library(tmp_path):
    from darspack.core.library import Library
    from darspack.core.importer import _subject_names
    lib = Library(tmp_path / 'lib').open()
    lib.conn.execute("INSERT INTO subjects(name, normalized) VALUES ('فیزیک', 'فیزیک')")
    names = _subject_names(lib.conn)
    assert 'فیزیک' in names and 'ریاضی' in names

