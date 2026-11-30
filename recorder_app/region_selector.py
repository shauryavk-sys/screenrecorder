"""Fullscreen overlay for drag-selecting a capture region."""

from __future__ import annotations

import tkinter as tk

from .monitors import get_virtual_screen


def _even(n: int) -> int:
    return n - (n % 2)


def select_region(parent: tk.Misc) -> tuple[int, int, int, int] | None:
    """Show a fullscreen overlay; return (x, y, w, h) in desktop coords or None."""
    vx, vy, vw, vh = get_virtual_screen()
    result: dict = {"rect": None}

    top = tk.Toplevel(parent)
    top.overrideredirect(True)
    top.attributes("-topmost", True)
    top.attributes("-alpha", 0.30)
    top.configure(bg="black")
    top.geometry(f"{vw}x{vh}+{vx}+{vy}")
    top.cursor = "crosshair"

    canvas = tk.Canvas(top, bg="black", highlightthickness=0, cursor="crosshair")
    canvas.pack(fill="both", expand=True)
    hint = canvas.create_text(
        vw // 2, 30,
        text="Drag to select a capture area   •   Esc / Right-click to cancel",
        fill="white", font=("Segoe UI", 16, "bold"),
    )

    state = {"x0": 0, "y0": 0, "rect_id": None}

    def on_press(event):
        state["x0"], state["y0"] = event.x_root, event.y_root
        state["rect_id"] = canvas.create_rectangle(
            event.x_root - vx, event.y_root - vy, event.x_root - vx, event.y_root - vy,
            outline="#00b0ff", width=3,
        )

    def on_drag(event):
        if state["rect_id"]:
            canvas.coords(
                state["rect_id"],
                state["x0"] - vx, state["y0"] - vy, event.x_root - vx, event.y_root - vy,
            )

    def on_release(event):
        x0, y0 = state["x0"], state["y0"]
        x1, y1 = event.x_root, event.y_root
        x, y = min(x0, x1), min(y0, y1)
        w, h = abs(x1 - x0), abs(y1 - y0)
        if w >= 32 and h >= 32:
            # x264/yuv420p needs even dimensions
            result["rect"] = (x, y, _even(w), _even(h))
        top.destroy()

    def cancel(_event=None):
        result["rect"] = None
        top.destroy()

    canvas.bind("<ButtonPress-1>", on_press)
    canvas.bind("<B1-Motion>", on_drag)
    canvas.bind("<ButtonRelease-1>", on_release)
    top.bind("<Escape>", cancel)
    top.bind("<ButtonPress-3>", cancel)
    top.focus_force()

    parent.wait_window(top)
    return result["rect"]
