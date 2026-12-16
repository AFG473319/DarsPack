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

import os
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


def feedback_enabled(settings=None) -> bool:
    """Whether feedback egress is switched on. Off by default; only an
    explicit ``feedback_enabled: true`` in settings turns it on (an
    explicit endpoint override alone does not)."""
    if not isinstance(settings, dict):
        return False
    return settings.get("feedback_enabled") is True


def resolve_feedback_endpoint(settings=None) -> str:
    """The endpoint to POST to, or "" when feedback must stay local:
    disabled, or the configured endpoint fails validation."""
    if not feedback_enabled(settings):
        return ""
    endpoint = settings.get("feedback_endpoint") or FEEDBACK_ENDPOINT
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
