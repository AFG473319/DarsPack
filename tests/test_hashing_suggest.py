"""Tests for streaming SHA-256 and filename suggestions."""
import hashlib

import pytest

from darspack.core.hashing import sha256_file
from darspack.core.suggest import DEFAULT_SUBJECTS, suggest

ABC_SHA256 = "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"


def test_sha256_known_vector(tmp_path):
    p = tmp_path / "abc.bin"
    p.write_bytes(b"abc")
    assert sha256_file(p) == ABC_SHA256


def test_suggest_full_case():
    out = suggest("نمونه سوال ریاضی نهم فصل 3")
    assert out == {"subject": "ریاضی", "chapter": 3, "lesson": None,
                   "kind": "نمونه‌سوال", "grade": "نهم"}


def test_suggest_word_number_and_zwnj():
    # «علوم» alone is not a subject name (canonical «علوم تجربی» only,
    # design decision 2026-10-24), but it is an ALIAS shared with detect():
    # a bare «علوم» filename now suggests the canonical name, the same
    # answer content detection gives for the same file
    out = suggest("جزوه علوم فصل پنج")
    assert out["chapter"] == 5 and out["kind"] == "جزوه"
    assert out["subject"] == "علوم تجربی"
    # an alias never overrides a custom vocabulary lacking its canonical
    assert suggest("جزوه علوم فصل پنج", subjects=["فیزیک"])["subject"] is None
    # and a custom subject is now suggested from the filename
    assert suggest("جزوه فیزیک فصل 2", subjects=["فیزیک"])["subject"] == "فیزیک"
    out = suggest("نمونه‌سوال عربی فصل ۷")     # ZWNJ + Persian digit
    assert out["kind"] == "نمونه‌سوال" and out["subject"] == "عربی"
    assert out["chapter"] == 7


def test_suggest_no_match_returns_none():
    assert suggest("IMG_20260101_1234") == {
        "subject": None, "chapter": None, "lesson": None,
        "kind": None, "grade": None}


def test_suggest_arabic_letters_still_match():
    out = suggest("كاربرگ فارسي")              # Arabic ك and ي
    assert out["kind"] == "کاربرگ" and out["subject"] == "فارسی"


# --- uncovered branches and boundaries ----------------------------------

def test_suggest_honors_a_custom_subject_list():
    out = suggest("جزوه فیزیک فصل 2", subjects=["فیزیک"])
    assert out["subject"] == "فیزیک"       # the passed list, not the defaults
    out = suggest("جزوه ریاضی فصل 2", subjects=["فیزیک"])
    assert out["subject"] is None          # a subject outside the list never matches


def test_suggest_chapter_boundaries():
    assert suggest("تکلیف ریاضی فصل 40")["chapter"] == 40    # MAX_CHAPTER edge
    assert suggest("تکلیف ریاضی فصل 41")["chapter"] is None  # above the bound
    assert suggest("جزوه علوم فصل یازده")["chapter"] == 11   # two-digit word number


def test_suggest_first_kind_hint_wins():
    # «نمونه سوال» and «جزوه» both appear in the name — dict order decides:
    # the kind list is checked top to bottom, and نمونه سوال comes first
    assert suggest("نمونه سوال جزوه ریاضی")["kind"] == "نمونه‌سوال"


# --- pinned current behavior still open for a ruling (later review) ---
# Each test below locks a verified behavior that a reasonable person might
# call a bug. Do NOT change the behavior silently: change it together with
# its test, on purpose.

def test_chapter_with_three_digits_is_no_chapter():
    # FIXED (was ⚖️ quirk): «فصل 123» used to be read as chapter 12;
    # a number that does not end after two digits is no chapter at all
    assert suggest("جزوه ریاضی فصل 123")["chapter"] is None


def test_chapter_zero_is_no_chapter():
    # FIXED (was ⚖️ quirk): 0 already meant "no chapter" in the UI, so
    # suggest now says so directly instead of returning 0
    assert suggest("جزوه ریاضی فصل 0")["chapter"] is None


def test_word_numbers_match_whole_words_longest_first():
    # FIXED (was ⚖️ quirk): «فصل دوازده» used to hit «فصل دو» → 2;
    # whole-word, longest-first matching now reads 12, and ordinals work
    assert suggest("جزوه علوم فصل دوازده")["chapter"] == 12
    assert suggest("جزوه ریاضی فصل یکم")["chapter"] == 1
    assert suggest("جزوه ریاضی فصل سوم")["chapter"] == 3


def test_subject_matches_whole_words_only():
    # FIXED (was ⚖️ quirk): «هنرستان» no longer suggests «هنر»
    assert suggest("برنامه هنرستان")["subject"] is None
    assert suggest("جزوه هنر فصل 2")["subject"] == "هنر"


def test_aloom_tajrobi_now_wins():
    # FIXED by a 2026-10-24 design decision: the bare «علوم» entry
    # was removed from DEFAULT_SUBJECTS and matching is longest-first,
    # so «علوم تجربی» — the official textbook name — is what suggests
    assert suggest("جزوه علوم تجربی فصل 3")["subject"] == "علوم تجربی"


def test_upper_secondary_science_subjects_are_suggested():
    out = suggest("فصل اول شیمی نهم")
    assert out["subject"] == "شیمی"
    assert out["chapter"] == 1
    assert suggest("جزوه فیزیک فصل 2")["subject"] == "فیزیک"
    assert suggest("زمین\u200cشناسی درس 4")["subject"] == "زمین\u200cشناسی"


def test_short_subject_aliases():
    assert suggest("سبک زندگی فصل 2")["subject"] == "تفکر و سبک زندگی"
    assert suggest("زیست درس 3")["subject"] == "زیست\u200cشناسی"
    # the full name still wins over the alias
    assert suggest("زیست\u200cشناسی")["subject"] == "زیست\u200cشناسی"


def test_kargah_is_not_a_default_subject():
    assert "کارگاه" not in DEFAULT_SUBJECTS
    assert suggest("جزوه کارگاه")["subject"] is None


# --- the A6 precision pack ------------------------------------------------

def test_suggest_lesson_parsed_separately_from_chapter():
    # «درس N» fills the NEW lesson field (design decision 2026-10-24:
    # درس and فصل are separate columns); «فارسی درس ۳» has no فصل at all
    out = suggest("فارسی درس 3")
    assert out["lesson"] == 3 and out["chapter"] is None
    out = suggest("جزوه ریاضی درس دو فصل 5")
    assert out["lesson"] == 2 and out["chapter"] == 5


def test_suggest_lesson_word_numbers():
    assert suggest("کاربرگ عربی درس سه")["lesson"] == 3
    # FIXED (was the same substring quirk as فصل): «درس دوازده» → 12
    assert suggest("کاربرگ عربی درس دوازده")["lesson"] == 12
    assert suggest("کاربرگ عربی درس دوم")["lesson"] == 2


def test_suggest_new_kind_keywords():
    for name in ("تست ریاضی", "بانک سوال فیزیک", "سوالات فصل 2"):
        assert suggest(name)["kind"] == "نمونه‌سوال", name
    for name in ("مرور فصل 3", "جمع بندی علوم تجربی", "فرمول های ریاضی"):
        assert suggest(name)["kind"] == "جزوه", name


def test_suggest_grade_hint():
    assert suggest("نمونه سوال ریاضی هشتم")["grade"] == "هشتم"
    assert suggest("کاربرگ هفتم")["grade"] == "هفتم"
    assert suggest("جزوه بدون پایه")["grade"] is None


def test_suggest_longest_match_first_custom_list():
    # longest-match-first also protects a custom list that still holds
    # both spellings: the longer subject wins
    out = suggest("جزوه علوم تجربی فصل 2", subjects=["علوم", "علوم تجربی"])
    assert out["subject"] == "علوم تجربی"


# --- hashing edges --------------------------------------------------------

EMPTY_SHA256 = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"


def test_sha256_of_empty_file(tmp_path):
    # a 0-byte upload is a real phone-client scenario; the digest is the
    # well-known empty-input one, and progress is never called (the loop
    # body never runs)
    p = tmp_path / "empty.bin"
    p.write_bytes(b"")
    seen = []
    assert sha256_file(p, progress=lambda d, t: seen.append((d, t))) == EMPTY_SHA256
    assert seen == []


def test_sha256_exact_at_chunk_boundaries(tmp_path):
    # 1 MB is exactly one chunk; +1 byte forces a second (1-byte) chunk —
    # both must equal the plain hashlib digest, not a padded approximation,
    # and the progress callback ends at the full file size
    for size in (1024 * 1024, 1024 * 1024 + 1):
        data = b"y" * size
        p = tmp_path / f"edge-{size}.bin"
        p.write_bytes(data)
        seen = []
        assert sha256_file(p, progress=lambda d, t: seen.append((d, t))) == \
            hashlib.sha256(data).hexdigest()
        assert seen[-1] == (size, size)


def test_sha256_progress_never_goes_backwards(tmp_path):
    # a progress bar needs a non-decreasing done counter — pin the sequence
    data = b"x" * (3 * 1024 * 1024)
    p = tmp_path / "big.bin"
    p.write_bytes(data)
    seen = []
    sha256_file(p, progress=lambda done, total: seen.append(done))
    assert seen == sorted(seen)


def test_sha256_explicit_size_matches_implicit(tmp_path):
    # the importer passes the size it already stat()ed; the digest must be
    # identical to the implicit path and the progress total must be that size
    data = b"explicit size" * 1000
    p = tmp_path / "sized.bin"
    p.write_bytes(data)
    seen = []
    digest = sha256_file(p, progress=lambda d, t: seen.append((d, t)),
                         size=len(data))
    assert digest == hashlib.sha256(data).hexdigest()
    assert seen[-1] == (len(data), len(data))


def test_sha256_size_larger_than_file_reports_total_not_reached(tmp_path):
    # a caller-supplied size bigger than the real file: the loop still ends
    # at EOF, so the digest is of the REAL content and progress stops short
    # of total — the digest must never be padded to match the lie
    data = b"short"
    p = tmp_path / "short.bin"
    p.write_bytes(data)
    seen = []
    digest = sha256_file(p, progress=lambda d, t: seen.append((d, t)),
                         size=10_000)
    assert digest == hashlib.sha256(data).hexdigest()
    assert seen[-1] == (len(data), 10_000)


def test_sha256_size_smaller_than_file_hashes_everything(tmp_path):
    # the mirror case: size smaller than the real file — reading continues
    # to EOF, so the digest is still the full content's and done exceeds total
    data = b"L" * (1024 * 1024 + 7)
    p = tmp_path / "longer.bin"
    p.write_bytes(data)
    seen = []
    digest = sha256_file(p, progress=lambda d, t: seen.append((d, t)),
                         size=1)
    assert digest == hashlib.sha256(data).hexdigest()
    assert seen[-1] == (len(data), 1)


def test_sha256_missing_file_raises(tmp_path):
    # hashing is called with a live path everywhere, but a file that
    # vanishes between stat and hash must fail loudly, not hash b""
    ghost = tmp_path / "ghost.bin"
    with pytest.raises(OSError):
        sha256_file(ghost)


# --- suggest edges -----------------------------------------------------------

def test_suggest_empty_subject_list_matches_nothing():
    # an explicitly empty list is different from "use the defaults":
    # even a default subject name must NOT match
    out = suggest("جزوه ریاضی فصل 2", subjects=[])
    assert out["subject"] is None


def test_suggest_short_learned_token_never_fires():
    # the len(token) >= 3 filter also guards tokens arriving inside a
    # hand-built learned dict (e.g. from a future bulk importer)
    learned = {"ab": {"subject": "ریاضی", "hits": 9}}
    assert suggest("جزوه ab فصل 2", learned=learned)["subject"] is None


# --- A4: learned token→subject hints (pre-fill only) ------------------------

def test_learned_hint_fires_only_at_two_hits_and_only_when_list_misses():
    learned = {"رضایی": {"subject": "ریاضی", "hits": 2}}
    # the fixed list missed → the learned rule pre-fills
    assert suggest("جزوه رضایی فصل 2", learned=learned)["subject"] == "ریاضی"
    # one confirmed hit is not enough to fire
    assert suggest("جزوه رضایی فصل 2",
                   learned={"رضایی": {"subject": "ریاضی", "hits": 1}}
                   )["subject"] is None
    # the fixed list always wins when it matches
    assert suggest("جزوه ریاضی رضایی", learned=learned)["subject"] == "ریاضی"


def test_learn_hint_round_trip_through_the_table(tmp_path):
    from darspack.core import db
    from darspack.core.suggest import forget_hint, learn_hint, load_hints, suggest
    conn = db.connect(tmp_path / "h.db")
    try:
        db.init_schema(conn)
        learn_hint(conn, "رضایی", "ریاضی")
        learn_hint(conn, "رضایی", "ریاضی")     # second save → hits = 2
        learn_hint(conn, "ahmadi", "انگلیسی")  # gets normalized/match-keyed
        hints = load_hints(conn)
        assert hints["رضایی"] == {"subject": "ریاضی", "hits": 2}
        assert suggest("جزوه رضایی", learned=hints)["subject"] == "ریاضی"
        forget_hint(conn, "رضایی")
        assert "رضایی" not in load_hints(conn)
        # tiny tokens (filenames like «آ» …) never become rules
        learn_hint(conn, "ab", "ریاضی")
        assert "ab" not in load_hints(conn)
    finally:
        conn.close()


def test_learn_hint_with_subject_that_normalizes_to_empty(tmp_path):
    # a subject name of only diacritics never creates a subject row, so the
    # hint must be dropped too — not crash on a None subject_id
    from darspack.core import db
    from darspack.core.suggest import learn_hint, load_hints
    conn = db.connect(tmp_path / "h2.db")
    try:
        db.init_schema(conn)
        learn_hint(conn, "رضایی", "َُِ")
        assert load_hints(conn) == {}
        assert conn.execute(
            "SELECT COUNT(*) c FROM subjects").fetchone()["c"] == 0
    finally:
        conn.close()


def test_learn_hint_skips_stopwords_and_tallies_per_subject(tmp_path):
    # noise tokens never vote; v2 keeps one tally per subject and reports
    # the leader's margin, so a token shared by two subjects stays below
    # the hits >= 2 threshold without throwing away history
    from darspack.core import db
    from darspack.core.suggest import learn_hint, load_hints
    conn = db.connect(tmp_path / 'lib.db')
    db.init_schema(conn)
    with conn:
        for noise in ('فصل', 'نهم', 'img', '2026', 'نمونه', 'دوازده'):
            learn_hint(conn, noise, 'ریاضی')
        assert load_hints(conn) == {}
        learn_hint(conn, 'رضایی', 'ریاضی')
        learn_hint(conn, 'رضایی', 'ریاضی')
        assert load_hints(conn)['رضایی']['hits'] == 2
        learn_hint(conn, 'رضایی', 'فارسی')
        # 2 vs 1: ریاضی still leads, by one — below the suggest threshold
        assert load_hints(conn)['رضایی'] == {'subject': 'ریاضی', 'hits': 1}
        learn_hint(conn, 'رضایی', 'فارسی')
        assert 'رضایی' not in load_hints(conn)          # a tie suggests nothing
        learn_hint(conn, 'رضایی', 'فارسی')
        learn_hint(conn, 'رضایی', 'فارسی')
        assert load_hints(conn)['رضایی'] == {'subject': 'فارسی', 'hits': 2}


def test_v2_migration_carries_old_hint_rules(tmp_path):
    from darspack.core import db
    from darspack.core.suggest import load_hints
    conn = db.connect(tmp_path / 'lib.db')
    db.init_schema(conn)
    with conn:
        sid = db.get_or_create(conn, 'subjects', 'علوم')
        conn.execute("INSERT INTO hint_rules VALUES ('کریمی', ?, 3, '2026-01-01')", (sid,))
        conn.execute('DELETE FROM hint_votes')
        conn.execute('PRAGMA user_version = 1')
    db.migrate(conn)
    assert conn.execute('PRAGMA user_version').fetchone()[0] == db.SCHEMA_VERSION
    assert load_hints(conn)['کریمی'] == {'subject': 'علوم', 'hits': 3}
