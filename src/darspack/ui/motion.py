"""Small, cheap motion for the desktop UI (حرکت سبک).

Every animation here is one QPropertyAnimation on a widget that already
exists: a short fade for popups and dialogs, a height slide for the
share InfoBar, a width slide for the nav indicator and a knob slide for
the toggle switch. Nothing runs while the UI is idle and nothing changes
layout permanently, so a transition costs one timer for the few hundred
milliseconds it lasts.

Headless platforms (offscreen/minimal) and ``DARSPACK_NO_MOTION`` skip
every animation and jump straight to the settled state: tests and the
screenshot harness must capture the final design, never a half-faded
frame.
"""
from __future__ import annotations

import os

from PySide6.QtCore import (
    QAbstractAnimation, QEasingCurve, QEvent, QObject, QPropertyAnimation,
)
from PySide6.QtWidgets import QApplication, QDialog, QMenu, QWidget

# One duration scale for the whole app: fast for hover-like feedback,
# base for popups and cards, slow for larger surfaces.
DURATION_FAST = 110
DURATION = 160
DURATION_SLOW = 220

_MAX_HEIGHT = 16777215  # QWIDGETSIZE_MAX


def _win32_reduced_motion() -> bool:
    """True when Windows client-area animation is turned off.

    SystemParametersInfoW with SPI_GETCLIENTAREAANIMATION (0x1042)
    reports whether animation effects are enabled in the OS settings;
    a user who switched them off gets no fades/slides from this app
    either. Best-effort: any failure means "no preference known".
    """
    import sys
    if sys.platform != "win32":
        return False
    try:
        import ctypes
        enabled = ctypes.c_bool(False)
        ok = ctypes.windll.user32.SystemParametersInfoW(
            0x1042, 0, ctypes.byref(enabled), 0)
        return bool(ok and not enabled.value)
    except Exception:
        return False


# Cache for the OS query: SystemParametersInfoW on every check is
# wasted work when dozens of widgets ask per frame. The cache is keyed
# by the query function's identity, so replacing it (tests, a future
# platform source) recomputes instead of serving a stale verdict, and
# refresh_reduced_motion() forces a fresh read on demand.
_reduced_motion_cache: tuple | None = None


def refresh_reduced_motion() -> None:
    """Drop the cached OS preference; the next check re-reads it."""
    global _reduced_motion_cache
    _reduced_motion_cache = None


def reduced_motion() -> bool:
    """The user's motion preference: env override or the OS setting."""
    global _reduced_motion_cache
    if os.environ.get("DARSPACK_NO_MOTION"):
        return True
    query = _win32_reduced_motion
    if _reduced_motion_cache is None or _reduced_motion_cache[0] is not query:
        _reduced_motion_cache = (query, bool(query()))
    return _reduced_motion_cache[1]


def animations_enabled() -> bool:
    """Whether motion should run in this process.

    Offscreen/minimal Qt platforms have no frames to show (tests, the
    screenshot harness), and DARSPACK_NO_MOTION / the OS animation
    setting are the user's own no-motion preference.
    """
    if reduced_motion():
        return False
    app = QApplication.instance()
    if app is None:
        return False
    return app.platformName() not in ("offscreen", "minimal")


# Live animation tokens, keyed by (widget id, property). Starting a new
# animation on a widget+property supersedes the previous one: its token
# no longer matches, so a stale fallback timer (or a finish emitted by
# stopping it) can never complete the newer fade with the old callback.
_animation_tokens: dict = {}
_active_anims: dict = {}


def animate(widget: QWidget, prop: bytes, start, end,
            duration: int = DURATION,
            easing: QEasingCurve.Type = QEasingCurve.Type.OutCubic,
            on_finished=None) -> QPropertyAnimation | None:
    """Animate one Qt property; no-op (final value applied) when motion is off.

    The finish callback is token-guarded: only the most recent
    animation on this widget+property may run it, exactly once.
    """
    if not animations_enabled():
        widget.setProperty(prop.decode(), end)
        if on_finished is not None:
            on_finished()
        return None
    key = (id(widget), prop)
    token = _animation_tokens.get(key, 0) + 1
    _animation_tokens[key] = token
    previous = _active_anims.pop(key, None)
    if previous is not None:
        try:
            previous.stop()
        except RuntimeError:
            pass                # already deleted; nothing to stop
    anim = QPropertyAnimation(widget, prop, widget)
    anim.setDuration(duration)
    anim.setStartValue(start)
    anim.setEndValue(end)
    anim.setEasingCurve(easing)
    _active_anims[key] = anim
    if on_finished is not None:
        fired = []

        def _once() -> None:
            if fired:
                return
            if _animation_tokens.get(key) != token:
                return          # superseded by a newer animation
            fired.append(True)
            _active_anims.pop(key, None)
            _animation_tokens.pop(key, None)
            on_finished()

        anim.finished.connect(_once)
        # Safety net: an animation that is stopped/deleted without a
        # finished signal (widget torn down mid-fade) must not strand
        # its widget half-faded — the callback still runs, once.
        from PySide6.QtCore import QTimer
        QTimer.singleShot(duration + 100, _once)
    anim.start(QAbstractAnimation.DeletionPolicy.DeleteWhenStopped)
    return anim


def _restore_window_opacity(widget: QWidget) -> None:
    try:
        widget.setWindowOpacity(1.0)
    except RuntimeError:
        pass        # widget already destroyed; nothing to restore


def fade_in(widget: QWidget, duration: int = DURATION) -> None:
    """Fade a top-level popup/window in from transparent.

    The settled state (opacity 1.0) is restored by the animation's
    finish callback — and by animate()'s fallback timer if the
    animation never reports finished — so a window can never be
    stranded invisible.
    """
    if not animations_enabled():
        widget.setWindowOpacity(1.0)
        return
    widget.setWindowOpacity(0.0)
    anim = animate(widget, b"windowOpacity", 0.0, 1.0, duration,
                   on_finished=lambda: _restore_window_opacity(widget))
    if anim is None:
        _restore_window_opacity(widget)


def reveal_height(widget: QWidget, duration: int = DURATION) -> None:
    """Show a widget by sliding its height open."""
    target = widget.sizeHint().height()
    if not animations_enabled():
        widget.setMaximumHeight(_MAX_HEIGHT)
        widget.show()
        return
    widget.setMaximumHeight(0)
    widget.show()
    animate(
        widget, b"maximumHeight", 0, max(1, target), duration,
        on_finished=lambda: widget.setMaximumHeight(_MAX_HEIGHT))


def conceal_height(widget: QWidget, duration: int = DURATION) -> None:
    """Hide a widget by sliding its height closed."""
    if not animations_enabled() or not widget.isVisible():
        widget.hide()
        widget.setMaximumHeight(_MAX_HEIGHT)
        return

    def _finish() -> None:
        widget.hide()
        widget.setMaximumHeight(_MAX_HEIGHT)

    animate(widget, b"maximumHeight", widget.height(), 0, duration,
            on_finished=_finish)


def fade_widget(widget: QWidget, visible: bool,
                duration: int = DURATION_FAST) -> None:
    """Fade a child widget in or out, then toggle its visibility.

    A QGraphicsOpacityEffect exists only for the length of the fade and
    is removed afterwards, so settled widgets paint with no effect layer.
    """
    if not animations_enabled():
        widget.setVisible(visible)
        return
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QGraphicsOpacityEffect

    effect = widget.graphicsEffect()
    if not isinstance(effect, QGraphicsOpacityEffect):
        effect = QGraphicsOpacityEffect(widget)
        widget.setGraphicsEffect(effect)
    if visible:
        widget.setVisible(True)
    start, end = effect.opacity(), (1.0 if visible else 0.0)

    def _finish() -> None:
        try:
            if visible:
                effect.setOpacity(1.0)
            if not visible:
                widget.setVisible(False)
        except RuntimeError:
            return          # widget already destroyed
        # The effect is the animation's parent: drop it on the next turn
        # of the event loop, never inside its own finished signal.
        QTimer.singleShot(0, lambda: widget.setGraphicsEffect(None))

    animate(effect, b"opacity", start, end, duration, on_finished=_finish)


class _ShowFader(QObject):
    """Fade menus and dialogs in when they are shown.

    One application-level filter covers every popup the app opens,
    including the ones Qt builds itself (QMessageBox, native menus), so
    no dialog can appear with a hard cut while the rest of the UI is
    animated.
    """

    def eventFilter(self, obj, event) -> bool:
        if event.type() == QEvent.Type.Show and animations_enabled():
            if isinstance(obj, QMenu):
                fade_in(obj, DURATION_FAST)
            elif isinstance(obj, QDialog) and obj.isWindow():
                fade_in(obj, DURATION)
        return False


def install(app: QApplication) -> None:
    """Install the show-fade filter once per application."""
    if getattr(app, "_dp_motion_fader", None) is not None:
        return
    fader = _ShowFader(app)
    app.installEventFilter(fader)
    app._dp_motion_fader = fader      # keep it alive for the whole run
