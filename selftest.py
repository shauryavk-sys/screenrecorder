"""Quick end-to-end smoke test: record ~2 s of a 640x480 screen region.

Run this after building the app on a Mac to verify the capture pipeline
(AVFoundation input forms, FFmpeg detection) works on that machine.

    python selftest.py
"""

import sys
import time
from pathlib import Path

from recorder_app import ffmpeg_manager
from recorder_app.recorder import Recorder, RecordingOptions


def main() -> int:
    ffmpeg = ffmpeg_manager.ffmpeg_path()
    if not ffmpeg:
        print("FAIL: ffmpeg not found (install with: python -m recorder_app ... "
              "or run build_mac.sh / 'brew install ffmpeg')")
        return 1
    print(f"ffmpeg: {ffmpeg}")

    devices = ffmpeg_manager.list_devices()
    print(f"devices: audio={devices['audio']} video={devices['video']}")

    opts = RecordingOptions(mode="region", x=0, y=0, width=640, height=480,
                            fps=24, fmt="MP4")
    if devices["audio"]:
        opts.mic_device = devices["audio"][0]

    out = Path("selftest_output.mp4")
    out.unlink(missing_ok=True)

    rec = Recorder(on_error=lambda m: print(f"ERROR: {m}"),
                   on_warning=lambda m: print(f"WARN: {m}"))
    print("recording 2 s ...")
    t0 = time.monotonic()
    rec.start(opts, out)
    time.sleep(2)
    result = rec.stop()
    elapsed = time.monotonic() - t0

    ok = result is not None and result.exists() and result.stat().st_size > 50 * 1024
    if ok:
        size_kb = result.stat().st_size // 1024
        print(f"OK  ({elapsed:.1f}s total, output {size_kb} KB) -> {result.resolve()}")
        return 0
    print("FAIL: no usable output was produced (see errors above)")
    out.unlink(missing_ok=True)
    return 1


if __name__ == "__main__":
    sys.exit(main())
