"""Where sent feedback goes (مقصد بازخورد), and whether it may go.

These defaults are baked into a release build: before giving the app to
friends, set FEEDBACK_ENDPOINT to an HTTPS URL that accepts a JSON POST
(Formaloo's API, a Cloudflare Worker, Formspree, …) and optionally
FEEDBACK_FORM_URL to a web form for the «open in browser» fallback.
Users can override both in settings.json without rebuilding. Empty
endpoint = feedback is only saved locally. See docs/feedback-setup.md.

Sending is opt-in: ``feedback_enabled`` is False unless the settings
explicitly turn it on, so the baked endpoint alone never causes a
network call on a machine whose owner has not asked for it.
"""
from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path
from urllib.parse import urlsplit

FEEDBACK_ENDPOINT = "https://formspree.io/f/mvkknjga"
FEEDBACK_FORM_URL = ""

_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


def validate_feedback_endpoint(url) -> bool:
    """True for an endpoint feedback may be POSTed to: https anywhere,
    plain http only on a loopback host (local development), no embedded
    credentials, no other schemes."""
    if not isinstance(url, str) or not url.strip() or len(url) > 2048:
        return False
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return False
    if parts.username or parts.password:
        return False
    if parts.scheme == "https":
        return bool(parts.hostname)
    if parts.scheme == "http":
        return (parts.hostname or "").lower() in _LOOPBACK_HOSTS
    return False


def validate_feedback_form_url(url) -> bool:
    """True for a web-form URL: http or https with a host, no embedded
    credentials. (An empty value is allowed at save time and is handled
    by the caller, not here.)"""
    if not isinstance(url, str) or not url.strip() or len(url) > 2048:
        return False
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return False
    if parts.username or parts.password:
        return False
    return parts.scheme in ("http", "https") and bool(parts.hostname)


def feedback_enabled(settings=None) -> bool:
    """Whether feedback egress is switched on. Off by default; only an
    explicit ``feedback_enabled: true`` in settings turns it on (an
    explicit endpoint override alone does not)."""
    if not isinstance(settings, dict):
        return False
    return settings.get("feedback_enabled") is True


def resolve_feedback_endpoint(settings=None) -> str:
    """The endpoint to POST to, or "" when feedback must stay local:
    disabled, or the configured endpoint fails validation. An explicit
    empty ``feedback_endpoint`` in settings disables sending (the user
    cleared the field); only a missing key falls back to the default."""
    if not feedback_enabled(settings):
        return ""
    if "feedback_endpoint" in settings:
        endpoint = settings.get("feedback_endpoint")
    else:
        endpoint = FEEDBACK_ENDPOINT
    return endpoint if validate_feedback_endpoint(endpoint) else ""


def feedback_storage_dir() -> Path:
    """Per-user app-data folder for the feedback queue and draft —
    deliberately OUTSIDE the library folder, so a shared or exported
    library never carries plaintext feedback/drafts with it."""
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or str(
            Path.home() / "AppData" / "Local")
        return Path(base) / "DarsPack" / "feedback"
    xdg_data = os.environ.get("XDG_DATA_HOME") or str(
        Path.home() / ".local" / "share")
    return Path(xdg_data) / "DarsPack" / "feedback"


def pending_queue_path() -> Path:
    return feedback_storage_dir() / "feedback_pending.json"


def draft_path() -> Path:
    return feedback_storage_dir() / "feedback_draft.json"


def feedback_mirror_path() -> Path:
    """The local feedback.jsonl mirror, in the same app-data folder."""
    return feedback_storage_dir() / "feedback.jsonl"


_MIGRATION_MARKER = ".feedback_storage_migrated"
_FEEDBACK_FILES = ("feedback_pending.json", "feedback_draft.json",
                   "feedback.jsonl")


def migrate_feedback_storage(lib_root) -> Path:
    """Move feedback files left in a library root into
    :func:`feedback_storage_dir`, once (marker-guarded).

    Older builds kept the pending queue, the draft and the local
    mirror beside catalog.db; a shared library folder must not carry
    them. On the first use after this migration exists, the files are
    moved (the pending queue is merged if the destination already has
    one, the mirror appended), the sources are removed, and a marker
    in the destination prevents any later re-run from touching files
    the user may have placed by hand afterwards.
    """
    dest = feedback_storage_dir()
    dest.mkdir(parents=True, exist_ok=True)
    marker = dest / _MIGRATION_MARKER
    if lib_root is None or marker.exists():
        return dest
    src_root = Path(lib_root)
    if src_root.resolve() != dest.resolve():
        for name in _FEEDBACK_FILES:
            src = src_root / name
            target = dest / name
            if not src.is_file():
                continue
            if not target.exists():
                shutil.move(str(src), str(target))
            elif name == "feedback_pending.json":
                try:
                    old = json.loads(target.read_text(encoding="utf-8"))
                    new = json.loads(src.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue            # keep both; never destroy data
                merged = (old if isinstance(old, list) else []) + \
                    (new if isinstance(new, list) else [])
                target.write_text(json.dumps(merged, ensure_ascii=False),
                                  encoding="utf-8")
                src.unlink(missing_ok=True)
            elif name == "feedback.jsonl":
                with open(src, encoding="utf-8") as f, \
                        open(target, "a", encoding="utf-8") as out:
                    shutil.copyfileobj(f, out)
                src.unlink(missing_ok=True)
            else:                       # draft: the newer one wins
                src.unlink(missing_ok=True)
    marker.write_text("1\n", encoding="utf-8")
    return dest


def drop_one_pending(entries, payload) -> list:
    """A new list with only the FIRST queued entry equal to ``payload``
    removed. Two legitimately identical submissions queued at
    different times are two entries; dropping every match would
    silently discard the second one unsent."""
    remaining = []
    dropped = False
    for entry in entries or []:
        if not dropped and isinstance(entry, dict) \
                and entry.get("payload") == payload:
            dropped = True
            continue
        remaining.append(entry)
    return remaining
