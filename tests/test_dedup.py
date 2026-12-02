"""Tests for duplicate/conflict detection (R1/R2/R3) against the labelled
synthetic test set — the same set the benchmark measures."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "eval"))
from make_testset import make_testset  # noqa: E402

from darspack.core.dedup import (  # noqa: E402
    duplicate_groups, likely_versions, rename_hints, strip_version_noise,
    version_conflicts,
)
from darspack.core.normalize import match_key  # noqa: E402
from darspack.core.importer import import_paths  # noqa: E402
from darspack.core.library import Library  # noqa: E402


@pytest.fixture(scope="module")
def built_with_dups(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("dedup-dups")
    labels = make_testset(tmp / "set", count=20, seed=42)
    lib = Library(tmp / "lib").open()
    import_paths(lib, [tmp / "set"], keep_duplicates=True)
    yield lib, labels
    lib.close()


@pytest.fixture(scope="module")
def built_no_dups(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("dedup-nodups")
    labels = make_testset(tmp / "set", count=20, seed=42)
    lib = Library(tmp / "lib").open()
    import_paths(lib, [tmp / "set"], keep_duplicates=False)
    yield lib, labels
    lib.close()


def test_r1_finds_exactly_the_planted_duplicates(built_with_dups):
    lib, labels = built_with_dups
    planted = {tuple(sorted(pair)) for pair in labels["duplicates"]}
    found = set()
    for g in duplicate_groups(lib.conn):
        names = sorted(r["original_name"] for r in g.rows)
        found.add(tuple(names))
    assert found == planted                    # no false positives either


def test_r2_finds_exactly_the_planted_conflicts(built_with_dups):
    lib, labels = built_with_dups
    planted = {Path(pair[0]).name for pair in labels["conflicts"]}
    found = {Path(g.rows[0]["original_name"]).name
             for g in version_conflicts(lib.conn)}
    assert found == planted


def test_default_import_leaves_no_duplicates(built_no_dups):
    lib, labels = built_no_dups
    planted = {tuple(sorted(pair)) for pair in labels["duplicates"]}
    assert planted                             # the set does contain plants
    assert duplicate_groups(lib.conn) == []    # …but import-time dedup removed them


# --- core-algorithm safety net: the empty case, spelling interaction,
# --- and the flag-only rule from both sides -----------------------------

def test_empty_library_has_no_groups(tmp_path):
    lib = Library(tmp_path / "lib").open()
    assert duplicate_groups(lib.conn) == []
    assert version_conflicts(lib.conn) == []
    assert rename_hints(lib.conn) == []


def test_r2_cross_spelling_names_are_one_conflict(tmp_path):
    # normalization × dedup interacting: the Arabic-ي spelling normalizes
    # to the same name_norm as the Persian one, so two DIFFERENT contents
    # under the two spellings are exactly one R2 group — the kind of thing
    # a rewrite can silently break
    lib = Library(tmp_path / "lib").open()
    a = tmp_path / "ریاضی نهم.pdf"
    a.write_bytes(b"persian-yeh version")
    b = tmp_path / "رياضي نهم.pdf"
    b.write_bytes(b"arabic-yeh version")
    import_paths(lib, [a, b])
    groups = version_conflicts(lib.conn)
    assert len(groups) == 1
    assert {r["original_name"] for r in groups[0].rows} == {
        "ریاضی نهم.pdf", "رياضي نهم.pdf"}


def test_r3_finds_exactly_the_planted_duplicates(built_with_dups):
    # strengthen R3 like R1/R2 above: every rename hint is a planted
    # duplicate pair (same bytes, different names) and nothing else
    lib, labels = built_with_dups
    planted = {tuple(sorted(pair)) for pair in labels["duplicates"]}
    found = {tuple(sorted(r["original_name"] for r in g.rows))
             for g in rename_hints(lib.conn)}
    assert found == planted


def test_default_import_keeps_version_conflicts(built_no_dups):
    # the other half of the flag-only rule: import-time dedup removes only
    # EXACT copies — different-content versions stay stored and stay flagged
    lib, labels = built_no_dups
    assert len(version_conflicts(lib.conn)) == len(labels["conflicts"])


def test_duplicate_groups_wasted_bytes_and_detail(conn):
    # 3 files with same sha, 100 bytes each -> wasted = (3-1) * 100 = 200 bytes
    for i in range(3):
        conn.execute(
            """INSERT INTO files(stored_name, original_name, name_norm,
               size_bytes, sha256, imported_at) VALUES ('', ?, ?, 100, 'sha-triple', '2026-10-25T10:00:00')""",
            (f"فایل_{i}.pdf", match_key(f"فایل_{i}.pdf")))
    groups = duplicate_groups(conn)
    assert len(groups) == 1
    assert "فضای اشغال‌شده‌ی تکراری: 200 بایت" in groups[0].detail_fa
    assert len(groups[0].rows) == 3


# --- R4-lite: likely versions (re-download noise, different content) -------

@pytest.fixture()
def conn(tmp_path):
    from darspack.core import db
    c = db.connect(tmp_path / "catalog.db")
    db.init_schema(c)
    yield c
    c.close()


def _insert_file(conn, name, sha, ts="2026-10-25T10:00:00"):
    conn.execute(
        """INSERT INTO files(stored_name, original_name, name_norm,
           size_bytes, sha256, imported_at) VALUES ('', ?, ?, 3, ?, ?)""",
        (name, match_key(name), sha, ts))


def test_strip_version_noise_table():
    # every noise marker vanishes; everything else stays untouched
    assert strip_version_noise("جزوه ریاضی.pdf") == "جزوه ریاضی.pdf"
    for noisy, clean in [
        ("جزوه ریاضی (1).pdf", "جزوه ریاضی.pdf"),
        ("جزوه ریاضی نهایی.pdf", "جزوه ریاضی.pdf"),
        ("جزوه ریاضی نسخه 2.pdf", "جزوه ریاضی.pdf"),
        ("جزوه ریاضی final.pdf", "جزوه ریاضی.pdf"),
        ("جزوه ریاضی v2.pdf", "جزوه ریاضی.pdf"),
        ("جزوه ریاضی اصلاح شده.pdf", "جزوه ریاضی.pdf"),
    ]:
        assert strip_version_noise(noisy) == clean, noisy


def test_likely_versions_groups_redownload_pair(conn):
    _insert_file(conn, "کاربرگ ریاضی.pdf", "sha-a")
    _insert_file(conn, "کاربرگ ریاضی (1).pdf", "sha-b")
    groups = likely_versions(conn)
    assert len(groups) == 1
    assert {r["original_name"] for r in groups[0].rows} == {
        "کاربرگ ریاضی.pdf", "کاربرگ ریاضی (1).pdf"}


def test_likely_versions_ignores_identical_content(conn):
    # same bytes under noisy names = R1's territory, not a version conflict
    _insert_file(conn, "جزوه علوم.pdf", "sha-a")
    _insert_file(conn, "جزوه علوم (1).pdf", "sha-a")
    assert likely_versions(conn) == []


def test_likely_versions_ignores_genuinely_different_files(conn):
    # different stripped keys never group, whatever the prefix overlap
    _insert_file(conn, "جزوه ریاضی.pdf", "sha-a")
    _insert_file(conn, "جزوه علوم.pdf", "sha-b")
    assert likely_versions(conn) == []


def test_likely_versions_ignores_single_name(conn):
    # >1 distinct NAME is required: one file under a noisy name alone
    # must not self-group
    _insert_file(conn, "جزوه علوم (1).pdf", "sha-a")
    assert likely_versions(conn) == []


def test_likely_versions_name_made_only_of_noise(conn):
    # a name stripped to noise-only buckets by itself; with two different
    # contents and two different stored names it groups — the
    # "fallback to itself" branch of likely_versions()
    _insert_file(conn, "نهایی.pdf", "sha-a")
    _insert_file(conn, "نهایی (1).pdf", "sha-b")
    groups = likely_versions(conn)
    assert len(groups) == 1
    assert {r["original_name"] for r in groups[0].rows} == {
        "نهایی.pdf", "نهایی (1).pdf"}


def test_strip_version_noise_caps_pathological_input():
    """Noise-word substitution leaves whitespace runs that the extension
    regex backtracks over quadratically — a hand-edited DB name of tens
    of KB used to pin a core for minutes. The 1 KB cap keeps real names
    unaffected and pathological ones fast."""
    import time
    huge = "final(1) " * 30000          # ~270 KB of pure noise
    start = time.perf_counter()
    out = strip_version_noise(huge)
    elapsed = time.perf_counter() - start
    assert len(out) <= 1024
    assert elapsed < 1.0


# --- more dedup edges ---------------------------------------------------------

def test_duplicate_groups_zero_byte_files_waste_nothing(conn):
    # an empty file imports with size 0 (real phone-upload scenario); the
    # wasted count uses the FIRST row's size, so plant the empty one first —
    # the `size_bytes or 0` branch fires and wasted must be 0, not a crash
    conn.execute(
        """INSERT INTO files(stored_name, original_name, name_norm,
           size_bytes, sha256, imported_at) VALUES ('', 'empty-b.pdf',
           'empty-b.pdf', 0, 'sha-zero', '2026-10-25T10:00:00')""")
    _insert_file(conn, "empty-a.pdf", "sha-zero",
                 ts="2026-10-25T10:01:00")
    conn.execute(
        """INSERT INTO files(stored_name, original_name, name_norm,
           size_bytes, sha256, imported_at) VALUES ('', 'empty-c.pdf',
           'empty-c.pdf', 0, 'sha-zero', '2026-10-25T10:02:00')""")
    groups = duplicate_groups(conn)
    assert len(groups) == 1
    assert "فضای اشغال‌شده‌ی تکراری: 0 بایت" in groups[0].detail_fa


def test_rename_hints_skip_same_name_duplicates(conn):
    # R3 is only for SAME content under DIFFERENT names: identical content
    # under one normalized name is a plain R1 group and no rename hint
    _insert_file(conn, "جزوه.pdf", "sha-same")
    _insert_file(conn, "جزوه.pdf", "sha-same")
    assert duplicate_groups(conn)          # R1 still flags the copy
    assert rename_hints(conn) == []


def test_strip_version_noise_more_tokens(conn):
    # the remaining noise tokens of _NOISE_RE, plus noise-only stems
    # without an extension and stacked noise in one name
    assert strip_version_noise("جزوه ریاضی کپی.pdf") == "جزوه ریاضی.pdf"
    assert strip_version_noise("جزوه ریاضی جدید.pdf") == "جزوه ریاضی.pdf"
    assert strip_version_noise("جزوه ریاضی copy.pdf") == "جزوه ریاضی.pdf"
    assert strip_version_noise("جزوه نهایی") == "جزوه"       # no extension
    assert strip_version_noise("جزوه (1) نهایی.pdf") == "جزوه.pdf"  # stacked


def test_kopi_shode_strips_cleanly(conn):
    """Regression (2026-11-28): _NOISE_RE listed «کپی» before «کپی شده»,
    so alternation always matched the shorter one first and «کپی شده»
    left a «شده» residue — the name never bucketed with its clean twin
    in likely_versions(). The longer form now comes first."""
    assert strip_version_noise("جزوه ریاضی کپی شده.pdf") == \
        "جزوه ریاضی.pdf"
    # the pair buckets together as one likely-version group again
    _insert_file(conn, "جزوه ریاضی.pdf", "sha-a")
    _insert_file(conn, "جزوه ریاضی کپی شده.pdf", "sha-b")
    groups = likely_versions(conn)
    assert len(groups) == 1


def test_likely_versions_groups_are_ordered_by_key(conn):
    # the UI shows groups in bucket order; pin the deterministic
    # sorted(buckets.items()) ordering so a refactor can't shuffle it
    _insert_file(conn, "b.pdf", "sha-b1", ts="2026-10-25T10:00:00")
    _insert_file(conn, "b (1).pdf", "sha-b2", ts="2026-10-25T10:01:00")
    _insert_file(conn, "a.pdf", "sha-a1", ts="2026-10-25T10:02:00")
    _insert_file(conn, "a (1).pdf", "sha-a2", ts="2026-10-25T10:03:00")
    groups = likely_versions(conn)
    assert len(groups) == 2
    assert [[r["original_name"] for r in g.rows] for g in groups] == [
        ["a.pdf", "a (1).pdf"], ["b.pdf", "b (1).pdf"]]
