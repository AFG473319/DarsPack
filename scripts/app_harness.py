"""DarsPack Control & Test Harness (ابزار کنترل و تست خودکار درس‌پک).

A unified programmatic and CLI driver to try, test, inspect, and visually
verify DarsPack. Used by developers and subagents to exercise all desktop UI
features, dialogs, state changes, screenshots, and LAN web server APIs.

Usage examples:
    # 1. Run full end-to-end smoke test (desktop UI + server) and output JSON:
    python scripts/app_harness.py smoke

    # 2. Capture high-resolution screenshots of main window & dialogs:
    python scripts/app_harness.py screenshot --out-dir eval/screenshots

    # 3. Test a desktop search query and return matching rows:
    python scripts/app_harness.py search "ریاضی"

    # 4. Test LAN server endpoints (auth, search, upload, inline view):
    python scripts/app_harness.py test-server

    # 5. Start a sandbox LAN server for interactive browser preview:
    python scripts/app_harness.py serve --port 8765

    # 6. Dump the widget tree / app state, or resolve one selector (JSON):
    python scripts/app_harness.py tree [--selector main.search_box]
    python scripts/app_harness.py state
    python scripts/app_harness.py find --selector "#SearchField"

    # 7. Drive one widget (JSON result), or capture just that widget:
    python scripts/app_harness.py click --selector main.btn_view_cards
    python scripts/app_harness.py type --selector main.search_box --text "ریاضی"
    python scripts/app_harness.py shot --selector main.table --out eval/screenshots/table.png

    # 8. Talk to the app as JSON lines over stdin/stdout (see docs/agent-harness.md):
    python scripts/app_harness.py agent
"""
from __future__ import annotations

import argparse
import http.client
import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

if hasattr(sys.stdout, 'reconfigure'):
    sys.stdout.reconfigure(encoding='utf-8')
if hasattr(sys.stderr, 'reconfigure'):
    sys.stderr.reconfigure(encoding='utf-8')

# Ensure offscreen Qt by default unless explicitly asked for headed display
if "--headed" not in sys.argv:
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from PySide6.QtCore import Qt


def ensure_qapp():
    """Ensure a single QApplication instance exists with DarsPack theme."""
    from PySide6.QtWidgets import QApplication
    from darspack import i18n
    from darspack.ui import theme
    app = QApplication.instance()
    if app is None:
        app = QApplication(["darspack_harness"])
        app.setStyle("Fusion")
        app.setLayoutDirection(Qt.RightToLeft if i18n.language() == "fa" else Qt.LeftToRight)
        theme.load_fonts()
        app.setStyleSheet(theme.build_qss())
    return app


class SandboxEnvironment:
    """Creates an isolated temporary DarsPack library with sample school materials."""

    def __init__(self, count: int = 12):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="darspack_sandbox_"))
        self.library_dir = self.temp_dir / "library"
        self.settings_path = self.temp_dir / "settings.json"
        self.settings = {
            "language": "fa",
            "library": str(self.library_dir),
            "share_port": 8765,
        }
        self.settings_path.write_text(json.dumps(self.settings, ensure_ascii=False), encoding="utf-8")
        self._populate_sample_files(count)

    def _populate_sample_files(self, count: int):
        from darspack.core.library import Library
        from darspack.core.importer import import_file
        from darspack.core import db

        with Library(self.library_dir) as lib:
            sample_data = [
                ("جزوه ریاضی فصل ۳ نهم.pdf", "ریاضی", 3, None, "جزوه", "1405-1406", "مهم برای امتحان"),
                ("نمونه سوال ریاضی نهم فصل ۳.pdf", "ریاضی", 3, None, "نمونه‌سوال", "1405-1406", "سوالات تستی"),
                ("کاربرگ علوم تجربی درس ۵.pdf", "علوم تجربی", None, 5, "کاربرگ", "1405-1406", ""),
                ("جزوه فارسی درس ۲ هشتم.pdf", "فارسی", None, 2, "جزوه", "1404-1405", "آرایه‌ها"),
                ("نمونه سوال علوم نهم فصل ۴.pdf", "علوم تجربی", 4, None, "نمونه‌سوال", "1405-1406", "حرکت و نیرو"),
                ("تکلیف زبان انگلیسی درس ۳.pdf", "انگلیسی", None, 3, "تکلیف", "1405-1406", "Grammar"),
                ("عکس تخته تدریس ریاضی فصل ۵.png", "ریاضی", 5, None, "جزوه", "1405-1406", "فرمول اتحاد"),
                ("فایل بدون درس برای تست.pdf", None, None, None, "سایر", "1405-1406", "هنوز دسته‌بندی نشده"),
            ]

            sources_dir = self.temp_dir / "sources"
            sources_dir.mkdir(exist_ok=True)

            for idx, (name, subj, ch, les, kind, yr, note) in enumerate(sample_data[:count]):
                src = sources_dir / name
                src.write_bytes(f"sample dummy school content {idx} {name}".encode("utf-8"))
                res = import_file(lib, src)
                if res.file_id:
                    with lib.conn:
                        subj_id = db.get_or_create(lib.conn, "subjects", subj) if subj else None
                        lib.conn.execute(
                            """UPDATE files SET subject_id=?, chapter=?, lesson=?, kind=?, school_year=?, note=?
                               WHERE id=?""",
                            (subj_id, ch, les, kind, yr, note, res.file_id)
                        )

    def cleanup(self):
        try:
            shutil.rmtree(self.temp_dir, ignore_errors=True)
        except Exception:
            pass


class AppDriver:
    """Programmatic driver to manipulate, inspect, and test MainWindow and Dialogs."""

    def __init__(self, sandbox: SandboxEnvironment | None = None):
        self.sandbox = sandbox or SandboxEnvironment()
        self.app = ensure_qapp()
        from darspack.ui.main_window import MainWindow
        self.window = MainWindow(self.sandbox.library_dir, self.sandbox.settings, self.sandbox.settings_path)
        self.window.show()
        self.process_events()

    def process_events(self, duration_ms: int = 50):
        """Process Qt event loop to ensure updates, timers and layouts settle."""
        from PySide6.QtCore import QCoreApplication
        t_end = time.time() + (duration_ms / 1000.0)
        while time.time() < t_end:
            QCoreApplication.processEvents()
            time.sleep(0.005)

    def search(self, text: str) -> list[dict]:
        """Set search box text, trigger debounce timer, and return visible rows."""
        self.window.search_box.setText(text)
        self.process_events(300)  # wait for 200ms QTimer to trigger refresh
        return self.get_table_rows()

    def set_filter(self, subject_name: str | None = None, kind: str | None = None, year: str | None = None) -> list[dict]:
        """Apply toolbar filters and return visible rows."""
        if subject_name is not None:
            idx = self.window.subject_combo.findText(subject_name)
            if idx >= 0:
                self.window.subject_combo.setCurrentIndex(idx)
        if kind is not None:
            idx = self.window.kind_combo.findText(kind)
            if idx >= 0:
                self.window.kind_combo.setCurrentIndex(idx)
        if year is not None:
            from darspack.core.normalize import persian_digits
            idx = self.window.year_combo.findText(persian_digits(year))
            if idx >= 0:
                self.window.year_combo.setCurrentIndex(idx)
        self.process_events(100)
        return self.get_table_rows()

    def select_row(self, row_idx: int):
        """Select a row in the catalog table."""
        self.window.table.clearSelection()
        self.window.table.selectRow(row_idx)
        self.process_events(50)

    def get_table_rows(self) -> list[dict]:
        """Extract all visible rows and data from QTableWidget."""
        table = self.window.table
        rows = []
        for r in range(table.rowCount()):
            item_name = table.item(r, 0)
            file_id = item_name.data(Qt.UserRole) if item_name else None
            name = item_name.text() if item_name else ""
            subject = table.item(r, 1).text() if table.item(r, 1) else ""
            chap_les = table.item(r, 2).text() if table.item(r, 2) else ""
            kind = table.item(r, 3).text() if table.item(r, 3) else ""
            size = table.item(r, 4).text() if table.item(r, 4) else ""
            date = table.item(r, 5).text() if table.item(r, 5) else ""
            year = table.item(r, 6).text() if table.item(r, 6) else ""
            rows.append({
                "id": file_id,
                "name": name,
                "subject": subject,
                "chapter_lesson": chap_les,
                "kind": kind,
                "size": size,
                "date": date,
                "year": year
            })
        return rows

    def get_status_info(self) -> dict:
        """Read status bar text and counters."""
        return {
            "status_text": self.window.count_label.text(),
            "unclassified_text": self.window.unclassified_button.text(),
            "unclassified_visible": self.window.unclassified_button.isVisible(),
            "total_rows": self.window.table.rowCount(),
        }

    def capture_screenshot(self, target_path: Path, widget=None) -> Path:
        """Capture a high-res PNG screenshot of a widget or the main window.

        A widget that was constructed but never shown grabs as a blank
        pixmap (offscreen or not), so show it first and let layouts and
        fonts settle before grabbing. Dialogs additionally get an
        adjustSize() so they are captured at their content size.
        """
        from PySide6.QtWidgets import QDialog

        target_path = Path(target_path)
        target_path.parent.mkdir(parents=True, exist_ok=True)
        w = widget or self.window
        if not w.isVisible():
            w.show()
            self.process_events(100)
        if isinstance(w, QDialog):
            w.adjustSize()
            self.process_events(50)
        pix = w.grab()
        pix.save(str(target_path), "PNG")
        return target_path

    def dump_tree(self, selector: str | None = None, max_depth: int = 12) -> dict:
        """Widget-tree snapshot of the whole window or one selected widget."""
        root = self.window if selector is None else self.find(selector)
        return dump_widget_tree(root, max_depth=max_depth)

    def find(self, selector: str):
        """Resolve a selector to a widget, or raise ValueError."""
        widget = find_widget(self.window, selector)
        if widget is None:
            raise ValueError(f"No widget matches selector: {selector!r}")
        return widget

    def get_state(self) -> dict:
        """App-state snapshot: search, filters, rows, selection, view mode."""
        window = self.window
        rows = self.get_table_rows()
        selected_ids = []
        try:
            for index in window.table.selectionModel().selectedRows():
                row = index.row()
                if 0 <= row < len(rows):
                    selected_ids.append(rows[row]["id"])
        except Exception:
            selected_ids = []
        return {
            "search_text": window.search_box.text(),
            "subject_filter": window.subject_combo.currentText(),
            "kind_filter": window.kind_combo.currentText(),
            "year_filter": window.year_combo.currentText(),
            "view_mode": "cards" if bool(window.btn_view_cards.property("active")) else "table",
            "rows": rows,
            "selected_ids": selected_ids,
            "status": self.get_status_info(),
            "window_title": window.windowTitle(),
        }

    def screenshot(self, out_path, selector: str | None = None) -> Path:
        """Capture a PNG of one widget, or the whole window by default."""
        widget = self.window if selector is None else self.find(selector)
        return self.capture_screenshot(Path(out_path), widget)

    def click(self, selector: str) -> dict:
        """Click a widget: .click() for buttons, a real mouse click otherwise."""
        from PySide6.QtTest import QTest
        from PySide6.QtWidgets import QAbstractButton

        widget = self.find(selector)
        if not widget.isVisible():
            widget.show()
            self.process_events(100)
        if isinstance(widget, QAbstractButton):
            widget.click()
        else:
            QTest.mouseClick(widget, Qt.LeftButton, pos=widget.rect().center())
        self.process_events(100)
        return {"clicked": selector, "class": type(widget).__name__}

    def type_text(self, selector: str, text: str) -> dict:
        """Type text into a widget as real input events (debounce included).

        Latin text goes through QTest.keyClicks, i.e. real key events.
        Non-Latin text (Persian, Arabic, ...) cannot go that way:
        QTest.keyClicks aborts the process on characters it cannot map
        to a Qt key (reproduced 2026-12-03: typing "ریاضی" killed the
        test run). Those characters go through QInputMethodEvent instead
        — the same path a real input method uses for non-Latin scripts —
        so the widget still receives the text as input events and
        textChanged still fires.
        """
        from PySide6.QtTest import QTest

        widget = self.find(selector)
        widget.setFocus()
        if text.isascii():
            QTest.keyClicks(widget, text)
        else:
            from PySide6.QtCore import QCoreApplication
            from PySide6.QtGui import QInputMethodEvent

            event = QInputMethodEvent()
            event.setCommitString(text)
            QCoreApplication.sendEvent(widget, event)
        self.process_events(300)  # let the 200 ms search debounce settle
        return {"typed": text, "selector": selector, "current_text": _widget_text(widget)}

    def select_combo(self, selector: str, text: str) -> dict:
        """Pick a combo-box option by its visible text."""
        from PySide6.QtWidgets import QComboBox

        widget = self.find(selector)
        if not isinstance(widget, QComboBox):
            raise ValueError(f"Selector {selector!r} is not a combo box")
        index = widget.findText(text)
        if index < 0:
            raise ValueError(f"Option {text!r} not in combo box {selector!r}")
        widget.setCurrentIndex(index)
        self.process_events(100)
        return {"selected": text, "selector": selector, "current_text": widget.currentText()}

    def press_key(self, selector: str, key_name: str) -> dict:
        """Press one key on a widget.

        Qt key name, e.g. Return, Escape, Delete — the ``Key_`` prefix
        is optional (``Key_Escape`` works too).
        """
        from PySide6.QtTest import QTest

        widget = self.find(selector)
        key = getattr(Qt, key_name, None)
        if key is None and not key_name.startswith("Key_"):
            key = getattr(Qt, "Key_" + key_name, None)
        if key is None:
            raise ValueError(f"Unknown key: {key_name!r}")
        QTest.keyClick(widget, key)
        self.process_events(100)
        return {"pressed": key_name, "selector": selector}

    def close(self):
        """Close window and teardown."""
        self.window.close()
        self.process_events(50)
        self.sandbox.cleanup()


# --- Agent inspection -------------------------------------------------------
# An AI agent driving the app needs three things: see the UI (widget tree),
# point at one widget (selectors), and read the app state (search, filters,
# rows, selection, view mode). All of it is plain data — no network, no
# side effects beyond the reads themselves.

MAX_TREE_NODES = 5000


def _widget_text(widget) -> str:
    """Best-effort visible text of a widget ("" when it has none)."""
    text = getattr(widget, "text", None)
    if callable(text):
        try:
            return str(text())
        except Exception:
            return ""
    return ""


def _widget_value(widget) -> dict:
    """Best-effort state value: checked / current text / numeric value."""
    from PySide6.QtWidgets import (
        QAbstractButton, QComboBox, QDoubleSpinBox, QSlider, QSpinBox, QTableWidget,
    )
    try:
        if isinstance(widget, QAbstractButton):
            return {"checked": widget.isChecked()}
        if isinstance(widget, QComboBox):
            return {"current_text": widget.currentText(), "current_index": widget.currentIndex()}
        if isinstance(widget, (QSpinBox, QDoubleSpinBox, QSlider)):
            return {"value": widget.value()}
        if isinstance(widget, QTableWidget):
            return {"row_count": widget.rowCount(), "column_count": widget.columnCount()}
    except Exception:
        return {}
    return {}


def dump_widget_tree(widget, max_depth: int = 12, _budget: list | None = None) -> dict:
    """Recursive, JSON-safe snapshot of a widget subtree.

    Each node carries the widget's class, objectName, visible text, state
    value, geometry, visibility and enabled flag, plus its children. The
    node budget stops a huge window (e.g. a card grid with hundreds of
    cards) from exploding the output: nodes past the budget are dropped
    and the node is marked truncated.
    """
    from PySide6.QtWidgets import QWidget

    if _budget is None:
        _budget = [MAX_TREE_NODES]
    geometry = widget.geometry()
    node = {
        "class": type(widget).__name__,
        "object_name": widget.objectName(),
        "text": _widget_text(widget),
        "value": _widget_value(widget),
        "geometry": {"x": geometry.x(), "y": geometry.y(),
                     "width": geometry.width(), "height": geometry.height()},
        "visible": widget.isVisible(),
        "enabled": widget.isEnabled(),
        "children": [],
    }
    if max_depth <= 0 or _budget[0] <= 0:
        node["truncated"] = True
        return node
    _budget[0] -= 1
    for child in widget.findChildren(QWidget, options=Qt.FindDirectChildrenOnly):
        if _budget[0] <= 0:
            node["truncated"] = True
            break
        node["children"].append(dump_widget_tree(child, max_depth - 1, _budget))
    return node


def find_widget(root, selector: str):
    """Resolve a selector to one widget, or None when nothing matches.

    Selector forms:
      #objectName   Qt objectName (recursive); falls back to an attribute
                    of the main window, so #search_box finds the search
                    box even though its objectName is "SearchField".
      main.attr     attribute of the main window (e.g. main.search_box).
      text=<exact>  first widget whose text() equals <exact>.
      ClassName     first widget of that Qt class (e.g. QLineEdit).
    """
    from PySide6.QtWidgets import QWidget

    if not selector:
        return None
    if selector.startswith("#"):
        name = selector[1:]
        found = root.findChild(QWidget, name)
        if found is not None:
            return found
        attr = getattr(root, name, None)
        return attr if isinstance(attr, QWidget) else None
    if selector.startswith("main."):
        attr = getattr(root, selector[5:], None)
        return attr if isinstance(attr, QWidget) else None
    candidates = [root] + root.findChildren(QWidget)
    if selector.startswith("text="):
        wanted = selector[5:]
        for widget in candidates:
            if _widget_text(widget) == wanted:
                return widget
        return None
    for widget in candidates:
        if type(widget).__name__ == selector:
            return widget
    return None


# --- Agent protocol ---------------------------------------------------------
# One persistent app instance driven over stdin/stdout: the agent sends one
# JSON object per line and gets one JSON object back per line. No network
# port, no extra process per command — the window stays alive between
# commands, so a multi-step check (search, then click a row, then read the
# state) is fast. Errors never kill the loop; they come back as
# {"ok": false, "error": ...} and the next line is read as usual.


def _run_agent_command(driver, req: dict):
    """Run one protocol command and return its JSON-safe result."""
    cmd = req.get("cmd")
    if cmd == "ping":
        return {"pong": True}
    if cmd == "tree":
        return driver.dump_tree(req.get("selector"), req.get("max_depth", 12))
    if cmd == "find":
        if not req.get("selector"):
            raise ValueError("find needs 'selector'")
        return dump_widget_tree(driver.find(req["selector"]),
                                max_depth=req.get("max_depth", 1))
    if cmd == "state":
        return driver.get_state()
    if cmd == "search":
        if "text" not in req:
            raise ValueError("search needs 'text'")
        return driver.search(req["text"])
    if cmd == "filter":
        return driver.set_filter(req.get("subject"), req.get("kind"), req.get("year"))
    if cmd == "rows":
        return driver.get_table_rows()
    if cmd == "status":
        return driver.get_status_info()
    if cmd == "screenshot":
        if not req.get("out"):
            raise ValueError("screenshot needs 'out'")
        return {"screenshot": str(driver.screenshot(req["out"], req.get("selector")))}
    if cmd == "click":
        if not req.get("selector"):
            raise ValueError("click needs 'selector'")
        return driver.click(req["selector"])
    if cmd == "type":
        if not req.get("selector") or "text" not in req:
            raise ValueError("type needs 'selector' and 'text'")
        return driver.type_text(req["selector"], req["text"])
    if cmd == "select":
        if not req.get("selector") or "text" not in req:
            raise ValueError("select needs 'selector' and 'text'")
        return driver.select_combo(req["selector"], req["text"])
    if cmd == "key":
        if not req.get("selector") or "text" not in req:
            raise ValueError("key needs 'selector' and 'text' (a Qt key name)")
        return driver.press_key(req["selector"], req["text"])
    if cmd == "select_row":
        if "row" not in req:
            raise ValueError("select_row needs 'row'")
        driver.select_row(req["row"])
        return driver.get_state()
    if cmd == "quit":
        return {"bye": True}
    raise ValueError(f"Unknown command: {cmd!r}")


def run_agent_loop(driver, stdin=None, stdout=None) -> None:
    """Serve JSON-lines commands until 'quit' or end of input."""
    import sys

    inp = stdin if stdin is not None else sys.stdin
    out = stdout if stdout is not None else sys.stdout

    def emit(payload):
        out.write(json.dumps(payload, ensure_ascii=False) + "\n")
        out.flush()

    for line in inp:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError as exc:
            emit({"ok": False, "error": f"invalid JSON: {exc}"})
            continue
        if not isinstance(req, dict):
            emit({"ok": False, "error": "each line must be a JSON object"})
            continue
        cmd = req.get("cmd")
        try:
            result = _run_agent_command(driver, req)
        except Exception as exc:
            emit({"ok": False, "cmd": cmd, "error": str(exc)})
            continue
        emit({"ok": True, "cmd": cmd, "result": result})
        if cmd == "quit":
            break


def run_smoke_test(out_dir: Path | None = None) -> dict:
    """Runs a complete test of the Desktop UI, Dialogs, and Web Server."""
    out_dir = out_dir or (REPO_ROOT / "eval" / "screenshots")
    out_dir.mkdir(parents=True, exist_ok=True)

    report = {"desktop": {}, "dialogs": {}, "server": {}, "screenshots": []}
    driver = AppDriver()
    try:
        # 1. Desktop Initial State
        initial_rows = driver.get_table_rows()
        status = driver.get_status_info()
        shot1 = driver.capture_screenshot(out_dir / "01_main_window_loaded.png")
        report["desktop"]["initial_row_count"] = len(initial_rows)
        report["desktop"]["unclassified_visible"] = status["unclassified_visible"]
        report["screenshots"].append(str(shot1))

        # 2. Search Test
        math_rows = driver.search("ریاضی")
        shot2 = driver.capture_screenshot(out_dir / "02_search_math.png")
        report["desktop"]["search_math_count"] = len(math_rows)
        report["screenshots"].append(str(shot2))

        # 3. Filter Reset
        all_rows = driver.search("")
        report["desktop"]["reset_count"] = len(all_rows)

        # 4. Dialog Verifications
        from darspack.ui import dialogs
        from darspack.core.dedup import duplicate_groups, version_conflicts, rename_hints
        from darspack.i18n import tr
        first_id = initial_rows[0]["id"]

        # 4a. Metadata Dialog
        meta_dlg = dialogs.MetadataDialog(driver.window, driver.window.lib, first_id)
        shot_meta = driver.capture_screenshot(out_dir / "03_metadata_dialog.png", meta_dlg)
        report["dialogs"]["metadata_subject"] = meta_dlg.subject.currentText()
        report["screenshots"].append(str(shot_meta))
        meta_dlg.close()

        # 4b. Bulk Edit Dialog
        bulk_dlg = dialogs.BulkEditDialog(driver.window, driver.window.lib, [r["id"] for r in initial_rows[:3]])
        shot_bulk = driver.capture_screenshot(out_dir / "04_bulk_edit_dialog.png", bulk_dlg)
        report["dialogs"]["bulk_edit_ready"] = True
        report["screenshots"].append(str(shot_bulk))
        bulk_dlg.close()

        # 4c. Stats Dialog
        stats_data = dialogs.library_stats(driver.window.lib.conn)
        stats_dlg = dialogs.StatsDialog(driver.window, stats_data)
        shot_stats = driver.capture_screenshot(out_dir / "05_stats_dialog.png", stats_dlg)
        report["dialogs"]["stats_ready"] = True
        report["screenshots"].append(str(shot_stats))
        stats_dlg.close()

        # 4d. Activity/History Dialog
        act_dlg = dialogs.ActivityDialog(driver.window, driver.window.lib)
        shot_act = driver.capture_screenshot(out_dir / "06_activity_dialog.png", act_dlg)
        report["dialogs"]["activity_ready"] = True
        report["screenshots"].append(str(shot_act))
        act_dlg.close()

        # 4e. Duplicates Dialog
        dup_groups = {
            tr("dups_tab1"): duplicate_groups(driver.window.lib.conn),
            tr("dups_tab2"): version_conflicts(driver.window.lib.conn),
            tr("dups_tab3"): rename_hints(driver.window.lib.conn),
        }
        dup_dlg = dialogs.DuplicatesDialog(driver.window, dup_groups)
        shot_dup = driver.capture_screenshot(out_dir / "07_duplicates_dialog.png", dup_dlg)
        report["dialogs"]["duplicates_ready"] = True
        report["screenshots"].append(str(shot_dup))
        dup_dlg.close()

        # 4f. Trash Dialog (seed files so table is captured populated)
        trash_dir = driver.window.lib.files_dir / ".trash"
        trash_dir.mkdir(exist_ok=True)
        trash_meta_dir = driver.window.lib.files_dir / ".trash_meta"
        trash_meta_dir.mkdir(exist_ok=True)
        (trash_dir / "old_quiz.pdf").write_bytes(b"%PDF-oldquiz")
        (trash_meta_dir / "old_quiz.pdf.json").write_text(json.dumps({
            "original_name": "آزمون_فصل_اول_علوم.pdf",
            "stored_name": "old_quiz.pdf",
            "subject_name": "علوم تجربی",
            "size": 12400,
            "deleted_at": "2026-10-30T14:00:00",
            "kind": "نمونه‌سوال"
        }, ensure_ascii=False), encoding="utf-8")
        (trash_dir / "draft_notes.docx").write_bytes(b"PK-notes")
        (trash_meta_dir / "draft_notes.docx.json").write_text(json.dumps({
            "original_name": "خلاصه_درس_دوم_فارسی.docx",
            "stored_name": "draft_notes.docx",
            "subject_name": "فارسی",
            "size": 45200,
            "deleted_at": "2026-10-30T15:30:00",
            "kind": "جزوه"
        }, ensure_ascii=False), encoding="utf-8")

        trash_dlg = dialogs.TrashDialog(driver.window, driver.window.lib)
        shot_trash = driver.capture_screenshot(out_dir / "08_trash_dialog.png", trash_dlg)
        report["dialogs"]["trash_ready"] = True
        report["screenshots"].append(str(shot_trash))
        trash_dlg.close()

        # 4g. Exam Pack Dialog
        exam_dlg = dialogs.ExamPackDialog(driver.window, driver.window.lib)
        # Assert no raw i18n keys leak into dialog headers or controls
        headers_text = [exam_dlg.table.horizontalHeaderItem(c).text() for c in range(exam_dlg.table.columnCount())]
        assert "col_chapter" not in headers_text, "Raw col_chapter key leaked to header"
        assert exam_dlg.subject_combo.itemText(0) != "filter_all_subjects", "Raw filter_all_subjects leaked to combo"
        shot_exam = driver.capture_screenshot(out_dir / "09_exam_pack_dialog.png", exam_dlg)
        report["dialogs"]["exam_pack_ready"] = True
        report["screenshots"].append(str(shot_exam))
        exam_dlg.close()

        # 5. Server Test
        from darspack.web.server import ShareServer
        server = ShareServer(str(driver.sandbox.library_dir))
        server.start()
        time.sleep(0.1)
        try:
            pin = server.pin
            port = server.port
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)

            # Test PIN gate
            conn.request("GET", "/api/search?q=")
            res403 = conn.getresponse()
            res403.read()
            report["server"]["pin_protected"] = (res403.status == 403)

            # Test search with valid PIN
            conn.request("GET", f"/api/search?q=&pin={pin}")
            res200 = conn.getresponse()
            data = json.loads(res200.read().decode("utf-8"))
            report["server"]["search_ok"] = (res200.status == 200 and "files" in data)

            # Test subjects endpoint
            conn.request("GET", f"/api/subjects?pin={pin}")
            res_sub = conn.getresponse()
            sub_data = json.loads(res_sub.read().decode("utf-8"))
            report["server"]["subjects_count"] = len(sub_data.get("subjects", []))
            conn.close()
        finally:
            server.stop()

        report["success"] = True
        return report

    finally:
        driver.close()


def main():
    parser = argparse.ArgumentParser(description="DarsPack App Control & Test Harness")
    parser.add_argument("command", choices=["smoke", "screenshot", "search", "test-server", "serve",
                                             "tree", "find", "state",
                                             "click", "type", "select", "key", "select-row", "shot",
                                             "agent"],
                        help="Action to perform")
    parser.add_argument("--query", type=str, default="", help="Query for search command")
    parser.add_argument("--out-dir", type=str, default="eval/screenshots", help="Directory for screenshots")
    parser.add_argument("--port", type=int, default=0, help="Port for server (0 = auto-assign)")
    parser.add_argument("--headed", action="store_true", help="Run with onscreen window display")
    parser.add_argument("--selector", type=str, default=None,
                        help="Widget selector for tree/find/click/type/select/key/shot "
                             "(#objectName, main.attr, text=<exact>, ClassName)")
    parser.add_argument("--max-depth", type=int, default=12, help="Max depth for the tree command")
    parser.add_argument("--text", type=str, default=None,
                        help="Text for type/select, or Qt key name for key")
    parser.add_argument("--row", type=int, default=None, help="Row index for select-row")
    parser.add_argument("--out", type=str, default=None, help="Output file for shot")

    args = parser.parse_args()

    if args.command == "smoke":
        res = run_smoke_test(Path(args.out_dir))
        print(json.dumps(res, indent=2, ensure_ascii=False))

    elif args.command == "screenshot":
        res = run_smoke_test(Path(args.out_dir))
        print(f"Screenshots saved to: {args.out_dir}")
        for s in res.get("screenshots", []):
            print(f"  - {s}")

    elif args.command == "search":
        driver = AppDriver()
        try:
            results = driver.search(args.query)
            print(json.dumps(results, indent=2, ensure_ascii=False))
        finally:
            driver.close()

    elif args.command == "test-server":
        sandbox = SandboxEnvironment()
        from darspack.web.server import ShareServer
        server = ShareServer(str(sandbox.library_dir))
        if args.port:
            server.port = args.port
        server.start()
        time.sleep(0.1)
        try:
            conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=3)
            conn.request("GET", f"/api/subjects?pin={server.pin}")
            res = conn.getresponse()
            body = res.read().decode("utf-8")
            print(f"Status: {res.status}")
            print(f"Response: {body}")
            conn.close()
        finally:
            server.stop()
            sandbox.cleanup()

    elif args.command == "serve":
        sandbox = SandboxEnvironment(count=20)
        from darspack.web.server import ShareServer
        server = ShareServer(str(sandbox.library_dir))
        if args.port:
            server.port = args.port
        urls = server.start()
        print("==================================================")
        print("DarsPack Sandbox LAN Server running!")
        print(f"URLs: {', '.join(urls)}")
        print(f"Local URL: http://127.0.0.1:{server.port}/")
        print(f"PIN: {server.pin}")
        print("Press Ctrl+C to terminate.")
        print("==================================================")
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            server.stop()
            sandbox.cleanup()

    elif args.command == "tree":
        driver = AppDriver()
        try:
            print(json.dumps(driver.dump_tree(args.selector, args.max_depth),
                             indent=2, ensure_ascii=False))
        finally:
            driver.close()

    elif args.command == "find":
        if not args.selector:
            parser.error("find needs --selector")
        driver = AppDriver()
        try:
            widget = driver.find(args.selector)
            print(json.dumps(dump_widget_tree(widget, max_depth=1),
                             indent=2, ensure_ascii=False))
        finally:
            driver.close()

    elif args.command == "state":
        driver = AppDriver()
        try:
            print(json.dumps(driver.get_state(), indent=2, ensure_ascii=False))
        finally:
            driver.close()

    elif args.command == "click":
        if not args.selector:
            parser.error("click needs --selector")
        driver = AppDriver()
        try:
            print(json.dumps(driver.click(args.selector), indent=2, ensure_ascii=False))
        finally:
            driver.close()

    elif args.command == "type":
        if not args.selector or args.text is None:
            parser.error("type needs --selector and --text")
        driver = AppDriver()
        try:
            print(json.dumps(driver.type_text(args.selector, args.text),
                             indent=2, ensure_ascii=False))
        finally:
            driver.close()

    elif args.command == "select":
        if not args.selector or args.text is None:
            parser.error("select needs --selector and --text")
        driver = AppDriver()
        try:
            print(json.dumps(driver.select_combo(args.selector, args.text),
                             indent=2, ensure_ascii=False))
        finally:
            driver.close()

    elif args.command == "key":
        if not args.selector or args.text is None:
            parser.error("key needs --selector and --text (a Qt key name)")
        driver = AppDriver()
        try:
            print(json.dumps(driver.press_key(args.selector, args.text),
                             indent=2, ensure_ascii=False))
        finally:
            driver.close()

    elif args.command == "select-row":
        if args.row is None:
            parser.error("select-row needs --row")
        driver = AppDriver()
        try:
            driver.select_row(args.row)
            print(json.dumps(driver.get_state(), indent=2, ensure_ascii=False))
        finally:
            driver.close()

    elif args.command == "shot":
        if not args.out:
            parser.error("shot needs --out")
        driver = AppDriver()
        try:
            path = driver.screenshot(args.out, args.selector)
            print(json.dumps({"screenshot": str(path)}, indent=2, ensure_ascii=False))
        finally:
            driver.close()

    elif args.command == "agent":
        driver = AppDriver()
        try:
            run_agent_loop(driver)
        finally:
            driver.close()


if __name__ == "__main__":
    main()
