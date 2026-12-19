"""Tests for DarsPack MCP (Model Context Protocol) server."""
import json
import os
from pathlib import Path
import subprocess
import sys
import pytest

from darspack.mcp.launch import (
    DEFAULT_LIBRARY_PATH, McpLaunch, SERVER_EXE_NAME, build_selftest_command, resolve_library_path,
)
from darspack.mcp.server import DarsPackMcpServer
from darspack.mcp.extractor import extract_preview
from darspack.paths import opencode_command


@pytest.fixture
def mcp_server(tmp_path):
    from darspack.core.library import Library

    library_path = tmp_path / "lib"
    Library(library_path).open().close()
    server = DarsPackMcpServer(library_path)
    yield server
    server.close()


def test_mcp_list_tools(mcp_server):
    req = {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}
    resp = mcp_server.handle_request(req)
    tool_names = [t["name"] for t in resp["result"]["tools"]]
    assert "darspack_list_subjects" in tool_names
    assert "darspack_classify_file" in tool_names
    assert "darspack_preview_file" in tool_names
    assert "darspack_get_unclassified_files" in tool_names
    assert "darspack_search_files" in tool_names


def test_mcp_tool_list_subjects(mcp_server):
    req = {
        "jsonrpc": "2.0",
        "id": 3,
        "method": "tools/call",
        "params": {"name": "darspack_list_subjects", "arguments": {}},
    }
    resp = mcp_server.handle_request(req)
    content = json.loads(resp["result"]["content"][0]["text"])
    subjects = [s["name"] for s in content["subjects"]]
    assert subjects == []                 # no preset subjects


def test_mcp_tool_add_subject(mcp_server):
    req = {
        "jsonrpc": "2.0",
        "id": 4,
        "method": "tools/call",
        "params": {"name": "darspack_add_subject", "arguments": {"name": "نجوم و کیهان‌شناسی"}},
    }
    resp = mcp_server.handle_request(req)
    content = json.loads(resp["result"]["content"][0]["text"])
    assert content["status"] == "ok"
    assert content["id"] is not None

    # Check that it exists now
    list_req = {
        "jsonrpc": "2.0",
        "id": 5,
        "method": "tools/call",
        "params": {"name": "darspack_list_subjects", "arguments": {}},
    }
    list_resp = mcp_server.handle_request(list_req)
    content = json.loads(list_resp["result"]["content"][0]["text"])
    names = [s["name"] for s in content["subjects"]]
    assert "نجوم و کیهان‌شناسی" in names


def test_mcp_classify_and_search_flow(mcp_server, tmp_path):
    # Create sample file and import it
    sample_file = tmp_path / "sample_exam.txt"
    sample_file.write_text("آزمون هماهنگ ریاضی نهم فصل ۳ مبحث استدلال و اثبات در هندسه", encoding="utf-8")

    import_req = {
        "jsonrpc": "2.0",
        "id": 6,
        "method": "tools/call",
        "params": {
            "name": "darspack_import_file",
            "arguments": {"path": str(sample_file)},
        },
    }
    import_resp = mcp_server.handle_request(import_req)
    res = json.loads(import_resp["result"]["content"][0]["text"])
    assert res["status"] == "imported"
    fid = res["file_id"]
    assert fid is not None

    # Verify it appears in unclassified files
    unclass_req = {
        "jsonrpc": "2.0",
        "id": 7,
        "method": "tools/call",
        "params": {"name": "darspack_get_unclassified_files", "arguments": {}},
    }
    unclass_resp = mcp_server.handle_request(unclass_req)
    unclass_data = json.loads(unclass_resp["result"]["content"][0]["text"])
    assert any(f["id"] == fid for f in unclass_data["files"])

    # Preview file
    preview_req = {
        "jsonrpc": "2.0",
        "id": 8,
        "method": "tools/call",
        "params": {"name": "darspack_preview_file", "arguments": {"file_id": fid}},
    }
    preview_resp = mcp_server.handle_request(preview_req)
    preview_data = json.loads(preview_resp["result"]["content"][0]["text"])
    assert "استدلال و اثبات در هندسه" in preview_data["preview"]

    # Classify file
    classify_req = {
        "jsonrpc": "2.0",
        "id": 9,
        "method": "tools/call",
        "params": {
            "name": "darspack_classify_file",
            "arguments": {
                "file_id": fid,
                "subject": "ریاضی",
                "chapter": 3,
                "lesson": 1,
                "kind": "نمونه‌سوال",
                "tags": ["نهم", "نهایی"],
                "school_year": "1405-1406",
                "note": "امتحان هماهنگ استانی",
            },
        },
    }
    classify_resp = mcp_server.handle_request(classify_req)
    classify_data = json.loads(classify_resp["result"]["content"][0]["text"])
    assert classify_data["status"] == "success"

    # Search and verify updated state
    search_req = {
        "jsonrpc": "2.0",
        "id": 10,
        "method": "tools/call",
        "params": {
            "name": "darspack_search_files",
            "arguments": {"query": "استانی", "subject": "ریاضی"},
        },
    }
    search_resp = mcp_server.handle_request(search_req)
    search_data = json.loads(search_resp["result"]["content"][0]["text"])
    assert len(search_data["results"]) == 1
    assert search_data["results"][0]["id"] == fid
    assert search_data["results"][0]["subject_name"] == "ریاضی"
    assert search_data["results"][0]["chapter"] == 3


def test_preview_text_extractor(tmp_path):
    txt_file = tmp_path / "notes.txt"
    txt_file.write_text("یادداشت درس ۱ علوم تجربی: ساختار اتم", encoding="utf-8")
    snippet = extract_preview(txt_file)
    assert "ساختار اتم" in snippet


def test_mcp_trash_and_restore(mcp_server, tmp_path):
    # Import a file
    f = tmp_path / "to_delete.txt"
    f.write_text("محتوای تستی برای سطل زباله", encoding="utf-8")
    imp_req = {
        "jsonrpc": "2.0",
        "id": 20,
        "method": "tools/call",
        "params": {"name": "darspack_import_file", "arguments": {"path": str(f)}},
    }
    imp_res = json.loads(mcp_server.handle_request(imp_req)["result"]["content"][0]["text"])
    fid = imp_res["file_id"]

    # Move to trash
    trash_req = {
        "jsonrpc": "2.0",
        "id": 21,
        "method": "tools/call",
        "params": {"name": "darspack_trash_file", "arguments": {"file_id": fid}},
    }
    trash_res = json.loads(mcp_server.handle_request(trash_req)["result"]["content"][0]["text"])
    assert trash_res["status"] == "success"
    trash_name = trash_res["trash_name"]

    # List trash
    list_trash_req = {
        "jsonrpc": "2.0",
        "id": 22,
        "method": "tools/call",
        "params": {"name": "darspack_list_trash", "arguments": {}},
    }
    list_res = json.loads(mcp_server.handle_request(list_trash_req)["result"]["content"][0]["text"])
    assert list_res["count"] == 1
    assert list_res["items"][0]["trash_name"] == trash_name

    # Restore from trash
    restore_req = {
        "jsonrpc": "2.0",
        "id": 23,
        "method": "tools/call",
        "params": {"name": "darspack_restore_trash_file", "arguments": {"trash_name": trash_name}},
    }
    restore_res = json.loads(mcp_server.handle_request(restore_req)["result"]["content"][0]["text"])
    assert restore_res["status"] == "success"
    assert restore_res["file_id"] is not None

    # Trash is empty now
    list_res_after = json.loads(mcp_server.handle_request(list_trash_req)["result"]["content"][0]["text"])
    assert list_res_after["count"] == 0


def test_mcp_package_export_verify_and_stats(mcp_server, tmp_path):
    # Import 2 files
    f1 = tmp_path / "sample1.txt"
    f1.write_text("درس یک", encoding="utf-8")
    f2 = tmp_path / "sample2.txt"
    f2.write_text("درس دو", encoding="utf-8")

    r1 = json.loads(mcp_server.handle_request({
        "jsonrpc": "2.0", "id": 30, "method": "tools/call",
        "params": {"name": "darspack_import_file", "arguments": {"path": str(f1)}}
    })["result"]["content"][0]["text"])
    r2 = json.loads(mcp_server.handle_request({
        "jsonrpc": "2.0", "id": 31, "method": "tools/call",
        "params": {"name": "darspack_import_file", "arguments": {"path": str(f2)}}
    })["result"]["content"][0]["text"])

    # Classify them
    mcp_server.handle_request({
        "jsonrpc": "2.0", "id": 32, "method": "tools/call",
        "params": {"name": "darspack_classify_file", "arguments": {"file_id": r1["file_id"], "subject": "علوم تجربی", "kind": "جزوه"}}
    })
    mcp_server.handle_request({
        "jsonrpc": "2.0", "id": 33, "method": "tools/call",
        "params": {"name": "darspack_classify_file", "arguments": {"file_id": r2["file_id"], "subject": "علوم تجربی", "kind": "کاربرگ"}}
    })

    # Stats
    stats_req = {"jsonrpc": "2.0", "id": 34, "method": "tools/call", "params": {"name": "darspack_get_stats", "arguments": {}}}
    stats_res = json.loads(mcp_server.handle_request(stats_req)["result"]["content"][0]["text"])
    assert stats_res["file_count"] == 2
    assert any(s["subject"] == "علوم تجربی" and s["count"] == 2 for s in stats_res["per_subject"])

    # Export package
    zip_out = tmp_path / "science_pack.zip"
    export_req = {
        "jsonrpc": "2.0", "id": 35, "method": "tools/call",
        "params": {"name": "darspack_export_package", "arguments": {"file_ids": [r1["file_id"], r2["file_id"]], "output_path": str(zip_out)}}
    }
    export_res = json.loads(mcp_server.handle_request(export_req)["result"]["content"][0]["text"])
    assert export_res["status"] == "success"
    assert export_res["count"] == 2
    assert zip_out.is_file()

    # Verify package
    verify_req = {
        "jsonrpc": "2.0", "id": 36, "method": "tools/call",
        "params": {"name": "darspack_verify_package", "arguments": {"package_path": str(zip_out)}}
    }
    verify_res = json.loads(mcp_server.handle_request(verify_req)["result"]["content"][0]["text"])
    assert verify_res["ok"] is True
    assert verify_res["problems"] == []

    # Check duplicates tool
    dup_req = {"jsonrpc": "2.0", "id": 37, "method": "tools/call", "params": {"name": "darspack_check_duplicates", "arguments": {}}}
    dup_res = json.loads(mcp_server.handle_request(dup_req)["result"]["content"][0]["text"])
    assert "exact_duplicates" in dup_res
    assert "version_conflicts" in dup_res


def test_build_mcp_config_python_mode(tmp_path):
    from darspack.mcp.prompt import build_mcp_config

    cfg = build_mcp_config(python_path="C:\\Python\\python.exe", library_path=tmp_path / "lib")
    entry = cfg["mcpServers"]["darspack"]
    assert entry["command"] == "C:\\Python\\python.exe"
    assert entry["args"][:2] == ["-m", "darspack.mcp"]
    assert entry["args"][-2] == "--library"
    assert entry["args"][-1] == str((tmp_path / "lib").resolve())
    # Source checkouts are not installed, so PYTHONPATH must point at src/.
    assert entry["env"]["PYTHONPATH"].endswith("src")


def test_build_opencode_config_shape(tmp_path):
    from darspack.mcp.prompt import build_opencode_config

    cfg = build_opencode_config(python_path="C:\\Python\\python.exe", library_path=tmp_path / "lib")
    entry = cfg["mcp"]["servers"]["darspack"]
    assert entry["type"] == "local"
    assert entry["command"][:3] == ["C:\\Python\\python.exe", "-m", "darspack.mcp"]
    assert entry["environment"]["PYTHONPATH"].endswith("src")
    # The old prompt put an `mcpServers` block in front of OpenCode users,
    # which OpenCode v2 silently ignores.
    assert "mcpServers" not in cfg


def test_resolve_launch_frozen_uses_bundled_exe(tmp_path, monkeypatch):
    from darspack.mcp.launch import SERVER_EXE_NAME, resolve_launch

    gui_exe = tmp_path / "DarsPack.exe"
    gui_exe.write_bytes(b"")
    server_exe = tmp_path / SERVER_EXE_NAME
    server_exe.write_bytes(b"")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(gui_exe))
    monkeypatch.setattr(sys, "argv", [str(gui_exe)])

    launch = resolve_launch(library_path=tmp_path / "lib")
    assert launch.mode == "frozen"
    assert launch.command == str(server_exe)
    assert launch.args == ["--library", str((tmp_path / "lib").resolve())]
    assert launch.env == {}  # frozen build resolves its own package
    assert launch.available


def test_resolve_launch_frozen_without_server_exe_is_explicit(tmp_path, monkeypatch):
    from darspack.mcp.prompt import build_agent_prompt
    from darspack.mcp.launch import resolve_launch

    gui_exe = tmp_path / "DarsPack.exe"
    gui_exe.write_bytes(b"")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(gui_exe))
    monkeypatch.setattr(sys, "argv", [str(gui_exe)])

    launch = resolve_launch(library_path=tmp_path / "lib")
    assert launch.mode == "unavailable"
    assert not launch.available
    # Never hand out a config that would just launch the GUI again.
    assert "DarsPack.exe" in launch.note

    prompt = build_agent_prompt(library_path=tmp_path / "lib")
    assert SERVER_EXE_NAME in prompt
    assert "mcpServers" not in prompt


def test_build_agent_prompt():
    from darspack.mcp.prompt import build_agent_prompt

    prompt = build_agent_prompt(library_path="D:/School/Lib", python_path="C:\\Python314\\python.exe")
    assert "# Connect to DarsPack MCP Server" in prompt
    assert "C:\\Python314\\python.exe" in prompt
    assert "claude mcp add darspack" in prompt
    assert f"{opencode_command()} mcp add darspack" in prompt
    assert "OpenCode" in prompt
    assert "Antigravity" in prompt
    assert "Hermes" in prompt
    assert "OpenClaw" in prompt
    assert "darspack_list_subjects" in prompt
    assert "darspack_classify_file" in prompt
    assert "Flag, never touch" in prompt
    # The agent is told how to verify the command before trusting it.
    assert "--selftest" in prompt
    assert "--print-config" in prompt
    assert "tool_count" in prompt
    # Headless promise, so nobody expects a window.
    assert "does **not** open" in prompt


def test_initialize_negotiates_protocol_and_sends_instructions(mcp_server):
    from darspack.mcp.server import SUPPORTED_PROTOCOL_VERSIONS

    for version in SUPPORTED_PROTOCOL_VERSIONS:
        resp = mcp_server.handle_request({
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": version, "capabilities": {}},
        })
        assert resp["result"]["protocolVersion"] == version

    resp = mcp_server.handle_request({
        "jsonrpc": "2.0", "id": 2, "method": "initialize",
        "params": {"protocolVersion": "1999-01-01", "capabilities": {}},
    })
    assert resp["result"]["protocolVersion"] == "2025-06-18"
    assert "darspack_get_stats" in resp["result"]["instructions"]
    # We advertise tools only; empty resource capabilities make clients probe.
    assert "resources" not in resp["result"]["capabilities"]


def test_optional_methods_answer_instead_of_erroring(mcp_server):
    for method, key in (
        ("resources/list", "resources"),
        ("resources/templates/list", "resourceTemplates"),
        ("prompts/list", "prompts"),
    ):
        resp = mcp_server.handle_request({"jsonrpc": "2.0", "id": 7, "method": method})
        assert resp["result"][key] == []
    assert mcp_server.handle_request({"jsonrpc": "2.0", "id": 8, "method": "logging/setLevel", "params": {"level": "info"}})["result"] == {}
    assert mcp_server.handle_request({"jsonrpc": "2.0", "id": 9, "method": "ping"})["result"] == {}
    # Unknown methods still get a proper JSON-RPC error.
    env = mcp_server.handle_request({"jsonrpc": "2.0", "id": 10, "method": "nope/nope"})
    assert env["error"]["code"] == -32601


def test_notifications_and_batches(mcp_server):
    assert mcp_server.handle_request({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
    batch = mcp_server.handle_request([
        {"jsonrpc": "2.0", "id": 1, "method": "ping"},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "ping"},
    ])
    assert [item["id"] for item in batch] == [1, 2]


def test_tools_list_marks_read_only_tools(mcp_server):
    resp = mcp_server.handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    by_name = {tool["name"]: tool for tool in resp["result"]["tools"]}
    assert by_name["darspack_search_files"]["annotations"] == {"readOnlyHint": True}
    assert by_name["darspack_get_stats"]["annotations"] == {"readOnlyHint": True}
    assert by_name["darspack_classify_file"]["annotations"] == \
        {"readOnlyHint": False, "destructiveHint": False}
    assert by_name["darspack_verify_package"]["annotations"] == \
        {"readOnlyHint": True}


def test_selftest_report_is_side_effect_free(tmp_path):
    from darspack.mcp.server import build_selftest_report

    library = tmp_path / "does_not_exist"
    report, code = build_selftest_report(library)
    assert code == 0
    assert report["ok"] is True
    assert report["tool_count"] == 16
    assert len(report["tools"]) == 16
    assert report["library_exists"] is False
    # A health check must not create the library it inspects.
    assert not library.exists()


def test_main_selftest_exit_code(capsysbinary, tmp_path):
    from darspack.mcp.server import main

    code = main(["--selftest", "--library", str(tmp_path / "lib")])
    out = capsysbinary.readouterr().out.decode("utf-8")
    report = json.loads(out)
    assert code == 0
    assert report["ok"] is True
    assert report["library"] == str((tmp_path / "lib").resolve())


def test_main_print_config_for_agents(capsysbinary, tmp_path):
    from darspack.mcp.server import main

    code = main(["--print-config", "--library", str(tmp_path / "lib")])
    out = capsysbinary.readouterr().out.decode("utf-8")
    config = json.loads(out)
    assert code == 0
    entry = config["mcpServers"]["darspack"]
    assert entry["args"][-1] == str((tmp_path / "lib").resolve())

    code = main(["--print-config", "--format", "opencode", "--library", str(tmp_path / "lib")])
    out = capsysbinary.readouterr().out.decode("utf-8")
    config = json.loads(out)
    assert code == 0
    assert config["mcp"]["servers"]["darspack"]["type"] == "local"


def test_mcp_import_does_not_load_qt():
    """The server runs inside an agent: importing it must not pull in Qt."""
    from darspack.mcp.launch import resolve_launch

    env = dict(os.environ)
    env.update(resolve_launch(library_path=Path.cwd() / "unused").env)
    probe = (
        "import sys, darspack.mcp; "
        "print('PySide6' in sys.modules, 'darspack.ui' in sys.modules)"
    )
    result = subprocess.run(
        [sys.executable, "-c", probe],
        capture_output=True, text=True, env=env, timeout=180,
        cwd=str(Path(__file__).resolve().parent),
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "False False"


def test_stdio_handshake_end_to_end(tmp_path):
    """What an MCP client actually does: spawn, initialize, list, call."""
    from darspack.core.library import Library
    from darspack.mcp.launch import resolve_launch

    Library(tmp_path / "lib").open().close()

    launch = resolve_launch(library_path=tmp_path / "lib", python_path=sys.executable)
    env = dict(os.environ)
    env.update(launch.env)
    proc = subprocess.Popen(
        launch.argv,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
    )

    def send(payload):
        proc.stdin.write((json.dumps(payload) + "\n").encode("utf-8"))
        proc.stdin.flush()

    def recv():
        line = proc.stdout.readline()
        assert line, proc.stderr.read().decode("utf-8", "replace")
        return json.loads(line.decode("utf-8"))

    try:
        send({"jsonrpc": "2.0", "id": 1, "method": "initialize",
              "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                         "clientInfo": {"name": "pytest", "version": "1"}}})
        init = recv()
        assert init["result"]["serverInfo"]["name"] == "darspack-mcp"
        assert init["result"]["protocolVersion"] == "2025-06-18"

        send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        send({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        assert len(recv()["result"]["tools"]) == 16

        send({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
              "params": {"name": "darspack_get_stats", "arguments": {}}})
        stats = json.loads(recv()["result"]["content"][0]["text"])
        assert stats["file_count"] == 0
    finally:
        proc.stdin.close()
        assert proc.wait(timeout=60) == 0


# --- Regression tests for the 2026-11-19 review (C1, M9, M13, M15, M16) ---

_REQ_ID = [1000]


def _call_tool(mcp_server, name, arguments):
    """Call one MCP tool and return the parsed JSON payload."""
    _REQ_ID[0] += 1
    resp = mcp_server.handle_request({
        "jsonrpc": "2.0", "id": _REQ_ID[0], "method": "tools/call",
        "params": {"name": name, "arguments": arguments},
    })
    return json.loads(resp["result"]["content"][0]["text"])


def _import_sample(mcp_server, tmp_path, name, content=None):
    f = tmp_path / name
    # Default content is unique per file name: identical bytes would be a
    # duplicate import instead of a fresh file.
    f.write_text(content if content is not None else f"متن نمونه برای آزمون {name}",
                 encoding="utf-8")
    res = _call_tool(mcp_server, "darspack_import_file", {"path": str(f)})
    assert res["status"] == "imported"
    return res["file_id"]


def _subject_names(mcp_server):
    return [s["name"] for s in _call_tool(mcp_server, "darspack_list_subjects", {})["subjects"]]


def test_classify_preserves_chapter_lesson_when_only_subject_given(mcp_server, tmp_path):
    """C1: classifying by subject only must not wipe chapter/lesson."""
    fid = _import_sample(mcp_server, tmp_path, "ch3.txt")
    res = _call_tool(mcp_server, "darspack_classify_file", {
        "file_id": fid, "subject": "ریاضی", "chapter": 3, "lesson": 2, "kind": "جزوه",
    })
    assert res["status"] == "success"

    # Second classify: subject only, no chapter/lesson keys at all.
    res = _call_tool(mcp_server, "darspack_classify_file", {
        "file_id": fid, "subject": "علوم تجربی",
    })
    assert res["status"] == "success"
    assert res["chapter"] == 3
    assert res["lesson"] == 2

    found = _call_tool(mcp_server, "darspack_search_files", {"subject": "علوم تجربی"})
    assert len(found["results"]) == 1
    assert found["results"][0]["chapter"] == 3
    assert found["results"][0]["lesson"] == 2


def test_classify_missing_file_creates_no_subject(mcp_server):
    """M16: a failed classify must not leave a junk subject behind."""
    res = _call_tool(mcp_server, "darspack_classify_file", {
        "file_id": 99999, "subject": "موضوع تازه و اشتباه",
    })
    assert "error" in res
    assert "موضوع تازه و اشتباه" not in _subject_names(mcp_server)


def test_classify_empty_subject_rejected_and_keeps_subject(mcp_server, tmp_path):
    """M16: an empty subject must not silently unclassify the file."""
    fid = _import_sample(mcp_server, tmp_path, "keep.txt")
    _call_tool(mcp_server, "darspack_classify_file", {
        "file_id": fid, "subject": "ریاضی", "chapter": 3,
    })

    for bad_subject in ("", "   "):
        res = _call_tool(mcp_server, "darspack_classify_file", {
            "file_id": fid, "subject": bad_subject,
        })
        assert "error" in res

    found = _call_tool(mcp_server, "darspack_search_files", {"subject": "ریاضی"})
    assert len(found["results"]) == 1
    assert found["results"][0]["chapter"] == 3


def test_classify_chapter_lesson_range_validated(mcp_server, tmp_path):
    """Chapter/lesson must be integers in the one range every editor
    accepts (1..999); 0 is the blank sentinel, never a stored value."""
    fid = _import_sample(mcp_server, tmp_path, "range.txt")
    _call_tool(mcp_server, "darspack_classify_file", {
        "file_id": fid, "subject": "ریاضی", "chapter": 3, "lesson": 2,
    })

    for bad in ({"chapter": 0}, {"chapter": 1000}, {"lesson": 0},
                {"lesson": 1000}, {"chapter": "3"}, {"lesson": 2.5}):
        args = {"file_id": fid, "subject": "ریاضی"}
        args.update(bad)
        res = _call_tool(mcp_server, "darspack_classify_file", args)
        assert "error" in res, bad

    # Boundaries are accepted, and the stored values survive the bad calls.
    res = _call_tool(mcp_server, "darspack_classify_file", {
        "file_id": fid, "subject": "ریاضی", "chapter": 999, "lesson": 1,
    })
    assert res["status"] == "success"
    assert res["chapter"] == 999
    assert res["lesson"] == 1


def test_search_unknown_subject_returns_empty_with_note(mcp_server, tmp_path):
    """M9: a subject filter that matches nothing must not search everything."""
    fid = _import_sample(mcp_server, tmp_path, "math.txt")
    _call_tool(mcp_server, "darspack_classify_file", {
        "file_id": fid, "subject": "ریاضی",
    })

    res = _call_tool(mcp_server, "darspack_search_files", {
        "query": "", "subject": "موضوعی که وجود ندارد",
    })
    assert res["results"] == []
    assert res["note"] == "subject not found"

    # The matching subject still finds the file.
    res = _call_tool(mcp_server, "darspack_search_files", {"subject": "ریاضی"})
    assert len(res["results"]) == 1


def test_batch_classify_survives_bad_item(mcp_server, tmp_path):
    """M13: one bad item must not abort the whole batch."""
    fid1 = _import_sample(mcp_server, tmp_path, "b1.txt")
    fid2 = _import_sample(mcp_server, tmp_path, "b2.txt")

    res = _call_tool(mcp_server, "darspack_batch_classify", {"items": [
        {"file_id": fid1, "subject": "ریاضی"},
        {"file_id": fid2, "subject": "ریاضی", "chapter": 0},  # invalid chapter
        {"file_id": 99999, "subject": "ریاضی"},  # missing file
        "not-an-object",
        {"file_id": fid2, "subject": "علوم تجربی", "chapter": 5},
    ]})
    assert res["processed"] == 5
    assert res["results"][0]["status"] == "success"
    assert "error" in res["results"][1]
    assert "error" in res["results"][2]
    assert "error" in res["results"][3]
    assert res["results"][4]["status"] == "success"

    # The good items actually took effect despite the bad ones.
    found = _call_tool(mcp_server, "darspack_search_files", {"subject": "علوم تجربی"})
    assert len(found["results"]) == 1
    assert found["results"][0]["chapter"] == 5


def test_limit_and_max_chars_clamped(mcp_server, tmp_path):
    """M15: negative/huge limit and max_chars must be clamped, not trusted."""
    from darspack.mcp.server import _clamp_int

    assert _clamp_int(-1, 20, 1, 200) == 1
    assert _clamp_int(0, 20, 1, 200) == 1
    assert _clamp_int(500, 20, 1, 200) == 200
    assert _clamp_int("abc", 20, 1, 200) == 20
    assert _clamp_int(None, 20, 1, 200) == 20
    assert _clamp_int(999999, 1500, 100, 10000) == 10000
    assert _clamp_int(5, 1500, 100, 10000) == 100

    fids = [_import_sample(mcp_server, tmp_path, f"f{i}.txt", content=f"file {i} " + "x" * 50) for i in range(3)]
    assert len(fids) == 3
    # A negative limit used to mean "unlimited" in SQLite (LIMIT -1);
    # now it clamps to the 1..200 range instead.
    res = _call_tool(mcp_server, "darspack_search_files", {"limit": -1})
    assert len(res["results"]) == 1
    res = _call_tool(mcp_server, "darspack_search_files", {"limit": 0})
    assert len(res["results"]) == 1
    res = _call_tool(mcp_server, "darspack_search_files", {"limit": 2})
    assert len(res["results"]) == 2
    res = _call_tool(mcp_server, "darspack_search_files", {"limit": 500})
    assert len(res["results"]) == 3

    # Preview clamps: a huge max_chars cannot dump more than 10_000 chars.
    fid = _import_sample(mcp_server, tmp_path, "big2.txt", content="متن طولانی " * 3000)
    preview = _call_tool(mcp_server, "darspack_preview_file", {
        "file_id": fid, "max_chars": 999999,
    })
    assert len(preview["preview"]) <= 10000 + len("\n... [truncated]")
    # A tiny max_chars is raised to the 100-char floor.
    preview = _call_tool(mcp_server, "darspack_preview_file", {
        "file_id": fid, "max_chars": 5,
    })
    assert len(preview["preview"]) <= 100 + len("\n... [truncated]")


def test_preview_large_pdf_does_not_read_whole_file(tmp_path):
    """M15: the PDF extractor must stop reading after MAX_PDF_BYTES."""
    import zlib

    from darspack.mcp.extractor import MAX_PDF_BYTES, extract_preview

    stream = b"stream\n" + zlib.compress(b"(Hello from the stream) Tj") + b"\nendstream"

    small = tmp_path / "small.pdf"
    small.write_bytes(b"%PDF-1.4\n" + stream)
    assert "Hello from the stream" in extract_preview(small)

    # Same stream, but buried past the read cap behind 9 MiB of padding.
    big = tmp_path / "big.pdf"
    big.write_bytes(b"A" * (MAX_PDF_BYTES + 1024 * 1024) + stream)
    assert "Hello from the stream" not in extract_preview(big)


# --- gap coverage: launch/config surface, prompt, extractor, stdio loop ---


def test_mcp_launch_properties_and_formats():
    launch = McpLaunch(command="C:/Python314/python.exe",
                       args=["-m", "darspack.mcp", "--library", "D:/X"],
                       env={"PYTHONPATH": "C:/repo/src"}, mode="python")
    assert launch.available
    assert launch.argv == ["C:/Python314/python.exe", "-m", "darspack.mcp",
                           "--library", "D:/X"]
    assert "C:/Python314/python.exe -m darspack.mcp" in launch.command_line()
    assert launch.selftest_line().endswith("--selftest")
    entry = launch.to_mcp_server()
    assert entry["command"] == "C:/Python314/python.exe"
    assert entry["args"][0] == "-m"
    assert entry["env"] == {"PYTHONPATH": "C:/repo/src"}
    oc = launch.to_opencode_server()
    assert oc["type"] == "local" and isinstance(oc["command"], list)
    assert McpLaunch(command="", mode="unavailable").available is False


def test_mcp_launch_quote_and_config_json():
    from darspack.mcp.launch import _quote, config_json
    assert _quote("plain") == "plain"
    assert _quote("a b") == '"a b"'
    assert _quote('with "quote') == '"with "quote"'
    cfg = config_json({"k": "فارسی"})
    assert json.loads(cfg) == {"k": "فارسی"}
    assert "فارسی" in cfg  # ensure_ascii=False: Persian is not escaped


def test_mcp_launch_resolve_library_path():
    assert isinstance(DEFAULT_LIBRARY_PATH, Path)
    assert resolve_library_path("D:/School/Lib") == \
        Path("D:/School/Lib").resolve()


def test_build_selftest_command_ends_with_the_flag():
    # (the config-shape assertions of the old
    # test_mcp_launch_build_configs_describe_the_launch live in
    # test_build_mcp_config_python_mode / test_build_opencode_config_shape)
    assert build_selftest_command(
        library_path="D:/School/Lib").endswith("--selftest")


def test_mcp_build_minimal_prompt():
    from darspack.mcp.prompt import build_minimal_prompt
    prompt = build_minimal_prompt(library_path="D:/School/Lib")
    assert prompt.startswith("Register this local MCP server")
    assert "darspack" in prompt and "--selftest" in prompt


def test_extractor_plain_text_truncates_with_notice(tmp_path):
    from darspack.mcp.extractor import _extract_plain_text
    f = tmp_path / "فایل.txt"
    f.write_text("سطر اول\nسطر دوم\n" + "x" * 200, encoding="utf-8")
    out = _extract_plain_text(f, max_chars=10)
    assert out.startswith("سطر اول")
    assert out.endswith("\n... [truncated]")


def test_extractor_pdf_text_from_stream(tmp_path):
    import zlib
    from darspack.mcp.extractor import _extract_pdf_text
    f = tmp_path / "ریاضی.pdf"
    f.write_bytes(b"%PDF-1.4\n" + b"stream\n"
                  + zlib.compress(b"(Hello PDF) Tj") + b"\nendstream")
    assert _extract_pdf_text(f, 2000) == "Hello PDF"


def test_extractor_pdf_without_text_reports_no_text(tmp_path):
    from darspack.mcp.extractor import _extract_pdf_text
    f = tmp_path / "خالی.pdf"
    f.write_bytes(b"%PDF-1.4\n")
    result = _extract_pdf_text(f, 2000)
    assert "[PDF:" in result and "No plain text stream extracted" in result


def test_stderr_only_stream_forwards_and_swallows():
    from darspack.mcp.server import _StderrOnlyStream
    sink = []

    class _Sink:
        def write(self, text):
            sink.append(text)
            return len(text)

        def flush(self):
            pass

    s = _StderrOnlyStream(_Sink())
    assert s.write("hello") == 5
    assert sink == ["hello"]
    assert s.isatty() is False
    s.flush()


def test_run_stdio_server_answers_and_exits_on_eof(tmp_path, monkeypatch):
    import io
    from darspack.mcp.server import run_stdio_server
    stdin_buf = io.BytesIO(b'{"jsonrpc": "2.0", "id": 1, "method": "ping"}\n')
    stdout_buf = io.BytesIO()

    class _FakeIn:
        buffer = stdin_buf

    class _FakeOut:
        buffer = stdout_buf

    monkeypatch.setattr(sys, "stdin", _FakeIn())
    monkeypatch.setattr(sys, "stdout", _FakeOut())
    run_stdio_server(str(tmp_path / "lib"))
    stdout_buf.seek(0)
    responses = [json.loads(line)
                 for line in stdout_buf.read().splitlines() if line.strip()]
    assert len(responses) == 1
    assert responses[0]["id"] == 1
    assert responses[0]["jsonrpc"] == "2.0"
    assert responses[0]["result"] == {}


def test_main_stdio_returns_zero_on_eof(tmp_path, monkeypatch):
    import io
    from darspack.mcp.server import main
    stdin_buf = io.BytesIO(b"")
    stdout_buf = io.BytesIO()

    class _FakeIn:
        buffer = stdin_buf

    class _FakeOut:
        buffer = stdout_buf

    monkeypatch.setattr(sys, "stdin", _FakeIn())
    monkeypatch.setattr(sys, "stdout", _FakeOut())
    assert main([str(tmp_path / "lib")]) == 0
    assert stdout_buf.getvalue() == b""


def test_mcp_rejects_malformed_requests_and_bad_tool_args(tmp_path):
    from darspack.core.importer import import_file
    from darspack.core.library import Library
    from darspack.mcp.server import DarsPackMcpServer

    with Library(tmp_path / "lib") as lib:
        src = tmp_path / "جزوه تست.pdf"
        src.write_bytes(b"mcp-test")
        res = import_file(lib, src)
        fid = res.file_id

    srv = DarsPackMcpServer(str(tmp_path / "lib"))
    try:
        r_scalar = srv.handle_request(123)
        assert r_scalar["error"]["code"] == -32600

        r_batch = srv.handle_request([None, {"jsonrpc": "2.0", "id": 7, "method": "ping"}])
        assert len(r_batch) == 2
        assert r_batch[0]["error"]["code"] == -32600
        assert r_batch[1]["result"] == {}

        r_bad_params = srv.handle_request({"jsonrpc": "2.0", "id": 8, "method": "tools/call", "params": "bad"})
        assert r_bad_params["error"]["code"] == -32602

        # String tags must not be iterated char-by-char; bad kind rejected; punctuation tags ignored
        bad_tags = srv.tool_classify_file({"file_id": fid, "subject": "ریاضی", "tags": "امتحان"})
        assert "error" in bad_tags
        bad_kind = srv.tool_classify_file({"file_id": fid, "subject": "ریاضی", "kind": "badkind"})
        assert "error" in bad_kind

        ok = srv.tool_classify_file({"file_id": fid, "subject": "ریاضی", "tags": ["---", "امتحان"]})
        assert ok["status"] == "success"
        null_tags = srv.lib.conn.execute(
            "SELECT COUNT(*) c FROM file_tags WHERE tag_id IS NULL").fetchone()["c"]
        assert null_tags == 0
    finally:
        srv.close()


def test_extractor_handles_utf8_bom_and_large_text_boundary(tmp_path):
    from darspack.mcp import extractor

    bom_file = tmp_path / "bom.txt"
    bom_file.write_bytes(b"\xef\xbb\xbf" + "سلام درس‌پک".encode("utf-8"))
    out_bom = extractor.extract_preview(bom_file)
    assert not out_bom.startswith("\ufeff")
    assert "سلام درس‌پک" in out_bom

    # 2-byte UTF-8 Persian letter split right on MAX_TEXT_BYTES boundary
    chunk = ("س" * 600_000).encode("utf-8")
    big_txt = tmp_path / "big.txt"
    big_txt.write_bytes(b"a" + chunk)  # shifts alignment across 1 MB boundary
    out_big = extractor.extract_preview(big_txt, max_chars=200)
    assert out_big.startswith("aس")
    assert "[truncated]" in out_big


# --- crash-audit regressions (2026-11-28) -----------------------------------

def test_tools_call_with_non_string_name_is_an_error_not_a_crash(mcp_server):
    # {"name": ["x"]} used to raise TypeError on the dict membership test
    # OUTSIDE the per-tool guard, killing the whole server process — i.e.
    # the agent connection — on one malformed message.
    req = {"jsonrpc": "2.0", "id": 9, "method": "tools/call",
           "params": {"name": ["x"], "arguments": {}}}
    resp = mcp_server.handle_request(req)
    assert resp["id"] == 9
    assert resp["error"]["code"] == -32601

    req_obj = {"jsonrpc": "2.0", "id": 10, "method": "tools/call",
               "params": {"name": {"a": 1}}}
    resp = mcp_server.handle_request(req_obj)
    assert resp["error"]["code"] == -32601


def test_run_stdio_server_answers_parse_errors_and_bom(tmp_path, monkeypatch):
    import io
    from darspack.mcp.server import run_stdio_server

    # A corrupted line used to be silently skipped: the client hangs
    # forever waiting for a reply it thinks it already got. And an
    # utf-8-sig first line (BOM) failed json.loads the same way.
    stdin_buf = io.BytesIO(
        b"{this is not json\n"
        b"\xef\xbb\xbf{\"jsonrpc\": \"2.0\", \"id\": 1, \"method\": \"ping\"}\n")
    stdout_buf = io.BytesIO()

    class _FakeIn:
        buffer = stdin_buf

    class _FakeOut:
        buffer = stdout_buf

    monkeypatch.setattr(sys, "stdin", _FakeIn())
    monkeypatch.setattr(sys, "stdout", _FakeOut())
    run_stdio_server(str(tmp_path / "lib"))
    stdout_buf.seek(0)
    responses = [json.loads(line)
                 for line in stdout_buf.read().splitlines() if line.strip()]
    assert len(responses) == 2
    assert responses[0]["id"] is None
    assert responses[0]["error"]["code"] == -32700
    assert responses[1]["id"] == 1          # the BOM-prefixed ping answered
    assert responses[1]["result"] == {}


def test_run_stdio_server_bails_out_without_pipes(tmp_path, monkeypatch):
    # Launched under pythonw (or with closed pipes), sys.stdin/stdout are
    # None: the old code died with AttributeError before producing any
    # diagnostic. Now it explains itself on stderr and exits.
    import io
    from darspack.mcp.server import run_stdio_server

    monkeypatch.setattr(sys, "stdin", None)
    monkeypatch.setattr(sys, "stdout", io.StringIO())
    stderr_buf = io.StringIO()
    monkeypatch.setattr(sys, "stderr", stderr_buf)
    assert run_stdio_server(str(tmp_path / "lib")) == 2
    assert "stdin" in stderr_buf.getvalue()


# --- dispatch edge cases: unknown tools, bad arguments, failing handlers -----

def _call(server, name, arguments, req_id=99):
    resp = server.handle_request({
        "jsonrpc": "2.0", "id": req_id, "method": "tools/call",
        "params": {"name": name, "arguments": arguments},
    })
    return json.loads(resp["result"]["content"][0]["text"])


def test_mcp_unknown_tool_is_minus_32601(mcp_server):
    # the -32601 test for unknown METHODS exists; an unknown TOOL name
    # inside a valid tools/call is its own branch
    resp = mcp_server.handle_request({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "darspack_nope", "arguments": {}},
    })
    assert resp["error"]["code"] == -32601
    assert "darspack_nope" in resp["error"]["message"]


def test_mcp_non_dict_arguments_is_minus_32602(mcp_server):
    # arguments is required to be an object — a list or string is a
    # params-level error, distinct from bad values INSIDE the dict
    for bad in ([1, 2], "file_id", 42):
        resp = mcp_server.handle_request({
            "jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": "darspack_preview_file", "arguments": bad},
        })
        assert resp["error"]["code"] == -32602, bad


def test_mcp_batch_of_only_notifications_returns_none(mcp_server):
    # notifications never get replies; a batch holding only them answers
    # nothing at all (the stdio loop must not write an empty response)
    batch = [
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "method": "ping"},
    ]
    assert mcp_server.handle_request(batch) is None


def test_mcp_handler_exception_becomes_is_error_envelope(mcp_server):
    """A tool handler that RAISES (not returns an error dict) must come
    back as a JSON-RPC result with isError=True — the server never dies
    on one bad call."""
    resp = mcp_server.handle_request({
        "jsonrpc": "2.0", "id": 3, "method": "tools/call",
        "params": {"name": "darspack_restore_trash_file",
                   "arguments": {"trash_name": "ghost.pdf"}},
    })
    result = resp["result"]
    assert result["isError"] is True
    assert "error" in json.loads(result["content"][0]["text"])


# --- per-tool validation branches ---------------------------------------------

def test_mcp_add_subject_empty_name_is_rejected(mcp_server):
    assert _call(mcp_server, "darspack_add_subject", {"name": "   "}) == \
        {"error": "Subject name cannot be empty"}
    assert _call(mcp_server, "darspack_add_subject", {}) == \
        {"error": "Subject name cannot be empty"}


def test_mcp_preview_file_id_validation(mcp_server, tmp_path):
    # bool is not an id, junk strings are not ids, unknown ids are "not found"
    sample = tmp_path / "s.txt"
    sample.write_text("سلام", encoding="utf-8")
    res = _call(mcp_server, "darspack_import_file",
                {"path": str(sample)})
    fid = res["file_id"]
    for bad, why in ((True, "bool"), ("abc", "junk"), (None, "none")):
        out = _call(mcp_server, "darspack_preview_file", {"file_id": bad})
        assert out == {"error": "file_id is required and must be an integer"}, why
    out = _call(mcp_server, "darspack_preview_file", {"file_id": 999999})
    assert "not found" in out["error"]
    out = _call(mcp_server, "darspack_preview_file", {"file_id": fid})
    assert out["id"] == fid and "سلام" in out["preview"]


def test_mcp_trash_file_id_validation_and_missing_row(mcp_server):
    assert _call(mcp_server, "darspack_trash_file",
                 {"file_id": True}) == \
        {"error": "file_id is required and must be an integer"}
    # a well-formed int whose row is gone raises inside move_to_trash —
    # the handler wraps it into the isError envelope
    resp = mcp_server.handle_request({
        "jsonrpc": "2.0", "id": 5, "method": "tools/call",
        "params": {"name": "darspack_trash_file", "arguments": {"file_id": 424242}},
    })
    assert resp["result"]["isError"] is True


def test_mcp_restore_trash_name_validation(mcp_server):
    for bad in (None, "", "   ", 5):
        out = _call(mcp_server, "darspack_restore_trash_file",
                    {"trash_name": bad})
        assert out == {"error": "trash_name is required and must be a "
                               "non-empty string"}, bad


def test_mcp_batch_classify_items_validation(mcp_server):
    out = _call(mcp_server, "darspack_batch_classify", {"items": None})
    assert out == {"processed": 0, "results": []}
    out = _call(mcp_server, "darspack_batch_classify",
                {"items": "not-a-list"})
    assert out == {"error": "items must be a list"}
    out = _call(mcp_server, "darspack_batch_classify", {"items": ["junk"]})
    assert out["processed"] == 1
    assert out["results"][0]["error"] == "Each batch item must be an object"


def test_mcp_export_package_validations(mcp_server, tmp_path):
    err_ids = {"error": "file_ids must be a list of integers"}
    assert _call(mcp_server, "darspack_export_package",
                 {"file_ids": 5, "output_path": "x.zip"}) == err_ids
    out = _call(mcp_server, "darspack_export_package",
                {"file_ids": [True], "output_path": "x.zip"})
    assert out == {"error": "file_ids must contain integers"}
    out = _call(mcp_server, "darspack_export_package",
                {"file_ids": ["abc"], "output_path": "x.zip"})
    assert out == {"error": "file_ids must contain integers"}
    out = _call(mcp_server, "darspack_export_package",
                {"file_ids": [], "output_path": "x.zip"})
    assert out == {"error": "file_ids cannot be empty"}
    out = _call(mcp_server, "darspack_export_package",
                {"file_ids": [1], "output_path": "   "})
    assert out == {"error": "output_path is required"}
    out = _call(mcp_server, "darspack_export_package",
                {"file_ids": [1]})
    assert out == {"error": "output_path is required"}


def test_mcp_verify_package_path_validation(mcp_server):
    out = _call(mcp_server, "darspack_verify_package", {"package_path": "  "})
    assert out == {"error": "package_path is required"}
    out = _call(mcp_server, "darspack_verify_package",
                {"package_path": str(tmp_path_factory() / "no.zip")})
    assert out["error"].startswith("Package file not found")


def tmp_path_factory():
    import tempfile
    return Path(tempfile.mkdtemp())


def test_mcp_import_keep_duplicate_passthrough(mcp_server, tmp_path):
    # the MCP import tool exposes keep_duplicate exactly like the desktop
    a = tmp_path / "a.txt"
    a.write_text("same", encoding="utf-8")
    b = tmp_path / "b.txt"
    b.write_text("same", encoding="utf-8")
    first = _call(mcp_server, "darspack_import_file", {"path": str(a)})
    assert first["status"] == "imported"
    second = _call(mcp_server, "darspack_import_file", {"path": str(b)})
    assert second["status"] == "duplicate"
    kept = _call(mcp_server, "darspack_import_file",
                 {"path": str(b), "keep_duplicate": True})
    assert kept["status"] == "imported" and kept["file_id"] is not None


def test_mcp_backup_library_tool(mcp_server, tmp_path):
    """The backup tool was never covered: it defaults the output dir,
    creates it, writes the ZIP and logs mcp_backup."""
    out_dir = tmp_path / "backups"
    out = _call(mcp_server, "darspack_backup_library",
                {"output_dir": str(out_dir)})
    assert out["status"] == "success"
    assert out["file_count"] == 0 and out["missing_count"] == 0
    zips = list(out_dir.glob("darspack-backup-*.zip"))
    assert len(zips) == 1
    log = mcp_server.lib.conn.execute(
        "SELECT detail FROM activity_log WHERE action='mcp_backup'").fetchone()
    assert log is not None and zips[0].name in log["detail"]


def test_mcp_check_duplicates_with_real_groups(mcp_server, tmp_path):
    # the tool was only ever tested on an empty library; plant a real
    # duplicate pair and a version conflict and check the serialized shapes
    for i, (name, data) in enumerate((("dup a.pdf", b"same"),
                                      ("dup b.pdf", b"same"),
                                      ("conflict.pdf", b"v1"),
                                      ("conflict.pdf", b"v2"))):
        p = tmp_path / f"src{i}.bin"
        p.write_bytes(data)
        # keep_duplicate for the twin: the tool must still import it so the
        # R1 group exists to be serialized
        res = _call(mcp_server, "darspack_import_file",
                    {"path": str(p), "keep_duplicate": i == 1})
        fid = res["file_id"]
        _call(mcp_server, "darspack_classify_file",
              {"file_id": fid, "subject": "ریاضی"})
        # fix up the names the importer kept from the tmp file
        mcp_server.lib.conn.execute(
            "UPDATE files SET original_name=?, name_norm=? WHERE id=?",
            (name, name, fid))
    mcp_server.lib.conn.commit()
    out = _call(mcp_server, "darspack_check_duplicates", {})
    assert len(out["exact_duplicates"]) == 1
    assert {f["original_name"] for f in
            out["exact_duplicates"][0]["files"]} == {"dup a.pdf", "dup b.pdf"}
    assert len(out["version_conflicts"]) == 1
    assert out["version_conflicts"][0]["label"] == "نسخه‌های متفاوت با نام یکسان"


# --- library resolution without an explicit path ------------------------------

def test_mcp_resolve_library_path_env_settings_and_fallback(monkeypatch, tmp_path):
    """_resolve_library_path has three sources in order: the DARSPACK_LIBRARY
    env var, settings.json in the default library folder, then the default
    itself. A corrupt settings.json must behave like a missing one."""
    import darspack.mcp.server as mcp_mod

    fake_default = tmp_path / "default-lib"
    monkeypatch.setattr(mcp_mod, "DEFAULT_LIBRARY_PATH", fake_default)
    monkeypatch.delenv("DARSPACK_LIBRARY", raising=False)

    # no env, no settings → the default
    assert DarsPackMcpServer()._resolve_library_path() == fake_default

    # settings.json wins when present
    fake_default.mkdir()
    (fake_default / "settings.json").write_text(
        json.dumps({"library": str(tmp_path / "from-settings")}),
        encoding="utf-8")
    assert DarsPackMcpServer()._resolve_library_path() == \
        tmp_path / "from-settings"

    # a corrupt settings.json falls back instead of crashing the launch
    (fake_default / "settings.json").write_text("{broken", encoding="utf-8")
    assert DarsPackMcpServer()._resolve_library_path() == fake_default

    # the env var beats everything
    monkeypatch.setenv("DARSPACK_LIBRARY", str(tmp_path / "from-env"))
    assert DarsPackMcpServer()._resolve_library_path() == tmp_path / "from-env"


# --- extractor branches ---------------------------------------------------------

def test_extractor_missing_file_and_unknown_suffix(tmp_path):
    from darspack.mcp.extractor import extract_preview
    out = extract_preview(tmp_path / "ghost.txt")
    assert out.startswith("[Error: File not found")
    img = tmp_path / "notes.png"
    img.write_bytes(b"\x89PNG fake")
    out = extract_preview(img)
    assert "[File: notes.png, Type: .png, Size:" in out
    assert "not supported" in out


def test_extractor_cp1256_arabic_bytes(tmp_path):
    # a file saved by an old Windows editor in codepage 1256 still previews
    # (note: Arabic ي — the Persian ی has no cp1256 mapping at all)
    from darspack.mcp.extractor import extract_preview
    p = tmp_path / "old.txt"
    p.write_bytes("الرياضي".encode("cp1256"))
    out = extract_preview(p)
    assert "الرياضي" in out


def test_extractor_latin1_last_resort(tmp_path):
    # 0x81 is undefined in cp1256 but valid latin-1: the last codec must
    # catch it instead of giving up
    from darspack.mcp.extractor import extract_preview
    p = tmp_path / "odd.txt"
    p.write_bytes(b"caf\xe9 \x81 note")
    out = extract_preview(p)
    assert "[Error" not in out
    assert "caf" in out


def test_extractor_pdf_tj_array_and_undecompressed_stream(tmp_path):
    """PDF text also arrives as an array operator `[(A) 10 (B)] TJ`, and a
    stream that fails zlib decompression is scanned raw — both paths."""
    import zlib as _zlib
    from darspack.mcp.extractor import extract_preview
    payload = b"[(Hello) 10 (World)] TJ"
    pdf = (b"%PDF-1.4\nstream\n" + _zlib.compress(payload) +
           b"\nendstream\nstream\n(plain) Tj junk not-zlib\nendstream\n")
    p = tmp_path / "arr.pdf"
    p.write_bytes(pdf)
    out = extract_preview(p)
    assert "Hello" in out and "World" in out
    assert "plain" in out                   # from the undecompressed stream


# --- launch helpers: env sanitising and server-exe discovery -------------------

def test_env_with_env_substitution_returns_a_copy():
    from darspack.mcp.launch import _env_with_env_substitution

    env = {"PYTHONPATH": "C:/x/src"}
    out = _env_with_env_substitution(env)
    assert out == env and out is not env


def test_package_parent_is_the_importable_root():
    from darspack.mcp.launch import _package_parent

    parent = _package_parent()
    assert parent is not None
    assert (parent / "darspack").is_dir()


def test_resolve_library_path_defaults_to_the_default_library():
    from darspack.mcp.launch import DEFAULT_LIBRARY_PATH, resolve_library_path

    assert resolve_library_path() == DEFAULT_LIBRARY_PATH.resolve()


def test_find_server_exe_next_to_the_interpreter(tmp_path, monkeypatch):
    import darspack.mcp.launch as launch_mod

    app_dir = tmp_path / "app"
    app_dir.mkdir()
    gui = app_dir / "DarsPack.exe"
    gui.write_bytes(b"")
    server_exe = app_dir / launch_mod.SERVER_EXE_NAME
    server_exe.write_bytes(b"")
    monkeypatch.setattr(launch_mod.sys, "executable", str(gui))
    monkeypatch.setattr(launch_mod.sys, "argv", [str(gui)])
    monkeypatch.delattr(launch_mod.sys, "_MEIPASS", raising=False)
    assert launch_mod._find_server_exe() == server_exe


def test_find_server_exe_falls_back_to_meipass_then_none(tmp_path, monkeypatch):
    import darspack.mcp.launch as launch_mod

    app_dir = tmp_path / "app"
    app_dir.mkdir()
    gui = app_dir / "DarsPack.exe"
    gui.write_bytes(b"")
    monkeypatch.setattr(launch_mod.sys, "executable", str(gui))
    monkeypatch.setattr(launch_mod.sys, "argv", [str(gui)])
    monkeypatch.delattr(launch_mod.sys, "_MEIPASS", raising=False)
    assert launch_mod._find_server_exe() is None      # nothing bundled

    unpacked = tmp_path / "meipass"
    unpacked.mkdir()
    bundled = unpacked / launch_mod.SERVER_EXE_NAME
    bundled.write_bytes(b"")
    monkeypatch.setattr(launch_mod.sys, "_MEIPASS", str(unpacked),
                        raising=False)
    assert launch_mod._find_server_exe() == bundled


# --- tool bounds, validation, disclosure -------------------------------------


def _tags_of(server, fid):
    rows = server.lib.conn.execute(
        "SELECT t.name FROM tags t JOIN file_tags ft ON ft.tag_id=t.id "
        "WHERE ft.file_id=? ORDER BY t.name", (fid,)).fetchall()
    return [r[0] for r in rows]


def _tool_call(server, name, arguments, req_id=501):
    return server.handle_request({
        "jsonrpc": "2.0", "id": req_id, "method": "tools/call",
        "params": {"name": name, "arguments": arguments},
    })


def _tool_payload(server, name, arguments):
    resp = _tool_call(server, name, arguments)
    return json.loads(resp["result"]["content"][0]["text"])


def test_uninitialised_library_is_a_clear_error_and_creates_nothing(tmp_path):
    fresh = tmp_path / "fresh-lib"
    server = DarsPackMcpServer(fresh)
    try:
        resp = _tool_call(server, "darspack_get_stats", {})
        payload = json.loads(resp["result"]["content"][0]["text"])
        assert "error" in payload
        assert "not initialised" in payload["error"]
        assert "desktop app" in payload["error"]
        assert resp["result"].get("isError") is True
    finally:
        server.close()
    assert not fresh.exists()


def test_empty_catalog_file_is_not_seeded(tmp_path):
    import sqlite3

    root = tmp_path / "empty-lib"
    root.mkdir()
    (root / "catalog.db").write_bytes(b"")
    server = DarsPackMcpServer(root)
    try:
        payload = _tool_payload(server, "darspack_list_subjects", {})
        assert "not initialised" in payload.get("error", "")
    finally:
        server.close()
    conn = sqlite3.connect(root / "catalog.db")
    try:
        tables = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    finally:
        conn.close()
    assert tables == []


def test_batch_of_many_write_calls_is_refused_without_transactions(mcp_server, tmp_path):
    fid = _import_sample(mcp_server, tmp_path, "batch-write.txt")
    batch = [{
        "jsonrpc": "2.0", "id": i + 1, "method": "tools/call",
        "params": {"name": "darspack_classify_file",
                   "arguments": {"file_id": fid, "subject": "ریاضی"}},
    } for i in range(100)]
    resp = mcp_server.handle_request(batch)
    assert isinstance(resp, dict)
    assert "error" in resp
    assert _subject_names(mcp_server) == []
    unclassified = _tool_payload(mcp_server, "darspack_get_unclassified_files", {})
    assert any(f["id"] == fid for f in unclassified["files"])


def test_batch_mixing_one_write_and_one_read_call_is_refused(mcp_server, tmp_path):
    fid = _import_sample(mcp_server, tmp_path, "batch-mixed.txt")
    resp = mcp_server.handle_request([
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
         "params": {"name": "darspack_classify_file",
                    "arguments": {"file_id": fid, "subject": "ریاضی"}}},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
         "params": {"name": "darspack_get_stats", "arguments": {}}},
    ])
    assert isinstance(resp, dict) and "error" in resp
    assert _subject_names(mcp_server) == []


def test_batch_over_read_cap_is_refused_and_small_read_batch_works(mcp_server):
    over = [{
        "jsonrpc": "2.0", "id": i + 1, "method": "tools/call",
        "params": {"name": "darspack_get_stats", "arguments": {}},
    } for i in range(21)]
    resp = mcp_server.handle_request(over)
    assert isinstance(resp, dict) and "error" in resp

    small = mcp_server.handle_request([
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
         "params": {"name": "darspack_get_stats", "arguments": {}}},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
         "params": {"name": "darspack_list_subjects", "arguments": {}}},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
         "params": {"name": "darspack_search_files", "arguments": {}}},
    ])
    assert isinstance(small, list) and len(small) == 3
    assert all("result" in item for item in small)


def test_single_write_call_in_a_batch_with_max_items_still_works(mcp_server, tmp_path):
    fid = _import_sample(mcp_server, tmp_path, "batch-max.txt")
    items = [{"file_id": fid, "subject": "ریاضی"} for _ in range(200)]
    resp = mcp_server.handle_request([{
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "darspack_batch_classify",
                   "arguments": {"items": items}},
    }])
    assert isinstance(resp, list) and len(resp) == 1
    payload = json.loads(resp[0]["result"]["content"][0]["text"])
    assert payload["processed"] == 200
    assert all(r.get("status") == "success" for r in payload["results"])


def test_add_subject_diacritic_only_name_is_an_error(mcp_server):
    res = _tool_payload(mcp_server, "darspack_add_subject",
                        {"name": "ًٌّ"})
    assert "error" in res
    assert res.get("id") is None
    assert _subject_names(mcp_server) == []


def test_subject_tag_and_year_lengths_follow_core_caps(mcp_server, tmp_path):
    resp = _tool_call(mcp_server, "darspack_add_subject", {"name": "س" * 121})
    assert "isError" not in resp["result"]
    too_long_subject = json.loads(resp["result"]["content"][0]["text"])
    assert "error" in too_long_subject
    ok_subject = _tool_payload(
        mcp_server, "darspack_add_subject", {"name": "س" * 120})
    assert ok_subject.get("status") == "ok"

    fid = _import_sample(mcp_server, tmp_path, "caps.txt")
    res = _tool_payload(mcp_server, "darspack_classify_file", {
        "file_id": fid, "subject": "ریاضی", "tags": ["ت" * 65]})
    assert "error" in res
    res = _tool_payload(mcp_server, "darspack_classify_file", {
        "file_id": fid, "subject": "ریاضی", "note": "ن" * 2001})
    assert "error" in res
    res = _tool_payload(mcp_server, "darspack_classify_file", {
        "file_id": fid, "subject": "ریاضی", "school_year": "۱" * 65})
    assert "error" in res
    res = _tool_payload(mcp_server, "darspack_classify_file", {
        "file_id": fid, "subject": "ریاضی",
        "tags": [f"برچسب{i}" for i in range(51)]})
    assert "error" in res


def test_classify_tags_absent_keeps_empty_clears_list_replaces(mcp_server, tmp_path):
    fid = _import_sample(mcp_server, tmp_path, "tags-flow.txt")
    _tool_payload(mcp_server, "darspack_classify_file", {
        "file_id": fid, "subject": "ریاضی", "chapter": 3,
        "tags": ["نهم", "نهایی"]})
    assert _tags_of(mcp_server, fid) == ["نهایی", "نهم"]

    _tool_payload(mcp_server, "darspack_classify_file", {
        "file_id": fid, "subject": "علوم تجربی"})
    assert _tags_of(mcp_server, fid) == ["نهایی", "نهم"]

    _tool_payload(mcp_server, "darspack_classify_file", {
        "file_id": fid, "subject": "علوم تجربی", "tags": []})
    assert _tags_of(mcp_server, fid) == []

    _tool_payload(mcp_server, "darspack_classify_file", {
        "file_id": fid, "subject": "علوم تجربی", "tags": ["فصل سوم"]})
    assert _tags_of(mcp_server, fid) == ["فصل سوم"]


def test_classify_diacritic_subject_changes_nothing_and_says_so(mcp_server, tmp_path):
    fid = _import_sample(mcp_server, tmp_path, "diacritic.txt")
    _tool_payload(mcp_server, "darspack_classify_file", {
        "file_id": fid, "subject": "ریاضی", "chapter": 3})
    res = _tool_payload(mcp_server, "darspack_classify_file", {
        "file_id": fid, "subject": "ًٌّ", "chapter": 5})
    assert res.get("subject_applied") is False
    assert res.get("subject") == "ریاضی"
    assert "subject" not in res.get("applied", [])
    found = _tool_payload(mcp_server, "darspack_search_files",
                          {"subject": "ریاضی"})
    assert len(found["results"]) == 1
    assert found["results"][0]["chapter"] == 5


def test_classify_does_not_revert_a_concurrent_edit(mcp_server, tmp_path, monkeypatch):
    from darspack.core import db as core_db

    fid = _import_sample(mcp_server, tmp_path, "concurrent.txt")
    _tool_payload(mcp_server, "darspack_classify_file", {
        "file_id": fid, "subject": "علوم تجربی", "chapter": 3, "kind": "جزوه"})
    original = core_db.get_or_create
    state = {"done": False}

    def racing_create(conn, table, name):
        result = original(conn, table, name)
        if table == "subjects" and not state["done"]:
            state["done"] = True
            conn.execute(
                "UPDATE files SET chapter=9, kind='کاربرگ' WHERE id=?", (fid,))
        return result

    monkeypatch.setattr(core_db, "get_or_create", racing_create)
    res = _tool_payload(mcp_server, "darspack_classify_file", {
        "file_id": fid, "subject": "ریاضی"})
    monkeypatch.undo()
    assert res.get("status") == "success"
    row = mcp_server.lib.conn.execute(
        "SELECT chapter, kind FROM files WHERE id=?", (fid,)).fetchone()
    assert row["chapter"] == 9
    assert row["kind"] == "کاربرگ"


def test_destructive_hints_cover_import_export_and_backup(mcp_server):
    resp = mcp_server.handle_request(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    by_name = {tool["name"]: tool for tool in resp["result"]["tools"]}
    for name in ("darspack_import_file", "darspack_export_package",
                 "darspack_backup_library", "darspack_trash_file"):
        assert by_name[name]["annotations"] == {
            "readOnlyHint": False, "destructiveHint": True}, name


def test_export_bound_uses_actual_disk_size(mcp_server, tmp_path, monkeypatch):
    import darspack.mcp.server as server_mod

    fid = _import_sample(mcp_server, tmp_path, "actual-size.txt",
                         content="محتوای واقعی بزرگ‌تر از سقف تعیین‌شده در آزمون")
    mcp_server.lib.conn.execute(
        "UPDATE files SET size_bytes=1 WHERE id=?", (fid,))
    mcp_server.lib.conn.commit()
    monkeypatch.setattr(server_mod, "MAX_EXPORT_BYTES", 10)
    out_path = tmp_path / "too-big.zip"
    res = _tool_payload(mcp_server, "darspack_export_package", {
        "file_ids": [fid], "output_path": str(out_path)})
    assert "error" in res
    assert not out_path.exists()


def test_export_refuses_to_overwrite_a_non_zip_without_overwrite_flag(
        mcp_server, tmp_path):
    fid = _import_sample(mcp_server, tmp_path, "overwrite.txt")
    out_path = tmp_path / "keep-me.txt"
    out_path.write_text("precious", encoding="utf-8")
    res = _tool_payload(mcp_server, "darspack_export_package", {
        "file_ids": [fid], "output_path": str(out_path)})
    assert "error" in res
    assert out_path.read_text(encoding="utf-8") == "precious"

    res = _tool_payload(mcp_server, "darspack_export_package", {
        "file_ids": [fid], "output_path": str(out_path), "overwrite": True})
    assert res.get("status") == "success"
    import zipfile
    assert zipfile.is_zipfile(out_path)


def test_backup_bound_uses_actual_disk_size(mcp_server, tmp_path, monkeypatch):
    import darspack.mcp.server as server_mod

    _import_sample(mcp_server, tmp_path, "backup-size.txt",
                   content="محتوای پشتیبان بزرگ‌تر از سقف تعیین‌شده در آزمون")
    monkeypatch.setattr(server_mod, "MAX_BACKUP_BYTES", 10)
    out_dir = tmp_path / "backups"
    res = _tool_payload(mcp_server, "darspack_backup_library",
                        {"output_dir": str(out_dir)})
    assert "error" in res
    assert not list(out_dir.glob("*.zip")) if out_dir.exists() else True


def test_backup_returns_the_claimed_path(mcp_server, tmp_path, monkeypatch):
    import darspack.mcp.server as server_mod

    original = server_mod.backup_library

    def claiming(lib, out_file):
        claimed = Path(str(out_file)).with_name(
            Path(str(out_file)).stem + "-claimed.zip")
        return original(lib, claimed)

    monkeypatch.setattr(server_mod, "backup_library", claiming)
    out_dir = tmp_path / "claimed"
    res = _tool_payload(mcp_server, "darspack_backup_library",
                        {"output_dir": str(out_dir)})
    assert res.get("status") == "success"
    assert res["path"].endswith("-claimed.zip")
    assert Path(res["path"]).is_file()


def test_import_refuses_a_dangerous_suffix(mcp_server, tmp_path):
    src = tmp_path / "program.exe"
    src.write_bytes(b"not a real program")
    res = _tool_payload(mcp_server, "darspack_import_file",
                        {"path": str(src)})
    assert "error" in res
    assert "dangerous" in res["error"]
    stats = _tool_payload(mcp_server, "darspack_get_stats", {})
    assert stats["file_count"] == 0


def test_outputs_do_not_disclose_stored_names(mcp_server, tmp_path):
    fid = _import_sample(mcp_server, tmp_path, "disclose.txt")
    preview = _tool_payload(mcp_server, "darspack_preview_file",
                            {"file_id": fid})
    assert "stored_name" not in preview
    search = _tool_payload(mcp_server, "darspack_search_files", {})
    assert all("stored_name" not in item for item in search["results"])
    unclassified = _tool_payload(
        mcp_server, "darspack_get_unclassified_files", {})
    assert all("stored_name" not in item for item in unclassified["files"])

    _tool_payload(mcp_server, "darspack_trash_file", {"file_id": fid})
    trash = _tool_payload(mcp_server, "darspack_list_trash", {})
    assert trash["count"] == 1
    item = trash["items"][0]
    assert "stored_name" not in item
    assert "meta" not in item
    assert item["trash_name"]
    assert item["original_name"] == "disclose.txt"
