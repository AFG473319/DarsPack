# CI and releases

GitHub Actions runs seven jobs on every push to `main`, every pull request, and on demand (`.github/workflows/ci.yml`). Windows is the main target platform and Linux is supported too (since the Linux port), so the test jobs run on both operating systems; on a public repository those runners are free.

| Job | What it does |
|---|---|
| **tests** | The full pytest suite on both supported Python versions — 3.12 (the declared floor in `pyproject.toml`) and 3.14 (the development machine) — on Windows **and** on Linux. Qt runs headless (`QT_QPA_PLATFORM=offscreen`, also set in `tests/conftest.py`). A pinned Node.js 22 (via `actions/setup-node`) covers the phone-client JavaScript checks. A `coverage.xml` report is published as an artifact so it is always visible which lines the tests execute. The pytest configuration in `pyproject.toml` prints the 20 slowest tests and every skip reason on each run, and caps a single hung test at 120 s (pytest-timeout, thread method) so a hang names itself instead of eating the whole job. |
| **lint** | `ruff check .` with a deliberately gentle, bug-catching-only ruleset (`ruff.toml`): syntax errors, undefined names, unused imports/variables. No formatting rules — the codebase predates the linter, and a clean run must stay meaningful instead of drowning in style churn. Also runs `shellcheck scripts/*.sh`. |
| **build** | The real Windows build, proving packaging never breaks: creates the `.venv` that `installer/build.bat` expects (from the build-only `requirements-build.txt`: runtime pins + PyInstaller), runs PyInstaller (onedir app + headless `DarsPackMcp.exe`) and the Inno Setup installer (preinstalled on the runner), smoke-tests the portable exe with `--smoke` (must exit 0), round-trips an MCP stdio `initialize`, installs/uninstalls the setup silently into a scratch folder (requiring `unins000.exe` to be present) and launches the installed exe with `--smoke`, zips the portable folder and uploads `DarsPack-windows.zip` + `DarsPack-Setup.exe` as downloadable artifacts (kept 14 days). Needs the tests, lint and hygiene jobs. A matching **Linux build** job runs `installer/build-linux.sh` from a build-only `.venv-linux`, smoke-tests the binary and the MCP server the same way, and uploads the portable app folder. |
| **wheel** | Builds the wheel with `pip wheel .`, installs it into a clean venv, imports `darspack.ui.app` offscreen and verifies the bundled package data (fonts/icons under `assets`, the web client under `web/client`) actually shipped. Needs the Linux tests, lint and hygiene jobs. |
| **hygiene** | A guard that fails if any file that must stay out of git is ever committed (working notes, respondent data, …, including paths that were committed and later deleted), or if a tracked text file contains an obvious secret shape (private-key headers, known token prefixes, password assignments). The list of guarded paths lives in the repo secret `GUARDED_PATHS` (newline-separated paths, matched case-insensitively, non-ASCII names included), so the workflow file itself reveals nothing about what is guarded. Pull requests from forks receive no secrets: there the guard passes with a warning instead of failing on the missing secret. |

All workflow actions are pinned to full commit SHAs or version tags (the version tag is kept as a comment next to each pin), checkouts never persist credentials, and the workflows run with least-privilege token permissions: read-only by default, `contents: write` only on the release publish job.

Node.js — installed at a pinned major (22) in the test jobs — covers the phone-client JavaScript syntax checks in `tests/test_web_client.py`; those tests skip gracefully when Node is absent (e.g. on a machine without it).

## Releases (`.github/workflows/release.yml`)

Releases are tag-driven and follow the standard GitHub two-channel convention:

- **Stable:** push tag `vX.Y.Z` (e.g. `v0.2.2`) → release named «DarsPack X.Y.Z», marked **Latest** by GitHub automatically.
- **Beta:** push tag `vX.Y.Z-beta.N` (e.g. `v0.2.2-beta.1`, counter from 1) → release named «DarsPack X.Y.Z-beta.1», published as a **Pre-release** — it never takes the Latest badge. (`-alpha.N` / `-rc.N` behave the same way.)

The pipeline has three jobs. The Windows and Linux platform jobs each run the gates (full pytest suite and `ruff check .`, the same ruleset as CI), the **version consistency gate** (`scripts/check_release_tag.py`: the tag, `__version__` in `src/darspack/__init__.py` and `AppVersion` in `installer/DarsPack.iss` must all agree, with the app displaying exactly what the tag says), build from the build-only `requirements-build.txt`, smoke-test the built app (`--smoke` must exit 0; the Windows installer smoke also requires `unins000.exe` and launches the installed exe; the MCP server gets a stdio `initialize` round-trip), and upload artifacts only — platform jobs never publish. One final **publish** job needs both platform jobs, downloads all artifacts, writes a single complete `SHA256SUMS.txt` covering every asset (`DarsPack-Setup.exe`, `DarsPack-windows.zip`, `DarsPack-linux.tar.gz`), and creates/uploads the GitHub Release once with all assets in one step; beta tags get `--prerelease`. Publishing is serialised in one shared concurrency group, and the publish job installs nothing.

Publishing is idempotent, but only on a clear answer: when the release already exists for the tag its assets are re-uploaded with `--clobber` (title/notes refreshed) instead of failing; when the release is clearly missing it is created with all assets. Any other `gh release view` failure (auth, network, ambiguous output) fails the job loudly instead of guessing — a re-run after a half-finished publish completes the same release once the cause is fixed.

Release notes come from `docs/releases/<tag>.md` when that file exists (a curated changelog committed with the version bump, so the notes always match the tagged code); otherwise the workflow falls back to GitHub's generated notes (a `## What's Changed` list of merged PRs plus a Full Changelog link).

To cut a release:

1. Bump `__version__` (`src/darspack/__init__.py`) and `MyAppVersion` (`installer/DarsPack.iss`, numeric-only) in one commit, add `docs/releases/<tag>.md`, and let CI go green.
2. `git tag v0.2.2-beta.1 && git push origin v0.2.2-beta.1` — the beta publishes as a Pre-release with the changelog as its body.
3. After the beta is confirmed, set `__version__` back to the plain number and tag `v0.2.2` — that release becomes Latest.

The pipeline can be rehearsed without publishing anything: run the Release workflow manually (Actions → Release → Run workflow) with **dry_run** enabled (the default) — it gates, builds and uploads artifacts but creates no release and uploads nothing to one. A tag push publishes unless a manual run explicitly asked for a dry run. A manual run with dry_run disabled but started from a branch publishes nothing (there is no tag to publish) and says so in the run summary. Artifact names carry a slash-sanitised ref suffix, so branch runs with slashes in their names upload cleanly.
