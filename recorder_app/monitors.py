"""Monitor and window enumeration.

Windows uses Win32 APIs via ctypes (no third-party deps). On macOS there is
no equally cheap API for monitor geometry, so the tkinter screen size is
used instead and window enumeration is unavailable (returns an empty list).
"""

from __future__ import annotations

import sys
from dataclasses import dataclass


@dataclass
class Monitor:
    name: str
    x: int
    y: int
    width: int
    height: int
    primary: bool = False

    @property
    def label(self) -> str:
        tag = " (Primary)" if self.primary else ""
        return f"{self.name}: {self.width}x{self.height}{tag}"


if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32

    class MONITORINFOEXW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("rcMonitor", wintypes.RECT),
            ("rcWork", wintypes.RECT),
            ("dwFlags", wintypes.DWORD),
            ("szDevice", wintypes.WCHAR * 32),
        ]

    MONITORENUMPROC = ctypes.WINFUNCTYPE(
        wintypes.BOOL, wintypes.HMONITOR, wintypes.HDC,
        ctypes.POINTER(wintypes.RECT), wintypes.LPARAM,
    )
    MONITORINFOF_PRIMARY = 0x00000001

    def get_monitors() -> list[Monitor]:
        monitors: list[Monitor] = []

        def _cb(hmon, hdc, lprect, lparam):
            info = MONITORINFOEXW()
            info.cbSize = ctypes.sizeof(MONITORINFOEXW)
            if user32.GetMonitorInfoW(hmon, ctypes.byref(info)):
                r = info.rcMonitor
                monitors.append(
                    Monitor(
                        name=info.szDevice.replace("\\\\.\\", ""),
                        x=r.left,
                        y=r.top,
                        width=r.right - r.left,
                        height=r.bottom - r.top,
                        primary=bool(info.dwFlags & MONITORINFOF_PRIMARY),
                    )
                )
            return True

        user32.EnumDisplayMonitors(None, None, MONITORENUMPROC(_cb), 0)
        monitors.sort(key=lambda m: not m.primary)
        return monitors

    def get_virtual_screen() -> tuple[int, int, int, int]:
        """(x, y, width, height) of the full virtual desktop (may have negative origin)."""
        x = user32.GetSystemMetrics(76)  # SM_XVIRTUALSCREEN
        y = user32.GetSystemMetrics(77)  # SM_YVIRTUALSCREEN
        w = user32.GetSystemMetrics(78)  # SM_CXVIRTUALSCREEN
        h = user32.GetSystemMetrics(79)  # SM_CYVIRTUALSCREEN
        return x, y, w, h

    WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def get_windows() -> list[str]:
        """Titles of visible top-level windows."""
        titles: list[str] = []
        own_pid = ctypes.windll.kernel32.GetCurrentProcessId()

        def _cb(hwnd, lparam):
            if not user32.IsWindowVisible(hwnd):
                return True
            length = user32.GetWindowTextLengthW(hwnd)
            if length <= 0:
                return True
            pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if pid.value == own_pid:
                return True
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, length + 1)
            title = buf.value.strip()
            if title and title != "Program Manager" and title not in titles:
                titles.append(title)
            return True

        user32.EnumWindows(WNDENUMPROC(_cb), 0)
        return sorted(titles, key=str.lower)

else:  # macOS and other platforms

    def _tk_screen_size() -> tuple[int, int]:
        """Screen size via tkinter (points; equals pixels at scale factor 1)."""
        import tkinter as tk
        root = tk.Tk()
        root.withdraw()
        try:
            return root.winfo_screenwidth(), root.winfo_screenheight()
        finally:
            root.destroy()

    def get_monitors() -> list[Monitor]:
        try:
            w, h = _tk_screen_size()
        except Exception:
            w, h = 1920, 1080
        return [Monitor(name="Main Display", x=0, y=0, width=w, height=h, primary=True)]

    def get_virtual_screen() -> tuple[int, int, int, int]:
        m = get_monitors()[0]
        return m.x, m.y, m.width, m.height

    def get_windows() -> list[str]:
        """Window-title capture is not available on macOS."""
        return []
