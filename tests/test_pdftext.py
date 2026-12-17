"""Tests for the shared PDF text scanner (core/pdftext.py).

Both PDF readers (the MCP preview and opt-in content detection) go
through stream_text, so its operator parsing and its early stop are
pinned here once instead of through two indirect callers.
"""
import time
import zlib

from darspack.core import pdftext
from darspack.core.pdftext import pdf_title, stream_text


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


def test_stream_text_total_decompressed_budget_caps_work_without_text(monkeypatch):
    """Many textless streams must stop at the aggregate decompressed
    budget, not expand every stream just because no text was found."""
    blob = zlib.compress(b"x" * (1024 * 1024))
    data = b"%PDF-1.4\n" + (b"stream\n" + blob + b"\nendstream\n") * 2000
    calls = []
    original = pdftext._capped_body

    def counting(raw, limit=pdftext.MAX_STREAM_BYTES):
        calls.append(1)
        return original(raw, limit)

    monkeypatch.setattr(pdftext, "_capped_body", counting)
    start = time.perf_counter()
    assert stream_text(data) == ""
    assert time.perf_counter() - start < 5
    # 4 MiB of budget at 1 MiB per stream is a handful of expansions,
    # never anything like all 2000 streams.
    assert len(calls) <= 8


def test_stream_text_stream_count_cap(monkeypatch):
    """Even tiny streams stop at the stream-count cap."""
    blob = zlib.compress(b"zz")
    data = b"%PDF-1.4\n" + (b"stream\n" + blob + b"\nendstream\n") * 500
    calls = []
    original = pdftext._capped_body

    def counting(raw, limit=pdftext.MAX_STREAM_BYTES):
        calls.append(1)
        return original(raw, limit)

    monkeypatch.setattr(pdftext, "_capped_body", counting)
    assert stream_text(data) == ""
    assert len(calls) <= pdftext.MAX_STREAM_COUNT


def test_pdf_title_repeated_open_is_fast():
    data = b"/Title(" * 25000
    start = time.perf_counter()
    assert pdf_title(data) == ""
    assert time.perf_counter() - start < 2


def test_stream_text_unclosed_bracket_run_is_fast():
    body = b"[" * 200000 + b" TJ"
    start = time.perf_counter()
    assert stream_text(_pdf(body)) == ""
    assert time.perf_counter() - start < 2


def test_stream_text_oversized_array_does_not_hide_later_text():
    body = b"[" + b"(x) 10 " * 5000 + b"] TJ [(hello) 5 (world)] TJ"
    out = stream_text(_pdf(body))
    assert "hello" in out and "world" in out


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
