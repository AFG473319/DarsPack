"""Tests for the i18n dictionaries (دوزبانه — a scored requirement).

The whole mechanism is two plain dicts and one lookup; what must never
break is fa/en parity (a key added to one language but not the other
would show raw English text in the Persian UI, or vice versa) and the
language switch restoring cleanly — the dialogs read the module-global
language, so a test that leaves it on English would silently turn every
later dialog test English too.
"""
import re
from pathlib import Path

from darspack import i18n


def test_fa_and_en_have_exactly_the_same_keys():
    assert set(i18n.STRINGS["fa"]) == set(i18n.STRINGS["en"])


def test_every_string_is_nonempty_text():
    for lang, strings in i18n.STRINGS.items():
        for key, value in strings.items():
            assert isinstance(value, str) and value.strip(), f"{lang}:{key}"


def test_tr_switches_to_english_and_back():
    i18n.set_language("en")
    try:
        assert i18n.tr("app_title") == "DarsPack"
    finally:
        i18n.set_language("fa")      # restore: later tests must stay Persian
    assert i18n.tr("app_title") == "درس‌پک"


def test_unknown_key_falls_back_to_the_key_itself():
    assert i18n.tr("no_such_key") == "no_such_key"


def test_num_formats_digits_for_the_active_language():
    """i18n.num() is the one place UI numbers become Persian digits —
    English stays Latin, Persian uses ۰-۹."""
    assert i18n.num(3) == "۳"
    assert i18n.num("1405-1406") == "۱۴۰۵-۱۴۰۶"
    i18n.set_language("en")
    try:
        assert i18n.num(3) == "3"
    finally:
        i18n.set_language("fa")
    assert i18n.num(3) == "۳"


def test_invalid_language_code_stays_persian():
    i18n.set_language("xx")
    try:
        assert i18n.language() == "fa"
        assert i18n.tr("app_title") == "درس‌پک"
    finally:
        i18n.set_language("fa")


def test_all_source_tr_keys_exist_in_strings():
    """Scan all Python files in src/ for tr(...) calls and assert every key exists in STRINGS."""
    src_dir = Path(__file__).parent.parent / "src"
    pattern = re.compile(r'\btr\(\s*["\']([a-zA-Z0-9_]+)["\']')
    found_keys = set()
    for py_file in src_dir.rglob("*.py"):
        text = py_file.read_text(encoding="utf-8")
        for m in pattern.finditer(text):
            found_keys.add(m.group(1))

    missing_fa = {k for k in found_keys if k not in i18n.STRINGS["fa"]}
    missing_en = {k for k in found_keys if k not in i18n.STRINGS["en"]}
    assert not missing_fa, f"Missing keys in STRINGS['fa']: {missing_fa}"
    assert not missing_en, f"Missing keys in STRINGS['en']: {missing_en}"


def test_bidi_filename_wraps_mixed_rtl_filenames():
    # Persian + ASCII extension: the stem is inside an RTL isolate and the
    # extension gets its own LTR isolate+brackets
    assert i18n.bidi_filename("فارسی ریاضی.pdf") == \
        "\u200F\u2067فارسی ریاضی\u2069 \u2066(.pdf)\u2069"
    # non-FA language: the name is returned untouched
    assert i18n.bidi_filename("فارسی ریاضی.pdf", lang="en") == "فارسی ریاضی.pdf"
    # purely-Latin name in FA: untouched (no RTL content to wrap)
    assert i18n.bidi_filename("eng notes.pdf") == "eng notes.pdf"
    # Persian name without an ASCII-alnum extension: the whole name is wrapped
    assert i18n.bidi_filename("فارسی بدون پسوند") == "\u200F\u2067فارسی بدون پسوند\u2069"
    assert i18n.bidi_filename("") == ""


def test_tr_unknown_language_falls_back_to_fa():
    # an explicit lang outside the table ("fa-IR", "de") used to raise
    # KeyError; set_language validates, the tr() parameter does not
    assert i18n.tr("btn_export", "de") == i18n.tr("btn_export", "fa")
    assert i18n.tr("btn_export", "fa-IR") == i18n.tr("btn_export", "fa")


# --- direct unit tests for the bidi helpers (were only indirect) ---------------

def test_has_rtl_covers_all_four_rtl_blocks():
    assert i18n.has_rtl("ریاضی")                       # Arabic block (0600-06FF)
    assert not i18n.has_rtl("plain latin")
    assert not i18n.has_rtl("")
    assert i18n.has_rtl("\u0750")                      # Arabic Supplement
    assert i18n.has_rtl("\uFB50")                      # Arabic Presentation Forms-A
    assert i18n.has_rtl("\uFE70")                      # Arabic Presentation Forms-B


def test_isolate_rtl_wraps_rtl_only_and_passes_latin():
    wrapped = i18n.isolate_rtl("فارسی ۱۲۳")
    assert wrapped.startswith("\u200F\u2067") and wrapped.endswith("\u2069")
    assert i18n.isolate_rtl("latin 123") == "latin 123"
    assert i18n.isolate_rtl("") == ""


def test_bidi_filename_edge_dot_cases():
    # with RTL content, a leading dot («.فارسی»), a trailing dot («نام.»)
    # and a non-alphanumeric suffix («نام.pdf!») are not name+extension
    # shapes — the WHOLE name is wrapped so the extension cannot float to
    # the wrong side of the stem
    for name in (".فارسی", "نام.", "نام.pdf!", "نام.فارسی"):
        wrapped = i18n.bidi_filename(name)
        assert wrapped.startswith("\u200F\u2067"), name
        assert wrapped.endswith("\u2069"), name
        assert "(" not in wrapped, name                # no separate ext group
    # no RTL content at all → untouched, whatever the dots
    assert i18n.bidi_filename(".pdf") == ".pdf"


def test_tr_explicit_lang_parameter():
    # the explicit lang arg (used by bidi_filename) follows the same
    # lookup as the active language
    assert i18n.tr("app_title", lang="en") == "DarsPack"
    assert i18n.tr("app_title", lang="fa") == "درس‌پک"
def test_tr_unknown_explicit_lang_falls_back_to_fa():
    """Regression (2026-11-28): tr(key, lang=...) used to index STRINGS
    directly, so an unknown explicit lang raised KeyError — the guard in
    set_language did not cover the parameter path. Unknown langs now fall
    back to fa, exactly like set_language's invalid-code guard."""
    assert i18n.tr("app_title", lang="xx") == "درس‌پک"
    # an unknown KEY on an unknown lang still falls back to the key itself
    assert i18n.tr("no_such_key", lang="xx") == "no_such_key"
