"""Windows 11 Fluent System & DWM backdrop integration.

Applies native Windows 11 Immersive Dark Mode, rounded corners, and
Mica / Acrylic system backdrop to top-level windows via dwmapi.dll.
Fails silently and safely on non-Windows platforms or in headless tests.
"""
from __future__ import annotations

import sys

# DwmSetWindowAttribute ids (dwmapi.h). 19 is the Windows 10 1809–2004
# spelling of the dark-mode switch; 20 replaced it from 20H1 on.
_DWMWA_USE_IMMERSIVE_DARK_MODE_OLD = 19
_DWMWA_USE_IMMERSIVE_DARK_MODE = 20
_DWMWA_WINDOW_CORNER_PREFERENCE = 33
_DWMWA_BORDER_COLOR = 34
_DWMWA_CAPTION_COLOR = 35
_DWMWA_TEXT_COLOR = 36
_DWMWA_SYSTEMBACKDROP_TYPE = 38

_DWMWCP_ROUND = 2
_DWMSBT_MAINWINDOW = 2          # Mica


def _colorref(hex_color: str) -> int:
    """#RRGGBB → the 0x00BBGGRR integer the colour attributes expect."""
    value = hex_color.lstrip("#")
    if len(value) != 6:
        raise ValueError(f"not a #RRGGBB colour: {hex_color!r}")
    red, green, blue = (int(value[i:i + 2], 16) for i in (0, 2, 4))
    return (blue << 16) | (green << 8) | red


def _window_handle(window) -> int:
    """The window's HWND, or 0 when there is no real window to talk to.

    Offscreen windows (the test suite) carry placeholder handles; DWM
    calls on those are at best useless and at worst block on a handle
    that belongs to something else, so they are skipped entirely.
    """
    if sys.platform != "win32" or window is None:
        return 0
    try:
        from PySide6.QtGui import QGuiApplication

        app = QGuiApplication.instance()
        if app is not None and app.platformName() == "offscreen":
            return 0
        # Never *create* a handle here: winId() on a window that has not
        # been shown yet forces native handles onto its ancestors too —
        # polish_dialog runs in dialog constructors, and that turned the
        # main window's central widget into a native child HWND. Windows
        # then routes WM_SETCURSOR to that child, Qt stops updating it,
        # and the last cursor (the share button's pointing hand) stuck
        # over the whole window. Windows without a handle yet are themed
        # by theme._WindowFrameStyler when they are shown.
        if not window.isWindow() or not window.internalWinId():
            return 0
        return int(window.internalWinId())
    except Exception:
        return 0


def set_titlebar_theme(window, dark: bool = True, background: str | None = None,
                       text: str | None = None, border: str | None = None) -> bool:
    """Paint a window's native title bar in the app's colours.

    `dark` picks the light or dark system frame — all Windows 10 can do.
    The three colours go further on Windows 11 22000+, where DWM accepts
    an explicit caption, caption-text and border colour. An attribute the
    OS does not know is ignored, so passing all of them is safe anywhere.

    Without this, only the main window followed the theme: every dialog
    kept the OS frame, which stays dark on a dark desktop even while the
    app runs the light theme.
    """
    if sys.platform != "win32":
        return False

    hwnd = _window_handle(window)
    if not hwnd:
        return False

    try:
        import ctypes
        from ctypes import wintypes

        dwmapi = ctypes.windll.dwmapi

        def set_int(attribute: int, value: int) -> int:
            data = ctypes.c_int(value)
            return dwmapi.DwmSetWindowAttribute(
                wintypes.HWND(hwnd), wintypes.DWORD(attribute),
                ctypes.byref(data), ctypes.sizeof(data))

        dark_value = 1 if dark else 0
        for attribute in (_DWMWA_USE_IMMERSIVE_DARK_MODE,
                          _DWMWA_USE_IMMERSIVE_DARK_MODE_OLD):
            if set_int(attribute, dark_value) == 0:
                break

        for attribute, colour in ((_DWMWA_CAPTION_COLOR, background),
                                  (_DWMWA_TEXT_COLOR, text),
                                  (_DWMWA_BORDER_COLOR, border)):
            if colour:
                set_int(attribute, _colorref(colour))
        return True
    except Exception:
        return False


def apply_fluent_window_effects(window, dark: bool = True,
                                background: str | None = None,
                                text: str | None = None,
                                border: str | None = None) -> bool:
    """Apply native Windows 11 Mica backdrop and titlebar styling.

    dark=False switches the titlebar (and Mica tint) to the light look,
    matching the light theme (پوسته‌ی روشن). The colour arguments theme
    the caption itself; see set_titlebar_theme."""
    if sys.platform != "win32":
        return False

    if not set_titlebar_theme(window, dark=dark, background=background,
                              text=text, border=border):
        return False

    hwnd = _window_handle(window)
    if not hwnd:
        return False

    try:
        import ctypes
        from ctypes import wintypes

        dwmapi = ctypes.windll.dwmapi

        def set_int(attribute: int, value: int) -> int:
            data = ctypes.c_int(value)
            return dwmapi.DwmSetWindowAttribute(
                wintypes.HWND(hwnd), wintypes.DWORD(attribute),
                ctypes.byref(data), ctypes.sizeof(data))

        # Windows 11 rounded corners (DWMWCP_ROUND).
        set_int(_DWMWA_WINDOW_CORNER_PREFERENCE, _DWMWCP_ROUND)
        # Windows 11 22H2+ system backdrop (DWMSBT_MAINWINDOW = Mica).
        set_int(_DWMWA_SYSTEMBACKDROP_TYPE, _DWMSBT_MAINWINDOW)
        return True
    except Exception:
        return False
