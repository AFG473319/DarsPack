"""Tests for the agent harness: inspection (tree, selectors, state).

The harness drives the real MainWindow over a throwaway sandbox library,
so an agent can see and point at the UI without a display (Qt offscreen).
One module-scoped driver keeps the suite fast; the fixture tears the
window down with the same close/deleteLater/processEvents sequence the
main-window tests use, so no event filter leaks into later tests.
"""
import importlib.util
import sys
from pathlib import Path

import pytest

HARNESS_PATH = Path(__file__).resolve().parent.parent / "scripts" / "app_harness.py"


def _load_harness():
    spec = importlib.util.spec_from_file_location("app_harness", HARNESS_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules["app_harness"] = module
    spec.loader.exec_module(module)
    return module


HARNESS = _load_harness()


@pytest.fixture(scope="module")
def driver(qapp):
    """One AppDriver for the whole module, closed afterwards."""
    drv = HARNESS.AppDriver()
    yield drv
    drv.close()
    from PySide6.QtWidgets import QApplication

    QApplication.processEvents()


def _walk(node):
    yield node
    for child in node.get("children", []):
        yield from _walk(child)


def _find_node(tree, class_name):
    for node in _walk(tree):
        if node["class"] == class_name:
            return node
    return None


def test_tree_dump_contains_main_widgets(driver):
    tree = driver.dump_tree()
    assert tree["class"] == "MainWindow"
    assert tree["object_name"] == ""
    classes = {node["class"] for node in _walk(tree)}
    assert "QLineEdit" in classes        # search box
    assert "QTableWidget" in classes     # catalog table
    # filters are _FilterComboBox (a QComboBox subclass painting its own
    # pill frame), so accept any ComboBox subclass name
    assert any(c.endswith("ComboBox") for c in classes)
    table = _find_node(tree, "QTableWidget")
    assert table["value"]["row_count"] == 8  # the sandbox library


def test_tree_dump_of_one_widget(driver):
    node = driver.dump_tree("main.search_box")
    assert node["class"] == "QLineEdit"
    assert node["object_name"] == "SearchField"


def test_find_by_object_name(driver):
    assert driver.find("#SearchField") is driver.window.search_box


def test_find_by_attribute_fallback(driver):
    # most widgets have no objectName; #name falls back to the attribute
    assert driver.find("#search_box") is driver.window.search_box
    assert driver.find("#table") is driver.window.table


def test_find_by_main_attribute(driver):
    assert driver.find("main.search_box") is driver.window.search_box
    assert driver.find("main.subject_combo") is driver.window.subject_combo


def test_find_by_class(driver):
    from PySide6.QtWidgets import QLineEdit

    found = driver.find("QLineEdit")
    assert isinstance(found, QLineEdit)
    assert found is driver.window.search_box


def test_find_by_text(driver):
    from darspack.i18n import tr

    assert driver.find("text=" + tr("btn_import")) is driver.window.import_button


def test_find_unknown_selector_raises(driver):
    with pytest.raises(ValueError):
        driver.find("#no_such_widget")
    with pytest.raises(ValueError):
        driver.find("main.no_such_attr")


def test_state_snapshot_initial(driver):
    state = driver.get_state()
    assert state["search_text"] == ""
    assert state["view_mode"] == "table"
    assert len(state["rows"]) == 8
    assert state["selected_ids"] == []
    assert state["status"]["total_rows"] == 8


def test_state_snapshot_after_search(driver):
    rows = driver.search("ریاضی")
    assert len(rows) == 3
    assert all("ریاضی" in r["name"] or "ریاضی" in r["subject"] for r in rows)
    state = driver.get_state()
    assert state["search_text"] == "ریاضی"
    assert len(state["rows"]) == 3
    # leave the driver clean for the next tests
    driver.search("")
    assert driver.get_state()["search_text"] == ""


# --- Interaction ------------------------------------------------------------


def test_click_switches_view_mode(driver):
    assert driver.click("main.btn_view_cards")["class"] == "QToolButton"
    assert driver.get_state()["view_mode"] == "cards"
    driver.click("main.btn_view_table")
    assert driver.get_state()["view_mode"] == "table"


def test_type_filters_search(driver):
    result = driver.type_text("main.search_box", "ریاضی")
    assert result["current_text"] == "ریاضی"
    assert len(driver.get_state()["rows"]) == 3
    driver.search("")
    assert driver.get_state()["search_text"] == ""


def test_type_ascii_uses_key_events(driver):
    # the Latin branch of type_text goes through QTest.keyClicks; pin it
    # separately from the Persian input-method branch above
    result = driver.type_text("main.search_box", "abc")
    assert result["current_text"] == "abc"
    driver.search("")
    assert driver.get_state()["search_text"] == ""


def test_select_combo_filters_subject(driver):
    from darspack.i18n import tr

    result = driver.select_combo("main.subject_combo", "ریاضی")
    assert result["current_text"] == "ریاضی"
    rows = driver.get_state()["rows"]
    assert len(rows) == 3
    assert all(r["subject"] == "ریاضی" for r in rows)
    driver.select_combo("main.subject_combo", tr("all_subjects"))
    assert len(driver.get_state()["rows"]) == 8


def test_press_key(driver):
    result = driver.press_key("main.search_box", "Escape")
    assert result == {"pressed": "Escape", "selector": "main.search_box"}
    with pytest.raises(ValueError):
        driver.press_key("main.search_box", "NotAKey")


def test_select_row(driver):
    first_id = driver.get_state()["rows"][0]["id"]
    driver.select_row(0)
    assert driver.get_state()["selected_ids"] == [first_id]
    driver.window.table.clearSelection()
    assert driver.get_state()["selected_ids"] == []


def test_widget_screenshot(driver, tmp_path):
    path = driver.screenshot(tmp_path / "search_box.png", "main.search_box")
    assert path.exists()
    assert path.stat().st_size > 0


# --- Agent protocol ---------------------------------------------------------


def test_agent_loop_over_stringio(driver):
    import io
    import json

    lines = [
        {"cmd": "ping"},
        {"cmd": "state"},
        {"cmd": "search", "text": "ریاضی"},
        {"cmd": "tree", "selector": "main.search_box"},
        {"cmd": "click", "selector": "main.btn_view_cards"},
        {"cmd": "state"},
        {"cmd": "quit"},
    ]
    stdin = io.StringIO("\n".join(json.dumps(line, ensure_ascii=False) for line in lines))
    stdout = io.StringIO()
    HARNESS.run_agent_loop(driver, stdin=stdin, stdout=stdout)
    replies = [json.loads(line) for line in stdout.getvalue().splitlines()]
    assert [r["ok"] for r in replies] == [True] * 7
    assert replies[0]["result"] == {"pong": True}
    assert len(replies[1]["result"]["rows"]) == 8
    assert len(replies[2]["result"]) == 3
    assert replies[3]["result"]["class"] == "QLineEdit"
    assert replies[5]["result"]["view_mode"] == "cards"
    assert replies[6]["result"] == {"bye": True}
    # leave the driver clean: table view, no search text
    driver.click("main.btn_view_table")
    driver.search("")


def test_agent_loop_bad_input_keeps_going(driver):
    import io
    import json

    stdin = io.StringIO('not json\n{"cmd": "nope"}\n{"cmd": "search"}\n{"cmd": "ping"}\n{"cmd": "quit"}\n')
    stdout = io.StringIO()
    HARNESS.run_agent_loop(driver, stdin=stdin, stdout=stdout)
    replies = [json.loads(line) for line in stdout.getvalue().splitlines()]
    assert len(replies) == 5
    assert replies[0]["ok"] is False
    assert replies[1]["ok"] is False
    assert replies[2]["ok"] is False
    assert replies[3] == {"ok": True, "cmd": "ping", "result": {"pong": True}}
    assert replies[4]["result"] == {"bye": True}


def test_agent_cli_subprocess(tmp_path):
    import json
    import os
    import subprocess
    import sys

    env = dict(os.environ)
    env["QT_QPA_PLATFORM"] = "offscreen"
    # The agent protocol prints rows with Persian text as UTF-8 (the
    # script reconfigures its stdout). Decode as UTF-8 explicitly: on
    # Windows the locale encoding is cp1252, which cannot decode the
    # Persian bytes and fails the test (CI: Windows jobs failed while
    # Linux passed, 2026-12-03).
    commands = "\n".join(json.dumps(c) for c in [
        {"cmd": "ping"},
        {"cmd": "state"},
        {"cmd": "quit"},
    ]) + "\n"
    proc = subprocess.run(
        [sys.executable, str(HARNESS_PATH), "agent"],
        input=commands, capture_output=True, text=True, encoding="utf-8",
        cwd=HARNESS_PATH.parent.parent, env=env, timeout=180)
    assert proc.returncode == 0, proc.stderr
    replies = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
    assert replies[0]["result"] == {"pong": True}
    assert len(replies[1]["result"]["rows"]) == 8
    assert replies[2]["result"] == {"bye": True}

