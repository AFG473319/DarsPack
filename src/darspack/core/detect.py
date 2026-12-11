"""Content-based metadata detection (تشخیص فراداده از متن فایل).

Opt-in only: the importer calls this when settings.json has
``"detect_from_content": true`` (off by default). It reads a small
sample of the file — the first content streams of a PDF (in practice
the first page or two), or the first characters of a text file — and
proposes درس / فصل / درس (lesson) / نوع for the review dialog.

The result is a SUGGESTION. Nothing here writes to the catalog; the
classify dialog shows the values and the user saves them (design
decision 2026-10-24: the app never auto-applies a subject).

How a field earns its confidence (all weights are constants below):

- subject: 0.60 when the name appears in the text, +0.15 when it sits
  in the title zone (first 300 characters), +0.10 per repeat (capped
  at +0.20), +0.35 when the filename also carries it.
- chapter / lesson: 0.75 from the text («فصل ۳», «درس دو»), 0.50 from
  the filename.
- kind: 0.65 from the text, 0.45 from the filename, first table entry
  wins (same order as the filename heuristic).

Bands: high ≥ 0.75, medium ≥ 0.55, low ≥ 0.40. Anything below 0.40 is
dropped instead of guessed. Two subjects within 0.10 of each other are
reported as ambiguous and the subject is dropped — a wrong درس is worse
than an empty one, because the dialog asks for it anyway.

Fallback: no readable text (scanned PDF, image, unknown type) means the
filename evidence is used alone; if that is also weak, every field is
None and the dialog keeps its existing filename pre-fill.
"""
from __future__ import annotations

import re
from pathlib import Path

from .normalize import match_key
from .pdftext import pdf_title, stream_text
from .suggest import (DEFAULT_SUBJECTS, KIND_HINT_KEYS, MAX_CHAPTER,  # noqa: F401
                      WORD_NUMBERS, parse_number, _NUMBER_WORDS,  # noqa: F401
                      _CHAPTER_RE, _LESSON_RE)

#: Characters kept from a sample. Four thousand characters is roughly
#: the first page or two of a school handout — enough for a title,
#: a subject name and a «فصل» line, small enough to stay instant.
SAMPLE_CHARS = 4000

#: Byte caps per file type. A PDF is read up to 4 MB (content streams
#: come first; a scanned page is mostly image data after that), a plain
#: text file up to 256 KB. Both keep an import of a huge file fast.
PDF_SAMPLE_BYTES = 4 * 1024 * 1024
TEXT_SAMPLE_BYTES = 256 * 1024

#: A sample with fewer letters than this has no usable text layer
#: (scanned page, binary file). Below it, text evidence is ignored.
#: 10 is low on purpose: a short worksheet title («جزوه ریاضی فصل ۳»)
#: is still real text, while a scanned PDF yields no characters at all.
MIN_LETTERS = 10

#: Score bands. MIN_SCORE is the floor for emitting a value at all.
MIN_SCORE = 0.40
MEDIUM_SCORE = 0.55
HIGH_SCORE = 0.75

#: Two subject candidates closer than this are a tie → no subject.
TIE_MARGIN = 0.10

#: Characters treated as the «title zone» of a document.
TITLE_ZONE = 300

# Weights, named so the docstring above and the code cannot drift.
W_SUBJECT_TEXT = 0.60
W_SUBJECT_TITLE = 0.15
W_SUBJECT_REPEAT = 0.10
W_SUBJECT_REPEAT_CAP = 0.20
W_SUBJECT_NAME = 0.35
W_CHAPTER_TEXT = 0.75
W_CHAPTER_NAME = 0.50
W_KIND_TEXT = 0.65
W_KIND_NAME = 0.45

#: Shared with suggest() so filename and content paths agree.
from .suggest import SUBJECT_ALIASES as _SUBJECT_ALIASES  # noqa: E402
from .suggest import active_subjects  # noqa: E402

_TEXT_SUFFIXES = {".txt", ".md", ".csv", ".json", ".log"}

#: Office files are zips of XML. Title metadata first (it lands in the
#: title zone), then the first body parts. Stdlib zipfile only.
_OFFICE_PARTS = {
    ".docx": ("docProps/core.xml", "word/document.xml"),
    ".pptx": ("docProps/core.xml", "ppt/slides/slide1.xml",
              "ppt/slides/slide2.xml"),
    ".odt": ("meta.xml", "content.xml"),
    ".odp": ("meta.xml", "content.xml"),
}
#: Uncompressed bytes read per part — bounds a zip bomb.
OFFICE_PART_BYTES = 512 * 1024
_XML_TAG_RE = re.compile(r"<[^>]+>")
_XML_TITLE_RE = re.compile(r"<dc:title>(.*?)</dc:title>", re.S)

# _CHAPTER_RE / _LESSON_RE come from suggest (shared, whole-word).

#: Letters only (Unicode): used by the readability gate.
_LETTER_RE = re.compile(r"[^\W\d_]", re.UNICODE)

#: Compiled word-boundary patterns, one per phrase. The subject list is
#: tiny, but a batch import calls detect() once per file and the same
#: phrases recur — compiling once keeps that cheap.
_PATTERN_CACHE: dict[str, re.Pattern] = {}


def sample_text(path) -> str:
    """Read a small text sample from a file; "" when there is none.

    Never raises for a missing/locked/odd file: detection is a bonus,
    and a bad file must not fail the import that called it.
    """
    p = Path(path)
    try:
        suffix = p.suffix.lower()
        if suffix in _TEXT_SUFFIXES:
            return _read_text(p)
        if suffix == ".pdf":
            return _read_pdf(p)
        if suffix in _OFFICE_PARTS:
            return _read_office(p, suffix)
    except (OSError, ValueError):
        # ValueError: a path with an embedded NUL (hand-edited input).
        return ""
    return ""


def detect(sample: str, filename_stem: str, subjects=None) -> dict:
    """Infer subject / chapter / lesson / kind from a text sample.

    `subjects` follows suggest()'s contract: None means the default
    junior-high list; a passed list is the whole vocabulary (custom
    subjects win, defaults are not mixed in).

    Returns a plain dict:
        subject, chapter, lesson, kind   — values or None
        confidence                       — best emitted field score
        field_confidence                 — {field: score} for the UI
        source                           — "content" | "filename" | "none"
        ambiguous                        — fields dropped for a tie
    """
    text_key = match_key(sample) if _readable(sample) else ""
    name_key = match_key(filename_stem)
    pairs = _subject_pairs(subjects)

    out: dict = {"subject": None, "chapter": None, "lesson": None,
                 "kind": None}
    field_confidence: dict[str, float] = {}
    ambiguous: list[str] = []
    used_text = False

    # --- درس (subject) -------------------------------------------------
    scores = _subject_scores(text_key, name_key, pairs)
    name, score, tied = _pick(scores)
    if tied:
        ambiguous.append("subject")
    elif name is not None:
        out["subject"] = name
        field_confidence["subject"] = round(score, 2)
        used_text = bool(text_key) and _count(text_key, match_key(name)) > 0

    # --- فصل (chapter) and درسِ شماره‌دار (lesson number) ----------------
    for field, label, pattern, weight_text, weight_name in (
            ("chapter", "فصل", _CHAPTER_RE, W_CHAPTER_TEXT, W_CHAPTER_NAME),
            ("lesson", "درس", _LESSON_RE, W_CHAPTER_TEXT, W_CHAPTER_NAME)):
        from_text = _majority_number(text_key, label, pattern,
                                     _field_number(name_key, label, pattern))
        if from_text is not None:
            out[field] = from_text
            field_confidence[field] = weight_text
            used_text = True
            continue
        from_name = _field_number(name_key, label, pattern)
        if from_name is not None:
            out[field] = from_name
            field_confidence[field] = weight_name

    # --- نوع (kind) -----------------------------------------------------
    kind, kind_score, kind_from_text = _kind(text_key, name_key)
    if kind is not None:
        out["kind"] = kind
        field_confidence["kind"] = kind_score
        used_text = used_text or kind_from_text

    confidence = max(field_confidence.values(), default=0.0)
    if used_text:
        source = "content"
    elif field_confidence:
        source = "filename"
    else:
        source = "none"
    out["confidence"] = round(confidence, 2)
    out["field_confidence"] = field_confidence
    out["source"] = source
    out["ambiguous"] = ambiguous
    return out


def confidence_band(score: float) -> str:
    """Map a score to the UI's confidence word: high / medium / low / none."""
    if score >= HIGH_SCORE:
        return "high"
    if score >= MEDIUM_SCORE:
        return "medium"
    if score >= MIN_SCORE:
        return "low"
    return "none"


# --- internals -------------------------------------------------------------

def _readable(text: str) -> bool:
    """True when the sample holds enough letters to be real text."""
    return bool(text) and len(_LETTER_RE.findall(text)) >= MIN_LETTERS


def _read_text(path: Path) -> str:
    """First characters of a plain-text file, tolerant of encodings."""
    with path.open("rb") as fh:
        raw = fh.read(TEXT_SAMPLE_BYTES)
    capped = len(raw) == TEXT_SAMPLE_BYTES
    for enc in ("utf-8-sig", "utf-8", "cp1256", "latin-1"):
        try:
            text = raw.decode(enc)
        except UnicodeDecodeError as exc:
            # A cap can split a multi-byte sequence at the very end;
            # decode everything before the split instead of giving up.
            if capped and exc.start >= len(raw) - 3:
                try:
                    text = raw[:exc.start].decode(enc)
                except UnicodeDecodeError:
                    continue
            else:
                continue
        return text[:SAMPLE_CHARS]
    return ""


def _read_office(path: Path, suffix: str) -> str:
    """Text of a .docx/.pptx/.odt/.odp: title first, then body XML.

    Any broken/encrypted/odd zip yields "" — never an exception.
    """
    import html
    import zipfile
    pieces: list[str] = []
    try:
        with zipfile.ZipFile(path) as zf:
            names = set(zf.namelist())
            for part in _OFFICE_PARTS[suffix]:
                if part not in names:
                    continue
                with zf.open(part) as fh:
                    raw = fh.read(OFFICE_PART_BYTES).decode("utf-8", "ignore")
                if part in ("docProps/core.xml", "meta.xml"):
                    m = _XML_TITLE_RE.search(raw)
                    if m:
                        pieces.append(html.unescape(m.group(1)).strip())
                    continue
                # paragraph/run ends become spaces so words don't glue
                text = _XML_TAG_RE.sub(" ", raw)
                pieces.append(html.unescape(text))
                if sum(len(p) for p in pieces) >= SAMPLE_CHARS:
                    break
    except (zipfile.BadZipFile, KeyError, RuntimeError, OSError,
            EOFError, NotImplementedError, ValueError):
        return ""
    except Exception:
        # zlib.error etc.: detection is a bonus, never an import failure
        return ""
    joined = " ".join(" ".join(pieces).split())
    return joined[:SAMPLE_CHARS]


def _read_pdf(path: Path) -> str:
    with path.open("rb") as fh:
        data = fh.read(PDF_SAMPLE_BYTES)
    # /Title first so it lands in the title zone; the body follows.
    title = pdf_title(data)
    body = stream_text(data, SAMPLE_CHARS)
    return " ".join(part for part in (title, body) if part)[:SAMPLE_CHARS]


def _count(haystack: str, phrase: str) -> int:
    """Whole-phrase occurrences, never inside a longer word.

    «هنر» must not match «هنرمند»; Persian letters are \\w in Python's
    Unicode regex, so a plain look-around is enough. ZWNJ was already
    turned into a space by match_key().
    """
    if not haystack or not phrase:
        return 0
    pattern = _PATTERN_CACHE.get(phrase)
    if pattern is None:
        pattern = re.compile(r"(?<!\w)" + re.escape(phrase) + r"(?!\w)")
        _PATTERN_CACHE[phrase] = pattern
    return len(pattern.findall(haystack))


def _subject_pairs(subjects) -> list[tuple[str, str]]:
    """(match key, display name) for the allowed vocabulary, longest first."""
    names = list(subjects) if subjects else list(DEFAULT_SUBJECTS)
    pairs = [(match_key(name), name) for name in names]
    known = {match_key(name) for name in names}
    for alias, canonical in _SUBJECT_ALIASES.items():
        if match_key(canonical) in known:
            pairs.append((match_key(alias), canonical))
    pairs.sort(key=lambda pair: len(pair[0]), reverse=True)
    return pairs


def _subject_scores(text_key: str, name_key: str, pairs) -> dict[str, float]:
    """Best score per subject name from the text and the filename."""
    scores: dict[str, float] = {}
    for key, name in pairs:
        in_text = _count(text_key, key)
        in_name = _count(name_key, key)
        if not in_text and not in_name:
            continue
        score = 0.0
        if in_text:
            score += W_SUBJECT_TEXT
            score += min(W_SUBJECT_REPEAT_CAP,
                         W_SUBJECT_REPEAT * (in_text - 1))
            if text_key.find(key) < TITLE_ZONE:
                score += W_SUBJECT_TITLE
        if in_name:
            score += W_SUBJECT_NAME
        scores[name] = max(scores.get(name, 0.0), min(1.0, score))
    return scores


def _pick(scores: dict[str, float]) -> tuple[str | None, float, bool]:
    """Highest score above the floor; (None, 0, True) when two are tied."""
    ranked = sorted(scores.items(), key=lambda pair: pair[1], reverse=True)
    if not ranked or ranked[0][1] < MIN_SCORE:
        return None, 0.0, False
    if len(ranked) > 1 and ranked[0][1] - ranked[1][1] < TIE_MARGIN:
        return None, 0.0, True
    return ranked[0][0], ranked[0][1], False


def _field_number(text_key: str, label: str, pattern) -> int | None:
    """«فصل ۳» / «فصل سه» in a normalized text; None when absent.

    Delegates to suggest.parse_number so filename and content parsing
    can never disagree (whole words, longest-first, ordinals, 1..MAX).
    """
    return parse_number(text_key, label, pattern)


def _majority_number(text_key: str, label: str, pattern,
                     name_hint: int | None = None) -> int | None:
    """The «فصل N» a page is ABOUT, not merely the first one it names.

    A فهرست listing فصل ۱…۸ once each, then «فصل ۳» repeated in the
    body, must yield 3. Most frequent wins; on a tie the filename's
    number wins if it is among the tied ones, else the earliest — so a
    page naming each number once behaves exactly as before.
    """
    if not text_key:
        return None
    hits: list[tuple[int, int]] = []          # (position, number)
    for m in pattern.finditer(text_key):
        number = int(m.group(1))
        if 1 <= number <= MAX_CHAPTER:
            hits.append((m.start(), number))
    taken: list[tuple[int, int]] = []         # spans already claimed
    for word, number in _NUMBER_WORDS:
        phrase = re.compile(r"(?<!\w)" + re.escape(f"{label} {word}") + r"(?!\w)")
        for m in phrase.finditer(text_key):
            if any(s <= m.start() < e for s, e in taken):
                continue                      # «دوازده» already counted
            taken.append((m.start(), m.end()))
            hits.append((m.start(), number))
    if not hits:
        return None
    counts: dict[int, int] = {}
    first: dict[int, int] = {}
    for pos, number in hits:
        counts[number] = counts.get(number, 0) + 1
        first[number] = min(pos, first.get(number, pos))
    best = max(counts.values())
    tied = [n for n, c in counts.items() if c == best]
    if name_hint in tied:
        return name_hint
    return min(tied, key=lambda n: first[n])


def _kind(text_key: str, name_key: str) -> tuple[str | None, float, bool]:
    """(kind, score, came_from_text) — text beats the filename."""
    for hint_key, kind in KIND_HINT_KEYS:
        if _count(text_key, hint_key):
            return kind, W_KIND_TEXT, True
    for hint_key, kind in KIND_HINT_KEYS:
        if _count(name_key, hint_key):
            return kind, W_KIND_NAME, False
    return None, 0.0, False
