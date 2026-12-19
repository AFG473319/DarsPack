"""The visual system: brand tokens, legible contrast, bundled font, QSS."""
import contextlib

from darspack.ui import theme


def _relative_luminance(hex_color: str) -> float:
    value = hex_color.lstrip("#")
    channels = [int(value[i:i + 2], 16) / 255 for i in (0, 2, 4)]
    linear = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4
              for c in channels]
    return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]


def _contrast(a: str, b: str) -> float:
    high, low = sorted((_relative_luminance(a), _relative_luminance(b)),
                       reverse=True)
    return (high + 0.05) / (low + 0.05)


def test_palette_contrast_passes_wcag():
    """Text pairs used in the UI must stay legible — the saffron accent
    is deliberately paired with dark text (white on saffron is 2.9:1)."""
    pairs = [
        ("text", "bg", 7.0),
        ("text", "surface", 7.0),
        ("muted", "bg", 4.5),
        ("text", "primary", 4.5),
        ("on_accent", "accent", 4.5),
        ("accent_text", "accent_soft", 4.5),
    ]
    palette = theme.PALETTE
    for foreground, background, minimum in pairs:
        ratio = _contrast(palette[foreground], palette[background])
        assert ratio >= minimum, f"{foreground}/{background}: {ratio:.2f}"


def test_vazirmatn_loads(qapp):
    assert theme.load_fonts() == "Vazirmatn"


def test_qss_covers_the_shared_widgets():
    qss = theme.build_qss()
    for selector in (
            "QMainWindow", "QDialog", "QLineEdit", "QComboBox", "QSpinBox",
            "QPushButton#Primary", "QPushButton#Secondary",
            "QPushButton#Danger", "QToolButton", "QMenu", "QTableWidget",
            "QHeaderView::section", "QScrollBar:vertical", "QTabBar::tab",
            "QProgressBar", "QStatusBar", "QToolTip"):
        assert selector in qss, f"missing style for {selector}"


def test_metrics_stay_on_the_even_pixel_grid():
    metrics = theme.METRICS
    assert metrics["control_height"] % 2 == 0
    assert metrics["row_height"] >= metrics["control_height"]
    assert metrics["radius"] == 8


def test_qss_font_sizes_follow_the_setting():
    """Every QSS font-size scales with the setting so one setting drives
    the whole UI: an explicit QSS size would otherwise override the app
    font and leave styled widgets (nav rail, titles, chips) fixed."""
    base = theme.build_qss()
    big = theme.build_qss(font_size=18)
    small = theme.build_qss(font_size=8)
    assert "font-size: 9.5pt" in base          # unchanged at the default
    assert "font-size: 17.1pt" in big          # 9.5 * 1.8
    assert "font-size: 7.6pt" in small         # 9.5 * 0.8
    # The hierarchy survives scaling: dialog title > nav item > nav badge.
    assert "font-size: 25.2pt" in big and "font-size: 13.5pt" in big


def test_scaled_int_grows_only_for_larger_fonts():
    """Fixed chrome dimensions floor at their default so settings below
    10 pt never shrink the layout, and grow proportionally above it."""
    assert theme.scaled_int(38, 10) == 38
    assert theme.scaled_int(38, 8) == 38
    assert theme.scaled_int(38, 18) == 68      # Vazirmatn 18pt is 38px tall
    assert theme.scaled_int(210, 18) == 378    # nav rail


def test_table_has_no_single_cell_hover_patch():
    """`QTableWidget::item:hover` paints only the cell under the cursor,
    which looked like a stray coloured box in screenshots and in real
    use. Hover is ROW-level and painted by the delegates instead
    (ui/delegates.py RowHover) — the stylesheet stays cell-hover-free."""
    import re

    qss = theme.build_qss()
    assert "QTableWidget::item:hover" not in qss
    # Cards react to hover with the stronger hover border token.
    card_hover = re.search(r"QFrame#FileCard:hover\s*\{([^}]*)\}", qss)
    assert card_hover is not None
    assert theme.PALETTE["hover_border"] in card_hover.group(1)


def test_menu_icon_spacing_and_border_in_qss():
    """QMenu items need explicit border styling and icon offset so icons don't
    collide with the curved hover highlight pill border."""
    qss = theme.build_qss()
    assert "QMenu::icon" in qss
    assert "left: 14px" in qss
    assert "border: 1px solid transparent;" in qss
    assert "min-width: 240px;" in qss


def test_combobox_popup_drop_down_in_qss():
    """`combobox-popup: 0` prevents Fusion style from injecting top/bottom
    spacers into the popup container."""
    qss = theme.build_qss()
    assert "combobox-popup: 0" in qss


def test_combobox_and_menu_popup_translucent(qapp):
    """Combobox popup containers and menus must have translucent backgrounds
    and frameless window flags so no square opaque box shows behind the
    rounded corners."""
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QComboBox, QMenu

    combo = QComboBox()
    container = combo.view().parentWidget()
    assert container is not None
    assert container.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
    flags = container.windowFlags()
    assert bool(flags & Qt.WindowType.FramelessWindowHint)
    assert bool(flags & Qt.WindowType.Popup)

    menu = QMenu()
    assert menu.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
    menu_flags = menu.windowFlags()
    assert bool(menu_flags & Qt.WindowType.FramelessWindowHint)
    assert bool(menu_flags & Qt.WindowType.NoDropShadowWindowHint)
    assert bool(menu_flags & Qt.WindowType.Popup)


def test_combobox_popup_rows_are_painted_pills(qapp):
    """Rows are drawn by _ComboItemDelegate, not tinted by QSS.

    A QSS `::item` background cannot be inset or rounded — that is what
    made the old popup's selection a square slab welded to the panel edge
    — so the delegate owns the row, with an inset and a corner radius.
    """
    from PySide6.QtWidgets import QComboBox

    combo = QComboBox()
    combo.addItems(["همه‌ی انواع", "جزوه"])
    view = combo.view()
    assert isinstance(view, theme._ComboPopupView)
    delegate = view.itemDelegate()
    assert isinstance(delegate, theme._ComboItemDelegate)
    assert delegate.H_INSET > 0        # pill never touches the panel edge
    assert delegate.RADIUS > 0         # ...and is rounded, not a slab
    assert delegate.MIN_ROW >= 26      # rows get breathing room
    # The popup keeps the combo's items: replacing the view must not
    # detach the model.
    assert [combo.itemText(i) for i in range(combo.count())] == [
        "همه‌ی انواع", "جزوه"]


def test_combobox_popup_tracks_the_current_value(qapp):
    """The popup marks the value the combo holds, not the row under the
    pointer: Qt moves the view's selection with the mouse, so the two are
    painted from different sources (navy pill vs hover pill)."""
    from PySide6.QtWidgets import QComboBox

    combo = QComboBox()
    combo.addItems(["الف", "ب", "ج"])
    combo.setCurrentIndex(2)
    assert combo.view().current_value_row() == 2


def test_combobox_popup_opens_clear_of_its_field():
    """Qt drops the popup one pixel onto the field, welding the two
    borders into one edge; the chrome lifts it clear — and leaves the
    geometry alone when it does not recognise it (an unstyled combo in a
    test must never be moved to a guessed position)."""
    # Opened just below the field (Qt's one-pixel overlap): lift to gap.
    assert theme._popup_top(0, 36, 35, 120, 3) == 39
    # Opened above the field: push it up, never down onto the field.
    assert theme._popup_top(200, 236, 80, 118, 3) == 77
    # Unrecognised geometry: hands off.
    assert theme._popup_top(2, 24, 2, 96, 3) is None
    assert theme._popup_top(0, 36, 200, 120, 3) is None


def test_combobox_popup_stays_at_least_as_wide_as_its_field(qapp):
    from PySide6.QtWidgets import QComboBox

    combo = QComboBox()
    combo.addItems(["همه‌ی درس‌ها", "ریاضی"])
    combo.setFixedWidth(170)
    combo.show()
    qapp.processEvents()
    combo.showPopup()
    qapp.processEvents()
    try:
        assert combo.view().window().width() >= combo.width()
    finally:
        combo.hidePopup()


def test_menu_fit_width_and_styled_standard_context_menu(qapp):
    """Menus must keep frameless translucent popup flags and fit all Persian
    labels and shortcuts inside the menu width without clipping."""
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QLineEdit, QMenu
    from darspack.ui.theme import apply_menu_style

    menu = QMenu()
    menu.setLayoutDirection(Qt.LayoutDirection.RightToLeft)
    act1 = menu.addAction("خروجی بسته‌ی درس‌پک...")
    act2 = menu.addAction("باز کردن فایل")
    act2.setShortcut("Enter")
    act3 = menu.addAction("بازگردانی")
    act3.setShortcut("Ctrl+Z")

    try:
        menu.show()
        qapp.processEvents()
        for act in (act1, act2, act3):
            geom = menu.actionGeometry(act)
            assert geom.right() < menu.width()
    finally:
        menu.close()

    edit = QLineEdit("سلام")
    std_menu = edit.createStandardContextMenu()
    apply_menu_style(std_menu)
    assert std_menu.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
    std_flags = std_menu.windowFlags()
    assert bool(std_flags & Qt.WindowType.Popup)
    assert bool(std_flags & Qt.WindowType.FramelessWindowHint)
    assert bool(std_flags & Qt.WindowType.NoDropShadowWindowHint)


def test_apply_palette_sets_placeholder_highlight_roles(qapp):
    from PySide6.QtGui import QColor, QPalette

    from darspack.ui import theme
    original = qapp.palette()
    try:
        theme.apply_palette(qapp)
        assert qapp.palette().color(
            QPalette.ColorRole.PlaceholderText) == QColor("#8e95a2")
        assert qapp.palette().color(
            QPalette.ColorRole.Highlight) == QColor(theme.PALETTE["selection"])
        assert qapp.palette().color(
            QPalette.ColorRole.HighlightedText) == QColor(theme.PALETTE["text"])
    finally:
        qapp.setPalette(original)


@contextlib.contextmanager
def _with_theme(qapp, name):
    """Context: switch to a named theme, yield, restore dark (the default)."""
    from darspack.ui import theme
    theme.apply_theme(qapp, name)
    try:
        yield
    finally:
        theme.apply_theme(qapp, "dark")
    assert theme.PALETTE == theme.DARK_PALETTE


def test_light_palette_covers_every_dark_key():
    """A key present in dark but missing in light would leave a dark patch."""
    assert theme.LIGHT_PALETTE.keys() == theme.DARK_PALETTE.keys()
    assert theme.theme_overrides("dark") is theme.DARK_PALETTE
    assert theme.theme_overrides("light") is theme.LIGHT_PALETTE
    assert theme.theme_overrides("nonsense") is theme.DARK_PALETTE


def test_theme_registry_is_the_single_source_of_truth():
    """Every theme lives in THEMES with a full palette; unknown names fall
    back to dark. The Settings combo and the QSS follow this registry, so
    a new theme needs only a palette dict + one entry here + tests."""
    assert list(theme.THEMES) == [
        "dark", "light", "green", "green_light",
        "pink", "pink_light", "yellow", "yellow_light"]
    for name, palette in theme.THEMES.items():
        assert palette.keys() == theme.DARK_PALETTE.keys(), name
        assert theme.theme_overrides(name) is palette
    assert theme.theme_overrides("nonsense") is theme.DARK_PALETTE


def test_every_family_and_theme_has_settings_labels():
    """The family combo and the registry both need translated labels: the
    combo lists THEME_FAMILIES, and every registry entry keeps its
    «settings_theme_<name>» pair so nothing pickable is unlabelled."""
    from darspack import i18n
    for name in theme.THEMES:
        key = f"settings_theme_{name}"
        for lang in ("fa", "en"):
            assert i18n.tr(key, lang) != key, (name, lang)
    for family in theme.THEME_FAMILIES:
        key = f"settings_family_{family}"
        for lang in ("fa", "en"):
            assert i18n.tr(key, lang) != key, (family, lang)
    for key in ("settings_family", "settings_dark_mode",
                "settings_follow_system"):
        for lang in ("fa", "en"):
            assert i18n.tr(key, lang) != key, (key, lang)


def test_theme_is_dark_decides_the_native_titlebar():
    for light_name in ("light", "green_light", "pink_light", "yellow_light"):
        assert not theme.theme_is_dark(light_name), light_name
    for dark_name in ("dark", "green", "pink", "yellow"):
        assert theme.theme_is_dark(dark_name), dark_name
    assert theme.theme_is_dark("nonsense")   # unknown → dark surfaces


def test_every_family_has_a_dark_and_light_name():
    assert list(theme.THEME_FAMILIES) == ["classic", "green", "pink", "yellow"]
    pairs = list(theme.THEME_FAMILIES.values())
    assert sorted(name for pair in pairs for name in pair) == sorted(theme.THEMES)
    for family, (dark_name, light_name) in theme.THEME_FAMILIES.items():
        assert theme.theme_name(family, True) == dark_name
        assert theme.theme_name(family, False) == light_name
        assert theme.family_and_mode(dark_name) == (family, "dark")
        assert theme.family_and_mode(light_name) == (family, "light")
    assert theme.theme_name("nonsense", False) == "light"
    assert theme.family_and_mode("nonsense") == ("classic", "dark")


def test_light_palette_contrast_passes_wcag():
    pairs = [
        ("text", "bg", 7.0),
        ("text", "surface", 7.0),
        ("muted", "bg", 4.5),
        ("text_on_primary", "primary", 4.5),
        ("on_accent", "accent", 4.5),
        # accent_soft is the mobile rgba tint here (not a hex surface),
        # so the readable pairing is accent_text on the light surface.
        ("accent_text", "surface", 4.5),
        ("selection_text", "selection", 4.5),
        ("nav_active_text", "nav_active_bg", 4.5),
    ]
    palette = theme.LIGHT_PALETTE
    for foreground, background, minimum in pairs:
        ratio = _contrast(palette[foreground], palette[background])
        assert ratio >= minimum, f"{foreground}/{background}: {ratio:.2f}"


def test_green_palette_contrast_passes_wcag():
    pairs = [
        ("text", "bg", 7.0),
        ("text", "surface", 7.0),
        ("muted", "bg", 4.5),
        ("text_on_primary", "primary", 4.5),
        ("on_accent", "accent", 4.5),
        ("accent_text", "accent_soft", 4.5),
        ("selection_text", "selection", 4.5),
        ("nav_active_text", "nav_active_bg", 4.5),
    ]
    palette = theme.GREEN_PALETTE
    for foreground, background, minimum in pairs:
        ratio = _contrast(palette[foreground], palette[background])
        assert ratio >= minimum, f"{foreground}/{background}: {ratio:.2f}"


def test_brand_accents_survive_the_light_theme():
    """Navy and saffron stay as accents; only surfaces/text/borders flip."""
    for key in ("primary", "accent", "on_accent"):
        assert theme.LIGHT_PALETTE[key] == theme.PALETTE[key]


def _rgb(color: str) -> tuple[int, int, int]:
    value = color.lstrip("#")
    return tuple(int(value[i:i + 2], 16) for i in (0, 2, 4))


def test_light_variants_keep_their_family_hue():
    """A family's light theme keeps its accent hue (green/orange/pink) and
    its accent tint tokens; only the surfaces flip to light. The exact
    tone is adjusted for contrast on light surfaces, like Classic light
    keeps navy and saffron."""
    for family in ("green", "pink", "yellow"):
        dark_name, light_name = theme.THEME_FAMILIES[family]
        dark, light = theme.THEMES[dark_name], theme.THEMES[light_name]
        light_r, light_g, light_b = _rgb(light["accent"])
        dark_r, dark_g, dark_b = _rgb(dark["accent"])
        if family == "green":
            assert light_g > light_r and light_g > light_b
            assert dark_g > dark_r and dark_g > dark_b
        elif family == "pink":
            assert light_r > light_g and light_b > light_g
        else:
            assert light_r > light_b and light_g > light_b
        # the tinted support tokens follow the family, not Classic
        for key in ("accent_soft", "accent_text", "nav_badge_bg",
                    "warn_pill_bg", "info_callout_bg"):
            assert light[key] != theme.LIGHT_PALETTE[key], (light_name, key)


def test_every_new_palette_passes_wcag_contrast():
    pairs = [
        ("text", "bg", 7.0),
        ("text", "surface", 7.0),
        ("muted", "bg", 4.5),
        ("text_on_primary", "primary", 4.5),
        ("on_accent", "accent", 4.5),
        ("accent_text", "accent_soft", 4.5),
        ("selection_text", "selection", 4.5),
        ("nav_active_text", "nav_active_bg", 4.5),
    ]
    for name in ("green_light", "pink", "pink_light", "yellow",
                 "yellow_light"):
        palette = theme.THEMES[name]
        for foreground, background, minimum in pairs:
            ratio = _contrast(palette[foreground], palette[background])
            assert ratio >= minimum, f"{name} {foreground}/{background}: {ratio:.2f}"


def test_new_palettes_have_no_wrong_family_leftovers(qapp):
    """The built QSS must not carry another family's surfaces or accent
    tints: a leftover would paint a stray patch from the wrong theme."""
    classic_dark = ("#14161b", "#1a1d24", "#202634", "#323b4c",
                    "#2a3a63", "#f6c453", "#e0a83c", "#2d3f6e")
    classic_light = ("#f3f1ea", "#fbfaf5", "#edece4", "#e4e2d8",
                     "#ccd8f0", "#2d3f6e")
    green = ("#121712", "#171d18", "#46b366", "#24503c")
    green_light = ("#eef2ec", "#f7faf6", "#4fae6f", "#cfe8d8")
    pink = ("#1a1216", "#211820", "#e88aa8", "#4a2a3c")
    pink_light = ("#f7eef1", "#fdf8fa", "#cf5f82", "#f0cfdb")
    saffron_tints = ("rgba(230, 179, 77", "rgba(224, 168, 60")
    families = {
        "classic": (classic_dark, classic_light),
        "green": (green, green_light),
        "pink": (pink, pink_light),
        "yellow": (("#191510", "#201b14", "#e8b93c", "#4a3a1e"),
                   ("#f5f0e2", "#fcfaf3", "#d9a52c", "#f1e3bd")),
    }
    for tested_family, (dark_name, light_name) in theme.THEME_FAMILIES.items():
        for name in (dark_name, light_name):
            with _with_theme(qapp, name):
                qss = theme.build_qss()
                for other_family, groups in families.items():
                    if other_family == tested_family:
                        continue
                    for group in groups:
                        for leftover in group:
                            assert leftover not in qss, (name, other_family, leftover)
                if tested_family != "classic":
                    for leftover in saffron_tints:
                        assert leftover not in qss, (name, leftover)
                assert theme.THEMES[name]["accent"] in qss
                assert theme.THEMES[name]["nav_badge_bg"] in qss


def test_mode_toggle_and_follow_system_resolve_to_the_right_palette(qapp):
    """One derivation point: family + mode, or the OS scheme when the
    follow-system box is ticked. The switch never disagrees with the
    applied palette because nothing stores the effective name."""
    for family in theme.THEME_FAMILIES:
        dark_name, light_name = theme.THEME_FAMILIES[family]
        assert theme.settings_theme_name(
            {"theme_family": family, "theme_mode": "dark"}) == dark_name
        assert theme.settings_theme_name(
            {"theme_family": family, "theme_mode": "light"}) == light_name
        assert theme.settings_theme_name(
            {"theme_family": family, "theme_mode": "light",
             "follow_system": True}, system_dark=True) == dark_name
        assert theme.settings_theme_name(
            {"theme_family": family, "theme_mode": "dark",
             "follow_system": True}, system_dark=False) == light_name


def test_old_theme_settings_migrate_to_family_and_mode():
    """A settings file from an older version opens with the look it had."""
    assert theme.theme_settings({"theme": "light"}) == ("classic", "light", False)
    assert theme.theme_settings({"theme": "dark"}) == ("classic", "dark", False)
    assert theme.theme_settings({"theme": "green"}) == ("green", "dark", False)
    assert theme.theme_settings({"theme": "pink_light"}) == (
        "pink", "light", False)
    assert theme.theme_settings({}) == ("classic", "dark", False)
    # a corrupt value resets to Classic dark rather than raising
    assert theme.theme_settings({"theme": "blue"}) == ("classic", "dark", False)
    assert theme.settings_theme_name({"theme": "green"}) == "green"
    assert theme.settings_theme_name({"theme": "light"}) == "light"


def test_dark_palette_definitions_do_not_drift():
    """The frozen dark snapshot must equal the literal PALETTE at import."""
    literal = {
        "bg": "#14161b", "surface": "#1a1d24", "surface_2": "#22262f",
        "surface_3": "#2a2f39", "header": "#1e222a", "alt_row": "#171a20",
        "border": "#2e3440", "border_soft": "#242932", "text": "#e9e6df",
        "muted": "#9aa0ab", "faint": "#808692", "primary": "#2d3f6e",
        "primary_hover": "#3a5290", "accent": "#e0a83c",
        "accent_hover": "#efb84f", "on_accent": "#1c1508",
        "accent_soft": "#3a2f18", "accent_text": "#f0c56a",
        "selection": "#2a3a63", "danger": "#d9736e", "danger_soft": "#3a2020",
        "success": "#8fd08f", "scroll": "#475166", "scroll_hover": "#5d6a82",
    }
    for key, value in literal.items():
        assert theme.DARK_PALETTE[key] == value, key


def test_apply_theme_switches_palette_qss_and_back(qapp):
    from darspack.ui import theme
    theme.apply_theme(qapp, "light")
    try:
        assert theme.active_theme() == "light"
        assert theme.PALETTE["nav_bg"] == theme.LIGHT_PALETTE["nav_bg"]
        qss = qapp.styleSheet()
        assert theme.LIGHT_PALETTE["nav_bg"] in qss
        assert theme.DARK_PALETTE["nav_bg"] not in qss
    finally:
        theme.apply_theme(qapp, "dark")
    assert theme.active_theme() == "dark"
    assert theme.PALETTE == theme.DARK_PALETTE
    assert theme.DARK_PALETTE["nav_bg"] in qapp.styleSheet()


def test_apply_theme_switches_to_green_and_back(qapp):
    with _with_theme(qapp, "green"):
        assert theme.active_theme() == "green"
        assert theme.PALETTE == theme.GREEN_PALETTE
        qss = qapp.styleSheet()
        assert theme.GREEN_PALETTE["bg"] in qss
        assert theme.GREEN_PALETTE["accent"] in qss
        assert theme.DARK_PALETTE["bg"] not in qss
        assert theme.LIGHT_PALETTE["bg"] not in qss
    assert theme.active_theme() == "dark"
    assert theme.PALETTE == theme.DARK_PALETTE
    assert theme.DARK_PALETTE["bg"] in qapp.styleSheet()


def test_light_qss_has_no_dark_surfaces_left(qapp):
    with _with_theme(qapp, "light"):
        qss = theme.build_qss()
        # every dark-only surface/border/hover value must be gone
        for leftover in ("#141720", "#202634", "#323b4c", "#482323",
                         "#242a38", "#3a4457", "#7b8393", "#cfd4dc",
                         "#f6c453", "#3c495e"):
            assert leftover not in qss, leftover
        # selection stays a light navy tint with dark text
        assert theme.LIGHT_PALETTE["selection"] in qss
        assert theme.LIGHT_PALETTE["selection_text"] in qss


def test_green_qss_has_no_dark_light_or_saffron_leftovers(qapp):
    with _with_theme(qapp, "green"):
        qss = theme.build_qss()
        # every dark-only surface/border/hover value must be gone
        # (danger/success/error tints are shared on purpose — they are
        # semantic colours that work on any dark surface)
        for leftover in ("#141720", "#202634", "#323b4c", "#242a38",
                         "#3a4457", "#7b8393", "#cfd4dc", "#f6c453",
                         "#3c495e"):
            assert leftover not in qss, leftover
        # every light-only surface must be gone
        for leftover in ("#f3f1ea", "#fbfaf5", "#edece4", "#e4e2d8",
                         "#ccd8f0", "#8a6410"):
            assert leftover not in qss, leftover
        # the saffron accent tints are tokens now: green tints them green
        for leftover in ("rgba(230, 179, 77", "rgba(224, 168, 60"):
            assert leftover not in qss, leftover
        assert theme.GREEN_PALETTE["nav_badge_bg"] in qss
        assert theme.GREEN_PALETTE["warn_pill_bg"] in qss
        assert theme.GREEN_PALETTE["info_callout_bg"] in qss


def test_kind_badges_follow_the_active_theme(qapp):
    from darspack.ui.delegates import (
        KIND_BADGES, KIND_BADGES_LIGHT, kind_badges)
    assert kind_badges() is KIND_BADGES
    for light_name in ("light", "green_light", "pink_light", "yellow_light"):
        with _with_theme(qapp, light_name):
            assert kind_badges() is KIND_BADGES_LIGHT, light_name
        assert kind_badges() is KIND_BADGES
    # the light badge pills (light tint + dark same-hue text) read the
    # same on every light family; the dark set stays on dark families
    for dark_name in ("green", "pink", "yellow"):
        with _with_theme(qapp, dark_name):
            assert kind_badges() is KIND_BADGES, dark_name
        assert kind_badges() is KIND_BADGES
    # Exact darspack-mobile kindColors (src/ui/theme.ts): the desktop
    # badge paints this foreground over a 15% alpha fill + 40% border,
    # the same formula the phone uses.
    assert KIND_BADGES == {
        "جزوه": "#7cc7ff", "نمونه‌سوال": "#f2c14e", "کاربرگ": "#8fe3b0",
        "تکلیف": "#c9a7eb", "سایر": "#b8bec9"}
    assert KIND_BADGES_LIGHT == {
        "جزوه": "#1d6fb8", "نمونه‌سوال": "#a8740a", "کاربرگ": "#1e8a4c",
        "تکلیف": "#7c4dbd", "سایر": "#5b6472"}


def test_menu_painter_uses_the_live_palette(qapp):
    """The custom menu painter must follow the theme without rebuilds."""
    from PySide6.QtWidgets import QMenu
    menu = QMenu()
    menu.addAction("حذف")
    with _with_theme(qapp, "light"):
        theme._MenuStyler._paint_menu(menu)   # must not raise on light colours
    theme._MenuStyler._paint_menu(menu)



def test_apply_theme_keeps_palette_intact_when_qss_fails(qapp, monkeypatch):
    """apply_theme builds the stylesheet BEFORE clearing the live
    PALETTE: a failing builder must not leave painters with a
    half-emptied palette (KeyError on every repaint until restart)."""
    import pytest as _pytest

    import darspack.ui.theme as theme

    before = dict(theme.PALETTE)

    def broken_qss(*a, **kw):
        raise RuntimeError("builder exploded")

    monkeypatch.setattr(theme, "build_qss", broken_qss)
    try:
        with _pytest.raises(RuntimeError):
            theme.apply_theme(qapp, "light")
        # the failed call must NOT have emptied the live palette
        assert dict(theme.PALETTE) == before
    finally:
        # _active_theme was already flipped when the builder raised —
        # restore the dark palette for the tests that follow
        monkeypatch.undo()
        theme.apply_theme(qapp, "dark")


# --- theme edges: language branch, out-of-range fonts, scaled_px, disabled ---

def test_build_qss_english_branch():
    """build_qss() has a whole LTR branch (en paddings, header radius);
    building it under English must work and stay deterministic — the
    language is restored afterwards so later tests stay Persian."""
    from darspack import i18n
    i18n.set_language("en")
    try:
        qss = theme.build_qss()
        assert qss                          # non-empty, no crash
        assert theme.build_qss() == qss     # deterministic per language
    finally:
        i18n.set_language("fa")


def test_current_font_size_out_of_range_falls_back_to_base(qapp):
    """An app font outside 8-18 pt (a stray OS-level font override) must
    fall back to the 10 pt base, not scale the whole UI by nonsense."""
    old = qapp.font()
    try:
        f = qapp.font()
        f.setPointSize(20)
        qapp.setFont(f)
        assert theme.current_font_size() == 10.0
        f.setPointSize(3)
        qapp.setFont(f)
        assert theme.current_font_size() == 10.0
    finally:
        qapp.setFont(old)


def test_scaled_px_direct(qapp):
    # scaled_px returns a ready-to-embed QSS fragment, not a number, and
    # (unlike font_scale()) follows the LIVE app font when no size is given
    assert theme.scaled_px(0) == "0px"
    live = theme.current_font_size()
    assert theme.scaled_px(12) == f"{12 * theme.font_scale(live):g}px"
    assert theme.scaled_px(12, font_size=10.0) == "12px"
    assert theme.scaled_px(12, font_size=18.0) == "21.6px"


def test_icon_disabled_mode_returns_a_dimmed_pixmap(qapp):
    from PySide6.QtGui import QIcon
    from darspack.ui import icons
    icon = icons.icon("plus", "#e0a83c", 24)
    assert not icon.isNull()
    normal = icon.pixmap(24, 24, QIcon.Mode.Normal)
    disabled = icon.pixmap(24, 24, QIcon.Mode.Disabled)
    assert not disabled.isNull()
    assert disabled.toImage() != normal.toImage()

def test_combo_popup_paints_its_own_panel(qapp):
    """The dropdown window fills its whole area by itself.

    The popup is translucent so its corners can be round; a transparent
    container leaves everything the item view has not repainted yet
    showing the desktop, which is the black box that used to flash behind
    a filter dropdown while it opened.
    """
    import re

    qss = theme.build_qss()
    container = re.search(r"QComboBoxPrivateContainer\s*\{([^}]*)\}", qss)
    assert container is not None, "the popup container lost its QSS rule"
    body = container.group(1)
    assert "transparent" not in body
    assert theme.PALETTE["surface_2"] in body
    # the container draws the panel border; the list must not double it
    view = re.search(r"QComboBox QAbstractItemView\s*\{([^}]*)\}", qss)
    assert view is not None
    assert "border: none" in view.group(1)


def test_combo_popup_fades_in_from_a_painted_frame(qapp):
    """The reveal is a fade of an already-painted panel, never a row-by-row
    paint, and a popup that closes early is not left invisible."""
    from PySide6.QtCore import QEvent
    from PySide6.QtWidgets import QComboBox

    combo = QComboBox()
    container = combo.view().parentWidget()
    faders = [child for child in container.children()
              if isinstance(child, theme._ComboPopupFader)]
    assert len(faders) == 1
    theme.setup_combobox(combo)                  # re-run: no second fader
    assert len([child for child in container.children()
                if isinstance(child, theme._ComboPopupFader)]) == 1

    fader = faders[0]
    fader.eventFilter(container, QEvent(QEvent.Type.Show))
    assert container.windowOpacity() == 0.0      # the first frame is the fade
    fader.eventFilter(container, QEvent(QEvent.Type.Hide))
    assert container.windowOpacity() == 1.0      # next open is not stuck at 0


def test_every_dialog_paints_its_native_title_bar(qapp, monkeypatch):
    """Only the main window used to follow the theme, so dialogs kept the
    OS frame — a black title bar on a light-theme dialog. polish_dialog is
    the one place every dialog goes through, so the frame is themed there."""
    from PySide6.QtWidgets import QDialog

    from darspack.ui import dialogs

    themed = []
    monkeypatch.setattr(theme, "apply_window_frame",
                        lambda window: themed.append(window) or True)
    dialog = QDialog()
    dialogs.polish_dialog(dialog, 420)
    assert themed == [dialog]


def test_only_real_windows_have_a_native_frame(qapp):
    """Dialogs and the main window do; popups and menus do not.

    Qt's window types are masks that all carry the Window bit, so a naive
    `flags & Qt.WindowType.Popup` is true for a QDialog as well (Dialog is
    0x3, Popup is 0x9) — which silently exempted every dialog from the
    theme."""
    from PySide6.QtWidgets import QDialog, QMenu, QWidget

    dialog = QDialog()
    assert theme._has_native_frame(dialog) is True
    assert theme._has_native_frame(QMenu()) is False
    assert theme._has_native_frame(QWidget(dialog)) is False    # a child


def test_windows_that_appear_later_are_themed_too(qapp, monkeypatch):
    """Qt's own windows (QMessageBox, file dialogs) never go through
    polish_dialog, so the application filter has to catch them."""
    from PySide6.QtWidgets import QDialog

    themed = []
    monkeypatch.setattr(theme, "apply_window_frame",
                        lambda window: themed.append(window) or True)
    theme.apply_theme(qapp, "light")          # installs the frame styler
    try:
        assert isinstance(qapp._dp_frame_styler, theme._WindowFrameStyler)
        dialog = QDialog()
        dialog.show()
        qapp.processEvents()
        assert dialog in themed
        dialog.close()
    finally:
        theme.apply_theme(qapp, "dark")


def test_window_frame_styler_is_installed_once(qapp):
    theme.apply_theme(qapp, "light")
    try:
        styler = qapp._dp_frame_styler
        theme.apply_theme(qapp, "green")
        assert qapp._dp_frame_styler is styler
    finally:
        theme.apply_theme(qapp, "dark")


# --- direction-aware stylesheet ----------------------------------------------


def _qss_block(qss, selector):
    import re
    match = re.search(re.escape(selector) + r"\s*\{([^}]*)\}", qss)
    assert match is not None, selector
    return match.group(1)


def test_qss_direction_explicit_both_ways():
    """The same selectors flip sides with the layout direction: in LTR
    the nav item text aligns left and the rail's inner border is its
    right edge; RTL keeps the historical right/left pairing."""
    from PySide6.QtCore import Qt

    rtl = theme.build_qss(direction=Qt.LayoutDirection.RightToLeft)
    ltr = theme.build_qss(direction=Qt.LayoutDirection.LeftToRight)

    rail_rtl = _qss_block(rtl, "QWidget#NavRail")
    rail_ltr = _qss_block(ltr, "QWidget#NavRail")
    assert "border-left:" in rail_rtl and "border-right:" not in rail_rtl
    assert "border-right:" in rail_ltr and "border-left:" not in rail_ltr

    nav_rtl = _qss_block(rtl, "QToolButton#NavItem")
    nav_ltr = _qss_block(ltr, "QToolButton#NavItem")
    assert "text-align: right" in nav_rtl
    assert "text-align: left" in nav_ltr
    assert "text-align: right" not in nav_ltr

    bar_rtl = _qss_block(rtl, "QFrame#InfoBar")
    bar_ltr = _qss_block(ltr, "QFrame#InfoBar")
    assert "border-right:" in bar_rtl
    assert "border-left:" in bar_ltr


def test_qss_reads_application_layout_direction(qapp):
    """With no explicit direction, build_qss follows the application's
    layout direction, so apply_theme renders on the correct side."""
    from PySide6.QtCore import Qt

    original = qapp.layoutDirection()
    try:
        qapp.setLayoutDirection(Qt.LayoutDirection.LeftToRight)
        ltr_block = _qss_block(theme.build_qss(), "QToolButton#NavItem")
        assert "text-align: left" in ltr_block
        qapp.setLayoutDirection(Qt.LayoutDirection.RightToLeft)
        rtl_block = _qss_block(theme.build_qss(), "QToolButton#NavItem")
        assert "text-align: right" in rtl_block
    finally:
        qapp.setLayoutDirection(original)


# --- reduced motion: cached OS query, token-guarded fades --------------------


def test_reduced_motion_os_query_is_cached(monkeypatch):
    """Repeated checks must not re-ask the OS each time; an explicit
    refresh forces a fresh read."""
    from darspack.ui import motion

    monkeypatch.delenv("DARSPACK_NO_MOTION", raising=False)
    calls = []

    def query():
        calls.append(1)
        return True

    monkeypatch.setattr(motion, "_win32_reduced_motion", query)
    motion.refresh_reduced_motion()
    assert motion.reduced_motion() is True
    assert motion.reduced_motion() is True
    assert motion.reduced_motion() is True
    assert len(calls) == 1
    motion.refresh_reduced_motion()
    assert motion.reduced_motion() is True
    assert len(calls) == 2


def test_animate_stale_timer_cannot_complete_a_newer_fade(qapp, monkeypatch):
    """Starting a second fade on the same widget+property supersedes
    the first: its fallback timer must not run the old callback."""
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QWidget

    from darspack.ui import motion

    monkeypatch.setattr(motion, "animations_enabled", lambda: True)
    widget = QWidget()
    widget.show()
    calls = []
    motion.animate(widget, b"windowOpacity", 0.0, 0.5, 60,
                   on_finished=lambda: calls.append("first"))
    motion.animate(widget, b"windowOpacity", 0.0, 1.0, 60,
                   on_finished=lambda: calls.append("second"))
    QTest.qWait(300)
    assert calls == ["second"]
    widget.close()

