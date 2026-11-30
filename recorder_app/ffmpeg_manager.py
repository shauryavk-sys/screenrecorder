"""Locate, download and query FFmpeg. Cross-platform (Windows + macOS)."""

from __future__ import annotations

import platform
import re
import shutil
import ssl
import subprocess
import sys
import urllib.request
import zipfile
from pathlib import Path

APP_DIR = (
    Path(sys.executable).resolve().parent
    if getattr(sys, "frozen", False)  # PyInstaller bundle: keep ffmpeg next to the exe
    else Path(__file__).resolve().parent.parent
)
BIN_DIR = APP_DIR / "bin"

IS_WINDOWS = sys.platform == "win32"
IS_MACOS = sys.platform == "darwin"

EXE_NAME = "ffmpeg.exe" if IS_WINDOWS else "ffmpeg"

# stable "latest" redirects from martin-riedl.de static builds, plus fallbacks
if IS_WINDOWS:
    FFMPEG_MIRRORS = [
        "https://ffmpeg.martin-riedl.de/redirect/latest/win/amd64/release/ffmpeg.zip",
        "https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-win64-gpl.zip",
        "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip",
    ]
elif IS_MACOS:
    _arch = "arm64" if platform.machine() == "arm64" else "amd64"
    FFMPEG_MIRRORS = [
        f"https://ffmpeg.martin-riedl.de/redirect/latest/macos/{_arch}/release/ffmpeg.zip",
    ]
else:
    FFMPEG_MIRRORS = []

CREATE_NO_WINDOW = 0x08000000 if IS_WINDOWS else 0


def _run(args: list[str], timeout: int = 60) -> subprocess.CompletedProcess:
    return subprocess.run(
        args,
        capture_output=True,
        text=True,
        timeout=timeout,
        creationflags=CREATE_NO_WINDOW,
    )


def _ssl_context() -> ssl.SSLContext | None:
    """Prefer certifi's CA bundle (fixes chain-validation quirks)."""
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return None  # urllib falls back to the system default


def find_executable(name: str) -> str | None:
    """Return path to ffmpeg/ffprobe, preferring the app-local bin folder."""
    exe = f"{name}.exe" if IS_WINDOWS else name
    local = BIN_DIR / exe
    if local.is_file():
        return str(local)
    return shutil.which(name)


def ffmpeg_path() -> str | None:
    return find_executable("ffmpeg")


def ffprobe_path() -> str | None:
    return find_executable("ffprobe")


def ffmpeg_version() -> str | None:
    path = ffmpeg_path()
    if not path:
        return None
    try:
        out = _run([path, "-version"]).stdout
        return out.splitlines()[0] if out else "unknown"
    except Exception:
        return None


def download_ffmpeg(progress_cb=None) -> Path:
    """Download a static FFmpeg build into ./bin. progress_cb(done_bytes, total_bytes)."""
    last_error: Exception | None = None
    for url in FFMPEG_MIRRORS:
        try:
            return _download_from(url, progress_cb)
        except Exception as exc:  # try the next mirror
            last_error = exc
    raise RuntimeError(f"All FFmpeg download mirrors failed. Last error: {last_error}")


def _download_from(url: str, progress_cb=None) -> Path:
    BIN_DIR.mkdir(exist_ok=True)
    zip_path = BIN_DIR / "ffmpeg-download.zip"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=60, context=_ssl_context()) as resp, \
                open(zip_path, "wb") as fh:
            total = int(resp.headers.get("Content-Length") or 0)
            done = 0
            while True:
                chunk = resp.read(1 << 20)
                if not chunk:
                    break
                fh.write(chunk)
                done += len(chunk)
                if progress_cb:
                    progress_cb(done, total)
        wanted = {"ffmpeg.exe", "ffprobe.exe"} if IS_WINDOWS else {"ffmpeg", "ffprobe"}
        with zipfile.ZipFile(zip_path) as zf:
            for member in zf.namelist():
                base = Path(member).name
                if base in wanted:
                    dest = BIN_DIR / base
                    with zf.open(member) as src, open(dest, "wb") as dst:
                        shutil.copyfileobj(src, dst)
                    if not IS_WINDOWS:
                        dest.chmod(0o755)
    finally:
        zip_path.unlink(missing_ok=True)
    if not ffmpeg_path():
        raise RuntimeError("FFmpeg download completed but the ffmpeg binary was not found.")
    return BIN_DIR


# ---------------------------------------------------------------- devices

# avfoundation device name -> index, refreshed by list_devices() on macOS
_AVF_INDEX: dict[str, dict[str, int]] = {"audio": {}, "video": {}}

_DSHOW_RE = re.compile(r'"(?P<name>.+)" \((?P<kind>audio|video)\)')
_AVF_SECTION_RE = re.compile(r"AVFoundation (audio|video) devices:")
_AVF_DEVICE_RE = re.compile(r"\[(?P<idx>\d+)\] (?P<name>.+)$")


def list_devices() -> dict[str, list[str]]:
    """Enumerate capture devices: {'audio': [...names], 'video': [...names]}.

    Windows uses DirectShow, macOS uses AVFoundation. On macOS the
    name->index mapping is cached for avfoundation_index().
    """
    if IS_WINDOWS:
        return _list_dshow_devices()
    if IS_MACOS:
        return _list_avfoundation_devices()
    return {"audio": [], "video": []}


def _list_dshow_devices() -> dict[str, list[str]]:
    devices: dict[str, list[str]] = {"audio": [], "video": []}
    path = ffmpeg_path()
    if not path:
        return devices
    try:
        proc = _run([path, "-hide_banner", "-list_devices", "true",
                     "-f", "dshow", "-i", "dummy"], timeout=30)
    except Exception:
        return devices
    for line in proc.stderr.splitlines():
        m = _DSHOW_RE.search(line)
        if m and "Alternative name" not in line:
            name = m.group("name")
            kind = m.group("kind")
            if name not in devices[kind]:
                devices[kind].append(name)
    return devices


def _list_avfoundation_devices() -> dict[str, list[str]]:
    devices: dict[str, list[str]] = {"audio": [], "video": []}
    path = ffmpeg_path()
    if not path:
        return devices
    try:
        proc = _run([path, "-hide_banner", "-f", "avfoundation",
                     "-list_devices", "true", "-i", ""], timeout=30)
    except Exception:
        return devices
    _AVF_INDEX["audio"].clear()
    _AVF_INDEX["video"].clear()
    section = None
    for line in proc.stderr.splitlines():
        sec = _AVF_SECTION_RE.search(line)
        if sec:
            section = sec.group(1)
            continue
        m = _AVF_DEVICE_RE.search(line)
        if m and section:
            name = m.group("name").strip()
            idx = int(m.group("idx"))
            devices[section].append(name)
            _AVF_INDEX[section][name] = idx
    return devices


def avfoundation_index(name: str, kind: str) -> int | None:
    """Map an AVFoundation device name to its capture index."""
    return _AVF_INDEX.get(kind, {}).get(name)


def avfoundation_screen_index() -> int:
    """Index of the screen capture device ('Capture screen 0' etc.)."""
    for name, idx in _AVF_INDEX.get("video", {}).items():
        if "capture screen" in name.lower():
            return idx
    return 1  # fallback: screen is conventionally video index 1
