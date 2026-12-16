"""Audit regressions for wheel packaging, workflows, and shell tooling."""
import os
import shutil
import subprocess
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


# --- M4: wheel packaging metadata -------------------------------------------


def test_pyproject_ships_assets_web_and_console_script():
    config = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert config["project"]["scripts"]["darspack"]
    package_data = config["tool"]["setuptools"]["package-data"]
    flattened = " ".join(p for pats in package_data.values() for p in pats)
    assert "assets" in flattened
    assert "client" in flattened


# --- M3/M5/M6/L5: workflow shape ---------------------------------------------


def _workflow(name):
    import yaml
    return yaml.safe_load((ROOT / ".github" / "workflows" / name).read_text(
        encoding="utf-8"))


def test_release_workflow_publish_is_idempotent_and_gated():
    import yaml  # noqa: F401  (skip cleanly if PyYAML is unavailable)
    doc = _workflow("release.yml")
    assert doc["permissions"] == {"contents": "read"}
    release_job = doc["jobs"]["release"]
    linux_job = doc["jobs"]["release-linux"]
    assert release_job["permissions"] == {"contents": "write"}
    assert linux_job["permissions"] == {"contents": "write"}
    win_steps = " ".join(str(s.get("run", "")) for s in release_job["steps"])
    assert "gh release view" in win_steps
    assert "gh release create" in win_steps
    assert "--clobber" in win_steps
    assert "ruff check" in win_steps           # L5: same gate as CI lint
    linux_steps = " ".join(str(s.get("run", "")) for s in linux_job["steps"])
    assert "ruff check" in linux_steps
    assert "pytest" in linux_steps


def test_ci_windows_job_smoke_tests_exe_and_installer():
    doc = _workflow("ci.yml")
    runs = " ".join(str(s.get("run", ""))
                    for s in doc["jobs"]["build"]["steps"])
    assert "DarsPack.exe" in runs
    assert "Start-Process" in runs or "timeout" in runs
    assert "DarsPack-Setup.exe" in runs
    assert "/VERYSILENT" in runs or "/SILENT" in runs


def test_workflow_actions_are_pinned_to_commits():
    for name in ("ci.yml", "release.yml"):
        text = (ROOT / ".github" / "workflows" / name).read_text(encoding="utf-8")
        for line in text.splitlines():
            stripped = line.strip()
            if stripped.startswith("- uses:"):
                ref = stripped.removeprefix("- uses:").strip()
                assert "@" in ref and len(ref.rsplit("@", 1)[1].split()[0]) == 40, \
                    f"{name}: unpinned action {ref!r}"


# --- L4: hygiene guard --------------------------------------------------------


def _bash():
    exe = shutil.which("bash")
    if exe:
        return exe
    candidate = Path(r"C:\Program Files\Git\bin\bash.exe")
    return str(candidate) if candidate.exists() else None


@pytest.mark.skipif(_bash() is None, reason="bash not available")
def test_hygiene_fork_pr_without_secret_passes_with_warning():
    env = dict(os.environ, GUARD_NAMES="", PR_HEAD_REPO="someone/fork",
               BASE_REPO="AFG473319/DarsPack")
    proc = subprocess.run([_bash(), "scripts/check_hygiene.sh"], cwd=ROOT,
                          env=env, capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stdout + proc.stderr


@pytest.mark.skipif(_bash() is None, reason="bash not available")
def test_hygiene_matches_paths_case_insensitively():
    env = dict(os.environ, GUARD_NAMES="README.MD")
    proc = subprocess.run([_bash(), "scripts/check_hygiene.sh"], cwd=ROOT,
                          env=env, capture_output=True, text=True, timeout=60)
    assert proc.returncode != 0     # README.md is tracked, any case


# --- M10: install-linux.sh ------------------------------------------------------


@pytest.mark.skipif(_bash() is None, reason="bash not available")
def test_install_linux_from_foreign_cwd_and_keeps_old_on_missing_source(tmp_path):
    repo = tmp_path / "repo"
    (repo / "installer").mkdir(parents=True)
    (repo / "dist" / "DarsPack").mkdir(parents=True)
    (repo / "src" / "darspack" / "assets" / "icon").mkdir(parents=True)
    shutil.copy2(ROOT / "installer" / "install-linux.sh", repo / "installer")
    shutil.copy2(ROOT / "installer" / "darspack.desktop", repo / "installer")
    (repo / "src" / "darspack" / "assets" / "icon" / "darspack-128.png").write_bytes(b"png")
    exe = repo / "dist" / "DarsPack" / "DarsPack"
    exe.write_text("#!/bin/sh\necho new\n")
    exe.chmod(0o755)
    (repo / "dist" / "DarsPack" / "DarsPackMcp").write_text("#!/bin/sh\n")
    home = tmp_path / "home"
    install_dir = home / ".local" / "share" / "DarsPack"
    install_dir.mkdir(parents=True)
    (install_dir / "marker").write_text("old")
    env = dict(os.environ, HOME=str(home))
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    proc = subprocess.run([_bash(), str(repo / "installer" / "install-linux.sh")],
                          cwd=elsewhere, env=env, capture_output=True, text=True,
                          timeout=60)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert (install_dir / "DarsPack").is_file()
    assert not (install_dir / "marker").exists()
    # Missing source must leave the installed copy untouched.
    shutil.rmtree(repo / "dist" / "DarsPack")
    (install_dir / "marker").write_text("still-old")
    proc = subprocess.run([_bash(), str(repo / "installer" / "install-linux.sh")],
                          cwd=elsewhere, env=env, capture_output=True, text=True,
                          timeout=60)
    assert proc.returncode != 0
    assert (install_dir / "marker").read_text() == "still-old"
