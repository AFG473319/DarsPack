"""Tests for the shared PDF text scanner (core/pdftext.py).

Both PDF readers (the MCP preview and opt-in content detection) go
through stream_text, so its operator parsing and its early stop are
pinned here once instead of through two indirect callers.
"""
import zlib

from darspack.core.pdftext import stream_text


def _pdf(*streams: bytes) -> bytes:
    """A PDF-shaped byte string with one `stream ... endstream` per body."""
    parts = [b"%PDF-1.4"]
    for body in streams:
        parts.append(b"stream\n" + zlib.compress(body) + b"\nendstream")
    return b"\n".join(parts)


def test_stream_text_joins_tj_and_tj_array():
    data = _pdf(b"BT (hello) Tj [(Hello) 10 (World)] TJ ET")
    assert stream_text(data) == "hello Hello World"


def test_tj_array_kerning_between_letters_inserts_a_space():
    # known quirk (open for a later ruling): every string inside one TJ
    # array becomes its own chunk, so a word split by kerning loses its
    # join («wor» + «ld» → "wor ld"). Pinned so changing it is deliberate.
    assert stream_text(_pdf(b"[(wor) 10 (ld)] TJ")) == "wor ld"


def test_stream_text_reads_uncompressed_streams():
    # not zlib: the scanner falls back to the raw stream body
    data = b"%PDF-1.4\nstream\n(plain) Tj\nendstream"
    assert stream_text(data) == "plain"


def test_stream_text_collapses_whitespace():
    data = _pdf(b"(line one) Tj\n\n(line   two) Tj")
    assert stream_text(data) == "line one line two"


def test_stream_text_empty_input():
    assert stream_text(b"") == ""
    assert stream_text(b"%PDF-1.4\nno streams here") == ""


def test_stream_text_stops_after_the_requested_amount():
    """max_chars is a stop condition, not just a truncation: once
    max_chars * 2 characters are collected, later streams are not read
    at all (a scanned PDF's image streams after the text are skipped)."""
    early = b"(" + b"x" * 40 + b") Tj"
    late = b"(LATE-MARKER) Tj"
    data = _pdf(early, late)
    out = stream_text(data, max_chars=10)
    assert out.count("x") == 40
    assert "LATE-MARKER" not in out
    # with room for everything, the same file yields the marker — so the
    # early stop above is a real stop, not a regex that never matched
    assert "LATE-MARKER" in stream_text(data, max_chars=1000)
