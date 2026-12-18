"""The visual system (سامانه‌ی ظاهر): one palette, one QSS, one font.

Every colour and size the UI uses lives here. Widgets never hard-code a
hex value; they use an objectName that the stylesheet paints. That keeps
the dark theme consistent and makes any future theme a palette dict plus
one registry entry instead of a hunt through the code.

The palette comes from the brand mark: navy #2d3f6e, cream #f6edda and
the saffron bookmark #e0a83c. Saffron is an accent only — white text on
it is 2.9:1, so primary buttons use dark text (8.5:1).
"""
from __future__ import annotations

import re
import sys
from string import Template

from PySide6.QtCore import (
    QEasingCurve, QEvent, QObject, QPoint, QPropertyAnimation, QRect, QRectF,
    QSize, Qt,
)
from PySide6.QtGui import (
    QColor, QFontDatabase, QFontMetrics, QPainter, QPainterPath, QPalette, QPen,
)
from PySide6.QtWidgets import (
    QApplication, QComboBox, QListView, QMenu, QStyle,
    QStyledItemDelegate, QWidget,
)

from .. import asset_path

FONT_FAMILY = "Vazirmatn"
# Segoe UI exists only on Windows; on Linux fall back to Noto Sans
# (Qt falls back further to the system default if that is missing too).
FONT_FALLBACK = "Segoe UI" if sys.platform == "win32" else "Noto Sans"

# The user-facing font size setting (Settings «اندازه‌ی قلم», 8–18 pt)
# drives every text size in the UI: the application font covers widgets
# without an explicit QSS size, and every hardcoded size below is written
# for the 10 pt base and scaled proportionally so titles stay bigger than
# body text and captions stay smaller at any setting.
BASE_FONT_SIZE = 10
FONT_SIZE_MIN = 8
FONT_SIZE_MAX = 18

PALETTE = {
    "bg": "#14161b",
    "surface": "#1a1d24",
    "surface_2": "#22262f",
    "surface_3": "#2a2f39",
    "header": "#1e222a",
    "alt_row": "#171a20",
    "border": "#2e3440",
    "border_soft": "#242932",
    "text": "#e9e6df",
    "muted": "#9aa0ab",
        "faint": "#808692",
    "primary": "#2d3f6e",
    "primary_hover": "#3a5290",
    "accent": "#e0a83c",
    "accent_hover": "#efb84f",
    "on_accent": "#1c1508",
    "accent_soft": "#3a2f18",
    "accent_text": "#f0c56a",
    "selection": "#2a3a63",
    "selection_text": "#e9e6df",
    "text_on_primary": "#e9e6df",
    "danger": "#d9736e",
    "danger_soft": "#3a2020",
    "success": "#8fd08f",
    "scroll": "#475166",
    "scroll_hover": "#5d6a82",
    "placeholder": "#8e95a2",

    # Navigation rail (previously inline in the QSS)
    "nav_bg": "#141720",
    "nav_text": "#cfd4dc",
    "nav_hover_text": "#ffffff",
    "nav_hover_bg": "#1d2330",
    "nav_hover_border": "#2b3446",
    "nav_pressed_bg": "#181d28",
    "nav_active_bg": "#202634",
    "nav_active_text": "#ffffff",
    "nav_active_border": "#2e384b",
    "nav_active_hover_bg": "#252c3c",
    "nav_active_hover_border": "#39455c",
    "nav_section": "#7b8393",
    "nav_badge_text": "#f6c453",
    "nav_badge_bg": "rgba(230, 179, 77, 0.16)",
    "nav_badge_border": "rgba(230, 179, 77, 0.30)",
    "nav_divider": "rgba(255, 255, 255, 0.07)",
    "nav_border_line": "rgba(255, 255, 255, 0.05)",

    # Hairline borders that were rgba(255,...) whites
    "header_line": "rgba(255, 255, 255, 0.06)",
    "table_line": "rgba(255, 255, 255, 0.08)",

    # Generic interactive states (chips, buttons, segments, menus)
    "hover_bg": "#323b4c",
    "hover_text": "#ffffff",
    "hover_border": "#4a576e",
    "hover_border_btn": "#4d5d77",
    "hover_border_alt": "#4a5870",
    "hover_border_input": "#455269",
    "segment_hover_bg": "#2c3547",
    "ghost_hover_bg": "#283140",
    "icon_hover_bg": "#2a3444",
    "iconghost_pressed_bg": "#1e2532",
    "iconghost_pressed_border": "#3c495e",
    "star_hover_bg": "#252b36",
    "star_hover_border": "#3c495e",
    "check_border": "#4d5669",

    # Custom-painted menus (_MenuStyler)
    "menu_border": "#3c495e",
    "menu_hover_border": "#4a5870",
    "menu_hover_sc": "#d0d7e3",
    "menu_separator": "#16ffffff",

    # Amber warning tints (text needs a darker partner in light mode).
    # The pill/callout tints below are tokens too: they are derived from
    # the saffron accent, so a theme that swaps the accent (green) tints
    # them with its own accent, while dark and light keep these literal
    # values and stay pixel-identical.
    "warn_text": "#f4c96b",
    "warn_text_hover": "#ffe094",
    "warn_pill_bg": "rgba(230, 179, 77, 0.08)",
    "warn_pill_bg_hover": "rgba(230, 179, 77, 0.16)",
    "warn_pill_border": "rgba(230, 179, 77, 0.24)",
    "warn_pill_border_hover": "rgba(230, 179, 77, 0.45)",
    "info_callout_bg": "rgba(224, 168, 60, 0.07)",
    "info_callout_border": "rgba(224, 168, 60, 0.28)",

    # Danger states
    "danger_hover_bg": "#482323",
    "danger_hover_border": "#e58782",
    "danger_hover_text": "#ffffff",
    "danger_focus_border": "#ff9d96",

    # Saffron primary-button edges
    "primary_hover_border": "#ffd875",
    "primary_focus_border": "#ffffff",

    "dropzone_active_bg": "#232d42",

    # Code boxes (MCP dialogs)
    "code_bg": "#141720",
    "code_border": "#3a4457",

    # Welcome tour
    "welcome_badge_bg": "#242a38",
    "welcome_badge_border": "#354159",
    "step_dot": "#3c4659",

    # Verify-report problem list
    "error_text": "#ff9d96",

    # File-type icon tints (table rows)
    "file_pdf_tint": "#8ca8d9",
    "file_image_tint": "#8fd0b8",

    # Painted table badges (delegates.py)
    "ext_border": "#2c3446",
    "ext_border_sel": "#3c4860",
    "ext_bg": "#1d222e",
    "ext_bg_sel": "#263044",
    "ext_text": "#949eae",
    "ext_text_sel": "#c7d1e2",
    "keycap_border": "#3d4658",
    "keycap_bg": "#22262f",
    "keycap_text": "#f0c56a",
    "keycap_plus": "#9aa0ab",
}

# The dark definitions, frozen at import. PALETTE itself is the *live*
# palette: apply_theme() swaps its contents in place so every reader of
# theme.PALETTE (icon tints, painters, delegates) follows the theme with
# no call-site changes. Switching back restores these exact values, so
# dark mode stays pixel-identical to the pre-light-theme look.
DARK_PALETTE: dict = dict(PALETTE)

# Light theme: same keys, light surfaces. Brand colours stay — navy
# #2d3f6e and saffron #e0a83c remain the accents; only surfaces, text
# and borders go light.
LIGHT_PALETTE: dict = {
    **PALETTE,
    "bg": "#f3f1ea",
    "surface": "#fbfaf5",
    "surface_2": "#f1efe8",
    "surface_3": "#e7e4da",
    "header": "#edebe2",
    "alt_row": "#f6f5ef",
    "border": "#d8d4c8",
    "border_soft": "#e4e1d7",
    "text": "#26282e",
    "muted": "#656e78",
        "faint": "#676b73",
    # Exact darspack-mobile light tokens (accentDim / warningBg).
    "accent_soft": "rgba(224, 168, 60, 0.16)",
    "accent_text": "#8a6410",
    "selection": "#ccd8f0",
    "selection_text": "#1f2a44",
    "text_on_primary": "#ffffff",
    "danger": "#c0433c",
    "danger_soft": "#fae7e5",
    "success": "#2e7d3e",
    "scroll": "#c3c6cd",
    "scroll_hover": "#a8adb8",
        "placeholder": "#686d76",

    "nav_bg": "#edece4",
    "nav_text": "#454b57",
    "nav_hover_text": "#23272f",
    "nav_hover_bg": "#e2e0d5",
    "nav_hover_border": "#c9c5b8",
    "nav_pressed_bg": "#e7e5da",
    "nav_active_bg": "#e0e5f2",
    "nav_active_text": "#1e2b52",
    "nav_active_border": "#c3cbe0",
    "nav_active_hover_bg": "#d6deef",
    "nav_active_hover_border": "#a9b6d4",
    "nav_section": "#8a8f99",
    "nav_badge_text": "#8a6410",
    "nav_divider": "rgba(0, 0, 0, 0.08)",
    "nav_border_line": "rgba(0, 0, 0, 0.06)",

    "header_line": "rgba(0, 0, 0, 0.07)",
    "table_line": "rgba(0, 0, 0, 0.08)",

    "hover_bg": "#e4e2d8",
    "hover_text": "#1f232b",
    "hover_border": "#c6c3b5",
    "hover_border_btn": "#b8b5a7",
    "hover_border_alt": "#b3b0a2",
    "hover_border_input": "#b5b2a4",
    "segment_hover_bg": "#dedbd0",
    "ghost_hover_bg": "#e0ded2",
    "icon_hover_bg": "#e2e0d5",
    "iconghost_pressed_bg": "#d8d5ca",
    "iconghost_pressed_border": "#bab6aa",
    "star_hover_bg": "#e6e4da",
    "star_hover_border": "#cbc7bb",
    "check_border": "#a9a698",

    "menu_border": "#cbc7bb",
    "menu_hover_border": "#b3b0a2",
    "menu_hover_sc": "#565b66",
    "menu_separator": "#19000000",

    "warn_text": "#8a6410",
    "warn_text_hover": "#6e4e0a",
    "warn_pill_bg": "rgba(230, 179, 77, 0.14)",
    "warn_pill_bg_hover": "rgba(230, 179, 77, 0.22)",
    "warn_pill_border": "rgba(230, 179, 77, 0.32)",
    "warn_pill_border_hover": "rgba(230, 179, 77, 0.50)",

    "danger_hover_bg": "#fbe7e5",
    "danger_hover_border": "#d4706a",
    "danger_hover_text": "#8f2c26",
    "danger_focus_border": "#c0433c",

    "primary_hover_border": "#c9992f",
    "primary_focus_border": "#2d3f6e",

    "dropzone_active_bg": "#e7ecf8",

    "code_bg": "#f7f5ef",
    "code_border": "#d5d1c5",

    "welcome_badge_bg": "#ede9dd",
    "welcome_badge_border": "#d0cbbc",
    "step_dot": "#c9c5b9",

    "error_text": "#b23c34",

    "file_pdf_tint": "#4a72b8",
    "file_image_tint": "#2e8b64",

    "ext_border": "#c3cbd9",
    "ext_border_sel": "#a9b4c9",
    "ext_bg": "#e9edf4",
    "ext_bg_sel": "#dde5f0",
    "ext_text": "#5f6a7d",
    "ext_text_sel": "#3e4a63",
    "keycap_border": "#c7c3b6",
    "keycap_bg": "#eeece4",
    "keycap_text": "#8a6410",
    "keycap_plus": "#6b7078",
}

# Green theme: the dark theme's structure with green-tinted charcoal
# surfaces and a green accent in place of the saffron one. Same keys as
# DARK_PALETTE (parity-tested); semantic colours that already work on
# any dark surface (danger red, success green, file-icon tints) are
# inherited unchanged. Contrast pairs are WCAG-tested like light's.
GREEN_PALETTE: dict = {
    **PALETTE,
    "bg": "#121712",
    "surface": "#171d18",
    "surface_2": "#1e2620",
    "surface_3": "#273028",
    "header": "#1a221c",
    "alt_row": "#141a15",
    "border": "#2c3a30",
    "border_soft": "#232e27",
    "text": "#e4ebe4",
    "muted": "#9aa89e",
        "faint": "#7a897f",
    "primary": "#1e5b40",
    "primary_hover": "#277452",
    "accent": "#46b366",
    "accent_hover": "#58c578",
    "on_accent": "#0e1a11",
    "accent_soft": "#1d3324",
    "accent_text": "#9fd8ae",
    "selection": "#24503c",
    "selection_text": "#e4ebe4",
    "text_on_primary": "#e4ebe4",
    "scroll": "#46604f",
    "scroll_hover": "#5c7763",
    "placeholder": "#8e9c92",

    "nav_bg": "#121a14",
    "nav_text": "#c8d4cb",
    "nav_hover_text": "#ffffff",
    "nav_hover_bg": "#1b2620",
    "nav_hover_border": "#293c31",
    "nav_pressed_bg": "#16201a",
    "nav_active_bg": "#1e2c24",
    "nav_active_text": "#ffffff",
    "nav_active_border": "#2c4032",
    "nav_active_hover_bg": "#23352a",
    "nav_active_hover_border": "#37503e",
    "nav_section": "#788a7e",
    "nav_badge_text": "#8fd8a5",
    "nav_badge_bg": "rgba(143, 216, 165, 0.14)",
    "nav_badge_border": "rgba(143, 216, 165, 0.32)",

    "hover_bg": "#2f3f35",
    "hover_text": "#ffffff",
    "hover_border": "#476154",
    "hover_border_btn": "#4a6556",
    "hover_border_alt": "#476050",
    "hover_border_input": "#425c4e",
    "segment_hover_bg": "#293a30",
    "ghost_hover_bg": "#25362b",
    "icon_hover_bg": "#27372c",
    "iconghost_pressed_bg": "#1c2a21",
    "iconghost_pressed_border": "#39513f",
    "star_hover_bg": "#232f27",
    "star_hover_border": "#39513f",
    "check_border": "#4a6052",

    "menu_border": "#39513f",
    "menu_hover_border": "#476154",
    "menu_hover_sc": "#ccd8cf",

    "warn_text": "#a8dcb0",
    "warn_text_hover": "#c6efc0",
    "warn_pill_bg": "rgba(143, 216, 165, 0.09)",
    "warn_pill_bg_hover": "rgba(143, 216, 165, 0.18)",
    "warn_pill_border": "rgba(143, 216, 165, 0.28)",
    "warn_pill_border_hover": "rgba(143, 216, 165, 0.50)",
    "info_callout_bg": "rgba(143, 216, 165, 0.08)",
    "info_callout_border": "rgba(143, 216, 165, 0.30)",

    "primary_hover_border": "#7fe09c",

    "dropzone_active_bg": "#1f3529",

    "code_bg": "#121a15",
    "code_border": "#37503e",

    "welcome_badge_bg": "#222f27",
    "welcome_badge_border": "#324a3a",
    "step_dot": "#39513f",

    "ext_border": "#2a3a30",
    "ext_border_sel": "#37503e",
    "ext_bg": "#1c2620",
    "ext_bg_sel": "#24352b",
    "ext_text": "#93a79a",
    "ext_text_sel": "#c3d5c7",
    "keycap_border": "#3a4f42",
    "keycap_bg": "#1e2620",
    "keycap_text": "#9fd8ae",
    "keycap_plus": "#97a69c",
}

# Green light: the light theme's structure with green-tinted cream
# surfaces and the green family's accent. Same keys as DARK_PALETTE
# (parity-tested); contrast pairs are WCAG-tested.
GREEN_LIGHT_PALETTE: dict = {
    **LIGHT_PALETTE,
    "bg": "#eef2ec",
    "surface": "#f7faf6",
    "surface_2": "#eaf0e9",
    "surface_3": "#dfe7dd",
    "header": "#e6ece4",
    "alt_row": "#f2f6f1",
    "border": "#cfd9cd",
    "border_soft": "#dde6da",
    "text": "#1f2a21",
    "muted": "#5a6a5e",
        "faint": "#666d69",
    "primary": "#1f5f43",
    "primary_hover": "#2f7d55",
    "accent": "#4fae6f",
    "accent_hover": "#63c083",
    "on_accent": "#0e1a11",
    "accent_soft": "#dff0e5",
    "accent_text": "#1f6b45",
    "selection": "#cfe8d8",
    "selection_text": "#16351f",
    "text_on_primary": "#ffffff",
    "scroll": "#bfc9bd",
    "scroll_hover": "#a4b1a4",
        "placeholder": "#656f68",

    "nav_bg": "#e9efe9",
    "nav_text": "#414d44",
    "nav_hover_text": "#1b2620",
    "nav_hover_bg": "#dde8da",
    "nav_hover_border": "#c0cfbd",
    "nav_pressed_bg": "#e2ece0",
    "nav_active_bg": "#dcebe1",
    "nav_active_text": "#17452e",
    "nav_active_border": "#bcd7c6",
    "nav_active_hover_bg": "#cfe3d7",
    "nav_active_hover_border": "#a3c6b1",
    "nav_section": "#858f88",
    "nav_badge_text": "#1f6b45",
    "nav_badge_bg": "rgba(46, 125, 84, 0.12)",
    "nav_badge_border": "rgba(46, 125, 84, 0.28)",

    "hover_bg": "#dee8dc",
    "hover_text": "#16241c",
    "hover_border": "#c0cfbe",
    "hover_border_btn": "#b4c4b1",
    "hover_border_alt": "#afc0ad",
    "hover_border_input": "#b1c2af",
    "segment_hover_bg": "#d8e3d5",
    "ghost_hover_bg": "#dae5d7",
    "icon_hover_bg": "#dee8dc",
    "iconghost_pressed_bg": "#d2ded0",
    "iconghost_pressed_border": "#b3c4b0",
    "star_hover_bg": "#e2ebe0",
    "star_hover_border": "#c6d2c4",
    "check_border": "#a3b5a1",

    "menu_border": "#c6d2c4",
    "menu_hover_border": "#afc0ad",
    "menu_hover_sc": "#4d5b50",

    "warn_text": "#2a6b45",
    "warn_text_hover": "#1d5236",
    "warn_pill_bg": "rgba(79, 174, 111, 0.10)",
    "warn_pill_bg_hover": "rgba(79, 174, 111, 0.20)",
    "warn_pill_border": "rgba(79, 174, 111, 0.30)",
    "warn_pill_border_hover": "rgba(79, 174, 111, 0.50)",
    "info_callout_bg": "rgba(79, 174, 111, 0.10)",
    "info_callout_border": "rgba(79, 174, 111, 0.32)",

    "primary_hover_border": "#2f7d55",
    "primary_focus_border": "#1f5f43",

    "dropzone_active_bg": "#e3f1e8",

    "code_bg": "#f4f8f2",
    "code_border": "#cfd9cc",

    "welcome_badge_bg": "#e6eee4",
    "welcome_badge_border": "#c9d6c6",
    "step_dot": "#c2cec0",

    "ext_border": "#c2d1c4",
    "ext_border_sel": "#a8bca9",
    "ext_bg": "#e7f0e8",
    "ext_bg_sel": "#dbe9dd",
    "ext_text": "#5a6f5e",
    "ext_text_sel": "#3a4f3e",
    "keycap_border": "#c3d0c2",
    "keycap_bg": "#eaefe8",
    "keycap_text": "#1f6b45",
    "keycap_plus": "#6a726b",
}

# Pink dark: rose-accented charcoal. Same keys as DARK_PALETTE.
PINK_PALETTE: dict = {
    **PALETTE,
    "bg": "#1a1216",
    "surface": "#211820",
    "surface_2": "#2a1e27",
    "surface_3": "#34242f",
    "header": "#251a22",
    "alt_row": "#1c1318",
    "border": "#3d2b36",
    "border_soft": "#31222b",
    "text": "#f0e6ea",
    "muted": "#b39aa6",
        "faint": "#92808a",
    "primary": "#6e2d4a",
    "primary_hover": "#8a3b5c",
    "accent": "#e88aa8",
    "accent_hover": "#f29dba",
    "on_accent": "#1c0d13",
    "accent_soft": "#3a2130",
    "accent_text": "#f4b8cb",
    "selection": "#4a2a3c",
    "selection_text": "#f0e6ea",
    "text_on_primary": "#f0e6ea",
    "scroll": "#5e4252",
    "scroll_hover": "#7a5669",
    "placeholder": "#a08d97",

    "nav_bg": "#1a1117",
    "nav_text": "#d8c6ce",
    "nav_hover_text": "#ffffff",
    "nav_hover_bg": "#291c24",
    "nav_hover_border": "#3d2b36",
    "nav_pressed_bg": "#221820",
    "nav_active_bg": "#2e1f2a",
    "nav_active_text": "#ffffff",
    "nav_active_border": "#452e3e",
    "nav_active_hover_bg": "#3a2735",
    "nav_active_hover_border": "#523849",
    "nav_section": "#8f7a85",
    "nav_badge_text": "#f4b8cb",
    "nav_badge_bg": "rgba(232, 138, 168, 0.14)",
    "nav_badge_border": "rgba(232, 138, 168, 0.32)",

    "hover_bg": "#3a2733",
    "hover_text": "#ffffff",
    "hover_border": "#5a3c4d",
    "hover_border_btn": "#5c3e4f",
    "hover_border_alt": "#583b4b",
    "hover_border_input": "#55394a",
    "segment_hover_bg": "#33222c",
    "ghost_hover_bg": "#2f1f29",
    "icon_hover_bg": "#31212b",
    "iconghost_pressed_bg": "#241a21",
    "iconghost_pressed_border": "#4a3142",
    "star_hover_bg": "#2c1e26",
    "star_hover_border": "#4a3142",
    "check_border": "#5c4552",

    "menu_border": "#4a3142",
    "menu_hover_border": "#5a3c4d",
    "menu_hover_sc": "#e2d3d9",

    "warn_text": "#f4b8cb",
    "warn_text_hover": "#ffd3e1",
    "warn_pill_bg": "rgba(232, 138, 168, 0.09)",
    "warn_pill_bg_hover": "rgba(232, 138, 168, 0.18)",
    "warn_pill_border": "rgba(232, 138, 168, 0.28)",
    "warn_pill_border_hover": "rgba(232, 138, 168, 0.50)",
    "info_callout_bg": "rgba(232, 138, 168, 0.08)",
    "info_callout_border": "rgba(232, 138, 168, 0.30)",

    "primary_hover_border": "#ffb3cc",

    "dropzone_active_bg": "#33202b",

    "code_bg": "#1a1418",
    "code_border": "#4a3543",

    "welcome_badge_bg": "#2c2029",
    "welcome_badge_border": "#45303d",
    "step_dot": "#4a3543",

    "file_pdf_tint": "#b7a3e8",

    "ext_border": "#3a2a34",
    "ext_border_sel": "#4f3747",
    "ext_bg": "#251b22",
    "ext_bg_sel": "#33242d",
    "ext_text": "#a892a0",
    "ext_text_sel": "#ddc9d5",
    "keycap_border": "#4a3543",
    "keycap_bg": "#2a1e27",
    "keycap_text": "#f4b8cb",
    "keycap_plus": "#b39aa6",
}

# Pink light: a rose-tinted cream with the pink family's accent.
PINK_LIGHT_PALETTE: dict = {
    **LIGHT_PALETTE,
    "bg": "#f7eef1",
    "surface": "#fdf8fa",
    "surface_2": "#f7ecef",
    "surface_3": "#efdfe5",
    "header": "#f4e6eb",
    "alt_row": "#faf2f5",
    "border": "#e0ccd4",
    "border_soft": "#eedde3",
    "text": "#2e2229",
    "muted": "#6d5a64",
        "faint": "#74686e",
    "primary": "#8a3b5c",
    "primary_hover": "#a34a6e",
    "accent": "#cf5f82",
    "accent_hover": "#db7292",
    "on_accent": "#1c0d13",
    "accent_soft": "#f7dfe7",
    "accent_text": "#8f2d4e",
    "selection": "#f0cfdb",
    "selection_text": "#4a1f31",
    "text_on_primary": "#ffffff",
    "scroll": "#d6c2ca",
    "scroll_hover": "#bfa9b2",
        "placeholder": "#766870",

    "nav_bg": "#f5e9ee",
    "nav_text": "#5a4651",
    "nav_hover_text": "#2b1f26",
    "nav_hover_bg": "#efdfe5",
    "nav_hover_border": "#dcc7d0",
    "nav_pressed_bg": "#f2e3e9",
    "nav_active_bg": "#f2d9e3",
    "nav_active_text": "#6b2340",
    "nav_active_border": "#e0bfcd",
    "nav_active_hover_bg": "#eed0dd",
    "nav_active_hover_border": "#d6acc0",
    "nav_section": "#98848e",
    "nav_badge_text": "#9c3256",
    "nav_badge_bg": "rgba(207, 95, 130, 0.12)",
    "nav_badge_border": "rgba(207, 95, 130, 0.28)",

    "hover_bg": "#ecdbe2",
    "hover_text": "#221820",
    "hover_border": "#d3bcc6",
    "hover_border_btn": "#c9b0bb",
    "hover_border_alt": "#c4abb6",
    "hover_border_input": "#c6adb8",
    "segment_hover_bg": "#e8d5dc",
    "ghost_hover_bg": "#ead8df",
    "icon_hover_bg": "#ecdbe2",
    "iconghost_pressed_bg": "#e2cfd7",
    "iconghost_pressed_border": "#c5aab5",
    "star_hover_bg": "#efe0e6",
    "star_hover_border": "#d7c1ca",
    "check_border": "#b6a0aa",

    "menu_border": "#d7c1ca",
    "menu_hover_border": "#c4abb6",
    "menu_hover_sc": "#5d4b54",

    "warn_text": "#9c3256",
    "warn_text_hover": "#7d2444",
    "warn_pill_bg": "rgba(207, 95, 130, 0.09)",
    "warn_pill_bg_hover": "rgba(207, 95, 130, 0.18)",
    "warn_pill_border": "rgba(207, 95, 130, 0.26)",
    "warn_pill_border_hover": "rgba(207, 95, 130, 0.46)",
    "info_callout_bg": "rgba(207, 95, 130, 0.09)",
    "info_callout_border": "rgba(207, 95, 130, 0.30)",

    "primary_hover_border": "#b8446a",
    "primary_focus_border": "#8a3b5c",

    "dropzone_active_bg": "#f8e3ea",

    "code_bg": "#fbf4f7",
    "code_border": "#e2ced6",

    "welcome_badge_bg": "#f6e8ee",
    "welcome_badge_border": "#dec8d2",
    "step_dot": "#d7c3cb",

    "file_pdf_tint": "#7a5bc4",

    "ext_border": "#d8c3cd",
    "ext_border_sel": "#c5aab7",
    "ext_bg": "#f5e7ed",
    "ext_bg_sel": "#eedae3",
    "ext_text": "#7d6672",
    "ext_text_sel": "#5c4550",
    "keycap_border": "#d6c1cb",
    "keycap_bg": "#f7eaf0",
    "keycap_text": "#9c3256",
    "keycap_plus": "#7d6a73",
}

# Yellow dark: warm amber-accented charcoal. Same keys as DARK_PALETTE.
YELLOW_PALETTE: dict = {
    **PALETTE,
    "bg": "#191510",
    "surface": "#201b14",
    "surface_2": "#292219",
    "surface_3": "#332b1f",
    "header": "#241e16",
    "alt_row": "#1b1712",
    "border": "#3d3323",
    "border_soft": "#30281c",
    "text": "#efe9dc",
    "muted": "#b3a68f",
        "faint": "#8d8476",
    "primary": "#6b4c1e",
    "primary_hover": "#8a6329",
    "accent": "#e8b93c",
    "accent_hover": "#f2c957",
    "on_accent": "#1c1508",
    "accent_soft": "#3a2f18",
    "accent_text": "#f0c56a",
    "selection": "#4a3a1e",
    "selection_text": "#efe9dc",
    "text_on_primary": "#efe9dc",
    "scroll": "#5e5137",
    "scroll_hover": "#7a6a4a",
    "placeholder": "#a3967f",

    "nav_bg": "#191410",
    "nav_text": "#d6cebe",
    "nav_hover_text": "#ffffff",
    "nav_hover_bg": "#292118",
    "nav_hover_border": "#3d3323",
    "nav_pressed_bg": "#221c14",
    "nav_active_bg": "#2f261a",
    "nav_active_text": "#ffffff",
    "nav_active_border": "#45381f",
    "nav_active_hover_bg": "#3a2f20",
    "nav_active_hover_border": "#52432a",
    "nav_section": "#8f8370",
    "nav_badge_text": "#f0c56a",
    "nav_badge_bg": "rgba(232, 185, 60, 0.14)",
    "nav_badge_border": "rgba(232, 185, 60, 0.32)",

    "hover_bg": "#3a3122",
    "hover_text": "#ffffff",
    "hover_border": "#5a4a2e",
    "hover_border_btn": "#5c4c30",
    "hover_border_alt": "#58492d",
    "hover_border_input": "#55462b",
    "segment_hover_bg": "#332b1e",
    "ghost_hover_bg": "#2f271b",
    "icon_hover_bg": "#31291d",
    "iconghost_pressed_bg": "#241e15",
    "iconghost_pressed_border": "#4a3d26",
    "star_hover_bg": "#2c2418",
    "star_hover_border": "#4a3d26",
    "check_border": "#5c4d33",

    "menu_border": "#4a3d26",
    "menu_hover_border": "#5a4a2e",
    "menu_hover_sc": "#e2dacb",

    "warn_text": "#f0c56a",
    "warn_text_hover": "#ffe094",
    "warn_pill_bg": "rgba(232, 185, 60, 0.09)",
    "warn_pill_bg_hover": "rgba(232, 185, 60, 0.18)",
    "warn_pill_border": "rgba(232, 185, 60, 0.28)",
    "warn_pill_border_hover": "rgba(232, 185, 60, 0.50)",
    "info_callout_bg": "rgba(232, 185, 60, 0.08)",
    "info_callout_border": "rgba(232, 185, 60, 0.30)",

    "primary_hover_border": "#ffd875",

    "dropzone_active_bg": "#332812",

    "code_bg": "#1a1510",
    "code_border": "#4a3d26",

    "welcome_badge_bg": "#2c2418",
    "welcome_badge_border": "#45371f",
    "step_dot": "#4a3d26",

    "ext_border": "#3a3022",
    "ext_border_sel": "#4f412a",
    "ext_bg": "#251f16",
    "ext_bg_sel": "#332b1e",
    "ext_text": "#a89a82",
    "ext_text_sel": "#ddd0bb",
    "keycap_border": "#4a3d26",
    "keycap_bg": "#291f16",
    "keycap_text": "#f0c56a",
    "keycap_plus": "#b3a68f",
}

# Yellow light: warm parchment with the yellow family's amber accent.
YELLOW_LIGHT_PALETTE: dict = {
    **LIGHT_PALETTE,
    "bg": "#f5f0e2",
    "surface": "#fcfaf3",
    "surface_2": "#f5f0e2",
    "surface_3": "#ece4d0",
    "header": "#f1ebdb",
    "alt_row": "#f8f4ea",
    "border": "#ded3bb",
    "border_soft": "#ebe3d2",
    "text": "#2b261c",
    "muted": "#6c6450",
        "faint": "#726b5c",
    "primary": "#6b4c1e",
    "primary_hover": "#8a6329",
    "accent": "#d9a52c",
    "accent_hover": "#e6b642",
    "on_accent": "#1c1508",
    "accent_soft": "#f7eccf",
    "accent_text": "#7d5a0e",
    "selection": "#f1e3bd",
    "selection_text": "#4a3a0e",
    "text_on_primary": "#ffffff",
    "scroll": "#cfc4ab",
    "scroll_hover": "#b8ac92",
        "placeholder": "#726b5c",

    "nav_bg": "#f3eddd",
    "nav_text": "#59503c",
    "nav_hover_text": "#2b261c",
    "nav_hover_bg": "#ece3cf",
    "nav_hover_border": "#d8cbb0",
    "nav_pressed_bg": "#efe7d5",
    "nav_active_bg": "#f4e8c6",
    "nav_active_text": "#5a4108",
    "nav_active_border": "#e0cd9f",
    "nav_active_hover_bg": "#efdfb4",
    "nav_active_hover_border": "#d4bd88",
    "nav_section": "#938a72",
    "nav_badge_text": "#8a6410",
    "nav_badge_bg": "rgba(217, 165, 44, 0.14)",
    "nav_badge_border": "rgba(217, 165, 44, 0.30)",

    "hover_bg": "#eae0c9",
    "hover_text": "#221d13",
    "hover_border": "#d0c3a5",
    "hover_border_btn": "#c6b797",
    "hover_border_alt": "#c1b291",
    "hover_border_input": "#c3b493",
    "segment_hover_bg": "#e6dbc2",
    "ghost_hover_bg": "#e8deca",
    "icon_hover_bg": "#eae0c9",
    "iconghost_pressed_bg": "#e0d5bc",
    "iconghost_pressed_border": "#c3b28f",
    "star_hover_bg": "#ede5d2",
    "star_hover_border": "#d5c8a9",
    "check_border": "#b8ab8b",

    "menu_border": "#d5c8a9",
    "menu_hover_border": "#c1b291",
    "menu_hover_sc": "#5c5442",

    "warn_text": "#8a6410",
    "warn_text_hover": "#6e4e0a",
    "warn_pill_bg": "rgba(217, 165, 44, 0.09)",
    "warn_pill_bg_hover": "rgba(217, 165, 44, 0.18)",
    "warn_pill_border": "rgba(217, 165, 44, 0.26)",
    "warn_pill_border_hover": "rgba(217, 165, 44, 0.46)",
    "info_callout_bg": "rgba(217, 165, 44, 0.10)",
    "info_callout_border": "rgba(217, 165, 44, 0.32)",

    "primary_hover_border": "#c9992f",
    "primary_focus_border": "#6b4c1e",

    "dropzone_active_bg": "#f8efd5",

    "code_bg": "#fbf7ee",
    "code_border": "#e2d6bd",

    "welcome_badge_bg": "#f4ecd8",
    "welcome_badge_border": "#ddcfae",
    "step_dot": "#d6c8a7",

    "ext_border": "#d8c9a8",
    "ext_border_sel": "#c5b48e",
    "ext_bg": "#f4ecd8",
    "ext_bg_sel": "#ece0c1",
    "ext_text": "#7f7358",
    "ext_text_sel": "#5c523c",
    "keycap_border": "#d6c7a5",
    "keycap_bg": "#f6efda",
    "keycap_text": "#8a6410",
    "keycap_plus": "#7d735c",
}

METRICS = {
    "control_height": 36,
    "row_height": 42,
    "radius": 8,
    "radius_card": 12,
}

_QSS = Template("""
* { font-family: "Vazirmatn", "Segoe UI Variable", "Segoe UI"; }
QMainWindow, QDialog { background: $bg; }
QWidget { color: $text; }
QWidget#AppBar { background: $surface; border-bottom: 1px solid $header_line; }
QWidget#FilterBar { background: transparent; border: none; }

/* Fluent Windows 11 Navigation Rail */
QWidget#NavRail {
    background: $nav_bg;
    border-$nav_rail_side: 1px solid $nav_border_line;
}
QToolButton#NavItem {
    background: transparent;
    color: $nav_text;
    border: 1px solid transparent;
    border-radius: 8px;
    padding: 6px 14px;
    font-size: 9.5pt;
    font-weight: 500;
    text-align: $nav_text_align;
}
QToolButton#NavItem:hover {
    background: $nav_hover_bg;
    color: $nav_hover_text;
    border: 1px solid $nav_hover_border;
}
QToolButton#NavItem:pressed {
    background: $nav_pressed_bg;
}
QToolButton#NavItem[active="true"] {
    background: $nav_active_bg;
    color: $nav_active_text;
    font-weight: 600;
    border: 1px solid $nav_active_border;
}
QToolButton#NavItem[active="true"]:hover {
    background: $nav_active_hover_bg;
    border: 1px solid $nav_active_hover_border;
}
QToolButton#NavItem:focus {
    border: 1px solid $accent;
}
QToolButton#NavItem[hasBadge="true"] {
    padding: $nav_badge_padding;
}
QFrame#NavIndicator {
    background: $accent;
    border: none;
    border-radius: 1px;
}
QLabel#NavSectionHeader {
    color: $nav_section;
    font-size: 8.5pt;
    font-weight: 700;
    padding: 12px 12px 4px 12px;
}
QLabel#NavBadge {
    background: $nav_badge_bg;
    color: $nav_badge_text;
    border-radius: 9px;
    padding: 0px 6px;
    font-size: 7.5pt;
    font-weight: 700;
    border: 1px solid $nav_badge_border;
}
QFrame#NavDivider {
    background: $nav_divider;
    max-height: 1px;
    margin: 8px 6px;
}

/* Fluent CommandBar & Page Header */
QWidget#CommandBar {
    background: $surface;
    border-bottom: 1px solid $header_line;
}
QWidget#FilterBar QComboBox {
    min-height: 16px;
    padding: 3px 12px;
    font-size: 9pt;
    background: $surface;
    border: 1px solid $border;
    border-radius: 15px;
}
QWidget#FilterBar QComboBox:hover {
    background: $surface_2;
    border-color: $hover_border;
}
QWidget#FilterBar QComboBox:focus { border-color: $accent; }
QWidget#FilterBar QToolButton {
    min-height: 16px;
    padding: 3px 10px;
    font-size: 9pt;
    background: transparent;
    border: 1px solid transparent;
}
QWidget#FilterBar QToolButton:hover {
    background: $surface_2;
    border-color: $border;
}
QWidget#FilterBar QToolButton[hasDropdown="true"] {
    padding: $filter_dropdown_padding;
}
QWidget#FilterBar QToolButton#IconGhost {
    padding: 0px;
}
QLabel#PageTitle {
    font-size: 15pt;
    font-weight: 700;
}
QLabel#PageSubtitle {
    color: $muted;
    font-size: 9pt;
}

/* Fluent View Segment Buttons */
QToolButton#SegmentBtn {
    background: $surface_2;
    color: $muted;
    border: 1px solid $border;
    border-radius: 8px;
    padding: 4px 8px;
}
QToolButton#SegmentBtn:hover {
    background: $hover_bg;
    border-color: $hover_border;
    color: $hover_text;
}
QToolButton#SegmentBtn[active="true"] {
    background: $selection;
    color: $selection_text;
    border-color: $accent;
    font-weight: 600;
}
QToolButton#SegmentBtn:focus, QWidget#FilterBar QToolButton:focus {
    border: 1px solid $accent;
}
QFrame#SegmentGroup {
    background: $surface_2;
    border: 1px solid $border;
    border-radius: 8px;
}
QFrame#SegmentGroup QToolButton#SegmentBtn {
    background: transparent;
    border: none;
    border-radius: 6px;
}
QFrame#SegmentGroup QToolButton#SegmentBtn:hover {
    background: $segment_hover_bg;
}
QFrame#SegmentGroup QToolButton#SegmentBtn[active="true"] {
    background: $selection;
    color: $selection_text;
}

/* Fluent InfoBar Banner */
QFrame#InfoBar {
    background: $surface_2;
    border: 1px solid $border;
    border-$infobar_side: 4px solid $accent;
    border-radius: 8px;
    padding: 6px 14px;
}
QFrame#InfoBar[type="success"] {
    border-$infobar_side: 4px solid $success;
}
QLabel#InfoBarText {
    color: $text;
    font-size: 9.5pt;
}
QPushButton#InfoBarAction {
    background: $accent;
    color: $on_accent;
    border: none;
    border-radius: 6px;
    padding: 4px 12px;
    font-weight: 600;
    font-size: 9pt;
}
QPushButton#InfoBarAction:hover {
    background: $accent_hover;
}
QToolButton#InfoBarClose {
    background: transparent;
    border: none;
    border-radius: 4px;
    padding: 2px;
}
QToolButton#InfoBarClose:hover {
    background: $surface_3;
}

/* Fluent Filter Chips */
QPushButton#FilterChip {
    background: $surface_2;
    color: $muted;
    border: 1px solid $border_soft;
    border-radius: 13px;
    padding: 3px 12px;
    font-size: 9pt;
}
QPushButton#FilterChip:hover {
    background: $hover_bg;
    color: $hover_text;
    border-color: $hover_border;
}
QPushButton#FilterChip[checked="true"] {
    background: $selection;
    color: $selection_text;
    border-color: $accent;
    font-weight: 600;
}

/* Fluent Cards Grid View */
QScrollArea#CardGridScroll {
    background: transparent;
    border: none;
}
QWidget#CardGridContainer {
    background: transparent;
}
QFrame#FileCard {
    background: $surface;
    border: 1px solid $border_soft;
    border-radius: 12px;
    padding: 12px 14px;
}
QFrame#FileCard:hover {
    background: $surface_2;
    border: 1px solid $hover_border;
}
QFrame#FileCard[selected="true"] {
    background: $selection;
    border: 1px solid $accent;
}
QLabel#CardTitle {
    font-size: 10pt;
    font-weight: 600;
    color: $text;
}
QLabel#CardMeta {
    font-size: 8.5pt;
    color: $muted;
}
QLabel#CardKindChip {
    border-radius: 6px;
    padding: 2px 8px;
    font-size: 8pt;
    font-weight: 600;
}
QLabel#CardSubjChip {
    background: $surface_3;
    color: $text;
    border-radius: 6px;
    padding: 2px 8px;
    font-size: 8pt;
}

QLabel { background: transparent; }
QLabel#BrandTitle { font-size: 14pt; font-weight: 700; }
QLabel#BrandSub { color: $muted; font-size: 8.5pt; }
QLabel#DialogTitle { font-size: 14pt; font-weight: 700; padding-bottom: 2px; }
QLabel#DialogHint { color: $muted; font-size: 9.5pt; }
QLabel#Counter { color: $muted; font-size: 8.5pt; }
QLabel#Muted { color: $muted; }
QLabel#EmptyHint { color: $muted; font-size: 10.5pt; }
QLabel#SuccessText { color: $success; }
QLabel#PinDigits {
    font-size: 22.5pt; font-weight: 700; letter-spacing: 6px;
}
QLabel#WarnPill {
    background: $accent_soft; color: $accent_text; border-radius: 11px;
    padding: 3px 12px; font-weight: 600;
}
QPushButton#WarnPill {
    background: $warn_pill_bg;
    color: $warn_text;
    border: 1px solid $warn_pill_border;
    border-radius: 9px;
    padding: 3px 11px;
    margin: 2px 0px;
    font-size: 8.5pt;
    font-weight: 500;
    min-height: 18px;
}
QPushButton#WarnPill:hover {
    background: $warn_pill_bg_hover;
    border-color: $warn_pill_border_hover;
    color: $warn_text_hover;
}

QFrame#BannerCard {
    background: $surface; border: 1px solid $border_soft;
    border-radius: $radius;
}
QFrame#StepCard {
    background: $surface_2; border: 1px solid $border_soft;
    border-radius: 8px;
}
QFrame#InfoCallout {
    background: $info_callout_bg;
    border: 1px solid $info_callout_border;
    border-radius: 8px;
}
QFrame#SuccessCard {
    background: rgba(143, 208, 143, 0.08);
    border: 1px solid rgba(143, 208, 143, 0.35);
    border-radius: 8px;
}
QFrame#DangerCard {
    background: rgba(217, 115, 110, 0.09);
    border: 1px solid rgba(217, 115, 110, 0.40);
    border-radius: 8px;
}
QFrame#DropZone {
    background: $surface_2;
    border: 1.5px dashed $hover_border_alt;
    border-radius: 10px;
}
QFrame#DropZone[dragActive="true"] {
    background: $dropzone_active_bg;
    border: 1.5px dashed $accent;
}
QFrame#SlideCard {
    background: $surface; border: 1px solid $border;
    border-radius: 10px;
}
QScrollArea, QScrollArea > QWidget#qt_scrollarea_viewport,
QScrollArea#TabScrollArea, QWidget#TabScrollViewport, QWidget#TabScrollContent {
    background: transparent;
    border: none;
}
/* Dialogs that host their form in a scroll area (Share, Settings): the
   dedicated body/viewport paint the dialog background instead of the
   palette window colour QScrollArea would otherwise fill them with. */
QWidget#DialogScrollBody, QWidget#DialogScrollViewport {
    background: $bg;
    border: none;
}
QFrame#BulkBar {
    background: $surface; border: 1px solid $border;
    border-radius: $radius;
}
QPushButton#BulkBtn {
    background: $surface_2; color: $text; border: 1px solid $border;
    border-radius: 6px; padding: 5px 11px; font-size: 9.5pt;
}
QPushButton#BulkBtn:hover {
    background: $hover_bg; border-color: $hover_border_btn; color: $hover_text;
}
QPushButton#BulkBtn:pressed { background: $primary; color: $text_on_primary; }
QPushButton#BulkBtn:focus { border: 1px solid $accent; }

QLineEdit, QComboBox, QSpinBox, QTextEdit {
    background: $surface_2; border: 1px solid $border;
    border-radius: $radius; padding: 7px 11px; min-height: 22px;
    selection-background-color: $primary; selection-color: $text_on_primary;
}
QLineEdit:hover, QComboBox:hover, QSpinBox:hover, QTextEdit:hover {
    border-color: $hover_border_input;
}
QLineEdit:read-only {
    background: $surface; color: $muted;
}
QComboBox QLineEdit, QSpinBox QLineEdit {
    padding: 0px; border: none; background: transparent; min-height: 0px;
}
QLineEdit:focus, QComboBox:focus, QSpinBox:focus, QTextEdit:focus {
    border: 1px solid $accent;
}
QFrame#SearchShell {
    background: $surface_2; border: 1px solid $border;
    border-radius: 20px;
}
QFrame#SearchShell[focused="true"] { border: 1px solid $accent; }
QLineEdit#SearchField {
    background: transparent; border: none; padding: 0;
}
QLineEdit#SearchField:focus { border: none; }
QToolButton#SearchClear {
    border: none; background: transparent; padding: 0;
}
QToolButton#SearchClear:hover {
    background: $surface_3; border-radius: 6px;
}
QToolButton#SearchClear:focus {
    border: 1px solid $accent; border-radius: 6px;
}
QLineEdit:disabled, QComboBox:disabled, QSpinBox:disabled {
    color: $faint; background: $surface; border-color: $border_soft;
}
QComboBox {
    combobox-popup: 0;
}
/* The popup window itself must never be unpainted: a translucent
   container that leaves its own area blank shows the desktop (black on a
   dark desktop) until the item view repaints — the black box that used to
   flash while the dropdown opened. _ComboPopupChrome paints the finished
   panel (10px radius, menu border) over this; this rule is the base
   surface underneath it, so the first frame is a real surface either way. */
QComboBoxPrivateContainer {
    background: $surface_2;
    border: 1px solid $border;
    border-radius: $radius;
}
QComboBox::drop-down {
    subcontrol-origin: padding;
    subcontrol-position: $combo_dropdown_pos;
    border: 0;
    width: 28px;
}
QComboBox::down-arrow {
    image: url("$chevron_down_icon");
    width: 14px;
    height: 14px;
}
QComboBox[emptyList="true"]::down-arrow { image: none; width: 0; height: 0; }
QComboBox[emptyList="true"]::drop-down { width: 4px; }
/* The popup panel is painted by _ComboPopupChrome and its rows by
   _ComboItemDelegate: a QSS ::item background cannot be inset or rounded,
   which is exactly what made the old popup look like a flat blue slab.
   Keep the view itself out of the way (transparent, no frame, no padding). */
QComboBox QAbstractItemView {
    background: transparent; border: none; padding: 0px; outline: 0;
    selection-background-color: transparent; selection-color: $text;
}
QComboBox QAbstractItemView::item {
    border: none; padding: 0px; min-height: 0px;
}
/* A slim overlay-style scrollbar: inset from the panel edge so its ends
   never poke through the rounded corners of the popup. */
QComboBox QAbstractItemView QScrollBar:vertical {
    background: transparent; width: 13px; margin: 7px 4px 7px 4px;
}
QComboBox QAbstractItemView QScrollBar::handle:vertical {
    background: $scroll; border-radius: 2px; min-height: 26px;
}
QComboBox QAbstractItemView QScrollBar::handle:vertical:hover {
    background: $scroll_hover;
}
QSpinBox::up-button, QSpinBox::down-button {
    width: 22px; border: 0; background: transparent;
}
QSpinBox::up-arrow {
    image: url("$chevron_up_icon");
    width: 14px;
    height: 14px;
}
QSpinBox::down-arrow {
    image: url("$chevron_down_icon");
    width: 14px;
    height: 14px;
}
QCheckBox { spacing: 8px; }
QCheckBox::indicator, QAbstractItemView::indicator {
    width: 18px; height: 18px; border-radius: 5px;
    border: 1px solid $check_border; background: $surface_2;
}
QCheckBox::indicator:hover, QAbstractItemView::indicator:hover {
    border-color: $muted;
}
QCheckBox::indicator:checked, QAbstractItemView::indicator:checked {
    background: $accent; border: 1px solid $accent;
    image: url($check_icon);
}
QCheckBox::indicator:checked:hover, QAbstractItemView::indicator:checked:hover {
    background: $accent_hover; border: 1px solid $accent_hover;
}
QCheckBox::indicator:disabled, QAbstractItemView::indicator:disabled {
    border-color: $border_soft; background: $surface;
}
QCheckBox:focus::indicator {
    border-color: $accent;
}
QCheckBox:focus { color: $text; }
QTextEdit { padding: 8px 10px; }

QPushButton {
    background: $surface_2; color: $text; border: 1px solid $border;
    border-radius: $radius; padding: 7px 14px; min-height: 20px;
}
QPushButton:hover {
    background: $hover_bg;
    border: 1px solid $hover_border_btn;
    color: $hover_text;
}
QPushButton:pressed { background: $primary; color: $text_on_primary; }
QPushButton:disabled {
    background: $surface; color: $faint; border-color: $border_soft;
}
QPushButton:focus { border: 1px solid $accent; }
QPushButton#Primary {
    background: $accent; color: $on_accent; border: 1px solid transparent;
    font-weight: 600; padding: 7px 16px;
}
QPushButton#Primary:hover {
    background: $accent_hover;
    border: 1px solid $primary_hover_border;
}
QPushButton#Primary:pressed { background: $accent; }
QPushButton#Primary:focus { border: 1px solid $primary_focus_border; }
QPushButton#Primary:disabled {
    background: $surface_2; color: $faint; border-color: $border_soft;
}
QPushButton#Secondary {
    background: transparent; color: $text; border: 1px solid $border;
}
QPushButton#Secondary:hover {
    background: $surface_2;
    border: 1px solid $hover_border_btn;
    color: $hover_text;
}
QPushButton#Secondary:focus { border: 1px solid $accent; }
QPushButton#Secondary:disabled {
    background: transparent; color: $faint; border-color: $border_soft;
}
QPushButton#EmptyCta {
    background: $accent; color: $on_accent; border: none;
    font-weight: 600; padding: 8px 18px;
}
QPushButton#EmptyCta:hover {
    background: $accent_hover;
    border: 1px solid $primary_hover_border;
}
QPushButton#EmptyCta:focus { border: 1px solid $primary_focus_border; }
QPushButton#Danger {
    background: transparent; color: $danger; border: 1px solid $danger;
}
QPushButton#Danger:hover {
    background: $danger_hover_bg;
    border: 1px solid $danger_hover_border;
    color: $danger_hover_text;
}
QPushButton#Danger:disabled {
    background: transparent; color: $faint; border-color: $border_soft;
}
QPushButton#Danger:focus { border: 1px solid $danger_focus_border; }
QPushButton#Ghost {
    background: transparent; border: 1px solid $border; color: $muted;
}
QPushButton#Ghost:hover {
    background: $ghost_hover_bg;
    border: 1px solid $hover_border_input;
    color: $hover_text;
}
QPushButton#Ghost:focus { border: 1px solid $accent; color: $text; }
QPushButton#Star {
    background: transparent; border: 1px solid transparent; padding: 0;
    border-radius: 8px; color: transparent; font-size: 1px;
}
QPushButton#Star:hover {
    background: $star_hover_bg;
    border: 1px solid $star_hover_border;
}

QToolButton {
    background: transparent; color: $text; border: 1px solid $border;
    border-radius: $radius; padding: 6px 12px; min-height: 20px;
}
QToolButton:hover {
    background: $hover_bg;
    border: 1px solid $hover_border_btn;
    color: $hover_text;
}
QToolButton:pressed { background: $primary; color: $text_on_primary; }
QToolButton:disabled { color: $faint; border-color: $border_soft; }
QToolButton::menu-indicator {
    image: none;
    width: 0px;
    height: 0px;
    margin: 0px;
    padding: 0px;
}
QToolButton[hasDropdown="true"]::menu-indicator {
    image: none;
    width: 0px;
    height: 0px;
}
QToolButton#IconGhost {
    background: transparent;
    border: 1px solid transparent;
    border-radius: 6px;
    padding: 0px;
    margin: 0px;
    color: $muted;
}
QToolButton#IconGhost:hover {
    background: $icon_hover_bg;
    border: 1px solid $hover_border_alt;
    color: $hover_text;
}
QToolButton#IconGhost:pressed {
    background: $iconghost_pressed_bg;
    border: 1px solid $iconghost_pressed_border;
}
QToolButton#IconGhost:focus {
    border: 1px solid $accent;
}

QMenu {
    background: $surface_2;
    border: 1px solid $menu_border;
    border-radius: 10px;
    padding: 5px 5px;
    min-width: 240px;
}
QMenu::item {
    border: 1px solid transparent;
    padding: $menu_item_padding;
    margin: 1px 4px;
    border-radius: 6px;
    min-width: 140px;
    color: $text;
}
QMenu::icon {
    left: 14px;
}
QMenu::item:selected {
    background: $hover_bg;
    border-color: $menu_hover_border;
    color: $hover_text;
}
QMenu::item:disabled {
    color: $faint;
}
QMenu::item:disabled:selected {
    background: transparent;
    border-color: transparent;
    color: $faint;
}
QMenu::separator {
    height: 1px;
    background: $menu_separator;
    margin: 4px 8px;
}

QTableWidget {
    background: $surface;
    alternate-background-color: $alt_row;
    border: 1px solid $table_line;
    border-radius: 8px;
    gridline-color: transparent;
    selection-background-color: $selection;
    selection-color: $selection_text;
}
QTableWidget::item {
    padding: 0 12px; border-bottom: 1px solid $border_soft;
}
QTableWidget#InlineEditTable::item {
    padding: 0 10px;
}
QTableWidget::item:selected { background: $selection; color: $selection_text; }
/* Row hover is painted by the delegates (ui/delegates.py: RowHover), not
   here: a `::item:hover` rule would light only the cell under the cursor. */

QTableWidget QComboBox, QTableWidget QSpinBox, QTableWidget QLineEdit {
    background: $surface_2; border: 1px solid $border;
    border-radius: 6px; padding: 2px 8px; min-height: 20px; font-size: 9.5pt;
}
QTableWidget QComboBox:hover, QTableWidget QSpinBox:hover, QTableWidget QLineEdit:hover {
    border-color: $hover_border_alt;
}
QTableWidget QComboBox:focus, QTableWidget QSpinBox:focus, QTableWidget QLineEdit:focus {
    border-color: $accent; background: $surface_3;
}

QHeaderView {
    background: $surface; border: none;
}
QHeaderView::section {
    background: $surface; color: $muted; padding: 10px 12px;
    border: none; border-bottom: 1px solid $border; font-weight: 600;
    font-size: 9pt;
}
QHeaderView::section:first {
    $header_first_radius
    $header_first_border
}
QHeaderView::section:last {
    $header_last_radius
    $header_last_border
}
QHeaderView::section:vertical {
    background: $header; color: $muted; border: none; border-$vheader_side: 1px solid $border;
}
QTableCornerButton::section { background: $surface; border: none; }
QAbstractScrollArea::corner { background: $surface; border: none; }

QScrollBar:vertical {
    background: transparent; width: 10px; margin: 2px;
}
QScrollBar::handle:vertical {
    background: $scroll; border-radius: 5px; min-height: 28px;
}
QScrollBar::handle:vertical:hover {
    background: $scroll_hover;
}
QScrollBar:horizontal {
    background: transparent; height: 10px; margin: 2px;
}
QScrollBar::handle:horizontal {
    background: $scroll; border-radius: 5px; min-width: 28px;
}
QScrollBar::handle:horizontal:hover {
    background: $scroll_hover;
}
QScrollBar::add-line, QScrollBar::sub-line { width: 0; height: 0; }
QScrollBar::add-page, QScrollBar::sub-page { background: transparent; }

QTabWidget::pane {
    border: none; border-top: 1px solid $border; border-radius: 0px;
}
QTabBar::tab {
    background: transparent; color: $muted; padding: 9px 16px;
    border-bottom: 2px solid transparent; font-size: 9.5pt;
}
QTabBar::tab:selected { color: $text; border-bottom: 2px solid $accent; }
QTabBar::tab:hover { color: $text; }
/* Tab-bar scroll buttons (shown only when tabs overflow): flat and
   quiet, never the generic outlined QToolButton pill. */
QTabBar QToolButton {
    background: transparent; border: none; padding: 0px;
    margin: 0px; width: 14px; min-height: 0px;
}
QTabBar QToolButton:hover { background: $surface_2; }

QListWidget {
    background: $surface; border: 1px solid $border; border-radius: $radius;
}
QListWidget::item { padding: 8px; border-bottom: 1px solid $border_soft; }
QListWidget::item:selected { background: $selection; }

QProgressBar {
    background: $surface_2; border: none; border-radius: 4px;
}
QProgressBar::chunk { background: $accent; border-radius: 4px; }

QStatusBar {
    background: $surface; border-top: 1px solid $border; color: $muted;
    min-height: 32px; padding: 2px 18px; font-size: 9pt;
}
QStatusBar::item { border: 0; }
QToolTip {
    background: $surface_2; color: $text; border: 1px solid $border;
    padding: 4px 8px;
}
""")


def load_fonts() -> str:
    """Register the bundled Vazirmatn weights; return the usable family.

    Falls back to Segoe UI on Windows (Noto Sans on Linux) if the files
    are missing so a damaged build still starts with readable Persian.
    """
    for weight in ("Regular", "Medium", "SemiBold", "Bold"):
        path = asset_path(f"fonts/Vazirmatn-{weight}.ttf")
        if path.is_file():
            QFontDatabase.addApplicationFont(str(path))
    families = set(QFontDatabase.families())
    return FONT_FAMILY if FONT_FAMILY in families else FONT_FALLBACK


def current_font_size(app: QApplication | None = None) -> float:
    """The size the application font is set to — the user's setting.

    Falls back to BASE_FONT_SIZE before any apply_font_size() has run
    (early widget construction, plain tests) or when the platform font
    sits outside the settings range.
    """
    app = app or QApplication.instance()
    size = app.font().pointSize() if app is not None else -1
    if not FONT_SIZE_MIN <= size <= FONT_SIZE_MAX:
        return float(BASE_FONT_SIZE)
    return float(size)


def font_scale(font_size: float | None = None) -> float:
    """Multiplier mapping every hardcoded size onto the user's setting.

    All sizes in the stylesheet and the one-off inline styles are written
    for the 10 pt default; scaling them by setting / base keeps the
    relative hierarchy (titles > body > captions) at any font size.
    Without an explicit size the base scale (1.0) is returned — callers
    that follow the live setting use scaled_px()/scaled_int() instead.
    """
    size = BASE_FONT_SIZE if font_size is None else float(font_size)
    if not FONT_SIZE_MIN <= size <= FONT_SIZE_MAX:
        size = float(BASE_FONT_SIZE)
    return size / BASE_FONT_SIZE


def scaled_px(px: float, font_size: float | None = None) -> str:
    """A one-off QSS size in px, scaled like the fonts around it.

    Follows the application font (the user's setting) unless an explicit
    size is passed.
    """
    if font_size is None:
        font_size = current_font_size()
    return f"{px * font_scale(font_size):g}px"


def scaled_int(value: int, font_size: float | None = None) -> int:
    """A pixel height/width sized for the default font, grown for larger
    settings so scaled-up text never clips (never shrunk below the
    comfortable default for settings under the base size).

    Follows the application font (the user's setting) unless an explicit
    size is passed.
    """
    if font_size is None:
        font_size = current_font_size()
    scale = font_scale(font_size)
    if scale <= 1.0:
        return value
    return max(value, round(value * scale))


_FONT_SIZE_RE = re.compile(r"(font-size:\s*)(\d+(?:\.\d+)?)pt\b")


def _qss_is_rtl(direction=None) -> bool:
    """Whether the stylesheet must be built for right-to-left layout.

    An explicit `direction` (Qt.LayoutDirection or "rtl"/"ltr") wins;
    otherwise the application's layout direction decides, so the
    sheet follows the direction apply_theme() runs under. Before any
    application exists the UI language is the fallback (Persian-first
    RTL, matching the historical default).
    """
    if direction is not None:
        if isinstance(direction, str):
            return direction.strip().lower() in (
                "rtl", "right", "righttoleft", "right-to-left")
        return direction == Qt.LayoutDirection.RightToLeft
    app = QApplication.instance()
    if app is not None:
        try:
            return app.layoutDirection() == Qt.LayoutDirection.RightToLeft
        except Exception:
            pass
    try:
        from .. import i18n
        return i18n.language() == "fa"
    except Exception:
        return True


def build_qss(palette: dict | None = None, font_size: float | None = None,
              direction=None) -> str:
    """The whole stylesheet, with optional palette overrides.

    `font_size` (the user's setting) scales every font-size in the sheet
    proportionally: an explicit QSS size overrides the application font,
    so scaling the sheet is what makes the setting reach the nav rail,
    titles, chips, dialogs — the whole UI, not just plain widgets.

    Direction-sensitive rules (nav rail edge, nav text alignment, the
    InfoBar accent edge, the vertical header edge and the asymmetric
    paddings) are generated for the application's layout direction —
    read from QApplication.layoutDirection() when `direction` is not
    given — so LTR and RTL both render on the correct side.
    """
    values = dict(PALETTE)
    values.update(METRICS)
    values.update(palette or {})
    check_icon = asset_path("icons/check.svg")
    values["check_icon"] = str(check_icon).replace("\\", "/")
    chevron_down_icon = asset_path("icons/chevron-down-muted.svg")
    values["chevron_down_icon"] = str(chevron_down_icon).replace("\\", "/")
    chevron_up_icon = asset_path("icons/chevron-up-muted.svg")
    values["chevron_up_icon"] = str(chevron_up_icon).replace("\\", "/")
    is_rtl = _qss_is_rtl(direction)
    values["menu_item_padding"] = "6px 14px 6px 14px" if is_rtl else "6px 32px 6px 14px"
    values["nav_badge_padding"] = "6px 16px 6px 38px" if is_rtl else "6px 38px 6px 16px"
    values["filter_dropdown_padding"] = "3px 10px 3px 26px" if is_rtl else "3px 26px 3px 10px"
    # The rail's inner edge faces the content: its left edge in RTL
    # (rail on the right), its right edge in LTR (rail on the left).
    values["nav_rail_side"] = "left" if is_rtl else "right"
    values["nav_text_align"] = "right" if is_rtl else "left"
    values["infobar_side"] = "right" if is_rtl else "left"
    values["vheader_side"] = "left" if is_rtl else "right"
    values["combo_dropdown_pos"] = "center right"
    # Qt's :first/:last header pseudo-states follow VISUAL order (leftmost
    # section on screen), not logical column order — in RTL the leftmost
    # section is the LAST column. So :first always owns the table's
    # top-LEFT corner and :last its top-RIGHT corner, in either language
    # (the old fa branch had this backwards, rounding the inner corners
    # at the section boundary and leaving the outer ones square).
    values["header_first_radius"] = "border-top-left-radius: 7px;"
    values["header_last_radius"] = "border-top-right-radius: 7px;"
    # A radius alone does nothing here: with `border: none` the header
    # painter fills the section's square rect, so its corners poke out
    # past the table's rounded frame. Giving the FIRST/LAST section a
    # same-colour border on its outer (top + side) edges makes Qt clip
    # the background to the radius above — the colour matches $header,
    # so the added border itself is invisible.
    _hb = values.get("header", "")
    values["header_first_border"] = (
        f"border-top: 1px solid {_hb}; border-left: 1px solid {_hb};")
    values["header_last_border"] = (
        f"border-top: 1px solid {_hb}; border-right: 1px solid {_hb};")
    qss = _QSS.substitute(values)
    scale = font_scale(font_size)
    if scale != 1.0:
        qss = _FONT_SIZE_RE.sub(
            lambda m: f"{m.group(1)}{float(m.group(2)) * scale:g}pt", qss)
    return qss


# The theme registry (ثبت پوسته‌ها): theme name → complete palette, in
# the order the Settings dialog lists them. Adding a theme is one job:
# define a palette dict with the same keys as DARK_PALETTE, add it here,
# and add its «settings_theme_<name>» label pair to i18n.py. Nothing
# else — the settings combo, the QSS and the painters all follow this
# registry.
THEMES: dict[str, dict] = {
    "dark": DARK_PALETTE,
    "light": LIGHT_PALETTE,
    "green": GREEN_PALETTE,
    "green_light": GREEN_LIGHT_PALETTE,
    "pink": PINK_PALETTE,
    "pink_light": PINK_LIGHT_PALETTE,
    "yellow": YELLOW_PALETTE,
    "yellow_light": YELLOW_LIGHT_PALETTE,
}

# The colour families the Settings dialog offers (تم), in display order:
# family → (dark registry name, light registry name). The saved settings
# hold a family + a mode; the effective registry name is derived from
# those two in exactly one place (theme_name / settings_theme_name), so
# the toggle and the palette can never disagree.
THEME_FAMILIES: dict[str, tuple[str, str]] = {
    "classic": ("dark", "light"),
    "green": ("green", "green_light"),
    "pink": ("pink", "pink_light"),
    "yellow": ("yellow", "yellow_light"),
}
THEME_MODES = ("dark", "light")

# Themes whose surfaces are light enough that the native Windows
# titlebar must flip to the light look; every other theme keeps
# Immersive Dark Mode.
LIGHT_TITLEBAR_THEMES = frozenset(
    light_name for _dark_name, light_name in THEME_FAMILIES.values())


def theme_overrides(name: str) -> dict:
    """The complete palette for a theme name; unknown names fall back to dark."""
    return THEMES.get(name, DARK_PALETTE)


class _TableCornerCutout(QWidget):
    """One 9x9 overlay that repaints a table's square top corner into the
    rounded frame arc.

    QTableWidget's QSS frame is rounded (8px), but the header view and its
    sections paint square corners that poke out past that frame — a visible
    square tip at each top corner. Section radii cannot fix it: the clipped
    corner reveals the header's own square background, and painting the
    cut-out from the header's paintEvent does not composite reliably. So a
    tiny mouse-transparent overlay on top of the corner repaints everything
    outside the frame's inner arc (radius 8 minus the 1px border) in the
    table surface colour, leaving the frame arc itself intact. Constants
    must match QTableWidget's QSS border (1px) and border-radius (8px).
    """

    _SIZE = 9       # radius 8 + border 1: covers the whole corner tip
    _RADIUS = 8
    _FRAME = 1

    def __init__(self, table, side: str):
        super().__init__(table)
        self._side = side                # "left" or "right"
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self.setFixedSize(self._SIZE, self._SIZE)

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        r, f, s = self._RADIUS, self._FRAME, self._SIZE
        inner = r - f                    # arc the frame border follows
        if self._side == "left":
            centre = (r, r)              # table coords == overlay coords
        else:
            centre = (s - r, r)          # overlay hugs the right edge
        square = QPainterPath()
        square.addRect(QRectF(0, 0, s, s))
        arc = QPainterPath()
        arc.addEllipse(QRectF(centre[0] - inner, centre[1] - inner,
                              2 * inner, 2 * inner))
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setPen(Qt.NoPen)
        painter.fillPath(square.subtracted(arc), QColor(PALETTE["surface"]))
        painter.end()


class _CornerRepositioner(QObject):
    """Keeps the corner cut-out overlays pinned to the table's top corners
    (and on top of the header) across resizes."""

    def __init__(self, table, cutouts):
        super().__init__(table)
        self._table = table
        self._cutouts = cutouts
        table.installEventFilter(self)
        self._place()

    def _place(self) -> None:
        size = _TableCornerCutout._SIZE
        for cutout in self._cutouts:
            x = 0 if cutout._side == "left" else self._table.width() - size
            cutout.move(x, 0)
            cutout.raise_()
            cutout.show()

    def eventFilter(self, watched, event) -> bool:
        if watched is self._table and event.type() == QEvent.Resize:
            self._place()
        return super().eventFilter(watched, event)


def rounded_table_corners(table) -> list:
    """Give a QTableWidget clean top corners that follow its rounded frame.

    Returns the two overlay widgets (left, right)."""
    left = _TableCornerCutout(table, "left")
    right = _TableCornerCutout(table, "right")
    _CornerRepositioner(table, (left, right))
    return [left, right]


def theme_is_dark(name: str) -> bool:
    """Whether a theme's surfaces are dark (native dark titlebar)."""
    return name not in LIGHT_TITLEBAR_THEMES


def theme_name(family: str, dark: bool) -> str:
    """The registry name for one family + mode; unknown families → Classic."""
    dark_name, light_name = THEME_FAMILIES.get(
        family, THEME_FAMILIES["classic"])
    return dark_name if dark else light_name


def family_and_mode(name: str) -> tuple[str, str]:
    """Split a registry name into (family, mode); unknown → Classic dark."""
    for family, (dark_name, light_name) in THEME_FAMILIES.items():
        if name == dark_name:
            return family, "dark"
        if name == light_name:
            return family, "light"
    return "classic", "dark"


def system_is_dark(app=None) -> bool:
    """The OS colour scheme, via Qt's platform style hints.

    Qt 6.5+ exposes QStyleHints.colorScheme(); Unknown (no platform
    hint, headless tests) reads as dark, matching the app's default.
    """
    app = app or QApplication.instance()
    if app is None:
        return True
    try:
        scheme = app.styleHints().colorScheme()
    except (AttributeError, RuntimeError):
        return True
    scheme_type = getattr(Qt, "ColorScheme", None)
    if scheme_type is not None:
        if scheme == scheme_type.Dark:
            return True
        if scheme == scheme_type.Light:
            return False
    return True


def theme_settings(settings: dict) -> tuple[str, str, bool]:
    """(family, mode, follow_system) from a settings dict.

    Tolerates the legacy single `theme` key ("dark"/"light"/"green")
    so a settings file written by an older version still opens with the
    same look.
    """
    family = settings.get("theme_family")
    mode = settings.get("theme_mode")
    if family not in THEME_FAMILIES or mode not in THEME_MODES:
        family, mode = family_and_mode(settings.get("theme", "dark"))
    return family, mode, bool(settings.get("follow_system", False))


def settings_theme_name(settings: dict, app=None,
                        system_dark: bool | None = None) -> str:
    """The registry theme a settings dict resolves to, right now.

    One derivation point for the whole app: follow-system reads the OS
    scheme, otherwise the saved mode decides. Nothing stores the
    effective name, so the toggle and the applied palette agree.
    """
    family, mode, follow = theme_settings(settings)
    dark = (system_is_dark(app) if system_dark is None
            else system_dark) if follow else mode == "dark"
    return theme_name(family, dark)


_active_theme = "dark"


def active_theme() -> str:
    """The name of the theme currently applied ("dark" until another theme
    is switched on)."""
    return _active_theme


def apply_theme(app, name: str) -> None:
    """Switch the whole app to a named theme, live.

    Unknown names fall back to dark. PALETTE is swapped in place (icon
    tints, delegates and the menu painter read it at render time), then
    the QPalette roles and the app-wide stylesheet are re-applied —
    every widget repolishes. The swap builds the QSS BEFORE clearing the
    live dict: a failure mid-switch (a broken palette/QSS would raise
    out of the builders) must not leave PALETTE half-emptied — painters
    would KeyError on every repaint until restart.
    """
    global _active_theme
    _active_theme = name if name in THEMES else "dark"
    pal = THEMES[_active_theme]
    qss = build_qss(palette=dict(pal))     # may raise — PALETTE untouched
    PALETTE.clear()
    PALETTE.update(pal)
    apply_palette(app, palette=dict(pal))
    # Setting an identical stylesheet still repolishes every widget.
    # Late in a long run — hundreds of theme switches in the test suite,
    # a big live window tree — that repolish is minutes of wasted work;
    # on Windows CI one redundant re-apply stalled a whole job past its
    # 20-minute timeout. The same text means the same look, so skip it;
    # the palette and the native frames below are still re-applied.
    if qss != app.styleSheet():
        app.setStyleSheet(qss)
    # The native frame is not part of the stylesheet: every window that is
    # already open (the Settings dialog previews themes live) is repainted
    # in the new colours here.
    for widget in app.topLevelWidgets():
        if widget.isVisible() and _has_native_frame(widget):
            apply_window_frame(widget)
    _install_window_frame_styler(app)


class _WindowFrameStyler(QObject):
    """Theme a window's native frame the moment it appears.

    polish_dialog covers the dialogs this app builds; this catches the
    ones it does not build itself — QMessageBox, QFileDialog, anything Qt
    creates on its own — so no window can keep the OS frame while the
    rest of the app is in another theme.
    """

    def eventFilter(self, obj, event) -> bool:
        if event.type() == QEvent.Type.Show and isinstance(obj, QWidget):
            if _has_native_frame(obj):
                apply_window_frame(obj)
        return False


def _install_window_frame_styler(app) -> None:
    """Install the frame styler once per application."""
    if getattr(app, "_dp_frame_styler", None) is not None:
        return
    styler = _WindowFrameStyler(app)
    app.installEventFilter(styler)
    app._dp_frame_styler = styler      # keep it alive for the whole run


def _has_native_frame(widget) -> bool:
    """Whether a top-level widget owns a title bar worth theming."""
    if not widget.isWindow():
        return False
    # Compare the type bits only: Qt's window types are masks that all
    # carry the Window bit, so `flags & Qt.WindowType.Popup` is also true
    # for a plain QDialog (Dialog is 0x3, Popup is 0x9 — both have 0x1).
    window_type = widget.windowFlags() & Qt.WindowType.WindowType_Mask
    return window_type not in (Qt.WindowType.Popup, Qt.WindowType.ToolTip,
                               Qt.WindowType.SplashScreen)


def apply_window_frame(window) -> bool:
    """Match a top-level window's native frame to the active theme.

    Every dialog calls this when it is built (polish_dialog), so a light
    theme never leaves a black title bar on a dialog just because only
    the main window knew about the theme.
    """
    if sys.platform != "win32":
        return False
    from . import fluent_win32
    return fluent_win32.set_titlebar_theme(
        window,
        dark=theme_is_dark(_active_theme),
        background=PALETTE["bg"],
        text=PALETTE["text"],
        border=PALETTE["border_soft"],
    )


def apply_palette(app, palette: dict | None = None) -> None:
    """Apply palette roles that QSS does not cover (e.g. PlaceholderText)."""
    values = dict(PALETTE)
    values.update(palette or {})
    pal = app.palette()
    pal.setColor(QPalette.ColorRole.PlaceholderText, QColor(values["placeholder"]))
    pal.setColor(QPalette.ColorRole.Highlight, QColor(values["selection"]))
    pal.setColor(QPalette.ColorRole.HighlightedText, QColor(values["selection_text"]))
    app.setPalette(pal)


class _ComboPopupFader(QObject):
    """Reveal a dropdown with a short fade instead of Qt's row-by-row one.

    Qt's built-in combo reveal grows the popup while the item view paints
    its rows one at a time. The popup window is translucent, so the rows
    that have not been painted yet show the desktop — the black box that
    flashes while a filter dropdown opens on Windows. The native reveal is
    switched off (see _disable_native_combo_animation) and replaced by a
    window-opacity fade that starts from an already-painted panel, so the
    first frame the user sees is the finished surface, only faded in.
    """

    DURATION_MS = 110

    def __init__(self, container) -> None:
        super().__init__(container)
        self._anim = QPropertyAnimation(container, b"windowOpacity", self)
        self._anim.setDuration(self.DURATION_MS)
        self._anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._anim.setStartValue(0.0)
        self._anim.setEndValue(1.0)

    def eventFilter(self, obj, event) -> bool:
        etype = event.type()
        if etype == QEvent.Type.Show:
            # Show is delivered before the native window is mapped, so the
            # very first frame is already transparent: no flash of a
            # full-opacity panel.
            self._anim.stop()
            obj.setWindowOpacity(0.0)
            self._anim.start()
        elif etype in (QEvent.Type.Hide, QEvent.Type.Close):
            # Leave the container opaque again for the next open, even if
            # the animation never ran to the end (fast open/close).
            self._anim.stop()
            obj.setWindowOpacity(1.0)
        return False


class _ComboItemDelegate(QStyledItemDelegate):
    """Paint combobox rows as inset pills.

    QSS can tint a row but it cannot inset or round one: the old popup's
    selection was a square bar welded to the panel edge. Painting the row
    here gives the popup the same pill language as the custom menus, with
    room to breathe on every side.

    Two states, deliberately different: the *current value* keeps a filled
    pill so the open list always shows what is chosen, while the row under
    the pointer gets a lighter one (Qt moves the view's selection with the
    mouse, so State_Selected cannot tell the two apart).
    """

    H_INSET = 4      # pill inset from the panel edge
    H_PAD = 7        # text inset inside the pill (4 + 7 = the field's 11)
    V_INSET = 1      # gap above and below each pill
    RADIUS = 6
    MIN_ROW = 28

    def __init__(self, view) -> None:
        super().__init__(view)
        self._view = view
        self.hover_row = -1

    def sizeHint(self, option, index) -> QSize:
        base = super().sizeHint(option, index)
        return QSize(
            base.width() + 2 * (self.H_PAD + self.H_INSET) + 6,
            max(self.MIN_ROW, base.height() + 10),
        )

    def paint(self, painter, option, index) -> None:
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        rect = option.rect.adjusted(
            self.H_INSET, self.V_INSET, -self.H_INSET, -self.V_INSET)
        row = index.row()
        current_row = self._view.current_value_row()
        enabled = bool(option.state & QStyle.StateFlag.State_Enabled)
        selected = row == current_row
        if current_row < 0:      # no combo attached: fall back to the model
            selected = bool(option.state & QStyle.StateFlag.State_Selected)
        hovered = enabled and row == self.hover_row and not selected

        if selected:
            fill = PALETTE["selection"]
        elif hovered:
            fill = PALETTE["hover_bg"]
        else:
            fill = None
        if fill:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(fill))
            painter.drawRoundedRect(QRectF(rect), self.RADIUS, self.RADIUS)

        text = str(index.data(Qt.ItemDataRole.DisplayRole) or "")
        if text:
            if selected:
                fg = QColor(PALETTE["selection_text"])
            elif hovered:
                fg = QColor(PALETTE["hover_text"])
            else:
                fg = QColor(PALETTE["text"] if enabled else PALETTE["faint"])
            painter.setPen(fg)
            painter.setFont(option.font)

            inner = rect.adjusted(self.H_PAD, 0, -self.H_PAD, 0)
            elided = option.fontMetrics.elidedText(
                text, Qt.TextElideMode.ElideRight, inner.width())
            align = (
                Qt.AlignmentFlag.AlignRight
                if option.direction == Qt.LayoutDirection.RightToLeft
                else Qt.AlignmentFlag.AlignLeft
            )
            painter.drawText(
                inner,
                align | Qt.AlignmentFlag.AlignAbsolute
                | Qt.AlignmentFlag.AlignVCenter,
                elided,
            )
        painter.restore()


class _ComboPopupView(QListView):
    """The list inside a combobox popup.

    Transparent and frameless so the rounded panel painted behind it by
    _ComboPopupChrome shows through, with the rows inset from that panel.
    """

    def __init__(self, combo=None) -> None:
        super().__init__()
        self._combo = combo
        self._delegate = _ComboItemDelegate(self)
        self.setItemDelegate(self._delegate)
        self.setFrameShape(QListView.Shape.NoFrame)
        self.setAutoFillBackground(False)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.viewport().setAutoFillBackground(False)
        self.viewport().setAttribute(
            Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setMouseTracking(True)
        self.viewport().setMouseTracking(True)
        self.setUniformItemSizes(True)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollMode(QListView.ScrollMode.ScrollPerPixel)
        self.setEditTriggers(QListView.EditTrigger.NoEditTriggers)
        self.setSpacing(0)
        # Breathing room above the first pill and below the last one.
        self.setViewportMargins(0, 5, 0, 5)

    # -- sizing -------------------------------------------------------
    def current_value_row(self) -> int:
        """Row of the value the combo actually holds (-1 when none)."""
        combo = self._combo
        return combo.currentIndex() if combo is not None else -1

    def sizeHint(self) -> QSize:
        hint = super().sizeHint()
        if self._combo is not None:
            hint.setWidth(max(hint.width(), self._combo.width()))
        return hint

    def minimumSizeHint(self) -> QSize:
        hint = super().minimumSizeHint()
        if self._combo is not None:
            hint.setWidth(max(hint.width(), self._combo.width()))
        return hint

    def showEvent(self, event) -> None:
        combo = self._combo
        if combo is not None:
            self.setLayoutDirection(combo.layoutDirection())
            if self.font() != combo.font():
                self.setFont(combo.font())
                self.doItemsLayout()
        super().showEvent(event)

    # -- hover --------------------------------------------------------
    def mouseMoveEvent(self, event) -> None:
        index = self.indexAt(event.position().toPoint())
        row = index.row() if index.isValid() else -1
        if row != self._delegate.hover_row:
            self._delegate.hover_row = row
            self.viewport().update()
        super().mouseMoveEvent(event)

    def leaveEvent(self, event) -> None:
        if self._delegate.hover_row != -1:
            self._delegate.hover_row = -1
            self.viewport().update()
        super().leaveEvent(event)


def _popup_top(field_top: int, field_bottom: int, popup_top: int,
               popup_height: int, gap: int) -> int | None:
    """Where a popup should be moved so it does not weld itself to its field.

    Qt drops the list one pixel onto the field, so the field's bottom
    border and the panel's top border merge into one thick edge. Returns
    the y to use, or None when the popup was placed somewhere this does
    not recognise (an unstyled combo in tests) — never guess in that case.
    """
    if field_bottom - 1 <= popup_top <= field_bottom + gap * 2:
        return field_bottom + gap           # opened below: lift it clear
    if popup_top + popup_height <= field_top + 1:
        return popup_top - gap              # opened above: push it clear
    return None


class _ComboPopupChrome(QObject):
    """Paint the rounded panel that frames a combobox popup.

    The popup is a frameless translucent window, so whatever is painted
    here is the whole visible surface: one rounded rect with a hairline
    border, exactly like the custom menus.
    """

    RADIUS = 10
    GAP = 3          # air between the field and the panel it opens

    def __init__(self, view) -> None:
        super().__init__(view)
        self._view = view

    def eventFilter(self, obj, event) -> bool:
        if event.type() == QEvent.Type.Show:
            self._separate_from_field(obj)
        elif event.type() == QEvent.Type.Paint:
            painter = QPainter(obj)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            rect = QRectF(obj.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
            path = QPainterPath()
            path.addRoundedRect(rect, self.RADIUS, self.RADIUS)
            painter.fillPath(path, QColor(PALETTE["surface_2"]))
            painter.setPen(QPen(QColor(PALETTE["menu_border"]), 1))
            painter.drawPath(path)
            painter.end()
            return True
        return False

    def _separate_from_field(self, container) -> None:
        combo = self._view._combo
        if combo is None:
            return
        field_top = combo.mapToGlobal(QPoint(0, 0)).y()
        field_bottom = field_top + combo.height()
        top = _popup_top(field_top, field_bottom, container.y(),
                         container.height(), self.GAP)
        if top is not None:
            container.move(container.x(), top)


def _disable_native_combo_animation() -> None:
    """Turn off Qt's own combo reveal, once, for the whole application.

    It is the animation that paints the popup row by row; the fader in
    setup_combobox takes over the reveal from an opaque first frame.
    """
    app = QApplication.instance()
    if app is None or getattr(app, "_dp_combo_reveal_off", False):
        return
    effect = getattr(getattr(Qt, "UIEffect", None), "UI_AnimateCombo", None)
    if effect is not None:
        app.setEffectEnabled(effect, False)
    app._dp_combo_reveal_off = True


def setup_combobox(combo: QComboBox) -> None:
    """Give a combobox a rounded, padded popup with pill-shaped rows.

    Called for every combobox (and from the QComboBox patches below), so
    one place decides how every dropdown in the app looks. Replacing the
    view is safe for editable combos too: QComboBox re-binds its model.

    The container keeps WA_TranslucentBackground so the rounded corners
    are really cut out, and a fader replaces Qt's native row-by-row
    reveal; the panel itself is painted by _ComboPopupChrome.
    """
    if not combo.property("_dp_combo_view"):
        combo.setProperty("_dp_combo_view", True)
        combo.setView(_ComboPopupView(combo))

    view = combo.view()
    if not isinstance(view, _ComboPopupView):
        return
    view._combo = combo
    if not combo.property("_dp_combo_value_hook"):
        combo.setProperty("_dp_combo_value_hook", True)
        # The filled "current value" pill must follow the value, not the
        # pointer: repaint when the value changes from anywhere.
        combo.currentIndexChanged.connect(
            lambda *_: view.viewport().update())

    container = view.parentWidget()
    if container is None:
        return
    # Frameless + translucent: the rounded panel must be the only surface,
    # otherwise Windows paints an opaque square behind the corners.
    container.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
    container.setWindowFlags(
        Qt.WindowType.Popup
        | Qt.WindowType.FramelessWindowHint
        | Qt.WindowType.NoDropShadowWindowHint
    )
    _disable_native_combo_animation()
    if container.property("_dp_faded_popup") is None:
        container.setProperty("_dp_faded_popup", True)
        container.installEventFilter(_ComboPopupFader(container))
    if not container.property("_dp_combo_chrome"):
        container.setProperty("_dp_combo_chrome", True)
        container._dp_chrome = _ComboPopupChrome(view)
        container.installEventFilter(container._dp_chrome)


_orig_combo_init = QComboBox.__init__


def _patched_combo_init(self, *args, **kwargs):
    _orig_combo_init(self, *args, **kwargs)
    setup_combobox(self)


QComboBox.__init__ = _patched_combo_init

_orig_combo_set_view = QComboBox.setView


def _patched_combo_set_view(self, view):
    _orig_combo_set_view(self, view)
    setup_combobox(self)


QComboBox.setView = _patched_combo_set_view

def _action_parts(action) -> tuple[str, str]:
    """Split a QAction label and its tab-separated / key-sequence shortcut."""
    raw = (action.text() or "").replace("&", "")
    parts = raw.split("\t", 1)
    label = parts[0].strip()
    shortcut = parts[1].strip() if len(parts) > 1 else ""
    if not shortcut and not action.shortcut().isEmpty():
        shortcut = action.shortcut().toString()
    return label, shortcut


def _menu_layout_width(menu: QMenu) -> int:
    """Compute a balanced menu width for tight icon-text gaps and shortcuts."""
    fm = QFontMetrics(menu.font())
    visible = [a for a in menu.actions() if a.isVisible() and not a.isSeparator()]
    has_icons = any(not a.icon().isNull() for a in visible)
    max_label = max((fm.horizontalAdvance(_action_parts(a)[0]) for a in visible), default=0)
    max_sc = max((fm.horizontalAdvance(_action_parts(a)[1]) for a in visible), default=0)
    w = 34 + max_label
    if has_icons:
        w += 16 + 9
    if max_sc:
        w += 24 + max_sc
    return max(168, w)


class _MenuStyler(QObject):
    """Paint QMenu panels, tight icon-text gaps, hover pills, and aligned shortcuts."""

    def eventFilter(self, obj, event) -> bool:
        if isinstance(obj, QMenu):
            etype = event.type()
            if etype == QEvent.Show:
                if obj.property("_dp_base_min_w") is None:
                    obj.setProperty("_dp_base_min_w", obj.minimumWidth())
                base_min = int(obj.property("_dp_base_min_w") or 0)
                obj.setMinimumWidth(0)
                obj.setMaximumWidth(16777215)
                obj.ensurePolished()
                w = max(base_min, _menu_layout_width(obj), obj.sizeHint().width())
                obj.setFixedWidth(w)
                obj.adjustSize()
            elif etype == QEvent.Paint:
                self._paint_menu(obj)
                return True
        return False

    @staticmethod
    def _paint_menu(menu: QMenu) -> None:
        painter = QPainter(menu)
        painter.setRenderHint(QPainter.Antialiasing)

        bg_rect = QRectF(menu.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        path = QPainterPath()
        path.addRoundedRect(bg_rect, 8, 8)
        painter.fillPath(path, QColor(PALETTE["surface_2"]))
        painter.setPen(QPen(QColor(PALETTE["menu_border"]), 1))
        painter.drawPath(path)

        rtl = menu.layoutDirection() == Qt.RightToLeft
        visible = [a for a in menu.actions() if a.isVisible()]
        has_icons = any((not a.isSeparator()) and (not a.icon().isNull()) for a in visible)
        active = menu.activeAction()

        painter.setFont(menu.font())
        icon_size = 16
        icon_gap = 9

        for act in visible:
            rect = menu.actionGeometry(act)
            if not rect.isValid():
                continue
            if act.isSeparator():
                y = rect.center().y()
                painter.setPen(QPen(QColor(PALETTE["menu_separator"]), 1))
                painter.drawLine(rect.left() + 10, y, rect.right() - 10, y)
                continue

            enabled = act.isEnabled()
            hovered = enabled and (act is active)

            pill = rect.adjusted(6, 1, -6, -1)
            if hovered:
                painter.setBrush(QColor(PALETTE["hover_bg"]))
                painter.setPen(QPen(QColor(PALETTE["menu_hover_border"]), 1))
                painter.drawRoundedRect(QRectF(pill).adjusted(0.5, 0.5, -0.5, -0.5), 6, 6)

            content = pill.adjusted(10, 0, -10, 0)
            if has_icons:
                if rtl:
                    icon_rect = QRect(
                        content.right() - icon_size + 1,
                        content.center().y() - icon_size // 2,
                        icon_size, icon_size,
                    )
                    text_left = content.left()
                    text_right = icon_rect.left() - icon_gap
                else:
                    icon_rect = QRect(
                        content.left(),
                        content.center().y() - icon_size // 2,
                        icon_size, icon_size,
                    )
                    text_left = icon_rect.right() + 1 + icon_gap
                    text_right = content.right()
                if not act.icon().isNull():
                    mode = act.icon().Mode.Normal if enabled else act.icon().Mode.Disabled
                    act.icon().paint(painter, icon_rect, Qt.AlignCenter, mode)
            else:
                text_left = content.left()
                text_right = content.right()

            label, shortcut = _action_parts(act)
            text_rect = QRect(
                text_left, content.top(),
                max(20, text_right - text_left + 1), content.height(),
            )
            fg = (
                QColor(PALETTE["hover_text"]) if hovered
                else QColor(PALETTE["text"] if enabled else PALETTE["faint"])
            )
            painter.setPen(fg)
            label_align = (
                (Qt.AlignRight if rtl else Qt.AlignLeft)
                | Qt.AlignAbsolute
                | Qt.AlignVCenter
            )
            painter.drawText(text_rect, label_align, label)

            if shortcut:
                sc_color = (
                    QColor(PALETTE["menu_hover_sc"]) if hovered
                    else QColor(PALETTE["muted"] if enabled else PALETTE["faint"])
                )
                painter.setPen(sc_color)
                # Explicit physical outer alignment so narrow keys like Del
                # share the same outer edge as Ctrl+Z / Ctrl+A.
                sc_align = (
                    (Qt.AlignLeft if rtl else Qt.AlignRight)
                    | Qt.AlignAbsolute
                    | Qt.AlignVCenter
                )
                painter.drawText(text_rect, sc_align, shortcut)

        painter.end()


def apply_menu_style(menu: QMenu) -> QMenu:
    """Attach translucent framing and custom item painting to any QMenu,
    including C++-constructed menus such as QLineEdit.createStandardContextMenu."""
    # FramelessWindowHint + NoDropShadowWindowHint are required on Windows so
    # Qt enables WS_EX_LAYERED for WA_TranslucentBackground (preventing black corners).
    menu.setWindowFlags(
        Qt.WindowType.Popup
        | Qt.WindowType.FramelessWindowHint
        | Qt.WindowType.NoDropShadowWindowHint
    )
    menu.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
    if not menu.property("_dp_menu_styled"):
        menu.setProperty("_dp_menu_styled", True)
        menu.setStyleSheet(
            "QMenu { min-width: 0px; } "
            "QMenu::item { min-width: 0px; padding: 6px 12px; }"
        )
        menu._menu_styler = _MenuStyler(menu)
        menu.installEventFilter(menu._menu_styler)
    return menu


_orig_menu_init = QMenu.__init__


def _patched_menu_init(self, *args, **kwargs):
    _orig_menu_init(self, *args, **kwargs)
    apply_menu_style(self)


QMenu.__init__ = _patched_menu_init
