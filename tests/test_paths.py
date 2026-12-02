"""Tests for darspack.paths — platform-aware defaults (Linux port)."""
import sys
from pathlib import Path

from darspack.mcp.launch import SERVER_EXE_NAME
from darspack.paths import (
    app_exe_name,
    default_library_path,
    opencode_command,
    server_exe_name,
    user_documents_dir,
)


def _set_home(monkeypatch, home):
    """Point Path.home() at *home*.

    Setting the HOME env var is not enough: on Windows, Path.home()
    ignores HOME and reads USERPROFILE instead, so the tests would see
    the real home directory. Mocking Path.home works on every platform.
    """
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: Path(home)))


def test_exe_names_follow_platform(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    assert server_exe_name() == "DarsPackMcp.exe"
    assert app_exe_name() == "DarsPack.exe"
    assert opencode_command() == "opencode.cmd"
    monkeypatch.setattr(sys, "platform", "linux")
    assert server_exe_name() == "DarsPackMcp"
    assert app_exe_name() == "DarsPack"
    assert opencode_command() == "opencode"


def test_default_library_uses_xdg_data_home_without_documents(
    tmp_path, monkeypatch
):
    """No ~/Documents and no user-dirs.dirs: XDG_DATA_HOME wins."""
    monkeypatch.setattr(sys, "platform", "linux")
    _set_home(monkeypatch, tmp_path)
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg-data"))
    assert default_library_path() == tmp_path / "xdg-data" / "DarsPackLibrary"


def test_default_library_prefers_existing_documents(tmp_path, monkeypatch):
    """A Linux desktop with ~/Documents keeps the Windows layout."""
    monkeypatch.setattr(sys, "platform", "linux")
    _set_home(monkeypatch, tmp_path)
    (tmp_path / "Documents").mkdir()
    assert default_library_path() == tmp_path / "Documents" / "DarsPackLibrary"


def test_default_library_respects_xdg_documents_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    _set_home(monkeypatch, tmp_path)
    cfg = tmp_path / ".config"
    cfg.mkdir()
    (cfg / "user-dirs.dirs").write_text(
        'XDG_DOCUMENTS_DIR="$HOME/MyDocs"\n', encoding="utf-8"
    )
    assert user_documents_dir() == tmp_path / "MyDocs"
    assert default_library_path() == tmp_path / "MyDocs" / "DarsPackLibrary"


def test_default_library_is_windows_documents_on_windows(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    _set_home(monkeypatch, Path("/home/someone"))
    # On Windows the documents folder is ~/Documents, XDG is ignored.
    assert default_library_path() == Path("/home/someone") / "Documents" / "DarsPackLibrary"


def test_launch_server_exe_name_matches_platform():
    expected = "DarsPackMcp.exe" if sys.platform == "win32" else "DarsPackMcp"
    assert SERVER_EXE_NAME == expected


# --- XDG config parsing edges ---------------------------------------------------

def test_xdg_documents_dir_brace_and_relative_forms(tmp_path, monkeypatch):
    """user-dirs.dirs uses ${HOME} or $HOME, and a RELATIVE value means
    'under home' — all resolve to real folders. (The bare «~/Docs» form
    goes through Path.expanduser, which reads the OS home, not the mocked
    one — that mapping is stdlib behavior, not ours to pin.)"""
    monkeypatch.setattr(sys, "platform", "linux")
    _set_home(monkeypatch, tmp_path)
    cfg = tmp_path / ".config"
    cfg.mkdir()
    cfgfile = cfg / "user-dirs.dirs"
    for raw, expected in (
            ('XDG_DOCUMENTS_DIR="${HOME}/DocsA"\n', tmp_path / "DocsA"),
            ('XDG_DOCUMENTS_DIR="$HOME/DocsB"\n', tmp_path / "DocsB"),
            ('XDG_DOCUMENTS_DIR="DocsC"\n', tmp_path / "DocsC")):
        cfgfile.write_text(raw, encoding="utf-8")
        from darspack.paths import _xdg_documents_dir
        assert _xdg_documents_dir() == expected, raw


def test_xdg_documents_config_without_the_variable(tmp_path, monkeypatch):
    # a user-dirs.dirs that exists but never defines XDG_DOCUMENTS_DIR
    # must fall through to the plain ~/Documents logic, not crash
    monkeypatch.setattr(sys, "platform", "linux")
    _set_home(monkeypatch, tmp_path)
    cfg = tmp_path / ".config"
    cfg.mkdir()
    (cfg / "user-dirs.dirs").write_text(
        'XDG_MUSIC_DIR="$HOME/Music"\n', encoding="utf-8")
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    # no Documents dir yet → the data-dir fallback
    assert user_documents_dir() == tmp_path / ".local" / "share"
    (tmp_path / "Documents").mkdir()
    assert user_documents_dir() == tmp_path / "Documents"


def test_xdg_data_home_unset_or_empty_falls_back(tmp_path, monkeypatch):
    """No XDG_DATA_HOME (or an empty one — the `or` branch): the library
    defaults to ~/.local/share, never to an empty-rooted path."""
    monkeypatch.setattr(sys, "platform", "linux")
    _set_home(monkeypatch, tmp_path)
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    assert default_library_path() == tmp_path / ".local" / "share" / "DarsPackLibrary"
    monkeypatch.setenv("XDG_DATA_HOME", "")
    assert default_library_path() == tmp_path / ".local" / "share" / "DarsPackLibrary"
