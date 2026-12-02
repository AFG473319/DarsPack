"""Tests for library_stats (آمار) — the one dict every consumer reads.

The stats dialog, the MCP get_stats tool and the benchmarks share this
function, so its exact shape (counts, byte totals, ordering, NULL-kind
exclusion) is pinned here independently of any UI test.
"""
from darspack.core import db
from darspack.core.library import Library
from darspack.core.stats import library_stats


def test_library_stats_of_empty_library(tmp_path):
    with Library(tmp_path / "lib") as lib:
        stats = library_stats(lib.conn)
    assert stats == {
        "file_count": 0,
        "total_bytes": 0,
        "dedup_bytes": 0,
        "unclassified": 0,
        "per_subject": [],
        "per_kind": [],
    }


def test_library_stats_expected_values_and_ordering(tmp_path):
    """Every number is asserted against a hand-counted fixture:
    total_bytes sums sizes, dedup_bytes sums import_skips, unclassified
    counts subject-less rows, per_subject/per_kind are biggest-first and
    NULL kinds are excluded from per_kind."""
    with Library(tmp_path / "lib") as lib:
        conn = lib.conn
        s_math = db.get_or_create(conn, "subjects", "ریاضی")
        s_sci = db.get_or_create(conn, "subjects", "علوم تجربی")
        rows = [
            # (size, subject, kind) — sizes chosen so sums are unambiguous
            (300, s_math, "جزوه"),
            (200, s_math, "جزوه"),
            (100, s_sci, "نمونه‌سوال"),
            (50, None, None),          # unclassified, NULL kind
        ]
        for i, (size, sid, kind) in enumerate(rows):
            conn.execute(
                """INSERT INTO files(stored_name, original_name, name_norm,
                   size_bytes, sha256, imported_at, subject_id, kind)
                   VALUES ('', ?, ?, ?, ?, 't', ?, ?)""",
                (f"f{i}.pdf", f"f{i}", size, f"sha-{i}", sid, kind))
        conn.execute(
            """INSERT INTO import_skips(ts, sha256, size_bytes, original_name)
               VALUES ('t', 'sha-dup-1', 40, 'x.pdf')""")
        conn.execute(
            """INSERT INTO import_skips(ts, sha256, size_bytes, original_name)
               VALUES ('t', 'sha-dup-2', 10, 'y.pdf')""")
        conn.commit()

        stats = library_stats(conn)
    assert stats["file_count"] == 4
    assert stats["total_bytes"] == 300 + 200 + 100 + 50
    assert stats["dedup_bytes"] == 50                 # 40 + 10
    assert stats["unclassified"] == 1
    assert stats["per_subject"] == [("ریاضی", 2), ("علوم تجربی", 1)]  # biggest first
    assert stats["per_kind"] == [("جزوه", 2), ("نمونه‌سوال", 1)]      # NULL excluded
