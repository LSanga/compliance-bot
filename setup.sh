#!/bin/bash
# One-time macOS setup: Python environment, Chromium, and a Dock-friendly launcher app.
# Safe to re-run (to repair, update dependencies, or after moving this folder).
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV="$PROJECT_DIR/.venv"
APP_NAME="Compliance Bot"
APP_DIR="$HOME/Applications/$APP_NAME.app"
MIN_VERSION="3.10"

step() { printf '\n\033[1m==> %s\033[0m\n' "$1"; }
fail() { printf '\n\033[31mSetup failed:\033[0m %s\n' "$1" >&2; exit 1; }

[[ "$(uname)" == "Darwin" ]] || fail "this script is for macOS."
[[ -f "$PROJECT_DIR/gui.py" && -f "$PROJECT_DIR/requirements.txt" ]] \
    || fail "run this script from inside the compliance-bot folder."

# Returns 0 for Python >= 3.10 with working Tk, 2 if only Tk is missing.
check_python() {
    "$1" - <<'PY' 2>/dev/null
import sys
if sys.version_info < (3, 10):
    sys.exit(1)
try:
    import tkinter
    tkinter.Tcl()
except Exception:
    sys.exit(2)
PY
}

step "Looking for Python $MIN_VERSION or newer"
PYTHON=""
TK_MISSING=""
candidates=()
for v in 3.14 3.13 3.12 3.11 3.10; do
    candidates+=(
        "/Library/Frameworks/Python.framework/Versions/$v/bin/python3"
        "/opt/homebrew/bin/python$v"
        "/usr/local/bin/python$v"
    )
done
candidates+=("$(command -v python3 || true)")

for candidate in "${candidates[@]}"; do
    [[ -n "$candidate" && -x "$candidate" ]] || continue
    if check_python "$candidate"; then
        PYTHON="$candidate"
        break
    elif [[ $? -eq 2 && -z "$TK_MISSING" ]]; then
        TK_MISSING="$candidate"
    fi
done

if [[ -z "$PYTHON" ]]; then
    if [[ -n "$TK_MISSING" ]]; then
        version="$("$TK_MISSING" -c 'import sys; print(f"{sys.version_info[0]}.{sys.version_info[1]}")')"
        fail "found $TK_MISSING but it has no Tk (GUI) support.
  Fix: brew install python-tk@$version   (or install Python from https://www.python.org/downloads/)"
    fi
    fail "no Python $MIN_VERSION+ found (macOS includes 3.9, which is too old).
  Install the latest Python from https://www.python.org/downloads/ and run this script again."
fi
echo "Using $PYTHON ($("$PYTHON" --version))"

step "Preparing the virtual environment (.venv)"
if [[ -x "$VENV/bin/python" ]] && check_python "$VENV/bin/python"; then
    echo "Reusing existing .venv"
else
    "$PYTHON" -m venv --clear "$VENV"
fi
VENV_PY="$VENV/bin/python"

step "Installing Python dependencies"
"$VENV_PY" -m pip install --quiet --upgrade pip
"$VENV_PY" -m pip install --quiet -r "$PROJECT_DIR/requirements.txt"

step "Installing the Chromium browser used for captures"
"$VENV_PY" -m playwright install chromium

step "Creating the launcher app"
# Script-based apps can be launched under Rosetta; pin the venv's architecture.
ARCH="$("$VENV_PY" -c 'import platform; print(platform.machine())')"
mkdir -p "$APP_DIR/Contents/MacOS" "$APP_DIR/Contents/Resources"

cat >"$APP_DIR/Contents/Info.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>CFBundleName</key><string>$APP_NAME</string>
    <key>CFBundleDisplayName</key><string>$APP_NAME</string>
    <key>CFBundleIdentifier</key><string>local.compliance-bot.launcher</string>
    <key>CFBundleExecutable</key><string>launcher</string>
    <key>CFBundleIconFile</key><string>AppIcon</string>
    <key>CFBundlePackageType</key><string>APPL</string>
    <key>CFBundleShortVersionString</key><string>1.0</string>
    <key>NSHighResolutionCapable</key><true/>
</dict>
</plist>
PLIST

{
    echo '#!/bin/bash'
    printf 'PROJECT_DIR=%q\n' "$PROJECT_DIR"
    printf 'ARCH=%q\n' "$ARCH"
    cat <<'LAUNCHER'
PYTHON="$PROJECT_DIR/.venv/bin/python"
# Apps opened from Finder/Dock don't get the Homebrew paths (needed for Tesseract).
export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"

alert() {
    /usr/bin/osascript -e 'on run argv' \
        -e 'display alert "Compliance Bot" message (item 1 of argv) as critical' \
        -e 'end run' "$1" >/dev/null 2>&1
}

if [[ ! -x "$PYTHON" || ! -f "$PROJECT_DIR/gui.py" ]]; then
    alert "Compliance Bot was not found at:
$PROJECT_DIR

If you moved or renamed the folder, run setup.sh again from its new location."
    exit 1
fi

cd "$PROJECT_DIR" || exit 1
exec /usr/bin/arch "-$ARCH" "$PYTHON" gui.py >"$PROJECT_DIR/launcher.log" 2>&1
LAUNCHER
} >"$APP_DIR/Contents/MacOS/launcher"
chmod +x "$APP_DIR/Contents/MacOS/launcher"

if [[ -f "$PROJECT_DIR/icon.png" ]]; then
    iconset="$(mktemp -d)/AppIcon.iconset"
    mkdir -p "$iconset"
    for size in 16 32 128 256 512; do
        sips -z "$size" "$size" "$PROJECT_DIR/icon.png" --out "$iconset/icon_${size}x${size}.png" >/dev/null
        double=$((size * 2))
        sips -z "$double" "$double" "$PROJECT_DIR/icon.png" --out "$iconset/icon_${size}x${size}@2x.png" >/dev/null
    done
    iconutil -c icns "$iconset" -o "$APP_DIR/Contents/Resources/AppIcon.icns" \
        || echo "(Icon could not be created; the app will use a generic icon.)"
    rm -rf "$(dirname "$iconset")"
fi

# Refresh Finder/Dock so the new icon appears.
touch "$APP_DIR"
/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister \
    -f "$APP_DIR" >/dev/null 2>&1 || true

if ! command -v tesseract >/dev/null 2>&1 \
        && [[ ! -x /opt/homebrew/bin/tesseract && ! -x /usr/local/bin/tesseract ]]; then
    step "Optional: Tesseract not found"
    echo "OCR censoring will be skipped. To enable it later: brew install tesseract"
fi

step "Done"
echo "The app is in: $APP_DIR"
echo "Drag it from the Finder window that just opened onto your Dock, then click it to start."
echo "If it ever fails to open, check: $PROJECT_DIR/launcher.log"
open -R "$APP_DIR"
