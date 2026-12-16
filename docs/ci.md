# CI and releases

GitHub Actions runs six jobs on every push to `main`, every pull request, and on demand (`.github/workflows/ci.yml`). Windows is the main target platform and Linux is supported too (since the Linux port), so the test jobs run on both operating systems; on a public repository those runners are free.

| Job | What it does |
|---|---|
| **tests** | The full pytest suite on both supported Python versions — 3.12 (the declared floor in `pyproject.toml`) and 3.14 (the development machine) — on Windows **and** on Linux. Qt runs headless (`QT_QPA_PLATFORM=offscreen`, also set in `tests/conftest.py`). A `coverage.xml` report is published as an artifact so it is always visible which lines the tests execute. |
| **lint** | `ruff check .` with a deliberately gentle, bug-catching-only ruleset (`ruff.toml`): syntax errors, undefined names, unused imports/variables. No formatting rules — the codebase predates the linter, and a clean run must stay meaningful instead of drowning in style churn. |
| **build** | The real Windows build, proving packaging never breaks: creates the `.venv` that `installer/build.bat` expects, runs PyInstaller (onedir app + headless `DarsPackMcp.exe`) and the Inno Setup installer (preinstalled on the runner), smoke-tests the portable exe headlessly and installs/uninstalls the setup silently into a scratch folder, zips the portable folder and uploads `DarsPack-windows.zip` + `DarsPack-Setup.exe` as downloadable artifacts (kept 14 days). A matching **Linux build** job runs `installer/build-linux.sh`, smoke-tests the built binary headlessly, and uploads the portable app folder. |
| **hygiene** | A guard that fails if any file that must stay out of git is ever committed (working notes, respondent data, …, including paths that were committed and later deleted). The list of guarded paths lives in the repo secret `GUARDED_PATHS` (newline-separated paths, matched case-insensitively), so the workflow file itself reveals nothing about what is guarded. Pull requests from forks receive no secrets: there the guard passes with a warning instead of failing on the missing secret. |

All workflow actions are pinned to full commit SHAs (the version tag is kept as a comment next to each pin), and the workflows run with least-privilege token permissions: read-only by default, `contents: write` only on the release publish jobs.

Node.js — preinstalled on the runners — covers the phone-client JavaScript syntax checks in `tests/test_web_client.py`; those tests skip gracefully when Node is absent (e.g. on a machine without it).

## Releases (`.github/workflows/release.yml`)

Releases are tag-driven and follow the standard GitHub two-channel convention:

- **Stable:** push tag `vX.Y.Z` (e.g. `v0.2.2`) → release named «DarsPack X.Y.Z», marked **Latest** by GitHub automatically.
- **Beta:** push tag `vX.Y.Z-beta.N` (e.g. `v0.2.2-beta.1`, counter from 1) → release named «DarsPack X.Y.Z-beta.1», published as a **Pre-release** — it never takes the Latest badge. (`-alpha.N` / `-rc.N` behave the same way.)

The pipeline has two jobs. The Windows job runs the gates (full pytest suite and `ruff check .`, the same ruleset as CI), then the **version consistency gate** (`scripts/check_release_tag.py`: the tag, `__version__` in `src/darspack/__init__.py` and `AppVersion` in `installer/DarsPack.iss` must all agree, with the app displaying exactly what the tag says), builds with PyInstaller + Inno Setup, writes `SHA256SUMS.txt` over the Windows artifacts, and creates the GitHub Release with `DarsPack-Setup.exe`, `DarsPack-windows.zip` and `SHA256SUMS.txt` attached. The Linux job then runs the same lint/test gates, builds the portable folder with `installer/build-linux.sh`, smoke-tests the binary headlessly, adds `DarsPack-linux.tar.gz` to the same release, and extends `SHA256SUMS.txt` to cover it (replacing the Linux line on re-runs, never duplicating it).

Publishing is idempotent: each publish step checks whether the release already exists for the tag and, when it does, re-uploads the assets with `--clobber` (and refreshes title/notes) instead of failing — a re-run after a half-finished publish completes the same release.

Release notes come from `docs/releases/<tag>.md` when that file exists (a curated changelog committed with the version bump, so the notes always match the tagged code); otherwise the workflow falls back to GitHub's generated notes (a `## What's Changed` list of merged PRs plus a Full Changelog link).

To cut a release:

1. Bump `__version__` (`src/darspack/__init__.py`) and `MyAppVersion` (`installer/DarsPack.iss`, numeric-only) in one commit, add `docs/releases/<tag>.md`, and let CI go green.
2. `git tag v0.2.2-beta.1 && git push origin v0.2.2-beta.1` — the beta publishes as a Pre-release with the changelog as its body.
3. After the beta is confirmed, set `__version__` back to the plain number and tag `v0.2.2` — that release becomes Latest.

The pipeline can be rehearsed without publishing anything: run the Release workflow manually (Actions → Release → Run workflow) with **dry_run** enabled (the default) — it gates, builds and uploads artifacts but creates no release and uploads nothing to one. A tag push publishes unless a manual run explicitly asked for a dry run.
