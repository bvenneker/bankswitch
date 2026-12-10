#!/usr/bin/env bash
# Build Bankswitch-<arch>.AppImage from bankswitch.py
#
# Put bankswitch.py, bankswitch.png and this script in one folder and run:
#     ./build-appimage.sh
#
# Everything is installed in a private virtual environment inside
# ./build-appimage - nothing is installed into your system Python.
# Needs: python3, python3-venv, curl (and an internet connection).
set -euo pipefail

cd "$(dirname "$(readlink -f "$0")")"
ARCH="$(uname -m)"
BUILD="$PWD/build-appimage"
APPDIR="$BUILD/AppDir"
OUT="$PWD/Bankswitch-$ARCH.AppImage"

for f in bankswitch.py bankswitch.png; do
    [[ -f "$f" ]] || { echo "error: $f must be in the same folder as this script"; exit 1; }
done
python3 -c "import venv, ensurepip" 2>/dev/null || {
    echo "error: python3-venv is missing.  Install it with:  sudo apt install python3-venv"; exit 1; }

echo "==> Fresh build folder"
rm -rf "$BUILD"
mkdir -p "$BUILD"

echo "==> Virtual environment with PySide6 + PyInstaller (this takes a minute)"
python3 -m venv "$BUILD/venv"
"$BUILD/venv/bin/pip" install --quiet --upgrade pip
# PySide6-Essentials = QtCore/QtGui/QtWidgets only, keeps the AppImage small
"$BUILD/venv/bin/pip" install --quiet PySide6-Essentials pyserial pyinstaller

echo "==> Bundling Python + Qt with PyInstaller"
"$BUILD/venv/bin/pyinstaller" --noconfirm --clean --log-level WARN \
    --name bankswitch --windowed \
    --add-data "$PWD/bankswitch.png:." \
    --exclude-module tkinter \
    --exclude-module serial.tools.list_ports_windows --exclude-module serial.tools.list_ports_osx \
    --exclude-module serial.serialwin32 --exclude-module serial.win32 \
    --distpath "$BUILD/dist" --workpath "$BUILD/work" --specpath "$BUILD" \
    "$PWD/bankswitch.py"

echo "==> Assembling AppDir"
mkdir -p "$APPDIR/usr/lib" \
         "$APPDIR/usr/share/applications" \
         "$APPDIR/usr/share/icons/hicolor/256x256/apps"
cp -a "$BUILD/dist/bankswitch" "$APPDIR/usr/lib/bankswitch"
cp bankswitch.png "$APPDIR/bankswitch.png"
cp bankswitch.png "$APPDIR/usr/share/icons/hicolor/256x256/apps/bankswitch.png"
ln -s bankswitch.png "$APPDIR/.DirIcon"

cat > "$APPDIR/bankswitch.desktop" <<'EOF'
[Desktop Entry]
Type=Application
Name=Bankswitch
Comment=IDE for 6502/Z80 assembly and ESP32 Arduino sketches
Exec=bankswitch %F
Icon=bankswitch
Terminal=false
Categories=Development;IDE;
StartupWMClass=bankswitch
EOF
cp "$APPDIR/bankswitch.desktop" "$APPDIR/usr/share/applications/"

cat > "$APPDIR/AppRun" <<'EOF'
#!/bin/sh
HERE="$(dirname "$(readlink -f "$0")")"
exec "$HERE/usr/lib/bankswitch/bankswitch" "$@"
EOF
chmod +x "$APPDIR/AppRun"

echo "==> Fetching appimagetool"
TOOL="$BUILD/appimagetool-$ARCH.AppImage"
curl -fL --progress-bar -o "$TOOL" \
    "https://github.com/AppImage/appimagetool/releases/download/continuous/appimagetool-$ARCH.AppImage"
chmod +x "$TOOL"

echo "==> Building AppImage"
rm -f "$OUT"
# extract-and-run: works even when FUSE is not installed
APPIMAGE_EXTRACT_AND_RUN=1 ARCH="$ARCH" "$TOOL" "$APPDIR" "$OUT"

[[ -f "$OUT" ]] || { echo "error: $OUT was not created; build folder kept for inspection"; exit 1; }

echo "==> Cleaning up"
rm -rf "$BUILD"                # only reached when everything above succeeded (set -e)

echo
echo "Done: $OUT ($(du -h "$OUT" | cut -f1))"
echo "Run it with:  $OUT [file.asm]"
