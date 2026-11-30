import sys

from recorder_app.app import main

if __name__ == "__main__":
    if sys.platform not in ("win32", "darwin"):
        raise SystemExit("This app records the screen via platform capture APIs "
                         "(gdigrab/DirectShow on Windows, AVFoundation on macOS) "
                         "and only runs on Windows or macOS.")
    main()
