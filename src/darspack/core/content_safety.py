"""Suffixes whose files run code (or hand control to another program)
when opened.

One set, shared by every path a file can enter or leave by: LAN/phone
upload, package import, the agent tools, and the desktop open
confirmation. A file with one of these suffixes may still be *stored*
by a manual import the user explicitly picked — the set is for
refusing network/package ingress and for warning before opening.
"""
from __future__ import annotations

DANGEROUS_SUFFIXES = frozenset({
    ".exe", ".msi", ".bat", ".cmd", ".ps1", ".com", ".scr", ".jar",
    ".hta", ".lnk", ".html", ".htm", ".svg", ".docm", ".xlsm", ".pptm",
    ".vbs", ".js", ".jse", ".wsf", ".reg", ".py", ".iso", ".img",
    ".url", ".chm", ".inf", ".scf", ".gadget", ".appx",
})


def dangerous_suffix_of(name) -> str:
    """The dangerous suffix `name` ends with (lowercase), or ""."""
    if not isinstance(name, str):
        return ""
    # Windows strips trailing dots and spaces when creating a file:
    # «evil.exe.» and «evil.exe » both become an executable «evil.exe».
    # Strip them before reading the suffix so a trailing-dot disguise
    # cannot slip past the upload, package and open guards.
    text = name.strip().rstrip(". ").lower()
    dot = text.rfind(".")
    if dot < 0:
        return ""
    suffix = text[dot:]
    return suffix if suffix in DANGEROUS_SUFFIXES else ""


def has_dangerous_suffix(*names) -> bool:
    """True when any given display/stored name ends dangerously."""
    return any(dangerous_suffix_of(name) for name in names)
