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

#: Content streams: `stream` … `endstream`. The dot matches newlines
#: because a compressed stream is binary. Non-greedy so each stream is
#: read on its own instead of one giant span from the first to the last.
_STREAM_RE = re.compile(rb"stream[\r\n]+(.*?)[\r\n]+endstream", re.DOTALL)

#: `(text) Tj` — one string shown at the current position.
_TJ_RE = re.compile(rb"\((.*?)\)\s*Tj")

#: `[(a) 10 (b)] TJ` — several strings with kerning between them.
_TJ_ARRAY_RE = re.compile(rb"\[(.*?)\]\s*TJ")
_PAREN_RE = re.compile(rb"\((.*?)\)")


#: `/Title (literal)` or `/Title <FEFF…hex>` in the Info dictionary.
_TITLE_LIT_RE = re.compile(rb"/Title\s*\(((?:\\.|[^\\)])*)\)", re.DOTALL)
_TITLE_HEX_RE = re.compile(rb"/Title\s*<([0-9A-Fa-f\s]+)>")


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


def stream_text(data: bytes, max_chars: int = 4000) -> str:
    """Join the text drawn by Tj/TJ operators, in stream order.

    Stops once ``max_chars * 2`` characters are collected: the caller
    only needs a snippet, and a large scanned PDF is mostly image data.
    Text is decoded as UTF-8 with errors ignored — a PDF string in a
    legacy encoding comes out garbled, which the caller's confidence
    gate then rejects instead of trusting.
    """
    chunks: list[str] = []
    total = 0
    for match in _STREAM_RE.finditer(data):
        raw = match.group(1)
        try:
            body = zlib.decompress(raw)
        except zlib.error:
            body = raw          # uncompressed stream, or another filter
        for item in _TJ_RE.findall(body):
            text = item.decode("utf-8", errors="ignore").strip()
            if text:
                chunks.append(text)
                total += len(text)
        for array in _TJ_ARRAY_RE.findall(body):
            for item in _PAREN_RE.findall(array):
                text = item.decode("utf-8", errors="ignore").strip()
                if text:
                    chunks.append(text)
                    total += len(text)
        if total >= max_chars * 2:
            break
    return re.sub(r"\s+", " ", " ".join(chunks)).strip()
