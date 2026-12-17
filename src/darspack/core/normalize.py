"""Persian text normalization (نرمال‌سازی متن فارسی).

Display keeps the user's original text exactly as typed. These helpers
build *match keys* instead — used for search and for comparing file
names — so that typing style never changes what matches:

- Arabic ي/ك become Persian ی/ک  (typing «رياضي» finds «ریاضی»)
- Arabic and Persian digits become Latin digits  («فصل ۳» matches «فصل 3»)
- diacritics (اعراب) and tatweel are removed
- ZWNJ (نیم‌فاصله) is treated as a space, so «نمونه‌سوال» matches «نمونه سوال»
- whitespace collapses to single spaces
"""
from __future__ import annotations

import unicodedata

# Arabic letters commonly mistyped for their Persian equivalents.
_AR_TO_FA = str.maketrans({"ي": "ی", "ك": "ک", "ۀ": "ه", "ة": "ه"})

# All ten Arabic-Indic and Extended Arabic-Indic digits → ASCII 0-9.
_TO_LATIN = str.maketrans("۰۱۲۳۴۵۶۷۸۹" + "٠١٢٣٤٥٦٧٨٩", "0123456789" * 2)
_TO_PERSIAN = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")

ZWNJ = "\u200c"

# One table for normalize(): the three substitutions above plus dropping
# combining marks (fatha, kasra, sukun, …) and tatweel (کشیده), and
# treating ZWNJ as a space. Disjoint character sets, so a single pass
# gives exactly what three chained passes used to.
_NORMALIZE_TABLE = {
    **_AR_TO_FA,
    **_TO_LATIN,
    ord(ZWNJ): " ",
    **{cp: None for cp in (*range(0x064B, 0x0660), 0x0670, 0x0640)},
    # Controls and bidi controls are dropped from match keys; the
    # whitespace controls become a space so words stay separated.
    **{cp: None for cp in range(0x20) if cp not in (9, 10, 11, 12, 13)},
    **{cp: None for cp in range(0x7F, 0xA0)},
    **{cp: None for cp in (*range(0x202A, 0x2030), *range(0x2066, 0x206A),
                            0x200E, 0x200F, 0x061C, 0xFEFF)},
}

# Control characters and bidi controls never belong in a match key or a
# stored display string: C0/C1 controls, bidi embeddings/overrides and
# isolates, directional marks and the BOM. ZWNJ/ZWJ are deliberately NOT
# in this set — Persian half-spaces are real text.
_BIDI_CONTROLS = frozenset(
    (*range(0x202A, 0x2030), *range(0x2066, 0x206A),
     0x200E, 0x200F, 0x061C, 0xFEFF))

#: Length caps for stored display text, enforced at the core entry points.
MAX_NAME_LEN = 500
MAX_SUBJECT_LEN = 120
MAX_TAG_LEN = 64
MAX_NOTE_LEN = 2000
MAX_TEACHER_LEN = 120
MAX_SCHOOL_YEAR_LEN = 64
MAX_TAGS_PER_FILE = 50


def _is_control(cp: int) -> bool:
    return cp < 0x20 or 0x7F <= cp <= 0x9F


def strip_controls(text, *, allow_newline: bool = False) -> str:
    """Drop C0/C1 controls and bidi controls from `text`.

    Tabs/newlines are kept only when `allow_newline` is set (notes);
    single-line names treat them as controls. Non-text input becomes "".
    """
    if not isinstance(text, str):
        return ""
    out = []
    for ch in text:
        cp = ord(ch)
        if cp in _BIDI_CONTROLS:
            continue
        if _is_control(cp):
            if allow_newline and ch in ("\n", "\t", "\r"):
                out.append("\n" if ch == "\r" else ch)
            continue
        out.append(ch)
    return "".join(out)


def sanitize_text(text, max_len: int, *, allow_newline: bool = False,
                  field: str = "text") -> str:
    """Clean stored display text; raise ValueError when over the cap.

    Strips control/bidi characters first, then checks length, so a
    hostile overlong value fails loudly instead of being silently
    truncated into a different-looking name.
    """
    if text is None:
        cleaned = ""
    elif not isinstance(text, str):
        raise ValueError(f"{field} must be text")
    else:
        cleaned = strip_controls(text, allow_newline=allow_newline)
    if len(cleaned) > max_len:
        raise ValueError(f"{field} is too long (max {max_len} characters)")
    return cleaned


def clean_int_value(value, lo: int = 0, hi: int = 40) -> int | None:
    """Strict integer-field cleaning: int, or a digit string, else None.

    Bools and floats are rejected (3.9 must not silently become 3),
    strings must be digits only after Persian/Arabic digit conversion,
    and the result must lie in [lo, hi]. Blanks and junk become None.
    """
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        number = value
    elif isinstance(value, str):
        digits = latin_digits(value.strip())
        if not digits or not digits.isdigit():
            return None
        try:
            number = int(digits)
        except ValueError:
            return None
    else:
        return None
    return number if lo <= number <= hi else None


def latin_digits(text: str | None) -> str:
    """Convert Persian/Arabic digits to Latin digits."""
    if not text:
        return ""
    return text.translate(_TO_LATIN)


def persian_digits(text: str | None) -> str:
    """Convert Latin digits to Persian digits (for UI display)."""
    if not text:
        return ""
    return text.translate(_TO_PERSIAN)


def normalize(text: str) -> str:
    """Canonical form used for matching keys (see module docstring)."""
    if not text:
        return ""
    text = unicodedata.normalize("NFC", text)
    # str.split() splits on the same Unicode whitespace runs the old
    # regex matched, and drops leading/trailing whitespace too.
    return " ".join(text.translate(_NORMALIZE_TABLE).split())


def match_key(text: str) -> str:
    """normalize + casefold — the key for names, tags, subjects, queries."""
    return normalize(text).casefold()
