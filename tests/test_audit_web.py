"""Audit regressions for the LAN server, sync protocol, MCP and feedback.

Each test pins a boundary that hostile or merely buggy wire data must not
cross: catalog rows are data, not trusted paths; sync metadata is merged
per canonical row; agent-facing tools are bounded.
"""
import hashlib
import http.client
import json
import socket
import sys
import urllib.parse

import pytest

from darspack.core import db
from darspack.core.importer import import_file
from darspack.core.library import Library
from darspack.web.server import ShareServer


def _get(share, path):
    conn = http.client.HTTPConnection("127.0.0.1", share.port, timeout=10)
    try:
        conn.request("GET", path)
        res = conn.getresponse()
        return res.status, res.read(), res.headers
    finally:
        conn.close()


def _post(share, path, data, headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", share.port, timeout=10)
    try:
        conn.request("POST", path, body=data, headers=headers or {})
        res = conn.getresponse()
        body = res.read()
        try:
            parsed = json.loads(body)
        except ValueError:
            parsed = {}
        return res.status, parsed, res.headers
    finally:
        conn.close()


@pytest.fixture()
def share_server(tmp_path):
    with Library(tmp_path / "lib") as lib:
        src = tmp_path / "note.pdf"
        src.write_bytes(b"audit-bytes")
        result = import_file(lib, src)
        share = ShareServer(str(lib.root))
        share.start()
        yield share, lib, result.file_id
        share.stop()


# --- sync: canonical rows, availability, strict ints, text caps -------------

def _classify(lib, fid, subject=None, **fields):
    if subject:
        sid = db.get_or_create(lib.conn, "subjects", subject)
        lib.conn.execute("UPDATE files SET subject_id=? WHERE id=?", (sid, fid))
    for key, value in fields.items():
        lib.conn.execute(f"UPDATE files SET {key}=? WHERE id=?", (value, fid))
    lib.conn.commit()


def test_sync_manifest_uses_one_canonical_row_not_a_hybrid(tmp_path):
    from darspack.web.sync import sync_manifest
    with Library(tmp_path / "lib") as lib:
        src = tmp_path / "a.pdf"
        src.write_bytes(b"twin-bytes")
        r1 = import_file(lib, src)
        _classify(lib, r1.file_id, subject="ریاضی", note="یادداشت یک")
        with lib.conn:
            tid = db.get_or_create(lib.conn, "tags", "الف")
            lib.conn.execute("INSERT INTO file_tags(file_id, tag_id) VALUES (?,?)",
                             (r1.file_id, tid))
        src2 = tmp_path / "b.pdf"
        src2.write_bytes(b"twin-bytes")
        r2 = import_file(lib, src2, keep_duplicate=True)
        _classify(lib, r2.file_id, chapter=5)
        with lib.conn:
            tid = db.get_or_create(lib.conn, "tags", "ب")
            lib.conn.execute("INSERT OR IGNORE INTO file_tags(file_id, tag_id) VALUES (?,?)",
                             (r2.file_id, tid))
        entry = sync_manifest(lib.conn, files_dir=lib.files_dir)["files"][0]
        # r1 is the canonical row (more fields filled); nothing may be
        # borrowed from its twin.
        assert entry["id"] == r1.file_id
        assert entry["subject"] == "ریاضی"
        assert entry["chapter"] is None
        assert entry["note"] == "یادداشت یک"
        assert entry["tags"] == ["الف"]


def test_sync_manifest_canonical_row_is_stable_when_twin_classified(tmp_path):
    # Classifying the OTHER twin more fully must not flip which row
    # represents the content between syncs.
    from darspack.web.sync import sync_manifest
    with Library(tmp_path / "lib") as lib:
        src = tmp_path / "a.pdf"
        src.write_bytes(b"stable-bytes")
        r1 = import_file(lib, src)
        src2 = tmp_path / "b.pdf"
        src2.write_bytes(b"stable-bytes")
        r2 = import_file(lib, src2, keep_duplicate=True)
        first = sync_manifest(lib.conn, files_dir=lib.files_dir)["files"][0]
        _classify(lib, r2.file_id, subject="علوم", chapter=9, note="پر")
        second = sync_manifest(lib.conn, files_dir=lib.files_dir)["files"][0]
        assert first["id"] == second["id"] == r1.file_id


def test_sync_manifest_marks_missing_file_unavailable(tmp_path):
    from darspack.web.sync import sync_manifest
    with Library(tmp_path / "lib") as lib:
        src = tmp_path / "a.pdf"
        src.write_bytes(b"gone")
        result = import_file(lib, src)
        row = lib.conn.execute("SELECT stored_name FROM files WHERE id=?",
                               (result.file_id,)).fetchone()
        (lib.files_dir / row["stored_name"]).unlink()
        entry = sync_manifest(lib.conn, files_dir=lib.files_dir)["files"][0]
        assert entry["available"] is False


def test_sync_manifest_rejects_traversal_stored_name_as_unavailable(tmp_path):
    from darspack.web.sync import sync_manifest
    with Library(tmp_path / "lib") as lib:
        src = tmp_path / "a.pdf"
        src.write_bytes(b"bytes")
        result = import_file(lib, src)
        secret = tmp_path / "secret.txt"
        secret.write_bytes(b"secret")
        with lib.conn:
            lib.conn.execute("UPDATE files SET stored_name=? WHERE id=?",
                             ("../../secret.txt", result.file_id))
        entry = sync_manifest(lib.conn, files_dir=lib.files_dir)["files"][0]
        assert entry["available"] is False


def test_sync_manifest_truncates_high_bound_with_flag(tmp_path):
    from darspack.web.sync import sync_manifest
    with Library(tmp_path / "lib") as lib:
        for i in range(2):
            src = tmp_path / f"f{i}.pdf"
            src.write_bytes(f"bytes-{i}".encode())
            import_file(lib, src)
        manifest = sync_manifest(lib.conn, files_dir=lib.files_dir, max_entries=1)
        assert len(manifest["files"]) == 1
        assert manifest["truncated"] is True
        assert manifest["total_files"] == 2


def test_apply_fill_targets_canonical_twin_only(tmp_path):
    from darspack.web.sync import apply_fill
    with Library(tmp_path / "lib") as lib:
        src = tmp_path / "a.pdf"
        src.write_bytes(b"dup")
        r1 = import_file(lib, src)
        _classify(lib, r1.file_id, subject="ریاضی")
        src2 = tmp_path / "b.pdf"
        src2.write_bytes(b"dup")
        r2 = import_file(lib, src2, keep_duplicate=True)
        sha = lib.conn.execute("SELECT sha256 FROM files WHERE id=?",
                               (r1.file_id,)).fetchone()[0]
        result = apply_fill(lib.conn, sha, {"subject": "علوم", "chapter": 2})
        assert result["rows"] == 1
        rows = {r["id"]: (r["sn"], r["chapter"]) for r in lib.conn.execute(
            """SELECT f.id, s.name sn, f.chapter FROM files f
               LEFT JOIN subjects s ON s.id=f.subject_id""")}
        assert rows[r1.file_id] == ("ریاضی", 2)      # canonical filled
        assert rows[r2.file_id] == (None, None)      # twin untouched


def test_apply_fill_with_file_id_targets_only_that_row(tmp_path):
    from darspack.web.sync import apply_fill
    with Library(tmp_path / "lib") as lib:
        src = tmp_path / "a.pdf"
        src.write_bytes(b"dup2")
        r1 = import_file(lib, src)
        _classify(lib, r1.file_id, subject="ریاضی")
        src2 = tmp_path / "b.pdf"
        src2.write_bytes(b"dup2")
        r2 = import_file(lib, src2, keep_duplicate=True)
        sha = lib.conn.execute("SELECT sha256 FROM files WHERE id=?",
                               (r1.file_id,)).fetchone()[0]
        result = apply_fill(lib.conn, sha, {"subject": "علوم", "chapter": 9},
                            file_id=r2.file_id)
        assert result["rows"] == 1
        rows = {r["id"]: (r["sn"], r["chapter"]) for r in lib.conn.execute(
            """SELECT f.id, s.name sn, f.chapter FROM files f
               LEFT JOIN subjects s ON s.id=f.subject_id""")}
        assert rows[r2.file_id] == ("علوم", 9)
        assert rows[r1.file_id] == ("ریاضی", None)


def test_clean_sync_meta_strict_ints_and_text_caps():
    from darspack.web.sync import _clean_int, clean_sync_meta
    assert _clean_int(True) is None
    assert _clean_int(2.0) is None
    assert _clean_int(2.5) is None
    assert _clean_int("3") is None
    assert _clean_int("۳") is None
    assert _clean_int(3) == 3
    assert _clean_int(0) == 0

    clean = clean_sync_meta({
        "subject": "ریاضی\u202e\x00" + "x" * 300,
        "school_year": "1405-1406\u200f",
        "note": "یادداشت\u202a تازه",
        "tags": ["مهم\x00", "ب" * 150, "نیم‌فاصله", "مهم"],
        "chapter": "3",
    })
    assert clean["subject"] is None            # overlong after cleaning
    assert clean["school_year"] == "1405-1406"  # bidi mark stripped
    assert "\u202a" not in clean["note"]
    assert clean["chapter"] is None
    assert clean["tags"] == ["مهم", "نیم‌فاصله"]  # overlong dropped, deduped


# --- server: stored_name, headers, ETag, PIN, quotas, read-only ------------

def test_serve_file_rejects_traversal_stored_name(share_server, tmp_path):
    share, lib, fid = share_server
    secret = tmp_path / "secret.txt"
    secret.write_bytes(b"top-secret")
    with lib.conn:
        lib.conn.execute("UPDATE files SET stored_name=? WHERE id=?",
                         ("../../secret.txt", fid))
    status, body, _ = _get(share, f"/api/file/{fid}?pin={share.pin}")
    assert status == 404
    assert b"top-secret" not in body


def test_file_response_headers_etag_and_304(share_server):
    share, lib, fid = share_server
    status, body, headers = _get(share, f"/api/file/{fid}?pin={share.pin}")
    assert status == 200 and body == b"audit-bytes"
    assert headers["X-Content-Type-Options"] == "nosniff"
    assert "default-src 'none'" in headers["Content-Security-Policy"]
    assert headers["Cache-Control"] == "private, no-store"
    etag = headers["ETag"]
    assert etag
    conn = http.client.HTTPConnection("127.0.0.1", share.port, timeout=10)
    try:
        conn.request("GET", f"/api/file/{fid}?pin={share.pin}",
                     headers={"If-None-Match": etag})
        res = conn.getresponse()
        assert res.status == 304
        assert res.read() == b""
    finally:
        conn.close()


def test_if_range_mismatch_serves_full_file(share_server):
    share, lib, fid = share_server
    conn = http.client.HTTPConnection("127.0.0.1", share.port, timeout=10)
    try:
        conn.request("GET", f"/api/file/{fid}?pin={share.pin}",
                     headers={"Range": "bytes=0-3", "If-Range": '"stale"'})
        res = conn.getresponse()
        assert res.status == 200
        assert res.read() == b"audit-bytes"
    finally:
        conn.close()


def test_pin_non_ascii_suffix_does_not_bypass(tmp_path):
    share = ShareServer(str(tmp_path / "lib"))
    assert share.check_pin("10.0.0.9", share.pin + "\u200f") is False
    assert share.check_pin("10.0.0.9", share.pin) is True


def test_lockout_response_is_uniform_403(share_server):
    # Wrong PIN, correct PIN while locked out, and locked-out wrong
    # PIN all answer identically: probing cannot tell when the
    # guessing budget has tripped.
    share, lib, fid = share_server
    wrong = "000000" if share.pin != "000000" else "111111"
    for _ in range(5):
        _get(share, f"/api/search?q=x&pin={wrong}")
    status_wrong, body_wrong, _ = _get(share, f"/api/search?q=x&pin={wrong}")
    status_right, body_right, _ = _get(share, f"/api/search?q=x&pin={share.pin}")
    assert status_wrong == status_right == 403
    assert json.loads(body_wrong) == json.loads(body_right) == {"error": "pin"}


def test_readonly_share_rejects_writes(tmp_path):
    with Library(tmp_path / "lib") as lib:
        src = tmp_path / "a.pdf"
        src.write_bytes(b"ro")
        import_file(lib, src)
        share = ShareServer(str(lib.root), read_only=True)
        share.start()
        try:
            status, _, _ = _get(share, f"/api/search?q=&pin={share.pin}")
            assert status == 200
            status, reply, _ = _post(
                share, f"/api/upload?pin={share.pin}&name=x.pdf", b"data")
            assert status == 403 and reply == {"error": "readonly"}
        finally:
            share.stop()


def test_upload_session_quota(tmp_path):
    with Library(tmp_path / "lib") as lib:
        share = ShareServer(str(lib.root), session_upload_limit=1,
                            write_rate_limit=1000)
        share.start()
        try:
            status, _, _ = _post(
                share, f"/api/upload?pin={share.pin}&name=one.pdf", b"one")
            assert status == 200
            status, reply, _ = _post(
                share, f"/api/upload?pin={share.pin}&name=two.pdf", b"two")
            assert status == 429 and reply == {"error": "quota"}
        finally:
            share.stop()


def test_upload_write_rate_limit(tmp_path):
    with Library(tmp_path / "lib") as lib:
        share = ShareServer(str(lib.root), session_upload_limit=1000,
                            write_rate_limit=1)
        share.start()
        try:
            status, _, _ = _post(
                share, f"/api/upload?pin={share.pin}&name=one.pdf", b"one")
            assert status == 200
            status, reply, _ = _post(
                share, f"/api/upload?pin={share.pin}&name=two.pdf", b"two")
            assert status == 429 and reply == {"error": "rate"}
        finally:
            share.stop()


def test_plain_upload_does_not_store_kind_or_lesson(share_server):
    share, lib, fid = share_server
    query = urllib.parse.urlencode(
        {"pin": share.pin, "name": "plainnote.pdf", "kind": "کاربرگ",
         "lesson": "3", "subject": "ریاضی"})
    status, reply, _ = _post(share, f"/api/upload?{query}", b"plain-bytes")
    assert status == 200 and reply["status"] == "imported"
    row = lib.conn.execute(
        "SELECT kind, lesson, subject_id FROM files WHERE original_name='plainnote.pdf'"
    ).fetchone()
    assert row["kind"] is None and row["lesson"] is None
    assert row["subject_id"] is None


def test_sync_upload_header_meta_preferred_over_query(share_server):
    share, lib, fid = share_server
    payload = b"header-meta-bytes"
    sha = hashlib.sha256(payload).hexdigest()
    meta = json.dumps({"subject": "فیزیک", "note": "از هدر",
                       "tags": ["هدر"]}).encode("utf-8")
    query = urllib.parse.urlencode(
        {"pin": share.pin, "name": "head.pdf", "sha256": sha,
         "subject": "ریاضی", "note": "از کوئری"})
    status, reply, _ = _post(share, f"/api/sync-upload?{query}", payload,
                             headers={"X-DarsPack-Meta": meta.decode("utf-8")})
    assert status == 200, reply
    row = lib.conn.execute(
        """SELECT s.name sn, f.note FROM files f
           LEFT JOIN subjects s ON s.id=f.subject_id WHERE f.sha256=?""",
        (sha,)).fetchone()
    assert (row["sn"], row["note"]) == ("فیزیک", "از هدر")


def test_sync_meta_hostile_payloads_are_400_not_crashes(share_server):
    share, lib, fid = share_server
    sha = lib.conn.execute("SELECT sha256 FROM files WHERE id=?",
                           (fid,)).fetchone()[0]
    url = f"/api/sync-meta?pin={share.pin}"
    hostile = [
        b"[" * 4000 + b"]" * 4000,                                  # deep nesting
        json.dumps({"sha256": sha, "chapter": {"x": 1}}).encode(),
        json.dumps({"sha256": sha, "chapter": 2.5}).encode(),
        json.dumps({"sha256": sha, "chapter": "3"}).encode(),
        json.dumps({"sha256": sha, "subject": 42}).encode(),
        json.dumps({"sha256": sha, "tags": {"a": 1}}).encode(),
        json.dumps({"sha256": sha, "note": ["x"]}).encode(),
        json.dumps({"sha256": sha, "tags": ["ت"] * 60}).encode(),
        json.dumps({"sha256": sha, "subject": "x" * 500}).encode(),
    ]
    for body in hostile:
        status, _, _ = _post(share, url, body)
        assert status == 400, body[:60]
    status, _, _ = _get(share, f"/api/search?q=&pin={share.pin}")
    assert status == 200


def test_sync_meta_identical_replay_is_deduped(share_server):
    share, lib, fid = share_server
    sha = lib.conn.execute("SELECT sha256 FROM files WHERE id=?",
                           (fid,)).fetchone()[0]
    body = json.dumps({"sha256": sha, "subject": "علوم", "chapter": 7},
                      ensure_ascii=False).encode("utf-8")
    url = f"/api/sync-meta?pin={share.pin}"
    s1, r1, _ = _post(share, url, body)
    s2, r2, _ = _post(share, url, body)
    assert s1 == s2 == 200
    assert r1 == r2                     # replayed ack, not a fresh apply
    assert "subject" in r1["applied"]


def test_download_transfer_deadline_closes_short_body(tmp_path):
    with Library(tmp_path / "lib") as lib:
        src = tmp_path / "a.pdf"
        src.write_bytes(b"deadline-bytes")
        result = import_file(lib, src)
        share = ShareServer(str(lib.root), transfer_timeout_seconds=0.0)
        share.start()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", share.port,
                                              timeout=10)
            try:
                conn.request("GET",
                             f"/api/file/{result.file_id}?pin={share.pin}")
                res = conn.getresponse()
                # The deadline is already expired, so the exact-length
                # body must arrive short — not as some other response.
                assert res.status == 200
                assert res.getheader("Content-Length") == "14"
                with pytest.raises(http.client.IncompleteRead):
                    res.read()
            finally:
                conn.close()
        finally:
            share.stop()


def test_library_registry_prunes_dead_threads(share_server):
    share, lib, fid = share_server
    _get(share, f"/api/search?q=&pin={share.pin}")
    # The search opened a library on its handler thread, so the registry
    # holds that thread's entry while the handler lives. Once the client
    # above has closed, the handler exits; pruning must then remove the
    # dead owner's entry (and only dead owners' entries) until none remain.
    prune = getattr(share, "_prune_library_registry", None)
    count = getattr(share, "_library_registry_count", None)
    assert prune is not None and count is not None
    import time
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        prune()
        if count() == 0:
            break
        time.sleep(0.1)
    assert count() == 0


def test_short_request_timeout_closes_stalled_client(tmp_path):
    with Library(tmp_path / "lib") as lib:
        share = ShareServer(str(lib.root), request_timeout=0.3)
        share.start()
        try:
            handler_cls = share._httpd.RequestHandlerClass
            assert handler_cls.timeout == 0.3
            sock = socket.create_connection(("127.0.0.1", share.port), timeout=3)
            try:
                sock.sendall(b"GET /api/search?pin=x HTTP/1.1\r\nHost: x\r\n")
                sock.settimeout(3)
                closed = False
                try:
                    while True:
                        if sock.recv(4096) == b"":
                            closed = True
                            break
                except (socket.timeout, TimeoutError):
                    closed = False
                assert closed
            finally:
                sock.close()
        finally:
            share.stop()


# --- MCP: bounds, strict ids, stdio limits -----------------------------------

@pytest.fixture()
def mcp(tmp_path):
    from darspack.core.library import Library
    from darspack.mcp.server import DarsPackMcpServer
    Library(tmp_path / "lib").open().close()
    server = DarsPackMcpServer(tmp_path / "lib")
    src = tmp_path / "sample.txt"
    src.write_text("متن نمونه", encoding="utf-8")
    res = import_file(server.lib, src)
    yield server, res.file_id, tmp_path
    server.close()


def _tool(server, name, arguments):
    resp = server.handle_request({
        "jsonrpc": "2.0", "id": 7, "method": "tools/call",
        "params": {"name": name, "arguments": arguments}})
    return json.loads(resp["result"]["content"][0]["text"])


def test_mcp_batch_classify_rejects_oversized_batch(mcp):
    server, fid, _ = mcp
    items = [{"file_id": fid, "subject": "ریاضی"}] * 201
    out = _tool(server, "darspack_batch_classify", {"items": items})
    assert "error" in out


def test_mcp_classify_rejects_coerced_ids_and_overlong_text(mcp):
    server, fid, _ = mcp
    for bad_id in ("1", 1.0, True):
        out = _tool(server, "darspack_classify_file",
                    {"file_id": bad_id, "subject": "ریاضی"})
        assert "error" in out, bad_id
    for args in (
        {"file_id": fid, "subject": "x" * 201},
        {"file_id": fid, "subject": "ریاضی", "tags": ["ت"] * 51},
        {"file_id": fid, "subject": "ریاضی", "tags": ["x" * 101]},
        {"file_id": fid, "subject": "ریاضی", "tags": [5]},
        {"file_id": fid, "subject": "ریاضی", "note": "x" * 2001},
        {"file_id": fid, "subject": "ریاضی", "school_year": "x" * 51},
    ):
        out = _tool(server, "darspack_classify_file", args)
        assert "error" in out, args


def test_mcp_classify_strips_bidi_from_subject(mcp):
    server, fid, _ = mcp
    out = _tool(server, "darspack_classify_file",
                {"file_id": fid, "subject": "ریاضی\u202e"})
    assert out["status"] == "success"
    assert "\u202e" not in out["subject"]


def test_mcp_add_subject_rejects_overlong_and_controls(mcp):
    server, fid, _ = mcp
    assert "error" in _tool(server, "darspack_add_subject", {"name": "x" * 201})
    assert "error" in _tool(server, "darspack_add_subject", {"name": 42})
    assert "error" in _tool(server, "darspack_add_subject", {"name": "\x00\x01"})


def test_mcp_export_bounds_and_strict_ids(mcp, monkeypatch):
    server, fid, tmp_path = mcp
    out = _tool(server, "darspack_export_package",
                {"file_ids": [float(fid)], "output_path": str(tmp_path / "x.zip")})
    assert "error" in out
    out = _tool(server, "darspack_export_package",
                {"file_ids": list(range(201)), "output_path": str(tmp_path / "x.zip")})
    assert "error" in out
    import darspack.mcp.server as mcp_mod
    monkeypatch.setattr(mcp_mod, "MAX_EXPORT_BYTES", 1)
    out_path = tmp_path / "too-big.zip"
    out = _tool(server, "darspack_export_package",
                {"file_ids": [fid], "output_path": str(out_path)})
    assert "error" in out
    assert not out_path.exists()


def test_mcp_verify_rejects_oversized_package(mcp, monkeypatch):
    server, fid, tmp_path = mcp
    import darspack.mcp.server as mcp_mod
    monkeypatch.setattr(mcp_mod, "MAX_VERIFY_PACKAGE_BYTES", 4)
    pkg = tmp_path / "pkg.zip"
    pkg.write_bytes(b"0123456789")
    out = _tool(server, "darspack_verify_package", {"package_path": str(pkg)})
    assert "error" in out


def test_mcp_export_rejects_traversal_stored_name(mcp, tmp_path):
    server, fid, _ = mcp
    with server.lib.conn:
        server.lib.conn.execute("UPDATE files SET stored_name=? WHERE id=?",
                                ("../../secret.txt", fid))
    out = _tool(server, "darspack_export_package",
                {"file_ids": [fid], "output_path": str(tmp_path / "evil.zip")})
    assert "error" in out
    assert not (tmp_path / "evil.zip").exists()


def test_mcp_preview_rejects_traversal_stored_name(mcp, tmp_path):
    server, fid, _ = mcp
    secret = tmp_path / "secret.txt"
    secret.write_text("top-secret", encoding="utf-8")
    with server.lib.conn:
        server.lib.conn.execute("UPDATE files SET stored_name=? WHERE id=?",
                                ("../../secret.txt", fid))
    out = _tool(server, "darspack_preview_file", {"file_id": fid})
    assert "error" in out
    assert "top-secret" not in json.dumps(out, ensure_ascii=False)


def test_mcp_batch_request_depth_and_size_caps(mcp):
    server, fid, _ = mcp
    nested = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
    for _ in range(6):
        nested = [nested]
    resp = server.handle_request(nested)
    assert resp["error"]["code"] == -32600

    big = [{"jsonrpc": "2.0", "id": i, "method": "ping"} for i in range(101)]
    resp = server.handle_request(big)
    assert resp["error"]["code"] == -32600


def test_mcp_stdio_line_limit_resyncs(mcp, monkeypatch):
    import io
    import sys as _sys

    import darspack.mcp.server as mcp_mod
    from darspack.mcp.server import run_stdio_server

    monkeypatch.setattr(mcp_mod, "MAX_STDIO_LINE_BYTES", 64)
    payload = (
        b"x" * 200 + b"\n"
        + b'{"jsonrpc": "2.0", "id": 1, "method": "ping"}\n'
    )
    stdin_buf = io.BytesIO(payload)
    stdout_buf = io.BytesIO()

    class _FakeIn:
        buffer = stdin_buf

    class _FakeOut:
        buffer = stdout_buf

    monkeypatch.setattr(_sys, "stdin", _FakeIn())
    monkeypatch.setattr(_sys, "stdout", _FakeOut())
    run_stdio_server(str(mcp[2] / "lib"))
    stdout_buf.seek(0)
    responses = [json.loads(line) for line in stdout_buf.read().splitlines()
                 if line.strip()]
    assert responses[0]["error"]["code"] == -32700
    assert responses[1]["id"] == 1


# --- feedback egress ----------------------------------------------------------

def test_feedback_endpoint_validation():
    from darspack import feedback_config as fc
    assert fc.validate_feedback_endpoint("https://example.com/f") is True
    assert fc.validate_feedback_endpoint("http://example.com/f") is False
    assert fc.validate_feedback_endpoint("http://127.0.0.1:8765/f") is True
    assert fc.validate_feedback_endpoint("http://localhost:8765/f") is True
    assert fc.validate_feedback_endpoint("ftp://example.com/f") is False
    assert fc.validate_feedback_endpoint("") is False
    assert fc.validate_feedback_endpoint("https://user:pass@example.com/f") is False


def test_feedback_disabled_until_explicitly_enabled():
    from darspack import feedback_config as fc
    assert fc.feedback_enabled({}) is False
    assert fc.feedback_enabled(None) is False
    assert fc.feedback_enabled({"feedback_enabled": True}) is True
    assert fc.feedback_enabled({"feedback_enabled": False,
                                "feedback_endpoint": "https://example.com/f"}) is False
    assert fc.resolve_feedback_endpoint({}) == ""
    assert fc.resolve_feedback_endpoint(
        {"feedback_enabled": True,
         "feedback_endpoint": "https://example.com/f"}) == "https://example.com/f"
    assert fc.resolve_feedback_endpoint(
        {"feedback_enabled": True,
         "feedback_endpoint": "http://example.com/f"}) == ""
    # enabling without an explicit endpoint falls back to the baked one
    assert fc.resolve_feedback_endpoint(
        {"feedback_enabled": True}) == fc.FEEDBACK_ENDPOINT


def test_feedback_storage_dir_is_app_data(monkeypatch, tmp_path):
    from darspack import feedback_config as fc
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "LocalAppData"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg-data"))
    directory = fc.feedback_storage_dir()
    assert directory.is_absolute()
    assert "DarsPackLibrary" not in str(directory)
    base = tmp_path / ("LocalAppData" if sys.platform == "win32"
                       else "xdg-data")
    assert base in directory.parents or directory.parent == base


def test_drop_one_pending_removes_only_one_match():
    from darspack import feedback_config as fc
    payload = {"message": "سلام", "sent_at": "2026-01-01T00:00:00"}
    entries = [{"payload": dict(payload), "mirrored": True},
               {"payload": dict(payload), "mirrored": True},
               {"payload": {"message": "دیگر"}, "mirrored": True}]
    remaining = fc.drop_one_pending(entries, payload)
    assert len(remaining) == 2
    assert remaining[0]["payload"] == payload


# --- share server: declared bounds that must actually be enforced ----------

def test_bind_host_is_honored_and_advertised(tmp_path):
    with Library(tmp_path / "lib") as lib:
        share = ShareServer(str(lib.root), bind_host="127.0.0.1")
        urls = share.start(ttl_seconds=0)
        try:
            assert share._httpd.server_address[0] == "127.0.0.1"
            assert urls == [f"http://127.0.0.1:{share.port}/"]
        finally:
            share.stop()


def test_read_rate_limit_enforced_on_api_reads(tmp_path):
    with Library(tmp_path / "lib") as lib:
        share = ShareServer(str(lib.root), read_rate_limit=3)
        share.start(ttl_seconds=0)
        try:
            codes = [_get(share, f"/api/search?q=&pin={share.pin}")[0]
                     for _ in range(5)]
            assert codes == [200, 200, 200, 429, 429]
            # static client assets stay unthrottled so the page can load
            assert _get(share, "/index.html")[0] == 200
        finally:
            share.stop()


def test_failed_uploads_refund_session_quota(tmp_path):
    """A rejected sync-upload (sha mismatch) must not consume the
    session's upload quota — only committed imports are charged."""
    with Library(tmp_path / "lib") as lib:
        share = ShareServer(str(lib.root), session_upload_limit=2,
                            write_rate_limit=100)
        share.start(ttl_seconds=0)
        try:
            for name in ("a.pdf", "b.pdf"):
                status, reply, _ = _post(
                    share,
                    f"/api/sync-upload?pin={share.pin}&name={name}"
                    f"&sha256={'0' * 64}",
                    b"wrong-content")
                assert status == 400 and reply["error"] == "sha mismatch"
            assert _post(share, f"/api/upload?pin={share.pin}&name=ok1.pdf",
                         b"good one")[0] == 200
            assert _post(share, f"/api/upload?pin={share.pin}&name=ok2.pdf",
                         b"good two")[0] == 200
            status, reply, _ = _post(
                share, f"/api/upload?pin={share.pin}&name=ok3.pdf",
                b"good three")
            assert status == 429 and reply == {"error": "quota"}
        finally:
            share.stop()


def test_upload_rejects_windows_trailing_dot_executable(tmp_path):
    with Library(tmp_path / "lib") as lib:
        share = ShareServer(str(lib.root))
        share.start(ttl_seconds=0)
        try:
            status, reply, _ = _post(
                share, f"/api/upload?pin={share.pin}&name=evil.exe.",
                b"MZbytes")
            assert status == 415 and reply == {"error": "type"}
        finally:
            share.stop()
