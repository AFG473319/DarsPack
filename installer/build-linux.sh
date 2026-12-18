#!/usr/bin/env bash
# Build script — one-command Linux build (PyInstaller onedir).
# PYTHONHASHSEED is fixed and timestamps are normalised where the
# toolchain supports it, which helps reproducibility; identical
# output across machines is not guaranteed (compiler, library and
# filesystem differences still apply).
# Usage: installer/build-linux.sh
# Output: dist/DarsPack/DarsPack  (+ dist/DarsPack/DarsPackMcp)
# Needs a venv with PyInstaller first:
#   python3 -m venv .venv-linux
#   .venv-linux/bin/pip install -r requirements-build.txt
set -euo pipefail
cd "$(dirname "$0")/.."

# Fixed hash seed so identical inputs build more alike artifacts, and a
# clean slate so files removed from the app cannot linger in dist/.
export PYTHONHASHSEED=0
rm -rf dist/DarsPack build

if [ -x .venv-linux/bin/pyinstaller ]; then
    PYINSTALLER=.venv-linux/bin/pyinstaller
elif [ -x .venv/bin/pyinstaller ]; then
    PYINSTALLER=.venv/bin/pyinstaller
else
    echo "PyInstaller not found. Create a venv first:"
    echo "  python3 -m venv .venv-linux"
    echo "  .venv-linux/bin/pip install -r requirements-build.txt"
    exit 1
fi

"$PYINSTALLER" --noconfirm --clean installer/darspack-linux.spec
echo
echo "Build output: dist/DarsPack/DarsPack"
