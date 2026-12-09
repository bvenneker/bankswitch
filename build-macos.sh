#!/usr/bin/env bash
# Build Bankswitch.app and a .dmg disk image - run this on a Mac.
#
# Put bankswitch.py, bankswitch.png and this script in one folder and run:
#     ./build-macos.sh
#
# The app is built for the kind of Mac this runs on (arm64 on Apple Silicon).
# Everything is installed in a private virtual environment inside ./build-macos;
# nothing is installed on the Mac itself.  Needs: python3 and an internet connection.
#
# GitHub runs this script automatically (.github/workflows/build-macos.yml),
# so you do not need a Mac yourself.
set -euo pipefail

cd "$(dirname "$0")"
[[ "$(uname)" == "Darwin" ]] || { echo "error: this script must run on a Mac"; exit 1; }
for f in bankswitch.py bankswitch.png; do
    [[ -f "$f" ]] || { echo "error: $f must be in the same folder as this script"; exit 1; }
done
command -v python3 >/dev/null || {
    echo "error: python3 not found - install it from https://www.python.org/downloads/macos/"; exit 1; }

VERSION="$(sed -n 's/^APP_VERSION = "\(.*\)"/\1/p' bankswitch.py)"
ARCH="$(uname -m)"
BUILD="$PWD/build-macos"
APP="$BUILD/dist/Bankswitch.app"
DMG="$PWD/Bankswitch-$VERSION-macos-$ARCH.dmg"

echo "==> Building Bankswitch $VERSION for macOS ($ARCH)"
rm -rf "$BUILD"
mkdir -p "$BUILD"

echo "==> Virtual environment with PySide6 + PyInstaller"
python3 -m venv "$BUILD/venv"
"$BUILD/venv/bin/pip" install --quiet --upgrade pip
"$BUILD/venv/bin/pip" install --quiet PySide6-Essentials pyserial pyinstaller

echo "==> App icon"
ICONSET="$BUILD/bankswitch.iconset"
mkdir -p "$ICONSET"
for s in 16 32 128 256 512; do
    sips -z "$s" "$s" bankswitch.png --out "$ICONSET/icon_${s}x${s}.png" >/dev/null
    d=$((s * 2))
    sips -z "$d" "$d" bankswitch.png --out "$ICONSET/icon_${s}x${s}@2x.png" >/dev/null
done
iconutil -c icns "$ICONSET" -o "$BUILD/bankswitch.icns"

echo "==> Bundling Python + Qt with PyInstaller"
"$BUILD/venv/bin/pyinstaller" --noconfirm --clean --log-level WARN \
    --name Bankswitch --windowed \
    --icon "$BUILD/bankswitch.icns" \
    --osx-bundle-identifier io.github.bvenneker.bankswitch \
    --add-data "$PWD/bankswitch.png:." \
    --exclude-module tkinter \
    --distpath "$BUILD/dist" --workpath "$BUILD/work" --specpath "$BUILD" \
    "$PWD/bankswitch.py"

echo "==> Version info and signature"
PLIST="$APP/Contents/Info.plist"
plist_set() {   # key, type, value
    /usr/libexec/PlistBuddy -c "Set :$1 $3" "$PLIST" 2>/dev/null \
        || /usr/libexec/PlistBuddy -c "Add :$1 $2 $3" "$PLIST"
}
plist_set CFBundleShortVersionString string "$VERSION"
plist_set CFBundleVersion string "$VERSION"
plist_set NSHighResolutionCapable bool true
# Apple Silicon only runs signed code; an "ad-hoc" signature needs no Apple account
codesign --force --deep --sign - "$APP"

echo "==> Disk image"
STAGE="$BUILD/dmg"
mkdir -p "$STAGE"
ditto "$APP" "$STAGE/Bankswitch.app"
ln -s /Applications "$STAGE/Applications"
cat > "$STAGE/READ ME FIRST.txt" <<EOF
Bankswitch $VERSION for macOS
==============================

1. Drag Bankswitch onto the Applications folder in this window.

2. Open your Applications folder and double-click Bankswitch.
   macOS will say it cannot check the app for malicious software,
   because it is a free hobby program that is not registered with Apple.
   Click "Done" (not "Move to Bin").

3. Open System Settings > Privacy & Security and scroll down to "Security".
   You will see a line saying Bankswitch was blocked. Click "Open Anyway",
   then "Open Anyway" again, and enter your Mac password.
   (The button only appears for about an hour after step 2.)

From then on Bankswitch opens normally with a double-click.

Alternative for step 2 and 3, in the Terminal app:
    xattr -dr com.apple.quarantine /Applications/Bankswitch.app

Bankswitch needs nothing else installed. Build and Program scripts
written in Python need python3 on the Mac (macOS offers to install it
the first time you type python3 in the Terminal).

https://github.com/bvenneker/bankswitch
EOF
rm -f "$DMG"
for attempt in 1 2 3; do      # hdiutil is sometimes briefly "busy" on build servers
    if hdiutil create -volname "Bankswitch $VERSION" -srcfolder "$STAGE" -ov -format UDZO "$DMG" >/dev/null; then
        break
    fi
    [[ $attempt == 3 ]] && { echo "error: hdiutil failed"; exit 1; }
    sleep 5
done

echo
echo "Done: $DMG ($(du -h "$DMG" | cut -f1))"
echo "The build folder can be removed with:  rm -rf '$BUILD'"
