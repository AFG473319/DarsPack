#!/usr/bin/env bash
# Install a Linux build of DarsPack for the current user (no sudo needed).
#
#   installer/install-linux.sh            install dist/DarsPack
#   installer/install-linux.sh --uninstall
#
# Installs to ~/.local/share/DarsPack, puts a launcher in
# ~/.local/share/applications/darspack.desktop, and copies the icon
# next to the app. Build first with installer/build-linux.sh.
# Paths are resolved from this script's own location, so the script
# works from any current directory. The new build is staged beside the
# install dir and swapped in only after the copy fully succeeds; the
# previous install is kept until the swap completes and restored if
# anything fails in between — a broken copy never deletes a working
# install first.
# Uninstall is just: installer/install-linux.sh --uninstall
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

INSTALL_DIR="$HOME/.local/share/DarsPack"
DESKTOP_DIR="$HOME/.local/share/applications"
PARENT_DIR="$(dirname "$INSTALL_DIR")"

if [ "${1:-}" = "--uninstall" ]; then
    rm -rf "$INSTALL_DIR" "$DESKTOP_DIR/darspack.desktop"
    update-desktop-database "$DESKTOP_DIR" 2>/dev/null || true
    echo "DarsPack uninstalled. Your library was not touched."
    echo "(Library lives in ~/Documents/DarsPackLibrary or"
    echo " ~/.local/share/DarsPackLibrary — delete it yourself if you"
    echo " really want it gone.)"
    exit 0
fi

SRC_DIR="$REPO_ROOT/dist/DarsPack"
if [ ! -x "$SRC_DIR/DarsPack" ]; then
    echo "$SRC_DIR/DarsPack not found — build first:"
    echo "  installer/build-linux.sh"
    exit 1
fi

mkdir -p "$PARENT_DIR" "$DESKTOP_DIR"

STAGE_DIR="$(mktemp -d "$PARENT_DIR/.DarsPack-stage.XXXXXX")"
BACKUP_DIR=""

# On any failure before the swap completes: drop the staging dir and,
# if the old install was already moved aside, put it back.
cleanup_on_failure() {
    rm -rf "$STAGE_DIR"
    if [ -n "${BACKUP_DIR:-}" ] && [ -e "$BACKUP_DIR" ] && [ ! -e "$INSTALL_DIR" ]; then
        mv "$BACKUP_DIR" "$INSTALL_DIR" || true
    fi
}
trap cleanup_on_failure EXIT

cp -r "$SRC_DIR/." "$STAGE_DIR/"
chmod +x "$STAGE_DIR/DarsPack"
if [ -e "$STAGE_DIR/DarsPackMcp" ]; then
    chmod +x "$STAGE_DIR/DarsPackMcp"
fi
cp "$REPO_ROOT/src/darspack/assets/icon/darspack-128.png" "$STAGE_DIR/darspack.png"
sed "s|@INSTALL_DIR@|$INSTALL_DIR|g" "$REPO_ROOT/installer/darspack.desktop" \
    > "$STAGE_DIR/darspack.desktop.tmp"

# Swap: park the old install, move the staged one in, then drop the old.
if [ -e "$INSTALL_DIR" ]; then
    BACKUP_DIR="$PARENT_DIR/.DarsPack-old.$$"
    while [ -e "$BACKUP_DIR" ]; do
        BACKUP_DIR="$BACKUP_DIR.x"
    done
    mv "$INSTALL_DIR" "$BACKUP_DIR"
fi
if ! mv "$STAGE_DIR" "$INSTALL_DIR"; then
    echo "Install failed while swapping into place — previous install restored." >&2
    exit 1
fi

trap - EXIT
rm -rf "$STAGE_DIR"
if [ -n "$BACKUP_DIR" ]; then
    rm -rf "$BACKUP_DIR"
fi
mv "$INSTALL_DIR/darspack.desktop.tmp" "$DESKTOP_DIR/darspack.desktop"
update-desktop-database "$DESKTOP_DIR" 2>/dev/null || true

echo "Installed to $INSTALL_DIR"
echo "Launch DarsPack from your app menu, or run: $INSTALL_DIR/DarsPack"
