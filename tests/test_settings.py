"""Tests for settings loading/saving robustness (H5, H6).

load_settings must never crash startup and never silently open an empty
library: corrupt JSON, a non-dict document, mistyped values and a library
path that is a file all fall back to safe defaults and report `damaged`.
SettingsDialog._save must reject a library path that is a file and must
offer to create a missing folder.
"""
import json
import sys

import pytest
from PySide6.QtWidgets import QApplication, QMessageBox

import darspack.ui.app as app_module
import darspack.ui.main_window as mw_module
from darspack.ui.app import apply_font_size, load_settings
from darspack.ui.dialogs import SettingsDialog


@pytest.fixture(autouse=True)
def _destroy_leaked_top_level_widgets(qapp):
    """Destroy every top-level widget a test leaves behind.

    SettingsDialogs built in these tests were never closed, so each one
    stayed alive (with all its children) until session end — and every
    later apply_theme/apply_font_size repolished the whole pile (CI #96:
    test_settings.py alone took 119 s). The MainWindows below get the
    same treatment in their own finally blocks; this catches the dialogs
    (including ones returned by the _dialog helper).
    """
    before = set(qapp.topLevelWidgets())
    yield
    for widget in qapp.topLevelWidgets():
        if widget not in before:
            widget.close()
            widget.deleteLater()
    qapp.processEvents()


@pytest.fixture()
def app_default(tmp_path, monkeypatch):
    """Point the app's default library at a temp folder."""
    monkeypatch.setattr(app_module, "DEFAULT_LIBRARY", tmp_path / "lib")
    return tmp_path / "lib"


def _write_settings(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


# --- H5: load_settings ------------------------------------------------------

def test_load_settings_corrupt_json_falls_back_and_reports_damaged(app_default):
    _write_settings(app_default / "settings.json", "{broken json")
    settings, path, damaged = load_settings()
    assert damaged is True
    assert settings["font_size"] == 10
    assert settings["language"] == "fa"
    assert settings["library"] == str(app_default)
    # the file is rewritten as valid JSON with the defaults
    assert json.loads(path.read_text(encoding="utf-8"))["font_size"] == 10


def test_load_settings_non_dict_json_does_not_crash(app_default):
    _write_settings(app_default / "settings.json", "[1, 2, 3]")
    settings, _, damaged = load_settings()
    assert damaged is True
    assert settings["font_size"] == 10
    assert settings["library"] == str(app_default)


def test_load_settings_bad_font_size_is_repaired(app_default):
    _write_settings(app_default / "settings.json",
                    json.dumps({"font_size": "abc"}))
    settings, _, damaged = load_settings()
    assert damaged is True
    assert settings["font_size"] == 10

    _write_settings(app_default / "settings.json",
                    json.dumps({"font_size": 99}))
    settings, _, damaged = load_settings()
    assert damaged is True
    assert settings["font_size"] == 18  # clamped to the allowed range

    _write_settings(app_default / "settings.json",
                    json.dumps({"font_size": 2}))
    settings, _, damaged = load_settings()
    assert settings["font_size"] == 8


def test_load_settings_bad_library_type(app_default):
    _write_settings(app_default / "settings.json",
                    json.dumps({"library": 123}))
    settings, _, damaged = load_settings()
    assert damaged is True
    assert settings["library"] == str(app_default)


def test_load_settings_library_is_file_falls_back(app_default, tmp_path):
    not_a_dir = tmp_path / "notadir"
    not_a_dir.write_bytes(b"i am a file")
    _write_settings(app_default / "settings.json",
                    json.dumps({"library": str(not_a_dir)}))
    settings, _, damaged = load_settings()
    assert damaged is True
    assert settings["library"] == str(app_default)


def test_load_settings_recovers_library_from_truncated_json(
        app_default, tmp_path):
    custom = tmp_path / "custom-lib"
    custom.mkdir()
    # truncated mid-write, but the "library" line survived
    _write_settings(app_default / "settings.json",
                    '{"library": "' + str(custom) + '", "font_size": 10')
    settings, _, damaged = load_settings()
    assert damaged is True  # the file is still corrupt
    assert settings["library"] == str(custom)  # ...but the library is found


def test_decode_json_string_loose_keeps_raw_windows_path():
    # A raw Windows path is not valid JSON (\\U, \\T are not escapes),
    # but the recovery must keep it literally instead of giving up —
    # and its \\r / \\t sequences are folder names, not JSON escapes.
    from darspack.ui.app import _decode_json_string_loose
    raw = r"C:\Users\runneradmin\AppData\Local\Temp\custom-lib"
    assert _decode_json_string_loose(raw) == raw
    # when every escape happens to be valid JSON, strict decoding wins
    # a properly escaped path still decodes the same way
    assert _decode_json_string_loose(r"C:\\Users\\runneradmin") == (
        r"C:\Users\runneradmin")
    assert _decode_json_string_loose(r"a\nb") == "a\nb"
    assert _decode_json_string_loose(r"\u0041") == "A"


def test_recover_library_path_keeps_raw_windows_backslashes(monkeypatch):
    # The Windows CI failure: a truncated settings.json holding a raw
    # "C:\\Users\\..." path recovered to the default library instead.
    from pathlib import Path as _Path

    from darspack.ui.app import _recover_library_path
    monkeypatch.setattr(
        _Path, "is_dir",
        lambda self: str(self) == r"C:\Users\runneradmin\custom-lib")
    recovered = _recover_library_path(
        r'{"library": "C:\Users\runneradmin\custom-lib", "font_size": 10')
    assert recovered == _Path(r"C:\Users\runneradmin\custom-lib")


@pytest.mark.skipif(sys.platform == "win32",
                    reason="backslash is a path separator on Windows")
def test_load_settings_recovers_library_with_backslash_in_name(
        app_default, tmp_path):
    # Same failure mode, end to end on POSIX: the raw backslash in the
    # truncated file must not lose the library.
    weird = tmp_path / "we\\ird-lib"
    weird.mkdir()
    _write_settings(app_default / "settings.json",
                    '{"library": "' + str(weird) + '", "font_size": 10')
    settings, _, damaged = load_settings()
    assert damaged is True
    assert settings["library"] == str(weird)


@pytest.mark.skipif(sys.platform == "win32",
                    reason="backslash is a path separator on Windows")
def test_load_settings_recovers_library_with_escape_like_backslash(
        app_default, tmp_path):
    # Backslash + "n" is a valid JSON escape, so strict decoding turns
    # this folder name into a newline — only the raw text is a real
    # folder, and the recovery must try that too.
    tricky = tmp_path / r"a\nb-lib"
    tricky.mkdir()
    _write_settings(app_default / "settings.json",
                    '{"library": "' + str(tricky) + '", "font_size": 10')
    settings, _, damaged = load_settings()
    assert damaged is True
    assert settings["library"] == str(tricky)


def test_load_settings_missing_file_is_fresh(app_default):
    settings, _, damaged = load_settings()
    assert damaged is False
    assert settings["font_size"] == 10
    assert settings["library"] == str(app_default)


def test_apply_font_size_bad_value_does_not_crash(qapp):
    apply_font_size({"font_size": "abc"})
    assert qapp.font().pointSize() == 10
    apply_font_size({"font_size": 99})
    assert qapp.font().pointSize() == 18


def test_apply_font_size_rebuilds_the_stylesheet(qapp, monkeypatch):
    """The setting must reach the styled widgets too: apply_font_size
    sets the app font AND re-applies the QSS with scaled sizes (an
    explicit QSS font-size overrides the app font). A sentinel sheet
    keeps the session's widget tree out of a full repolish."""
    original_font = qapp.font()
    sizes = []

    def fake_build_qss(palette=None, font_size=None):
        sizes.append(font_size)
        return f"SENTINEL-{font_size}"

    monkeypatch.setattr(app_module.theme, "build_qss", fake_build_qss)
    try:
        apply_font_size({"font_size": 18}, qapp)
        assert qapp.font().pointSize() == 18
        assert qapp.styleSheet() == "SENTINEL-18"
        apply_font_size({"font_size": 8}, qapp)
        assert qapp.styleSheet() == "SENTINEL-8"
    finally:
        monkeypatch.undo()
        qapp.setFont(original_font)
        qapp.setStyleSheet("")


# --- H5: SettingsDialog tolerates damaged values ----------------------------

def test_settings_dialog_bad_font_size_does_not_crash(tmp_path, qapp):
    dlg = SettingsDialog(None, {"language": "fa", "font_size": "abc",
                                "library": ""}, tmp_path / "settings.json")
    assert dlg.font_size.value() == 10
    dlg = SettingsDialog(None, {"language": "fa", "font_size": 99,
                                "library": ""}, tmp_path / "settings.json")
    assert dlg.font_size.value() == 18


# --- H6: SettingsDialog._save validates the library path --------------------

def _dialog(tmp_path, library):
    settings = {"language": "fa", "font_size": 10, "library": library}
    return settings, SettingsDialog(None, settings,
                                    tmp_path / "settings.json")


def test_settings_save_rejects_library_path_that_is_a_file(
        tmp_path, qapp, monkeypatch):
    not_a_dir = tmp_path / "notadir"
    not_a_dir.write_bytes(b"i am a file")
    settings, dlg = _dialog(tmp_path, str(tmp_path / "lib"))
    dlg.library.setText(str(not_a_dir))
    warned = []
    monkeypatch.setattr(
        "darspack.ui.dialogs.QMessageBox.warning",
        lambda *a, **k: warned.append(a))
    dlg._save()
    assert warned  # the user is told, not silently saved
    assert settings["library"] == str(tmp_path / "lib")  # unchanged
    assert not (tmp_path / "settings.json").exists()  # nothing written


def test_settings_save_empty_library_path_is_rejected(
        tmp_path, qapp, monkeypatch):
    settings, dlg = _dialog(tmp_path, str(tmp_path / "lib"))
    dlg.library.setText("   ")
    warned = []
    monkeypatch.setattr(
        "darspack.ui.dialogs.QMessageBox.warning",
        lambda *a, **k: warned.append(a))
    dlg._save()
    assert warned
    assert settings["library"] == str(tmp_path / "lib")


def test_settings_save_missing_folder_asks_before_creating(
        tmp_path, qapp, monkeypatch):
    settings, dlg = _dialog(tmp_path, str(tmp_path / "lib"))
    missing = tmp_path / "new-lib"
    dlg.library.setText(str(missing))
    monkeypatch.setattr(
        "darspack.ui.dialogs.QMessageBox.question",
        lambda *a, **k: QMessageBox.No)
    dlg._save()
    assert not missing.exists()  # declined: not created, not saved
    assert settings["library"] == str(tmp_path / "lib")

    monkeypatch.setattr(
        "darspack.ui.dialogs.QMessageBox.question",
        lambda *a, **k: QMessageBox.Yes)
    dlg._save()
    assert missing.is_dir()  # accepted: created and saved
    assert settings["library"] == str(missing)
    saved = json.loads((tmp_path / "settings.json").read_text(
        encoding="utf-8"))
    assert saved["library"] == str(missing)


# --- H6: changing the library offers a restart ------------------------------

def test_offer_restart_no_does_nothing(tmp_path, qapp, monkeypatch):
    win = mw_module.MainWindow(
        tmp_path / "lib",
        {"language": "fa", "font_size": 10, "library": str(tmp_path / "lib")},
        tmp_path / "settings.json")
    try:
        asked = []
        monkeypatch.setattr(
            mw_module.QMessageBox, "question",
            lambda *a, **k: asked.append(True) or QMessageBox.No)
        win._offer_restart_for_library_change()
        assert asked
    finally:
        win.lib.close()
        win.close()
        win.deleteLater()
        QApplication.processEvents()


def test_offer_restart_yes_relaunches_and_quits(tmp_path, qapp, monkeypatch):
    win = mw_module.MainWindow(
        tmp_path / "lib",
        {"language": "fa", "font_size": 10, "library": str(tmp_path / "lib")},
        tmp_path / "settings.json")
    try:
        launched = []
        monkeypatch.setattr(
            mw_module.QMessageBox, "question",
            lambda *a, **k: QMessageBox.Yes)
        monkeypatch.setattr(
            "PySide6.QtCore.QProcess.startDetached",
            lambda *a, **k: launched.append(a) or True)
        quit_called = []
        monkeypatch.setattr(
            "PySide6.QtWidgets.QApplication.quit",
            lambda: quit_called.append(True))
        win._offer_restart_for_library_change()
        assert launched  # the app is relaunched
        assert quit_called  # ...and the old process quits
    finally:
        win.lib.close()
        win.close()
        win.deleteLater()
        QApplication.processEvents()


def test_open_settings_offers_restart_when_library_changes(
        tmp_path, qapp, monkeypatch):
    settings = {"language": "fa", "font_size": 10,
                "library": str(tmp_path / "lib")}
    win = mw_module.MainWindow(tmp_path / "lib", settings,
                               tmp_path / "settings.json")
    try:
        asked = []
        monkeypatch.setattr(
            mw_module.QMessageBox, "question",
            lambda *a, **k: asked.append(True) or QMessageBox.No)

        class FakeDialog:
            def __init__(self, *a, **k):
                pass

            def exec(self):
                settings["library"] = str(tmp_path / "other-lib")
                return True

        monkeypatch.setattr(mw_module.dialogs, "SettingsDialog", FakeDialog)
        win.open_settings()
        assert asked  # the restart question was asked
    finally:
        win.lib.close()
        win.close()
        win.deleteLater()
        QApplication.processEvents()


# --- sanitize_settings: the mistyped-value repair contract -----------------

def test_sanitize_settings_repairs_and_reports_damage():
    from darspack.ui.app import sanitize_settings
    # a clean dict passes through untouched (font_size is written back with
    # the same value — the write-back itself is not damage)
    clean = {"language": "en", "font_size": 14, "library": "C:/X"}
    assert sanitize_settings(dict(clean)) == (clean, False)
    # mistyped language: repaired to the default + damage flagged
    assert sanitize_settings({"language": "de"}) == (
        {"language": "fa", "font_size": 10}, True)
    # mistyped font_size values: repaired to range or default
    assert sanitize_settings({"font_size": True})[0]["font_size"] == 10
    assert sanitize_settings({"font_size": "big"})[0]["font_size"] == 10
    assert sanitize_settings({"font_size": 0})[0]["font_size"] == 8
    assert sanitize_settings({"font_size": 99})[0]["font_size"] == 18
    # a blank/whitespace library is dropped (font_size written back too)
    assert sanitize_settings({"library": "   "}) == ({"font_size": 10}, True)
    # not a dict at all
    assert sanitize_settings("nope") == ({}, True)


# --- relocating the library twice (bootstrap desync) -------------------------

def test_second_relocation_survives_restart(qapp, app_default, tmp_path):
    """The bootstrap settings.json in the default library must follow every
    relocation, not only the first one, or load_settings reopens Lib1."""
    lib1, lib2 = tmp_path / "Lib1", tmp_path / "Lib2"
    lib1.mkdir()
    lib2.mkdir()
    _write_settings(app_default / "settings.json",
                    json.dumps({"library": str(lib1)}))
    settings, path, _ = load_settings()
    assert path == lib1 / "settings.json"
    dlg = SettingsDialog(None, settings, path)
    dlg.library.setText(str(lib2))
    dlg._save()
    settings, path, _ = load_settings()
    assert path == lib2 / "settings.json"
    assert settings["library"] == str(lib2)


def test_offer_restart_uses_module_flag_when_not_frozen(tmp_path, qapp, monkeypatch):
    win = mw_module.MainWindow(
        tmp_path / "lib",
        {"language": "fa", "font_size": 10, "library": str(tmp_path / "lib")},
        tmp_path / "settings.json")
    try:
        launched = []
        monkeypatch.setattr(mw_module.QMessageBox, "question",
                            lambda *a, **k: QMessageBox.Yes)
        monkeypatch.setattr("PySide6.QtCore.QProcess.startDetached",
                            lambda exe, args: launched.append((exe, args)) or True)
        monkeypatch.setattr("PySide6.QtWidgets.QApplication.quit", lambda: None)
        win._offer_restart_for_library_change()
        assert launched and launched[0][1][:2] == ["-m", "darspack"]
    finally:
        win.lib.close()
        win.close()
        win.deleteLater()
        QApplication.processEvents()


# --- theme setting (پوسته) ----------------------------------------------------

def test_load_settings_defaults_theme_to_classic_dark(app_default):
    settings, _, damaged = load_settings()
    assert damaged is False
    assert settings["theme_family"] == "classic"
    assert settings["theme_mode"] == "dark"
    assert settings["follow_system"] is False
    assert "theme" not in settings


def test_load_settings_repairs_bad_theme(app_default):
    _write_settings(app_default / "settings.json", json.dumps({"theme": "blue"}))
    settings, _, damaged = load_settings()
    assert damaged is True
    assert settings["theme_family"] == "classic"
    assert settings["theme_mode"] == "dark"
    assert "theme" not in settings


def test_load_settings_migrates_old_theme_values(app_default):
    """An existing settings file opens with the look it had."""
    for legacy, family, mode in (("dark", "classic", "dark"),
                                 ("light", "classic", "light"),
                                 ("green", "green", "dark")):
        _write_settings(app_default / "settings.json",
                        json.dumps({"theme": legacy}))
        settings, _, damaged = load_settings()
        assert damaged is False, legacy
        assert (settings["theme_family"], settings["theme_mode"]) == (
            family, mode), legacy
        assert "theme" not in settings


def test_sanitize_settings_repairs_bad_theme():
    from darspack.ui.app import sanitize_settings
    assert sanitize_settings({"theme": "blue"}) == (
        {"theme_family": "classic", "theme_mode": "dark",
         "font_size": 10}, True)
    clean = {"language": "en", "font_size": 12, "theme_family": "classic",
             "theme_mode": "light", "follow_system": False}
    assert sanitize_settings(dict(clean)) == (clean, False)
    green = {"language": "en", "font_size": 12, "theme_family": "green",
             "theme_mode": "dark", "follow_system": True}
    assert sanitize_settings(dict(green)) == (green, False)
    assert sanitize_settings({"theme_family": "blue"}) == (
        {"theme_family": "classic", "font_size": 10}, True)
    assert sanitize_settings({"theme_mode": "dim", "follow_system": "yes"}) == (
        {"theme_mode": "dark", "follow_system": False, "font_size": 10}, True)


def test_settings_family_combo_follows_the_registry(tmp_path, qapp):
    """The family combo is built from theme.THEME_FAMILIES in registry
    order; a saved green family is preselected and an unknown value falls
    back to Classic."""
    from darspack.ui import theme
    dlg = SettingsDialog(None, {"language": "fa", "font_size": 10,
                                "theme": "green", "library": ""},
                         tmp_path / "settings.json")
    assert dlg.theme_family.count() == len(theme.THEME_FAMILIES)
    assert [dlg.theme_family.itemData(i)
            for i in range(dlg.theme_family.count())] \
        == list(theme.THEME_FAMILIES)
    assert dlg.theme_family.currentData() == "green"
    assert dlg.dark_mode.isChecked() is True
    for i in range(dlg.theme_family.count()):
        label = dlg.theme_family.itemText(i)
        assert label and not label.startswith("settings_family_")
    dlg2 = SettingsDialog(None, {"language": "fa", "font_size": 10,
                                 "theme_family": "bogus", "library": ""},
                          tmp_path / "settings2.json")
    assert dlg2.theme_family.currentData() == "classic"


def test_settings_dialog_theme_defaults_to_classic_dark(tmp_path, qapp):
    dlg = SettingsDialog(None, {"language": "fa", "font_size": 10,
                                "library": ""}, tmp_path / "settings.json")
    assert dlg.theme_family.currentData() == "classic"
    assert dlg.dark_mode.isChecked() is True
    assert dlg.follow_system.isChecked() is False
    assert dlg.dark_mode.isEnabled() is True


def test_settings_dialog_remembers_light_theme(tmp_path, qapp):
    dlg = SettingsDialog(None, {"language": "fa", "font_size": 10,
                                "theme": "light", "library": ""},
                         tmp_path / "settings.json")
    assert dlg.theme_family.currentData() == "classic"
    assert dlg.dark_mode.isChecked() is False


def test_follow_system_disables_the_switch(tmp_path, qapp):
    from darspack.ui import theme as theme_module
    dlg = SettingsDialog(None, {"language": "fa", "font_size": 10,
                                "library": ""}, tmp_path / "settings.json")
    dlg.follow_system.setChecked(True)
    assert dlg.dark_mode.isEnabled() is False
    assert dlg.dark_mode.isChecked() == theme_module.system_is_dark()
    dlg.follow_system.setChecked(False)
    assert dlg.dark_mode.isEnabled() is True


def test_settings_dialog_saves_family_and_mode(tmp_path, qapp):
    lib = tmp_path / "lib"
    lib.mkdir()
    settings = {"language": "fa", "font_size": 10, "library": str(lib),
                "theme": "green"}
    dlg = SettingsDialog(None, settings, tmp_path / "settings.json")
    dlg.theme_family.setCurrentIndex(dlg.theme_family.findData("yellow"))
    dlg.dark_mode.setChecked(False)
    dlg._save()
    assert settings["theme_family"] == "yellow"
    assert settings["theme_mode"] == "light"
    assert settings["follow_system"] is False
    assert "theme" not in settings
    saved = json.loads((tmp_path / "settings.json").read_text(encoding="utf-8"))
    assert saved["theme_family"] == "yellow"
    assert saved["theme_mode"] == "light"
    assert "theme" not in saved


def test_settings_dialog_reset_restores_dark(tmp_path, qapp):
    dlg = SettingsDialog(None, {"language": "en", "font_size": 12,
                                "theme": "light", "library": ""},
                         tmp_path / "settings.json")
    dlg._reset_defaults()
    assert dlg.theme_family.currentData() == "classic"
    assert dlg.dark_mode.isChecked() is True
    assert dlg.follow_system.isChecked() is False


# --- opt-in content detection (off by default) ------------------------------

def test_load_settings_detection_is_off_by_default(app_default):
    settings, _, _ = load_settings()
    assert settings["detect_from_content"] is False


def test_load_settings_bad_detection_value_turns_off(app_default):
    _write_settings(app_default / "settings.json",
                    json.dumps({"detect_from_content": "yes"}))
    settings, _, damaged = load_settings()
    assert damaged is True
    assert settings["detect_from_content"] is False


def test_settings_dialog_saves_and_resets_detection(tmp_path, qapp):
    lib = tmp_path / "lib"
    lib.mkdir()
    settings = {"language": "fa", "font_size": 10, "library": str(lib)}
    dlg = SettingsDialog(None, settings, tmp_path / "settings.json")
    assert dlg.detect.isChecked() is False        # off until opted in
    dlg.detect.setChecked(True)
    dlg._save()
    assert settings["detect_from_content"] is True
    saved = json.loads((tmp_path / "settings.json").read_text(encoding="utf-8"))
    assert saved["detect_from_content"] is True

    dlg2 = SettingsDialog(None, settings, tmp_path / "settings.json")
    assert dlg2.detect.isChecked() is True        # remembered
    dlg2._reset_defaults()
    assert dlg2.detect.isChecked() is False


# --- crash-audit regressions (2026-11-28) -----------------------------------

def test_sanitize_settings_repairs_infinite_font_size():
    # json parses 1e400 (and bare Infinity) as float("inf"); int(inf)
    # raises OverflowError, which the old except tuple never saw.
    settings, damaged = app_module.sanitize_settings({"font_size": float("inf")})
    assert settings["font_size"] == 10
    assert damaged is True


def test_load_settings_repairs_infinite_font_size(app_default):
    path = app_default / "settings.json"
    _write_settings(path, json.dumps({"font_size": 1e400}))
    settings, settings_path, damaged = load_settings()
    assert settings["font_size"] == 10
    assert damaged is True


def test_load_settings_survives_nul_in_library_path(app_default):
    # A hand-edited "library" with an embedded NUL: Path.exists() returns
    # False, but mkdir raises ValueError (not OSError) — the old except
    # tuple let it escape load_settings, before any crash hook existed.
    path = app_default / "settings.json"
    _write_settings(path, json.dumps({"library": "C:\bad\x00dir"}))
    settings, settings_path, damaged = load_settings()
    assert "\x00" not in settings["library"]
    assert damaged is True
    assert settings_path.parent == app_default


def test_apply_font_size_survives_infinite_font_size(qapp):
    app_module.apply_font_size({"font_size": float("inf")}, qapp)
    assert qapp.font().pointSize() == 10


def test_excepthook_is_reentrancy_guarded(qapp, monkeypatch):
    # The crash dialog runs a modal loop that still dispatches timers and
    # paints; a faulting timer used to re-enter the hook inside its own
    # dialog and stack one modal per firing.
    old_hook = sys.excepthook
    try:
        app_module._install_excepthook()
        dialogs_shown = []

        def fake_critical(*a, **kw):
            dialogs_shown.append(1)
            # simulate a repeating exception source firing inside the
            # modal loop: a second (re-entrant) excepthook call
            sys.excepthook(ValueError, ValueError("repeat"), None)

        monkeypatch.setattr(app_module.QMessageBox, "critical",
                            staticmethod(fake_critical))
        sys.excepthook(RuntimeError, RuntimeError("boom"), None)
        assert len(dialogs_shown) == 1
    finally:
        sys.excepthook = old_hook


def test_excepthook_without_app_never_creates_a_widget(qapp, monkeypatch):
    # A widget without a QApplication aborts the process natively
    # (qFatal): with no app instance the hook must only chain to the
    # default excepthook.
    old_hook = sys.excepthook
    try:
        app_module._install_excepthook()
        monkeypatch.setattr(app_module.QApplication, "instance",
                            staticmethod(lambda: None))
        sys.excepthook(RuntimeError, RuntimeError("boom"), None)
    finally:
        sys.excepthook = old_hook


def test_app_user_model_id_is_noop_off_windows(monkeypatch):
    # The AppUserModelID call is win32-only; elsewhere run() must sail
    # straight past it (no ctypes.windll access, no exception).
    monkeypatch.setattr(sys, "platform", "linux")
    app_module._set_app_user_model_id()


@pytest.mark.skipif(sys.platform != "win32",
                    reason="AppUserModelID is a Windows-only shell call")
def test_app_user_model_id_calls_shell32_once(monkeypatch):
    import ctypes

    calls = []
    monkeypatch.setattr(
        ctypes.windll.shell32,
        "SetCurrentProcessExplicitAppUserModelID",
        lambda value: calls.append(value),
        raising=False)
    app_module._set_app_user_model_id()
    assert calls == [app_module.APP_USER_MODEL_ID]


def test_window_class_icon_is_noop_off_windows(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    app_module._set_window_class_icon(12345)  # must not raise or call Win32


@pytest.mark.skipif(sys.platform != "win32",
                    reason="window-class icons are a Windows-only shell call")
def test_window_class_icon_sets_big_and_small_from_ico(monkeypatch):
    import ctypes

    calls = []
    user32 = ctypes.windll.user32
    monkeypatch.setattr(user32, "LoadImageW", lambda *a: 777, raising=False)
    monkeypatch.setattr(user32, "GetSystemMetrics", lambda i: 32,
                        raising=False)
    monkeypatch.setattr(
        user32, "SetClassLongPtrW",
        lambda hwnd, idx, hicon: calls.append((hwnd, idx, hicon)),
        raising=False)
    app_module._set_window_class_icon(4242)
    # GCLP_HICON then GCLP_HICONSM, both with the loaded handle.
    assert calls == [(4242, -14, 777), (4242, -34, 777)]
