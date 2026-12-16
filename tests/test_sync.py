"""Tests for the sync manifest + diff (سنکرون)."""
from darspack.core.importer import import_file
from darspack.core.library import Library
from darspack.web.sync import catalog_manifest, diff


def test_diff_symmetry_and_rename_detection():
    ours = {"S1": {"name": "a.pdf"}, "S2": {"name": "b.pdf"}}
    theirs = {"S1": {"name": "a-old.pdf"}, "S3": {"name": "c.pdf"}}
    d = diff(ours, theirs)
    assert d["missing_on_theirs"] == ["S2"]    # they can fetch it from us
    assert d["missing_on_ours"] == ["S3"]      # we can fetch it from them
    assert d["same_content_different_name"] == ["S1"]


def test_diff_identical_manifests_is_empty():
    m = {"S1": {"name": "a.pdf"}}
    assert diff(m, m) == {"missing_on_theirs": [], "missing_on_ours": [],
                          "same_content_different_name": []}


# --- core-algorithm safety net: entry contents, degenerate diffs, and the
# --- whole-module path the server actually uses --------------------------

def test_manifest_entries_carry_name_and_size(tmp_path):
    with Library(tmp_path / "lib") as lib:
        for i, name in enumerate(("a.pdf", "b.pdf")):
            p = tmp_path / name
            p.write_bytes(f"bytes-{i}".encode())
            import_file(lib, p)
        m = catalog_manifest(lib.conn)
        assert len(m) == 2                     # one entry per distinct content
        assert {e["name"] for e in m.values()} == {"a.pdf", "b.pdf"}
        assert {e["size"] for e in m.values()} == {len("bytes-0"), len("bytes-1")}


def test_manifest_groups_same_content_into_one_entry(tmp_path):
    # (merged with the old test_manifest_groups_by_content) known quirk (⚖️):
    # with two names for the same bytes, catalog_manifest keeps ONE entry per
    # sha256 and its name is whichever row the GROUP BY returns —
    # deliberately not pinned to a specific name. Fine for diff
    # semantics; the rewrite should make the choice deterministic.
    with Library(tmp_path / "lib") as lib:
        for name in ("first.pdf", "second.pdf"):
            p = tmp_path / name
            p.write_bytes(b"same")
            import_file(lib, p)
        m = catalog_manifest(lib.conn)
        assert len(m) == 1
        assert next(iter(m.values()))["name"] in {"first.pdf", "second.pdf"}


def test_diff_with_empty_sides():
    m = {"S1": {"name": "a.pdf"}, "S2": {"name": "b.pdf"}}
    assert diff({}, {}) == {"missing_on_theirs": [], "missing_on_ours": [],
                            "same_content_different_name": []}
    d = diff(m, {})                            # they have nothing at all
    assert d["missing_on_theirs"] == ["S1", "S2"]   # sorted shas
    assert d["missing_on_ours"] == []
    assert d["same_content_different_name"] == []


def test_diff_between_two_real_libraries(tmp_path):
    # the end-to-end guard: build two libraries the way two students would
    # have them, then diff their catalogs. B has one file we lack, one we
    # have that they lack, and one renamed copy of ours.
    with Library(tmp_path / "a") as lib_a, Library(tmp_path / "b") as lib_b:
        x = tmp_path / "a.pdf"
        x.write_bytes(b"content-x")
        y = tmp_path / "b.pdf"
        y.write_bytes(b"content-y")
        import_file(lib_a, x)
        import_file(lib_a, y)
        z = tmp_path / "c.pdf"
        z.write_bytes(b"content-z")
        y2 = tmp_path / "b-renamed.pdf"
        y2.write_bytes(b"content-y")
        import_file(lib_b, z)
        import_file(lib_b, y2)

        d = diff(catalog_manifest(lib_a.conn), catalog_manifest(lib_b.conn))
        assert len(d["missing_on_theirs"]) == 1      # a.pdf
        assert len(d["missing_on_ours"]) == 1        # c.pdf
        assert len(d["same_content_different_name"]) == 1   # b.pdf = b-renamed.pdf


def _classify(lib, file_id, subject=None, **fields):
    """Set catalog fields directly (the importer never stores a subject,
    so a classified row is made the way the classify dialog makes it)."""
    conn = lib.conn
    if subject:
        from darspack.core import db
        sid = db.get_or_create(conn, "subjects", subject)
        conn.execute("UPDATE files SET subject_id=? WHERE id=?",
                     (sid, file_id))
    for key, value in fields.items():
        conn.execute(f"UPDATE files SET {key}=? WHERE id=?", (value, file_id))
    conn.commit()


def test_sync_manifest_carries_metadata_and_groups_by_content(tmp_path):
    from darspack.web.sync import SYNC_FORMAT, sync_manifest
    with Library(tmp_path / "lib") as lib:
        p = tmp_path / "a.pdf"
        p.write_bytes(b"same-bytes")
        res = import_file(lib, p)
        _classify(lib, res.file_id, subject="ریاضی", chapter=3,
                  kind="جزوه", note="یادداشت")
        # a duplicate row (same content, other name, no metadata)
        p2 = tmp_path / "a-copy.pdf"
        p2.write_bytes(b"same-bytes")
        import_file(lib, p2, keep_duplicate=True)
        m = sync_manifest(lib.conn)
        assert m["format"] == SYNC_FORMAT and m["version"] == 1
        assert len(m["files"]) == 1              # one transfer unit
        entry = m["files"][0]
        assert entry["subject"] == "ریاضی"       # the canonical row's metadata
        assert entry["chapter"] == 3 and entry["kind"] == "جزوه"
        assert entry["note"] == "یادداشت"
        assert entry["available"] is True and entry["id"]


def test_sync_manifest_includes_tag_names(tmp_path):
    # Regression: the tags query returns (file_id, name) — indexing the
    # wrong column fed an int file_id to match_key and crashed the
    # manifest on any library that has tagged files.
    from darspack.core import db
    from darspack.web.sync import sync_manifest
    with Library(tmp_path / "lib") as lib:
        p = tmp_path / "tagged.pdf"
        p.write_bytes(b"tagged-bytes")
        res = import_file(lib, p)
        with lib.conn:
            tag_id = db.get_or_create(lib.conn, "tags", "مهم")
            lib.conn.execute(
                "INSERT INTO file_tags(file_id, tag_id) VALUES (?,?)",
                (res.file_id, tag_id))
        m = sync_manifest(lib.conn)
        assert m["files"][0]["tags"] == ["مهم"]


def test_sync_manifest_trashed_entries_are_flagged_and_deduped(tmp_path):
    from darspack.web.sync import sync_manifest
    with Library(tmp_path / "lib") as lib:
        p = tmp_path / "gone.pdf"
        p.write_bytes(b"gone-bytes")
        res = import_file(lib, p)
        lib.move_to_trash(res.file_id)
        trashed = lib.list_trash()
        m = sync_manifest(lib.conn, trashed)
        assert m["files"] == []
        assert len(m["trashed"]) == 1
        assert m["trashed"][0]["name"] == "gone.pdf"
        assert len(m["trashed"][0]["sha256"]) == 64


def test_plan_fill_only_fills_blanks_and_unions_tags():
    from darspack.web.sync import plan_fill
    local = {"subject": "ریاضی", "chapter": None, "lesson": 2,
             "kind": "جزوه", "school_year": None, "note": "", "tags": ["الف"]}
    remote = {"subject": "علوم", "chapter": 4, "lesson": 2,
              "kind": "جزوه", "school_year": "1405-1406",
              "note": "یادداشت تازه", "tags": ["الف", "ب"]}
    plan = plan_fill(local, remote)
    assert plan["fill"] == {"chapter": 4, "school_year": "1405-1406",
                            "note": "یادداشت تازه"}
    assert plan["new_tags"] == ["ب"]
    assert plan["conflicts"] == ["subject"]


def test_plan_fill_normalized_equals_are_not_conflicts():
    from darspack.web.sync import plan_fill
    local = {"subject": "ریاضی", "kind": "نمونه\u200cسوال", "tags": []}
    remote = {"subject": "رياضي", "kind": "نمونه سوال"}   # Arabic ي, space
    plan = plan_fill(local, remote)
    assert plan["conflicts"] == []
    assert plan["fill"] == {}


def test_clean_sync_meta_rejects_hostile_values():
    from darspack.web.sync import clean_sync_meta
    clean = clean_sync_meta({"subject": 42, "chapter": True,
                             "lesson": 10 ** 40, "kind": "executable",
                             "school_year": ["x"], "note": None,
                             "tags": "not-a-list"})
    assert clean == {"subject": None, "chapter": None, "lesson": None,
                     "kind": None, "school_year": None, "note": "",
                     "tags": []}


def test_apply_fill_updates_all_duplicate_rows(tmp_path):
    """Duplicate rows share bytes, not identity: the fill lands on the
    canonical row only (here the lowest id, both rows being equally
    complete), and its twin is left untouched."""
    from darspack.web.sync import apply_fill
    with Library(tmp_path / "lib") as lib:
        p = tmp_path / "a.pdf"
        p.write_bytes(b"dup-bytes")
        r1 = import_file(lib, p)
        p2 = tmp_path / "b.pdf"
        p2.write_bytes(b"dup-bytes")
        r2 = import_file(lib, p2, keep_duplicate=True)
        sha = lib.conn.execute(
            "SELECT sha256 FROM files WHERE id=?",
            (r1.file_id,)).fetchone()[0]
        result = apply_fill(lib.conn, sha, {
            "subject": "علوم", "chapter": 2, "tags": ["مهم"]})
        assert result["rows"] == 1
        assert result["file_id"] == r1.file_id
        assert "subject" in result["applied"]
        row = lib.conn.execute(
            """SELECT s.name sn, f.chapter FROM files f
               LEFT JOIN subjects s ON s.id=f.subject_id
               WHERE f.id=?""", (r1.file_id,)).fetchone()
        assert (row["sn"], row["chapter"]) == ("علوم", 2)
        twin = lib.conn.execute(
            """SELECT s.name sn, f.chapter FROM files f
               LEFT JOIN subjects s ON s.id=f.subject_id
               WHERE f.id=?""", (r2.file_id,)).fetchone()
        assert twin["sn"] is None and twin["chapter"] is None


def test_apply_fill_never_overwrites_and_reports_conflict(tmp_path):
    from darspack.web.sync import apply_fill
    with Library(tmp_path / "lib") as lib:
        p = tmp_path / "a.pdf"
        p.write_bytes(b"keep-mine")
        res = import_file(lib, p)
        _classify(lib, res.file_id, subject="ریاضی")
        sha = lib.conn.execute(
            "SELECT sha256 FROM files WHERE id=?",
            (res.file_id,)).fetchone()[0]
        result = apply_fill(lib.conn, sha, {"subject": "علوم"})
        assert result["applied"] == []
        assert result["conflicts"] == ["subject"]
        name = lib.conn.execute(
            """SELECT s.name sn FROM files f JOIN subjects s
               ON s.id=f.subject_id WHERE f.id=?""",
            (res.file_id,)).fetchone()["sn"]
        assert name == "ریاضی"


def test_apply_full_meta_stores_subject_note_and_tags(tmp_path):
    from darspack.web.sync import apply_full_meta
    with Library(tmp_path / "lib") as lib:
        p = tmp_path / "a.pdf"
        p.write_bytes(b"full-meta")
        res = import_file(lib, p)
        out = apply_full_meta(lib.conn, res.file_id, {
            "subject": "زبان انگلیسی", "note": "نکته", "tags": ["لغت"]})
        assert sorted(out["applied"]) == ["note", "subject", "tags"]
        row = lib.conn.execute(
            """SELECT s.name sn, f.note FROM files f
               LEFT JOIN subjects s ON s.id=f.subject_id WHERE f.id=?""",
            (res.file_id,)).fetchone()
        assert (row["sn"], row["note"]) == ("زبان انگلیسی", "نکته")


def test_diff_accepts_the_simple_sha_to_name_shape(tmp_path):
    """The docstring's own vocabulary allows {sha256: name} maps; the old
    .get() call crashed with AttributeError on them."""
    ours = {"a" * 64: "a.pdf"}
    theirs = {"a" * 64: "a-renamed.pdf", "b" * 64: "b.pdf"}
    d = diff(ours, theirs)
    assert d["missing_on_theirs"] == []
    assert d["missing_on_ours"] == ["b" * 64]
    assert d["same_content_different_name"] == ["a" * 64]
