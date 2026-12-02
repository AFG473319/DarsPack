"""Import dialog: Downloads default folder and Ctrl+V paste (2026-11-27)."""
from pathlib import Path

from PySide6.QtCore import QMimeData, QUrl

from darspack.ui.dialogs import downloads_dir, paths_from_mime


def test_downloads_dir_prefers_download_location(tmp_path, monkeypatch, qapp):
    # the patched paths must be REAL directories: downloads_dir() checks
    # that the candidate exists before trusting it
    from PySide6.QtCore import QStandardPaths
    downloads = tmp_path / "downloads"
    home = tmp_path / "home"
    downloads.mkdir()
    home.mkdir()
    monkeypatch.setattr(
        QStandardPaths, "writableLocation",
        lambda loc: str(downloads) if loc == QStandardPaths.DownloadLocation
        else str(home))
    assert downloads_dir() == str(downloads)


def test_downloads_dir_falls_back_to_home_then_empty(tmp_path, monkeypatch,
                                                     qapp):
    """No Downloads folder (locked-down profiles): Home, then Qt's own
    default — never a nonexistent path."""
    from PySide6.QtCore import QStandardPaths
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(
        QStandardPaths, "writableLocation",
        lambda loc: str(tmp_path / "no-such-downloads")
        if loc == QStandardPaths.DownloadLocation else str(home))
    assert downloads_dir() == str(home)
    monkeypatch.setattr(
        QStandardPaths, "writableLocation",
        lambda loc: str(tmp_path / "gone"))
    assert downloads_dir() == ""


def test_paths_from_mime_files_and_folders(tmp_path):
    f = tmp_path / "جزوه.pdf"
    f.write_bytes(b"x")
    mime = QMimeData()
    mime.setUrls([QUrl.fromLocalFile(str(f)), QUrl.fromLocalFile(str(tmp_path)),
                  QUrl("https://example.com/a.pdf")])
    paths = [Path(p) for p in paths_from_mime(mime)]
    assert paths == [f, tmp_path]          # web URL ignored


def test_paths_from_mime_text_only_or_none():
    mime = QMimeData()
    mime.setText("just text")
    assert paths_from_mime(mime) == []
    assert paths_from_mime(None) == []
