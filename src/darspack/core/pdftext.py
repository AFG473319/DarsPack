"""Minimal PDF text scanning with the standard library only (متن PDF).

A school PDF exported from Word keeps its text in FlateDecode content
streams as `(text) Tj` or `[(a) 10 (b)] TJ` operators. Reading those
operators covers the common case without adding a PDF library — the
project stays dependency-light on purpose (docs/dependencies.md).

Two callers share this scanner: the MCP preview (`mcp/extractor.py`)
and the opt-in content detection (`core/detect.py`). Both only need a
snippet, so scanning stops early.

An empty result is normal, not an error: a scanned page is one big
image, and a PDF built with embedded CID fonts stores glyph ids instead
of readable characters. Callers must treat "" as «no text layer» and
fall back to the filename heuristic.
"""
from __future__ import annotations

import re
import zlib

#: Bounds for the scan work: callers only need a snippet, so a crafted
#: or huge stream must never cost unbounded time or memory. The input
#: is sliced, each decompressed stream is capped, and the string
#: patterns below are possessive so a long run of "(" or "[" cannot
#: backtrack quadratically.
MAX_SCAN_BYTES = 4 * 1024 * 1024
MAX_STREAM_BYTES = 1024 * 1024

#: `(text) Tj` — one string shown at the current position. The
#: possessive body consumes escapes and non-paren characters in one
#: pass; a nested unescaped "(" fails only that start position.
_TJ_RE = re.compile(rb"\(((?:\\.|[^()\\])*+)\)\s*Tj")

#: `[(a) 10 (b)] TJ` — several strings with kerning between them. The
#: body is everything up to the first "]", also possessive.
_TJ_ARRAY_RE = re.compile(rb"\[([^\]]*+)\]\s*TJ")
_PAREN_RE = re.compile(rb"\(((?:\\.|[^()\\])*+)\)")


def _stream_bodies(data: bytes):
    """Yield each `stream`...`endstream` body in order (linear scan).

    A bytes.find loop replaces a dot-star regex: repeated "stream"
    keywords with no endstream cannot rescan the tail per keyword.
    """
    pos = 0
    while True:
        start = data.find(b"stream", pos)
        if start < 0:
            return
        if start >= 3 and data[start - 3:start] == b"end":
            pos = start + 6               # inside "endstream": not a keyword
            continue
        body_start = start + 6
        while body_start < len(data) and data[body_start] in (10, 13):
            body_start += 1
        if body_start == start + 6:
            pos = start + 6               # "stream" not followed by EOL
            continue
        end = data.find(b"endstream", body_start)
        if end < 0:
            return
        body_end = end
        while body_end > body_start and data[body_end - 1] in (10, 13):
            body_end -= 1
        yield data[body_start:body_end]
        pos = end + 9


#: `/Title (literal)` or `/Title <FEFF…hex>` in the Info dictionary.
_TITLE_LIT_RE = re.compile(rb"/Title\s*\(((?:\\.|[^\\)]){0,8192})\)", re.DOTALL)
_TITLE_HEX_RE = re.compile(rb"/Title\s*<([0-9A-Fa-f\s]{0,8192})>")


def _decode_pdf_string(raw: bytes) -> str:
    if raw.startswith(b"\xfe\xff"):
        return raw[2:].decode("utf-16-be", errors="ignore")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("latin-1", errors="ignore")


def pdf_title(data: bytes) -> str:
    """The document's /Title metadata, or "" — often correct in a
    Word-exported PDF even when the body text is CID-garbled."""
    if not data:
        return ""
    data = bytes(data[:MAX_SCAN_BYTES])
    m = _TITLE_HEX_RE.search(data)
    if m:
        hexstr = re.sub(rb"\s+", b"", m.group(1))
        if len(hexstr) % 2:
            hexstr += b"0"
        try:
            text = _decode_pdf_string(bytes.fromhex(hexstr.decode("ascii")))
        except ValueError:
            text = ""
        if text.strip():
            return " ".join(text.split())
    m = _TITLE_LIT_RE.search(data)
    if m:
        raw = re.sub(rb"\\([()\\])", rb"\1", m.group(1))
        return " ".join(_decode_pdf_string(raw).split())
    return ""


def _capped_body(raw: bytes) -> bytes:
    """Decompressed stream body, capped at MAX_STREAM_BYTES.

    zlib streams are decompressed with an output limit so a small
    compressed bomb cannot expand without bound; anything that is not
    zlib falls back to the raw bytes, also capped.
    """
    try:
        decomp = zlib.decompressobj()
        body = decomp.decompress(raw, MAX_STREAM_BYTES)
        return body
    except zlib.error:
        return raw[:MAX_STREAM_BYTES]


def stream_text(data: bytes, max_chars: int = 4000) -> str:
    """Join the text drawn by Tj/TJ operators, in stream order.

    Stops once ``max_chars * 2`` characters are collected: the caller
    only needs a snippet, and a large scanned PDF is mostly image data.
    Text is decoded as UTF-8 with errors ignored — a PDF string in a
    legacy encoding comes out garbled, which the caller's confidence
    gate then rejects instead of trusting.
    """
    if not data:
        return ""
    data = bytes(data[:MAX_SCAN_BYTES])
    limit = max_chars * 2
    chunks: list[str] = []
    total = 0
    for raw in _stream_bodies(data):
        if total >= limit:
            break
        body = _capped_body(raw)
        # Cheap token gates: a stream with no Tj/TJ operator at all
        # (image data, a paren bomb) skips the regex scans entirely.
        tj_items = _TJ_RE.finditer(body) if b"Tj" in body else ()
        for item in tj_items:
            text = item.group(1).decode("utf-8", errors="ignore").strip()
            if text:
                chunks.append(text)
                total += len(text)
                if total >= limit:
                    break
        if total < limit and b"TJ" in body:
            for array in _TJ_ARRAY_RE.finditer(body):
                for item in _PAREN_RE.finditer(array.group(1)):
                    text = item.group(1).decode(
                        "utf-8", errors="ignore").strip()
                    if text:
                        chunks.append(text)
                        total += len(text)
                        if total >= limit:
                            break
                if total >= limit:
                    break
    return re.sub(r"\s+", " ", " ".join(chunks)).strip()
