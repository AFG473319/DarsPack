"""Import dialog: Downloads default folder and Ctrl+V paste (2026-11-27)."""
from pathlib import Path

from PySide6.QtCore import QMimeData, Qt, QUrl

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


# --- the dialog's own Ctrl+V path (the docstring's promise) ------------------

class _ClipboardParent:
    def __init__(self):
        self.calls = []

    def run_import_worker(self, paths, keep=False):
        self.calls.append((list(paths), keep))


def _paste_dialog(qapp):
    from darspack.ui.dialogs import ImportDialog
    dlg = ImportDialog(None)
    parent = _ClipboardParent()
    dlg.parent_window = parent
    return dlg, parent


def test_ctrl_v_pastes_copied_files_into_the_import(qapp, tmp_path):
    """Ctrl+V is the second entry into the same _start() as drag-and-drop:
    the clipboard carries files copied in the file manager."""
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication

    dlg, parent = _paste_dialog(qapp)
    f = tmp_path / "پیست.pdf"
    f.write_bytes(b"pasted")
    mime = QMimeData()
    mime.setUrls([QUrl.fromLocalFile(str(f))])
    QApplication.clipboard().setMimeData(mime)
    try:
        QTest.keyClick(dlg, Qt.Key_V, Qt.ControlModifier)
    finally:
        QApplication.clipboard().clear()
    # toLocalFile() speaks forward slashes on Windows, like Qt does
    assert parent.calls == [([f.as_posix()], False)]


def test_ctrl_v_with_no_file_urls_imports_nothing(qapp):
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication

    dlg, parent = _paste_dialog(qapp)
    mime = QMimeData()
    mime.setText("plain text, not files")
    QApplication.clipboard().setMimeData(mime)
    try:
        QTest.keyClick(dlg, Qt.Key_V, Qt.ControlModifier)
    finally:
        QApplication.clipboard().clear()
    assert parent.calls == []
