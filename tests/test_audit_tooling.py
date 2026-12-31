"""Tooling regressions for wheel packaging, workflows and shell tooling.

Workflow assertions run on the parsed YAML structure (yaml.safe_load):
job graph, permissions, step placement and step configuration — never
on substring presence in the raw workflow text.
"""
import copy
import importlib.util
import os
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

try:
    import yaml
except ImportError:  # YAML-dependent tests skip; the rest still run.
    yaml = None


# --- wheel packaging metadata -------------------------------------------------

def _requirement_name(spec):
    match = re.match(r"([A-Za-z0-9_.\-]+)", spec.strip())
    assert match, spec
    return match.group(1).lower().replace("_", "-")


def _pins_from_lines(lines):
    pins = {}
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or line.startswith("-"):
            continue
        name = _requirement_name(line)
        pins[name] = line[len(name):].strip() if not line.lower().startswith(name) else line.strip()
        # Normalise to "name==version" for comparison across files.
        spec = line.strip()
        pins[name] = f"{name}=={spec.split('==', 1)[1].strip()}" if "==" in spec else spec
    return pins


def test_pyproject_ships_assets_web_and_console_script():
    config = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert config["project"]["scripts"]["darspack"] == "darspack.ui.app:run"
    package_data = config["tool"]["setuptools"]["package-data"]
    flattened = " ".join(p for pats in package_data.values() for p in pats)
    assert "assets" in flattened
    assert "client" in flattened


def test_pyproject_runtime_deps_cover_console_script_needs():
    """`pip install .` must yield the runnable console script: every
    import the entry point needs (Qt binding, QR generation, Jalali
    dates) is a declared runtime dependency, pinned as in
    requirements.txt. Behavioural: names and pins are compared as
    data, not as text."""
    config = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    runtime = {_requirement_name(d): d for d in config["project"]["dependencies"]}
    needed = {"pyside6-essentials", "qrcode", "jdatetime"}
    assert needed <= set(runtime)
    runtime_pins = _pins_from_lines(
        (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines())
    for name in needed:
        assert _requirement_name(runtime[name]) == name
        assert runtime[name].lower().replace("_", "-") == runtime_pins[name], name


def test_pyproject_dev_extra_matches_requirements_dev_pins():
    config = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    extra = config["project"]["optional-dependencies"]["dev"]
    extra_pins = {_requirement_name(d): d.lower().replace("_", "-") for d in extra}
    file_pins = _pins_from_lines(
        (ROOT / "requirements-dev.txt").read_text(encoding="utf-8").splitlines())
    assert extra_pins == file_pins
    assert "pytest-timeout" in extra_pins


def test_pytest_config_caps_hangs_and_surfaces_slow_and_skipped():
    config = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    options = config["tool"]["pytest"]["ini_options"]
    addopts = options["addopts"]
    if isinstance(addopts, list):
        addopts = " ".join(addopts)
    assert "--durations=20" in addopts
    assert "-rs" in addopts.split()
    assert options["timeout"] == 120
    assert options["timeout_method"] == "thread"


# --- workflow structure helpers ----------------------------------------------

def _workflow(name):
    if yaml is None:
        pytest.skip("PyYAML not installed (see requirements-dev.txt)")
    return yaml.safe_load((ROOT / ".github" / "workflows" / name).read_text(
        encoding="utf-8"))


def _steps(job):
    return job.get("steps", []) or []


def _runs(job):
    return [str(step.get("run", "")) for step in _steps(job)]


def _all_runs(job):
    return "\n".join(_runs(job))


def _walk_uses(node):
    """Every `uses:` value anywhere in a parsed document."""
    refs = []
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "uses" and isinstance(value, str):
                refs.append(value)
            else:
                refs.extend(_walk_uses(value))
    elif isinstance(node, list):
        for item in node:
            refs.extend(_walk_uses(item))
    return refs


def _checkout_steps(doc):
    found = []
    for job in (doc.get("jobs") or {}).values():
        for step in _steps(job):
            if str(step.get("uses", "")).startswith("actions/checkout@"):
                found.append(step)
    return found


# --- release workflow: publish only after both platform gates ------------------

def _release_gating_ok(doc):
    """Predicate the release tests assert: both platform jobs gate the
    single publish job, and no platform job publishes."""
    jobs = doc.get("jobs") or {}
    publish = jobs.get("publish") or {}
    if set(publish.get("needs") or []) != {"windows", "linux"}:
        return False
    for platform in ("windows", "linux"):
        for run in _runs(jobs.get(platform) or {}):
            if "gh release" in run:
                return False
    creating = [s for s in _steps(publish) if "gh release create" in str(s.get("run", ""))]
    return len(creating) == 1


def test_release_publish_needs_both_platform_jobs():
    doc = _workflow("release.yml")
    assert _release_gating_ok(doc)
    jobs = doc["jobs"]
    assert set(jobs["publish"]["needs"]) == {"windows", "linux"}
    assert jobs["publish"]["permissions"] == {"contents": "write"}
    for platform in ("windows", "linux"):
        assert jobs[platform]["permissions"] == {"contents": "read"}
        # Platform jobs upload artifacts; they publish nothing.
        upload_steps = [s for s in _steps(jobs[platform])
                        if str(s.get("uses", "")).startswith("actions/upload-artifact@")]
        assert upload_steps, platform


def test_release_platform_jobs_smoke_gate_the_publish():
    doc = _workflow("release.yml")
    windows_runs = _all_runs(doc["jobs"]["windows"])
    linux_runs = _all_runs(doc["jobs"]["linux"])
    # App smoke: --smoke must exit 0 on both platforms.
    assert "--smoke" in windows_runs
    assert "--smoke" in linux_runs
    # Installer smoke (Windows): the uninstaller must be required, and
    # the installed exe must be launched with --smoke.
    assert "unins000.exe" in windows_runs
    assert "installed DarsPack.exe --smoke" in windows_runs
    # MCP stdio initialize round-trip against the built server binary.
    assert "DarsPackMcp" in windows_runs and "initialize" in windows_runs
    assert "DarsPackMcp" in linux_runs and "initialize" in linux_runs
    # The publish job needs both platform jobs, so every smoke above
    # gates the release.
    assert set(doc["jobs"]["publish"]["needs"]) == {"windows", "linux"}


def test_release_publish_is_one_step_without_installs():
    doc = _workflow("release.yml")
    publish = doc["jobs"]["publish"]
    publish_steps = _steps(publish)
    creating = [s for s in publish_steps if "gh release create" in str(s.get("run", ""))]
    assert len(creating) == 1
    run = str(creating[0].get("run", ""))
    # One complete publish: all assets, one checksums file, beta
    # prerelease handling and the not-found distinction in the same step.
    for asset in ("DarsPack-Setup.exe", "DarsPack-windows.zip",
                  "DarsPack-linux.tar.gz", "SHA256SUMS.txt"):
        assert asset in run
    assert "sha256sum" in run
    assert "--prerelease" in run
    assert "gh release view" in run
    assert "not found" in run
    # The publish job never installs anything.
    for step in publish_steps:
        assert "pip install" not in str(step.get("run", ""))
    # Publishing is serialised in one shared concurrency group.
    concurrency = publish["concurrency"]
    assert concurrency["group"]
    assert concurrency.get("cancel-in-progress") is False
    # Dry runs (and non-tag manual runs) publish nothing: the job is
    # gated on a tag ref with dry_run off.
    condition = str(publish.get("if", ""))
    assert "ref_type == 'tag'" in condition
    assert "dry_run" in condition


def test_release_platform_build_venvs_use_build_requirements():
    doc = _workflow("release.yml")
    for platform, venv_python in (("windows", ".venv/Scripts/python"),
                                  ("linux", ".venv-linux/bin/python")):
        runs = _runs(doc["jobs"][platform])
        assert any("requirements-build.txt" in run and venv_python in run
                   for run in runs), platform
        assert not any(f"{venv_python} -m pip install -r requirements-dev.txt" in run
                       for run in runs), platform


def test_release_artifact_names_are_slash_safe():
    doc = _workflow("release.yml")
    for job_name in ("windows", "linux", "publish"):
        job = doc["jobs"][job_name]
        suffix_steps = [s for s in _steps(job) if s.get("id") == "artifact"]
        assert suffix_steps, job_name
        assert "tr '/' '-'" in str(suffix_steps[0].get("run", ""))
    windows_upload = [s for s in _steps(doc["jobs"]["windows"])
                      if str(s.get("uses", "")).startswith("actions/upload-artifact@")][0]
    assert "steps.artifact.outputs.suffix" in str(
        windows_upload.get("with", {}).get("name", ""))
    # A manual dry_run=false launch from a branch warns in the summary.
    assert "GITHUB_STEP_SUMMARY" in _all_runs(doc["jobs"]["windows"])


def test_release_reverting_publish_restructure_fails_gating():
    doc = _workflow("release.yml")
    assert _release_gating_ok(doc)
    # Move the publish step into the Windows job (the old shape): the
    # gating predicate must now fail.
    mutated = copy.deepcopy(doc)
    publish_step = next(s for s in _steps(mutated["jobs"]["publish"])
                        if "gh release create" in str(s.get("run", "")))
    mutated["jobs"]["windows"]["steps"].append(publish_step)
    assert not _release_gating_ok(mutated)
    # Dropping the needs edge must fail too.
    mutated2 = copy.deepcopy(doc)
    del mutated2["jobs"]["publish"]["needs"]
    assert not _release_gating_ok(mutated2)


# --- CI workflow structure ------------------------------------------------------

def test_ci_build_jobs_need_hygiene():
    doc = _workflow("ci.yml")
    assert {"test", "lint", "hygiene"} <= set(doc["jobs"]["build"]["needs"])
    assert {"test-linux", "lint", "hygiene"} <= set(doc["jobs"]["build-linux"]["needs"])


def test_ci_test_jobs_pin_node_and_skip_pip_upgrade():
    doc = _workflow("ci.yml")
    for job_name in ("test", "test-linux"):
        job = doc["jobs"][job_name]
        assert "--upgrade pip" not in _all_runs(job), job_name
        node_steps = [s for s in _steps(job)
                      if str(s.get("uses", "")).startswith("actions/setup-node@")]
        assert node_steps, job_name
        assert str(node_steps[0].get("with", {}).get("node-version", "")) == "22"


def test_ci_wheel_job_installs_into_clean_venv():
    doc = _workflow("ci.yml")
    assert "wheel" in doc["jobs"]
    runs = _all_runs(doc["jobs"]["wheel"])
    assert "pip wheel" in runs
    assert "import darspack.ui.app" in runs
    assert "Vazirmatn-Regular.ttf" in runs
    assert "web" in runs and "index.html" in runs
    assert "venv" in runs


def test_ci_lint_shellchecks_scripts():
    doc = _workflow("ci.yml")
    runs = _all_runs(doc["jobs"]["lint"])
    assert "shellcheck" in runs
    assert "scripts/*.sh" in runs


def test_ci_build_jobs_smoke_the_built_artifacts():
    doc = _workflow("ci.yml")
    assert "--smoke" in _all_runs(doc["jobs"]["build"])
    assert "unins000.exe" in _all_runs(doc["jobs"]["build"])
    assert "--smoke" in _all_runs(doc["jobs"]["build-linux"])
    assert "requirements-build.txt" in _all_runs(doc["jobs"]["build"])
    assert "requirements-build.txt" in _all_runs(doc["jobs"]["build-linux"])


def test_ci_apt_retry_present_where_qt_libs_install():
    doc = _workflow("ci.yml")
    for job_name in ("test-linux", "build-linux", "wheel"):
        assert "apt-cache policy libegl1" in _all_runs(doc["jobs"][job_name]), job_name


def test_every_checkout_disables_persisted_credentials():
    for name in ("ci.yml", "release.yml"):
        doc = _workflow(name)
        checkouts = _checkout_steps(doc)
        assert checkouts, name
        for step in checkouts:
            assert step.get("with", {}).get("persist-credentials") is False, name


def test_workflow_action_refs_are_pinned():
    """Every `uses:` ref (walked recursively through the parsed
    document) is either a full 40-hex commit SHA or a version tag
    such as ``v4``/``v5``. Tag refs in these files carry a version
    comment next to the pin in the raw text; comments are not part
    of the parsed structure, so the enforceable rule asserted here
    is the ref shape itself."""
    hex40 = re.compile(r"^[0-9a-f]{40}$")
    version_tag = re.compile(r"^v?\d+(\.\d+)*$")
    for name in ("ci.yml", "release.yml"):
        doc = _workflow(name)
        refs = _walk_uses(doc)
        assert refs, name
        for ref in refs:
            assert "@" in ref, ref
            tail = ref.rsplit("@", 1)[1].strip()
            # A trailing comment never reaches the parsed value.
            tail = tail.split("#")[0].strip()
            assert hex40.match(tail) or version_tag.match(tail), \
                f"{name}: unpinned action ref {ref!r}"


# --- leaked-widget / stuck-thread reporting helpers (pure) ----------------------

def _conftest_helpers():
    spec = importlib.util.spec_from_file_location(
        "darspack_conftest_helpers", ROOT / "tests" / "conftest.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules.setdefault("darspack_conftest_helpers", module)
    spec.loader.exec_module(module)
    return module


class _FakeWidget:
    def __init__(self, name, title):
        self._name = name
        self._title = title

    def objectName(self):
        return self._name

    def windowTitle(self):
        return self._title


def test_leaked_widget_names_report_new_widgets_only():
    helpers = _conftest_helpers()
    existing = _FakeWidget("main-window", "کتابخانه")
    leaked = _FakeWidget("export-dialog", "خروجی")
    names = helpers.leaked_widget_names([existing], [existing, leaked])
    assert names == ["_FakeWidget('export-dialog', 'خروجی')"]
    assert helpers.leaked_widget_names([existing], [existing]) == []


class _FakeThread:
    def __init__(self, name, finished):
        self.name = name
        self._finished = finished

    def wait(self, _milliseconds):
        return self._finished


def test_wait_for_threads_names_stuck_threads_within_budget():
    helpers = _conftest_helpers()
    stuck = helpers.wait_for_threads(
        [_FakeThread("worker-a", True), _FakeThread("worker-b", False)],
        budget_seconds=0.01)
    assert stuck == ["_FakeThread('worker-b')"]


# --- hygiene guard --------------------------------------------------------------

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


def _git_repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    script = repo / "scripts" / "check_hygiene.sh"
    script.parent.mkdir()
    shutil.copy2(ROOT / "scripts" / "check_hygiene.sh", script)
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True,
                   capture_output=True, timeout=60)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo,
                   check=True, capture_output=True, timeout=60)
    subprocess.run(["git", "config", "user.name", "t"], cwd=repo,
                   check=True, capture_output=True, timeout=60)
    return repo


@pytest.mark.skipif(_bash() is None or shutil.which("git") is None,
                    reason="bash/git not available")
def test_hygiene_flags_obvious_secret_shape(tmp_path):
    repo = _git_repo(tmp_path)
    token = "ghp_" + "A" * 36          # built at runtime, not a literal
    (repo / "notes.txt").write_text(f"token = \"{token}\"\n", encoding="utf-8")
    subprocess.run(["git", "add", "notes.txt", "scripts/check_hygiene.sh"],
                   cwd=repo, check=True, capture_output=True, timeout=60)
    env = dict(os.environ, GUARD_NAMES="never-matches-anything")
    proc = subprocess.run([_bash(), "scripts/check_hygiene.sh"], cwd=repo,
                          env=env, capture_output=True, text=True, timeout=60)
    assert proc.returncode != 0
    assert "notes.txt" in proc.stdout + proc.stderr
    assert "revoke/rotate" in proc.stdout + proc.stderr


@pytest.mark.skipif(_bash() is None or shutil.which("git") is None,
                    reason="bash/git not available")
def test_hygiene_ignores_binary_files_and_placeholders(tmp_path):
    repo = _git_repo(tmp_path)
    token = "ghp_" + "A" * 36          # built at runtime, not a literal
    (repo / "secret.bin").write_bytes(b"\x00binary\n" + token.encode())
    (repo / "notes.txt").write_text(
        f'password = "example-{token}"\n', encoding="utf-8")
    subprocess.run(["git", "add", "secret.bin", "notes.txt",
                    "scripts/check_hygiene.sh"],
                   cwd=repo, check=True, capture_output=True, timeout=60)
    env = dict(os.environ, GUARD_NAMES="never-matches-anything")
    proc = subprocess.run([_bash(), "scripts/check_hygiene.sh"], cwd=repo,
                          env=env, capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stdout + proc.stderr


@pytest.mark.skipif(_bash() is None or shutil.which("git") is None,
                    reason="bash/git not available")
def test_hygiene_matches_non_ascii_paths(tmp_path):
    repo = _git_repo(tmp_path)
    guarded = "پنهان.md"
    (repo / guarded).write_text("x\n", encoding="utf-8")
    subprocess.run(["git", "add", guarded, "scripts/check_hygiene.sh"],
                   cwd=repo, check=True, capture_output=True, timeout=60)
    env = dict(os.environ, GUARD_NAMES=guarded)
    proc = subprocess.run([_bash(), "scripts/check_hygiene.sh"], cwd=repo,
                          env=env, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=60)
    assert proc.returncode != 0
    assert guarded in proc.stdout + proc.stderr


# --- install-linux.sh ------------------------------------------------------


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
