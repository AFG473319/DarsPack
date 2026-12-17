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
#: is sliced, each decompressed stream is capped, the total amount
#: decompressed across every stream is capped, and the number of
#: streams scanned is capped. The budget applies whether or not any
#: text was found, so a file of many textless streams still stops
#: early instead of expanding every stream.
MAX_SCAN_BYTES = 4 * 1024 * 1024
MAX_STREAM_BYTES = 1024 * 1024
MAX_TOTAL_DECOMPRESSED_BYTES = 4 * 1024 * 1024
MAX_STREAM_COUNT = 256
MAX_TJ_ARRAY_BYTES = 8192
MAX_TITLE_BYTES = 8192

#: `(text) Tj` — one string shown at the current position. The
#: possessive body consumes escapes and non-paren characters in one
#: pass; a nested unescaped "(" fails only that start position.
_TJ_RE = re.compile(rb"\(((?:\\.|[^()\\])*+)\)\s*Tj")

_PAREN_RE = re.compile(rb"\(((?:\\.|[^()\\])*+)\)")
_WHITESPACE = b" \t\r\n\x0c\x0b\x00"


def _tj_array_bodies(body: bytes):
    """Yield the body of each `[...] TJ` array, bounded in size.

    A find-based scan replaces a regex over the whole stream: the
    closing "]" is located with bytes.find (linear, in C), an array
    body longer than MAX_TJ_ARRAY_BYTES is skipped by jumping to the
    first "[" that could still reach that "]" inside the bound, and
    only a bounded slice is ever handed to the string matcher. A long
    run of "[" with no "]" therefore costs one linear scan, not one
    rescan per bracket.
    """
    pos = 0
    while True:
        start = body.find(b"[", pos)
        if start < 0:
            return
        close = body.find(b"]", start + 1)
        if close < 0:
            return
        if close - start - 1 > MAX_TJ_ARRAY_BYTES:
            jump_from = max(start + 1, close - MAX_TJ_ARRAY_BYTES - 1)
            nxt = body.find(b"[", jump_from)
            if nxt < 0:
                return
            pos = nxt
            continue
        idx = close + 1
        while idx < len(body) and body[idx] in _WHITESPACE:
            idx += 1
        if body[idx:idx + 2] == b"TJ":
            yield body[start + 1:close]
        pos = close + 1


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


def _decode_pdf_string(raw: bytes) -> str:
    if raw.startswith(b"\xfe\xff"):
        return raw[2:].decode("utf-16-be", errors="ignore")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("latin-1", errors="ignore")


def pdf_title(data: bytes) -> str:
    """The document's /Title metadata, or "" — often correct in a
    Word-exported PDF even when the body text is CID-garbled.

    The first real /Title candidate is parsed directly and the value
    is bounded, instead of searching a pattern at every offset: a
    long run of "/Title(" with no closing paren costs one bounded
    parse of the first candidate, not a rescan per repetition. A
    candidate that is not a value at all ("/Titles", say) is stepped
    over with bytes.find, which stays linear across the whole scan.
    """
    if not data:
        return ""
    data = bytes(data[:MAX_SCAN_BYTES])
    search = 0
    while True:
        idx = data.find(b"/Title", search)
        if idx < 0:
            return ""
        pos = idx + len(b"/Title")
        while pos < len(data) and data[pos] in _WHITESPACE:
            pos += 1
        if pos >= len(data):
            return ""
        marker = data[pos:pos + 1]
        if marker == b"<":
            if data[pos:pos + 2] == b"<<":
                return ""            # a dictionary, not a hex string
            limit = min(len(data), pos + 1 + MAX_TITLE_BYTES)
            close = data.find(b">", pos + 1, limit + 1)
            if close < 0:
                return ""
            hexstr = re.sub(rb"\s+", b"", data[pos + 1:close])
            if len(hexstr) % 2:
                hexstr += b"0"
            try:
                text = _decode_pdf_string(
                    bytes.fromhex(hexstr.decode("ascii")))
            except ValueError:
                return ""
            return " ".join(text.split())
        if marker == b"(":
            end_limit = min(len(data), pos + 1 + MAX_TITLE_BYTES)
            i = pos + 1
            while i < end_limit:
                byte = data[i]
                if byte == 0x5C:                # backslash: skip escaped char
                    i += 2
                    continue
                if byte == 0x29:                # unescaped ')'
                    raw = re.sub(rb"\\([()\\])", rb"\1", data[pos + 1:i])
                    return " ".join(_decode_pdf_string(raw).split())
                i += 1
            return ""
        search = idx + len(b"/Title")


def _capped_body(raw: bytes, limit: int = MAX_STREAM_BYTES) -> bytes:
    """Decompressed stream body, capped at ``limit`` bytes.

    zlib streams are decompressed with an output limit so a small
    compressed bomb cannot expand without bound; anything that is not
    zlib falls back to the raw bytes, also capped.
    """
    if limit <= 0:
        return b""
    try:
        decomp = zlib.decompressobj()
        body = decomp.decompress(raw, limit)
        return body
    except zlib.error:
        return raw[:limit]


def stream_text(data: bytes, max_chars: int = 4000,
                max_decompressed_bytes: int = MAX_TOTAL_DECOMPRESSED_BYTES,
                max_streams: int = MAX_STREAM_COUNT) -> str:
    """Join the text drawn by Tj/TJ operators, in stream order.

    Stops once ``max_chars * 2`` characters are collected: the caller
    only needs a snippet, and a large scanned PDF is mostly image data.
    It also stops once ``max_decompressed_bytes`` have been expanded
    across all streams or ``max_streams`` streams have been scanned,
    whether or not any text was found — a file with thousands of
    textless streams must not cost thousands of decompressions.
    Text is decoded as UTF-8 with errors ignored — a PDF string in a
    legacy encoding comes out garbled, which the caller's confidence
    gate then rejects instead of trusting.
    """
    if not data:
        return ""
    data = bytes(data[:MAX_SCAN_BYTES])
    limit = max_chars * 2
    try:
        budget = max(0, int(max_decompressed_bytes))
    except (TypeError, ValueError):
        budget = MAX_TOTAL_DECOMPRESSED_BYTES
    try:
        stream_cap = max(0, int(max_streams))
    except (TypeError, ValueError):
        stream_cap = MAX_STREAM_COUNT
    chunks: list[str] = []
    total = 0
    decompressed = 0
    scanned = 0
    for raw in _stream_bodies(data):
        if total >= limit or scanned >= stream_cap or decompressed >= budget:
            break
        scanned += 1
        remaining = budget - decompressed
        body = _capped_body(raw, min(MAX_STREAM_BYTES, remaining))
        decompressed += len(body)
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
            for array in _tj_array_bodies(body):
                for item in _PAREN_RE.finditer(array):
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
