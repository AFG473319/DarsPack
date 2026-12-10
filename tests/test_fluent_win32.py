"""Windows 11 Fluent titlebar/backdrop helper: colour encoding and the
no-HWND early exits."""
from types import SimpleNamespace

from darspack.ui.fluent_win32 import (
    _colorref, apply_fluent_window_effects, set_titlebar_theme,
)


def test_zero_or_missing_hwnd_returns_false():
    # Offscreen windows have no real HWND — the helper's early-exit branch.
    assert apply_fluent_window_effects(SimpleNamespace(winId=lambda: 0)) is False
    assert apply_fluent_window_effects(None) is False
    assert set_titlebar_theme(SimpleNamespace(winId=lambda: 0)) is False
    assert set_titlebar_theme(None) is False


def test_caption_colour_is_encoded_as_colourref():
    """DWM takes 0x00BBGGRR, not #RRGGBB — swapping it paints the caption
    in the wrong hue (red and blue exchanged) instead of failing."""
    assert _colorref("#000000") == 0x000000
    assert _colorref("#ffffff") == 0xFFFFFF
    assert _colorref("#102030") == 0x302010      # R=10 G=20 B=30
    assert _colorref("14161b") == 0x1B1614       # the '#' is optional


def test_malformed_colour_is_rejected_not_guessed():
    for bad in ("#12345", "#1234567", "", "#gggggg"):
        try:
            _colorref(bad)
        except ValueError:
            continue
        raise AssertionError(f"{bad!r} should be rejected")


def test_handle_lookup_never_creates_a_native_window(monkeypatch):
    """Regression: winId() on an unshown dialog made the main window's
    central widget a native child HWND, and the last cursor (pointing
    hand after LAN sharing) then stuck over the whole window. The helper
    must only read an existing handle, never force one into existence."""
    import sys
    from darspack.ui import fluent_win32

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr("PySide6.QtGui.QGuiApplication.instance",
                        staticmethod(lambda: None))

    def boom():
        raise AssertionError("winId() creates a native handle")

    unshown = SimpleNamespace(isWindow=lambda: True, internalWinId=lambda: 0,
                              winId=boom)
    assert fluent_win32._window_handle(unshown) == 0
    child = SimpleNamespace(isWindow=lambda: False, internalWinId=lambda: 42,
                            winId=boom)
    assert fluent_win32._window_handle(child) == 0
    shown = SimpleNamespace(isWindow=lambda: True, internalWinId=lambda: 42,
                            winId=boom)
    assert fluent_win32._window_handle(shown) == 42
