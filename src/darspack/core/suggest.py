"""Metadata suggestions from Persian filenames (پیشنهاد فراداده).

Students and teachers already encode metadata in filenames — «نمونه
سوال ریاضی نهم فصل 3.pdf». This module reads exactly that and proposes
subject / chapter / kind. Suggestions are *shown for review* in the
import dialog; nothing is applied silently.
"""
from __future__ import annotations

import datetime as _dt
import re

from .normalize import latin_digits, match_key

# Default subject list (فهرست دروس دوره اول متوسطه); editable in the app later.
# The canonical science subject is «علوم تجربی» (the official textbook name —
# design decision 2026-10-24): the bare «علوم» entry is gone so the two can
# never fight over the same filename.
DEFAULT_SUBJECTS = [
    "ریاضی", "علوم تجربی", "فارسی", "عربی", "دینی", "انگلیسی",
    "مطالعات اجتماعی", "هنر", "کار و فناوری", "تربیت بدنی",
    "آمادگی دفاعی", "سلامت و بهداشت", "تفکر و سبک زندگی",
    # Upper-secondary science subjects: junior-high handouts are often
    # titled by these topic names («فصل اول شیمی نهم»).
    "شیمی", "فیزیک", "زیست‌شناسی", "زمین‌شناسی",
]

# Keyword → file kind (نوع فایل). Keys are matched after normalization,
# so «نمونه‌سوال» with a half-space also matches the «نمونه سوال» key.
_KIND_HINTS = {
    "نمونه سوال": "نمونه‌سوال", "نمونه سوالات": "نمونه‌سوال",
    "امتحان": "نمونه‌سوال", "آزمون": "نمونه‌سوال",
    "بانک سوال": "نمونه‌سوال", "سوالات": "نمونه‌سوال", "سوال": "نمونه‌سوال",
    "تست": "نمونه‌سوال",
    "جزوه": "جزوه", "خلاصه": "جزوه", "جزوات": "جزوه",
    "مرور": "جزوه", "جمع بندی": "جزوه", "فرمول": "جزوه",
    "کاربرگ": "کاربرگ", "ورقه": "کاربرگ",
    "تکلیف": "تکلیف", "تمرین": "تکلیف", "پروژه": "تکلیف", "مشی": "تکلیف",
}

# «فصل سه» style chapter words (school books have up to 12+ chapters).
_WORD_NUMBERS = {"یک": 1, "دو": 2, "سه": 3, "چهار": 4, "پنج": 5, "شش": 6,
                 "هفت": 7, "هشت": 8, "نه": 9, "ده": 10, "یازده": 11,
                 "دوازده": 12}
# Read-only alias for other modules (search parses «فصل سه» queries too);
# the table itself stays private to this module.
WORD_NUMBERS = _WORD_NUMBERS

# (?<!\w) keeps «فصلنامه»/«مدرسه» from matching; (?![0-9]) rejects «فصل 123»
# instead of silently reading it as 12.
_CHAPTER_RE = re.compile(r"(?<!\w)فصل\s*([0-9]{1,2})(?![0-9])")
_LESSON_RE = re.compile(r"(?<!\w)درس\s*([0-9]{1,2})(?![0-9])")
MAX_CHAPTER = 40  # sanity bound — anything larger is not a school chapter
# درس reuses the same bound: junior-high books have at most ~12 of each.

# Ordinal forms («فصل یکم», «درس دوم», «فصل سوم») next to the cardinals.
_ORDINALS = {"یکم": 1, "اول": 1, "دوم": 2, "سوم": 3, "چهارم": 4,
             "پنجم": 5, "ششم": 6, "هفتم": 7, "هشتم": 8, "نهم": 9,
             "دهم": 10, "یازدهم": 11, "دوازدهم": 12}
# Longest word first, whole word only: «دوازده» must never be read as «دو».
_NUMBER_WORDS = sorted({**_WORD_NUMBERS, **_ORDINALS}.items(),
                       key=lambda pair: len(pair[0]), reverse=True)
_WORD_RE_CACHE: dict[str, re.Pattern] = {}


def has_phrase(haystack: str, phrase: str) -> bool:
    """Whole-phrase match on match-keyed text, never inside a longer word.

    «هنر» must not match «هنرستان». Persian letters are \\w in Python's
    Unicode regex, so a look-around is enough (ZWNJ is already a space).
    """
    if not haystack or not phrase:
        return False
    pattern = _WORD_RE_CACHE.get(phrase)
    if pattern is None:
        pattern = re.compile(r"(?<!\w)" + re.escape(phrase) + r"(?!\w)")
        _WORD_RE_CACHE[phrase] = pattern
    return pattern.search(haystack) is not None


def parse_number(key: str, label: str, pattern) -> int | None:
    """«فصل ۳» / «فصل سه» / «فصل سوم» in a match-keyed text → 1..MAX_CHAPTER.

    Shared by the filename heuristic and content detection so the two
    can never disagree on the same words.
    """
    if not key:
        return None
    m = pattern.search(key)
    if m:
        number = int(m.group(1))
        return number if 1 <= number <= MAX_CHAPTER else None
    for word, number in _NUMBER_WORDS:
        if has_phrase(key, f"{label} {word}"):
            return number
    return None

# Grade words in filenames («نمونه سوال ریاضی نهم»); a display hint only.
_GRADES = ("نهم", "هشتم", "هفتم")

# Pre-normalized lookup tables (A6): match_key() is the expensive part and
# these are constants, so normalize once at import instead of once per
# filename per hint. Insertion order is kept — the first match wins.
_KIND_HINT_KEYS = [(match_key(hint), kind) for hint, kind in _KIND_HINTS.items()]
# Read-only alias for content detection (core/detect.py): both use the
# same kind vocabulary, so the two can never drift apart.
KIND_HINT_KEYS = _KIND_HINT_KEYS
#: Short forms students actually type on a handout. Each alias only
#: counts when its canonical name is in the active subject list, so a
#: custom vocabulary is never overridden by a default. Shared with
#: detect() so filename and content paths give the same answer.
SUBJECT_ALIASES = {
    "ریاضیات": "ریاضی",
    "علوم": "علوم تجربی",
    "اجتماعی": "مطالعات اجتماعی",
    "زبان انگلیسی": "انگلیسی",
    "سبک زندگی": "تفکر و سبک زندگی",
    "زیست": "زیست\u200cشناسی",
}

_DEFAULT_SUBJECT_KEYS = sorted(
    ((match_key(name), name) for name in DEFAULT_SUBJECTS),
    key=lambda pair: len(pair[0]), reverse=True)


def active_subjects(subjects=None) -> list[str]:
    """The subjects detection may pick: the library's own plus the defaults.

    Subjects are created on first use, so a library's list only holds the
    subjects that already have files. Keeping the defaults alongside it
    lets the first file of a default subject be recognised too. A library
    name wins over a default with the same match key.
    """
    names = list(subjects or [])
    seen = {match_key(name) for name in names}
    for name in DEFAULT_SUBJECTS:
        if match_key(name) not in seen:
            names.append(name)
            seen.add(match_key(name))
    return names


def suggest(filename_stem: str, subjects=None, learned: dict | None = None) -> dict:
    """Suggest {'subject', 'chapter', 'lesson', 'kind', 'grade'} from a filename.

    The stem carries no extension. Every value may be None. The importer
    turns subject names into ids; here we keep it string-based so the
    function is trivially testable. chapter is the «فصل» number and lesson
    the «درس» number — stored in separate columns because a file may have
    either, both, or neither (design decision 2026-10-24).

    learned (A4, optional): {token: {'subject': name, 'hits': n}} from
    the hint_rules table — a class-specific memory consulted only when
    the fixed subject list misses, and only at hits >= 2. Pre-fill only.
    """
    key = match_key(latin_digits(filename_stem))
    out: dict = {"subject": None, "chapter": None, "lesson": None,
                 "kind": None, "grade": None}

    # Longest match first: «علوم تجربی» must beat any shorter overlap, and
    # a custom subject list gets the same courtesy.
    if subjects is None:
        subject_pairs = _DEFAULT_SUBJECT_KEYS
    else:
        subject_pairs = sorted(
            ((match_key(name), name) for name in subjects),
            key=lambda pair: len(pair[0]), reverse=True)
    for subj_key, subj in subject_pairs:
        if has_phrase(key, subj_key):
            out["subject"] = subj
            break
    if out["subject"] is None:
        # Aliases only when the canonical name is in the active list.
        active = {name for _, name in subject_pairs}
        for alias, canonical in sorted(SUBJECT_ALIASES.items(),
                                       key=lambda p: len(p[0]), reverse=True):
            if canonical in active and has_phrase(key, match_key(alias)):
                out["subject"] = canonical
                break

    out["chapter"] = parse_number(key, "فصل", _CHAPTER_RE)
    out["lesson"] = parse_number(key, "درس", _LESSON_RE)

    for hint_key, kind in _KIND_HINT_KEYS:
        if hint_key in key:
            out["kind"] = kind
            break

    for grade in _GRADES:
        if grade in key:
            out["grade"] = grade
            break

    # A4 — learned token→subject memory (pre-fill only, like everything
    # here). Fires only when the fixed list missed and the class has
    # confirmed the same token → subject at least twice.
    if out["subject"] is None and learned:
        for token in key.split():
            entry = learned.get(token)
            if entry and len(token) >= 3 and entry.get("hits", 0) >= 2:
                out["subject"] = entry.get("subject")
                break
    return out


# --- A4: the learned-hint store (hint_rules table) ---------------------------
# The classify dialog's save path calls learn_hint() once per
# saved file; suggest() consumes the table via load_hints(). Pre-fill only —
# nothing here ever touches a file's stored subject.

_CAMERA_PREFIXES = ("img", "dsc", "scan", "photo", "screenshot", "vid", "doc")


def is_hint_stopword(key: str) -> bool:
    """Tokens that say nothing about a subject and must never be learned:
    «فصل»/«درس», number words, kind keywords, grade words, pure numbers
    and camera/scanner prefixes (IMG_2026 → «img 2026»)."""
    if not key or len(key) < 3 or key.isdigit():
        return True
    if key in ("فصل", "درس", "جزوه") or key in _WORD_NUMBERS or key in _ORDINALS:
        return True
    if any(key == hint or key in hint.split() for hint, _ in _KIND_HINT_KEYS):
        return True
    if any(key == grade for grade in _GRADES):
        return True
    return key.lower().startswith(_CAMERA_PREFIXES)


def learn_hint(conn, token: str, subject_name: str) -> None:
    """Record/refresh one token→subject vote from a confirmed save.

    A vote for the SAME subject adds a hit; a vote for a DIFFERENT
    subject replaces the rule and restarts at 1 hit, so a token the class
    uses for several subjects never reaches the hits >= 2 threshold.
    """
    from . import db as _db
    key = match_key(token)
    if is_hint_stopword(key):
        return
    subject_id = _db.get_or_create(conn, "subjects", subject_name)
    if subject_id is None:
        return
    now = _dt.datetime.now().isoformat(timespec="seconds")
    conn.execute(
        """INSERT INTO hint_rules(token, subject_id, hits, last_used)
           VALUES (?, ?, 1, ?)
           ON CONFLICT(token) DO UPDATE SET
             hits = CASE WHEN hint_rules.subject_id = excluded.subject_id
                         THEN hint_rules.hits + 1 ELSE 1 END,
             subject_id = excluded.subject_id,
             last_used = excluded.last_used""",
        (key, subject_id, now))
    # v2: per-subject tallies — a vote for another subject no longer
    # wipes the history; load_hints() picks the clear leader.
    conn.execute(
        """INSERT INTO hint_votes(token, subject_id, hits, last_used)
           VALUES (?, ?, 1, ?)
           ON CONFLICT(token, subject_id) DO UPDATE SET
             hits = hint_votes.hits + 1, last_used = excluded.last_used""",
        (key, subject_id, now))


def forget_hint(conn, token: str) -> None:
    """Delete one learned rule (the user changed their mind)."""
    key = match_key(token)
    conn.execute("DELETE FROM hint_rules WHERE token = ?", (key,))
    conn.execute("DELETE FROM hint_votes WHERE token = ?", (key,))


def load_hints(conn) -> dict:
    """Learned rules as {token: {'subject': name, 'hits': lead}} for suggest().

    `hits` is the leader's margin over the runner-up, so suggest()'s
    hits >= 2 threshold means "this subject leads by at least two
    confirmed saves"; a tie yields no entry.
    """
    rows = conn.execute(
        """SELECT v.token, v.hits, s.name AS subject
           FROM hint_votes v JOIN subjects s ON s.id = v.subject_id
           ORDER BY v.token, v.hits DESC, v.last_used DESC""").fetchall()
    tally: dict = {}
    for row in rows:
        entry = tally.setdefault(row["token"], [row["subject"], row["hits"], None])
        if entry[2] is None and entry[0] != row["subject"]:
            entry[2] = row["hits"]
    out: dict = {}
    for token, (subject, top, second) in tally.items():
        lead = top - (second or 0)
        if lead > 0:
            out[token] = {"subject": subject, "hits": lead}
    return out
