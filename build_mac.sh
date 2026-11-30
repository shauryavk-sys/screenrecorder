#!/usr/bin/env bash
# Build ScreenRecorder.app + DMG on macOS.
# Usage: ./build_mac.sh
set -euo pipefail
cd "$(dirname "$0")"

PY=python3
VENV=.venv

echo "==> Setting up virtualenv"
if [ ! -d "$VENV" ]; then
    $PY -m venv "$VENV"
fi
source "$VENV/bin/activate"
python -m pip install --upgrade pip

echo "==> Installing dependencies"
pip install customtkinter pillow pystray certifi pyinstaller
# keyboard is optional on macOS (global hotkeys); don't fail the build
pip install keyboard || true

echo "==> Ensuring FFmpeg"
if ! python -c "from recorder_app import ffmpeg_manager; exit(0 if ffmpeg_manager.ffmpeg_path() else 1)"; then
    python -c "from recorder_app import ffmpeg_manager; ffmpeg_manager.download_ffmpeg()"
fi
python -c "from recorder_app import ffmpeg_manager; print(ffmpeg_manager.ffmpeg_version())"

if [ "${SKIP_SELFTEST:-0}" = "1" ]; then
    echo "==> Skipping self-test (SKIP_SELFTEST=1; CI runners cannot grant capture permissions)"
else
    echo "==> Running capture self-test (grant Screen Recording permission when asked)"
    python selftest.py || echo "WARNING: self-test failed; the app may still work after granting permissions in System Settings."
fi

echo "==> Building app with PyInstaller"
python -m PyInstaller --noconfirm --clean --windowed --name ScreenRecorder \
    --collect-all customtkinter --collect-data certifi main.py

echo "==> Bundling FFmpeg into the app"
MACOS_DIR="dist/ScreenRecorder.app/Contents/MacOS"
mkdir -p "$MACOS_DIR/bin"
FFMPEG_SRC="$(python -c 'from recorder_app import ffmpeg_manager; print(ffmpeg_manager.ffmpeg_path())')"
cp "$FFMPEG_SRC" "$MACOS_DIR/bin/ffmpeg"
chmod +x "$MACOS_DIR/bin/ffmpeg"

echo "==> Adding privacy descriptions to Info.plist"
PLIST="dist/ScreenRecorder.app/Contents/Info.plist"
add_key() {
    /usr/libexec/PlistBuddy -c "Add :$1 string $2" "$PLIST" 2>/dev/null || \
    /usr/libexec/PlistBuddy -c "Set :$1 $2" "$PLIST" || true
}
add_key NSMicrophoneUsageDescription "Screen Recorder captures microphone audio for your recordings."
add_key NSCameraUsageDescription "Screen Recorder captures webcam video for picture-in-picture overlays."
add_key NSScreenCaptureDescription "Screen Recorder captures your screen."

echo "==> Creating DMG"
hdiutil create -volname ScreenRecorder -srcfolder "dist/ScreenRecorder.app" \
    -ov -format UDZO "ScreenRecorder-mac.dmg"

echo ""
echo "Done. Distributable: ScreenRecorder-mac.dmg"
echo "The app is unsigned: open it with right-click -> Open, or run:"
echo "  xattr -dr com.apple.quarantine dist/ScreenRecorder.app"
