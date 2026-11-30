"""Minimal, modern screen recorder UI (customtkinter)."""

from __future__ import annotations

import datetime
import os
import queue
import subprocess
import sys
import threading
from pathlib import Path
from tkinter import filedialog, messagebox

import customtkinter as ctk

from . import ffmpeg_manager
from .monitors import get_monitors, get_virtual_screen, get_windows
from .recorder import FORMAT_EXT, Recorder, RecordingOptions
from .region_selector import select_region

DEFAULT_OUTPUT = Path.home() / "Videos" / "ScreenRecorder"

# ---- design tokens ----
BG = "#131418"
CARD = "#1c1e24"
RING = "#3a3e49"
SWITCH_BG = "#2e313b"
SWITCH_BG_H = "#3a3e49"
TEXT = "#e8eaef"
SUBTLE = "#8a8f9d"
RED = "#e5484d"
RED_H = "#ef6461"
GREEN = "#4cc38a"
AMBER = "#f5a524"

QUALITY_CRF = {"High (CRF 20)": 20, "Balanced (CRF 23)": 23, "Small file (CRF 28)": 28}
if sys.platform == "darwin":
    ENCODERS = {
        "Auto (x264)": "libx264",
        "Apple (VideoToolbox)": "h264_videotoolbox",
    }
else:
    ENCODERS = {
        "Auto (x264)": "libx264",
        "NVIDIA (NVENC)": "h264_nvenc",
        "Intel (Quick Sync)": "h264_qsv",
        "AMD (AMF)": "h264_amf",
    }
WEBCAM_SIZES = {"Small (240px)": 240, "Medium (320px)": 320, "Large (480px)": 480}
HOTKEY_RECORD = "ctrl+alt+r"
HOTKEY_PAUSE = "ctrl+alt+p"

BASE_GEOMETRY = "520x640"


class CircleButton(ctk.CTkCanvas):
    """Round record/stop/pause/resume button drawn on a canvas."""

    def __init__(self, master, size: int, mode: str, command, bg: str = CARD):
        super().__init__(master, width=size, height=size, bg=bg,
                         highlightthickness=0, borderwidth=0, cursor="hand2")
        self._size = size
        self._mode = mode
        self._command = command
        self._hover = False
        self._enabled = True
        self.bind("<Button-1>", lambda _e: self._click())
        self.bind("<Enter>", lambda _e: self._set_hover(True))
        self.bind("<Leave>", lambda _e: self._set_hover(False))
        self._draw()

    def set_mode(self, mode: str):
        self._mode = mode
        self._draw()

    def set_enabled(self, enabled: bool):
        self._enabled = enabled
        self.configure(cursor="hand2" if enabled else "arrow")
        self._draw()

    def _click(self):
        if self._enabled:
            self._command()

    def _set_hover(self, hover: bool):
        self._hover = hover
        self._draw()

    def _draw(self):
        self.delete("all")
        s = self._size
        if self._mode == "record":
            self.create_oval(2, 2, s - 2, s - 2, outline=RING, width=3)
            m = 15 if (self._hover and self._enabled) else 17
            self.create_oval(m, m, s - m, s - m,
                             fill=RED_H if (self._hover and self._enabled) else RED, outline="")
        elif self._mode == "stop":
            ring = RED if self._enabled else RING
            self.create_oval(2, 2, s - 2, s - 2, outline=ring, width=3)
            r = s * 0.17
            fill = RED_H if (self._hover and self._enabled) else (RED if self._enabled else RING)
            self.create_rectangle(s / 2 - r, s / 2 - r, s / 2 + r, s / 2 + r,
                                  fill=fill, outline="")
        elif self._mode in ("pause", "play"):
            fill = SWITCH_BG_H if (self._hover and self._enabled) else SWITCH_BG
            self.create_oval(2, 2, s - 2, s - 2, fill=fill, outline="")
            if self._mode == "pause":
                bw, bh, gap = s * 0.10, s * 0.32, s * 0.10
                for cx in (s / 2 - gap - bw / 2, s / 2 + gap + bw / 2):
                    self.create_rectangle(cx - bw / 2, s / 2 - bh / 2,
                                          cx + bw / 2, s / 2 + bh / 2, fill=TEXT, outline="")
            else:
                r = s * 0.22
                self.create_polygon(s / 2 - r * 0.6, s / 2 - r, s / 2 - r * 0.6, s / 2 + r,
                                    s / 2 + r, s / 2, fill=TEXT, outline="")


class App(ctk.CTk):
    def __init__(self):
        super().__init__()
        ctk.set_appearance_mode("dark")
        self.configure(fg_color=BG)
        self.title("Screen Recorder")
        self.geometry(BASE_GEOMETRY)
        self.minsize(500, 620)

        self._queue: queue.Queue = queue.Queue()
        self._recorder = Recorder(
            on_error=lambda msg: self._queue.put(("error", msg)),
            on_warning=lambda msg: self._queue.put(("warning", msg)),
        )
        self._state = "idle"  # idle | countdown | recording | paused | finalizing
        self._region: tuple[int, int, int, int] | None = None
        self._output_path: Path | None = None
        self._tray_icon = None
        self._monitors = get_monitors()
        self._advanced_open = False

        self._build_ui()
        self._refresh_devices()
        self._setup_hotkeys()
        self.after(100, self._poll_queue)
        self.after(250, self._tick_timer)
        self.protocol("WM_DELETE_WINDOW", self._on_close)

    # ------------------------------------------------------------------- UI

    def _build_ui(self):
        outer = ctk.CTkFrame(self, fg_color="transparent")
        outer.pack(fill="both", expand=True, padx=16, pady=14)

        # header
        header = ctk.CTkFrame(outer, fg_color="transparent")
        header.pack(fill="x", pady=(0, 12))
        dot = ctk.CTkCanvas(header, width=10, height=10, bg=BG, highlightthickness=0)
        dot.create_oval(1, 1, 9, 9, fill=RED, outline="")
        dot.pack(side="left", pady=(6, 0))
        ctk.CTkLabel(header, text="Screen Recorder", text_color=TEXT,
                     font=ctk.CTkFont(size=15, weight="bold")).pack(side="left", padx=(8, 0))

        # hero: timer + status + record button
        hero = ctk.CTkFrame(outer, fg_color=CARD, corner_radius=18)
        hero.pack(fill="x", pady=(0, 12))
        self.timer_label = ctk.CTkLabel(hero, text="00:00:00", text_color=TEXT,
                                        font=ctk.CTkFont(family="Consolas", size=40, weight="bold"))
        self.timer_label.pack(pady=(22, 0))
        self.status_label = ctk.CTkLabel(hero, text="Ready", text_color=SUBTLE,
                                         font=ctk.CTkFont(size=12))
        self.status_label.pack(pady=(0, 8))
        btn_row = ctk.CTkFrame(hero, fg_color="transparent")
        btn_row.pack(pady=(0, 20))
        self.pause_circle = CircleButton(btn_row, 52, "pause", self._on_pause_clicked)
        self.record_circle = CircleButton(btn_row, 84, "record", self._on_record_toggle)
        self.record_circle.pack(side="left")
        self.progress = ctk.CTkProgressBar(hero, height=6, progress_color=RED,
                                           fg_color=SWITCH_BG)
        self.progress.set(0)

        # controls card
        self.controls = ctk.CTkFrame(outer, fg_color=CARD, corner_radius=18)
        self.controls.pack(fill="x")
        body = ctk.CTkFrame(self.controls, fg_color="transparent")
        body.pack(fill="x", padx=14, pady=14)

        self.mode_var = ctk.StringVar(value="Full Screen")
        mode_values = ["Full Screen", "Region"]
        if sys.platform == "win32":  # window-title capture is gdigrab-only
            mode_values.append("Window")
        self.mode_seg = ctk.CTkSegmentedButton(
            body, values=mode_values, variable=self.mode_var,
            command=lambda _v: self._update_mode_row(),
            fg_color=SWITCH_BG, selected_color=RED, selected_hover_color=RED_H,
            unselected_color=SWITCH_BG, unselected_hover_color=SWITCH_BG_H)
        self.mode_seg.pack(fill="x")

        self.context_row = ctk.CTkFrame(body, fg_color="transparent")
        self.context_row.pack(fill="x", pady=(10, 0))

        self.monitor_menu = ctk.CTkOptionMenu(
            self.context_row, values=[m.label for m in self._monitors] or ["Primary"],
            fg_color=SWITCH_BG, button_color=RING, button_hover_color=SWITCH_BG_H)

        self.region_frame = ctk.CTkFrame(self.context_row, fg_color="transparent")
        self.region_btn = ctk.CTkButton(self.region_frame, text="Select area", width=110,
                                        fg_color=SWITCH_BG, hover_color=SWITCH_BG_H,
                                        text_color=TEXT, command=self._pick_region)
        self.region_btn.pack(side="left")
        self.region_label = ctk.CTkLabel(self.region_frame, text="No area selected",
                                         text_color=SUBTLE, font=ctk.CTkFont(size=12))
        self.region_label.pack(side="left", padx=10)

        self.window_frame = ctk.CTkFrame(self.context_row, fg_color="transparent")
        self.window_menu = ctk.CTkOptionMenu(
            self.window_frame, values=["(refresh list)"], width=330,
            fg_color=SWITCH_BG, button_color=RING, button_hover_color=SWITCH_BG_H)
        self.window_menu.pack(side="left")
        self.window_refresh = ctk.CTkButton(self.window_frame, text="↻", width=34,
                                            fg_color=SWITCH_BG, hover_color=SWITCH_BG_H,
                                            text_color=TEXT, command=self._refresh_windows)
        self.window_refresh.pack(side="left", padx=(6, 0))
        self._refresh_windows()
        self._update_mode_row()

        row = ctk.CTkFrame(body, fg_color="transparent")
        row.pack(fill="x", pady=(12, 0))
        ctk.CTkLabel(row, text="Format", text_color=SUBTLE,
                     font=ctk.CTkFont(size=12)).pack(side="left")
        self.format_menu = ctk.CTkOptionMenu(
            row, values=list(FORMAT_EXT), width=86,
            fg_color=SWITCH_BG, button_color=RING, button_hover_color=SWITCH_BG_H,
            command=lambda _v: self._update_format_state())
        self.format_menu.pack(side="left", padx=(6, 14))
        ctk.CTkLabel(row, text="FPS", text_color=SUBTLE,
                     font=ctk.CTkFont(size=12)).pack(side="left")
        self.fps_menu = ctk.CTkOptionMenu(
            row, values=["15", "24", "30", "60"], width=72,
            fg_color=SWITCH_BG, button_color=RING, button_hover_color=SWITCH_BG_H)
        self.fps_menu.set("30")
        self.fps_menu.pack(side="left", padx=(6, 0))

        row = ctk.CTkFrame(body, fg_color="transparent")
        row.pack(fill="x", pady=(14, 0))
        self.mic_switch = ctk.CTkSwitch(row, text="Mic", text_color=TEXT,
                                        progress_color=RED, button_hover_color=RED_H)
        self.mic_switch.pack(side="left")
        self.sys_switch = ctk.CTkSwitch(row, text="System audio", text_color=TEXT,
                                        progress_color=RED, button_hover_color=RED_H)
        self.sys_switch.pack(side="left", padx=18)
        self.cam_switch = ctk.CTkSwitch(row, text="Webcam", text_color=TEXT,
                                        progress_color=RED, button_hover_color=RED_H)
        self.cam_switch.pack(side="left")

        self.advanced_toggle = ctk.CTkButton(
            body, text="Advanced options  ▸", text_color=SUBTLE, fg_color="transparent",
            hover_color=SWITCH_BG, anchor="w", height=26, font=ctk.CTkFont(size=12),
            command=self._toggle_advanced)
        self.advanced_toggle.pack(fill="x", pady=(12, 0))

        self.advanced_panel = ctk.CTkFrame(body, fg_color="transparent")
        self._build_advanced(self.advanced_panel)

        # footer
        footer = ctk.CTkFrame(outer, fg_color="transparent")
        footer.pack(fill="x", pady=(10, 0))
        self.folder_label = ctk.CTkLabel(footer, text="", text_color=SUBTLE,
                                         font=ctk.CTkFont(size=12), anchor="w")
        self.folder_label.pack(side="left", fill="x", expand=True)
        self.folder_path = str(DEFAULT_OUTPUT)
        self._update_folder_label()
        self.folder_change = ctk.CTkButton(footer, text="Change", width=70, height=26,
                                           fg_color=SWITCH_BG, hover_color=SWITCH_BG_H,
                                           text_color=TEXT, font=ctk.CTkFont(size=12),
                                           command=self._browse_folder)
        self.folder_change.pack(side="left", padx=(6, 0))
        self.folder_open = ctk.CTkButton(footer, text="Open", width=60, height=26,
                                         fg_color=SWITCH_BG, hover_color=SWITCH_BG_H,
                                         text_color=TEXT, font=ctk.CTkFont(size=12),
                                         command=self._open_folder)
        self.folder_open.pack(side="left", padx=(6, 0))
        ctk.CTkLabel(outer, text=f"{HOTKEY_RECORD.replace('+', ' + ').title()}  record"
                                 f"    ·    {HOTKEY_PAUSE.replace('+', ' + ').title()}  pause",
                     text_color=SUBTLE, font=ctk.CTkFont(size=11)).pack(pady=(8, 0))

    def _build_advanced(self, panel: ctk.CTkFrame):
        def labeled(parent, label, values, width=170, default=None):
            row = ctk.CTkFrame(panel, fg_color="transparent")
            row.pack(fill="x", pady=3)
            ctk.CTkLabel(row, text=label, text_color=SUBTLE, width=110, anchor="w",
                         font=ctk.CTkFont(size=12)).pack(side="left")
            menu = ctk.CTkOptionMenu(row, values=values, width=width,
                                     fg_color=SWITCH_BG, button_color=RING,
                                     button_hover_color=SWITCH_BG_H)
            if default:
                menu.set(default)
            menu.pack(side="right")
            return menu

        self.quality_menu = labeled(panel, "Quality", list(QUALITY_CRF),
                                    default="Balanced (CRF 23)")
        self.encoder_menu = labeled(panel, "Encoder", list(ENCODERS))
        self.mic_menu = labeled(panel, "Mic device", ["None"], width=260)
        self.sys_menu = labeled(panel, "System device", ["None"], width=260)
        loopback_tip = ('System audio needs a loopback device ("Stereo Mix" / VB-Cable)'
                        if sys.platform == "win32" else
                        'System audio needs a loopback device (e.g. BlackHole)')
        ctk.CTkLabel(panel, text=loopback_tip,
                     text_color=SUBTLE, font=ctk.CTkFont(size=11)).pack(anchor="w")
        self.cam_menu = labeled(panel, "Camera", ["None"], width=260)
        self.cam_pos = labeled(panel, "Webcam position",
                               ["Top Right", "Top Left", "Bottom Right", "Bottom Left"])
        self.cam_size = labeled(panel, "Webcam size", list(WEBCAM_SIZES),
                                default="Medium (320px)")

        row = ctk.CTkFrame(panel, fg_color="transparent")
        row.pack(fill="x", pady=(8, 0))
        self.cursor_switch = ctk.CTkSwitch(row, text="Show cursor", text_color=TEXT,
                                           progress_color=RED, button_hover_color=RED_H)
        self.cursor_switch.select()
        self.cursor_switch.pack(side="left")
        self.countdown_switch = ctk.CTkSwitch(row, text="Countdown", text_color=TEXT,
                                              progress_color=RED, button_hover_color=RED_H)
        self.countdown_switch.pack(side="left", padx=14)
        self.tray_switch = ctk.CTkSwitch(row, text="Minimize", text_color=TEXT,
                                         progress_color=RED, button_hover_color=RED_H)
        self.tray_switch.select()
        self.tray_switch.pack(side="left")

    # ------------------------------------------------------------- UI events

    def _toggle_advanced(self):
        self._advanced_open = not self._advanced_open
        if self._advanced_open:
            self.advanced_panel.pack(fill="x", pady=(6, 0))
            self.advanced_toggle.configure(text="Advanced options  ▾")
            self.geometry("520x1000")
            self.update_idletasks()
            # clamp so the window fits on screen even under DPI scaling
            bottom = self.winfo_y() + self.winfo_height()
            limit = self.winfo_screenheight() - 20
            if bottom > limit:
                new_h = max(620, limit - max(self.winfo_y(), 0))
                self.geometry(f"520x{new_h}")
        else:
            self.advanced_panel.pack_forget()
            self.advanced_toggle.configure(text="Advanced options  ▸")
            self.geometry(BASE_GEOMETRY)

    def _update_mode_row(self):
        for w in self.context_row.winfo_children():
            w.pack_forget()
        mode = self.mode_var.get()
        if mode == "Full Screen":
            self.monitor_menu.pack(fill="x")
        elif mode == "Region":
            self.region_frame.pack(fill="x")
        else:
            self.window_frame.pack(fill="x")

    def _update_format_state(self):
        is_gif = self.format_menu.get() == "GIF"
        for sw in (self.mic_switch, self.sys_switch, self.cam_switch):
            sw.configure(state="disabled" if is_gif else "normal")

    def _pick_region(self):
        self.withdraw()
        self.update()
        try:
            rect = select_region(self)
        finally:
            self.deiconify()
        if rect:
            self._region = rect
            x, y, w, h = rect
            self.region_label.configure(text=f"{w} × {h}", text_color=GREEN)
        else:
            self.region_label.configure(text="No area selected", text_color=SUBTLE)

    def _refresh_windows(self):
        titles = get_windows()
        self.window_menu.configure(values=titles or ["(no windows found)"])
        if titles:
            self.window_menu.set(titles[0])

    def _refresh_devices(self):
        def work():
            devices = ffmpeg_manager.list_devices()
            self._queue.put(("devices", devices))
        threading.Thread(target=work, daemon=True).start()

    def _browse_folder(self):
        folder = filedialog.askdirectory(initialdir=self.folder_path)
        if folder:
            self.folder_path = folder
            self._update_folder_label()

    def _update_folder_label(self):
        path = self.folder_path
        self.folder_label.configure(text=path if len(path) <= 48 else "…" + path[-47:])

    def _open_folder(self):
        folder = Path(self.folder_path)
        folder.mkdir(parents=True, exist_ok=True)
        if sys.platform == "win32":
            os.startfile(folder)  # type: ignore[attr-defined]
        else:
            subprocess.Popen(["open", str(folder)])

    # ------------------------------------------------------------- recording

    def _on_record_toggle(self):
        if self._state == "idle":
            self._start_flow()
        elif self._state == "countdown":
            self._state = "idle"
            self._set_status("Ready")
        elif self._state in ("recording", "paused"):
            self._on_stop_clicked()

    def _on_pause_clicked(self):
        if self._state == "recording":
            self._recorder.pause()
            self._state = "paused"
            self.pause_circle.set_mode("play")
            self._set_status("Paused", AMBER)
        elif self._state == "paused":
            # resume blocks while capture devices re-initialize -> thread it
            self._state = "resuming"
            self._set_status("Resuming…", AMBER)

            def work():
                self._recorder.resume()
                self._queue.put(("resumed", None))
            threading.Thread(target=work, daemon=True).start()

    def _on_stop_clicked(self):
        if self._state not in ("recording", "paused", "resuming"):
            return
        self._state = "finalizing"
        self.record_circle.set_enabled(False)
        self.pause_circle.pack_forget()
        self._set_status("Finalizing…", SUBTLE)
        threading.Thread(target=self._finalize_recording, daemon=True).start()

    def _start_flow(self):
        try:
            options = self._collect_options()
        except ValueError as exc:
            messagebox.showwarning("Cannot start", str(exc))
            return

        if not ffmpeg_manager.ffmpeg_path():
            if not messagebox.askyesno(
                "FFmpeg required",
                "FFmpeg is required for recording (~120 MB one-time download). Download now?"):
                return
            self._set_status("Downloading FFmpeg…", SUBTLE)
            self.progress.pack(fill="x", padx=20, pady=(0, 16))
            threading.Thread(target=self._download_ffmpeg, args=(options,), daemon=True).start()
            return
        self._begin_countdown_or_record(options)

    def _download_ffmpeg(self, options: RecordingOptions):
        try:
            ffmpeg_manager.download_ffmpeg(
                lambda done, total: self._queue.put(("progress", (done, total))))
            self._queue.put(("ffmpeg_ready", options))
        except Exception as exc:
            self._queue.put(("error", f"FFmpeg download failed:\n{exc}"))

    def _begin_countdown_or_record(self, options: RecordingOptions):
        if self.countdown_switch.get():
            self._state = "countdown"
            self._countdown(options, 3)
        else:
            self._do_start(options)

    def _countdown(self, options: RecordingOptions, n: int):
        if self._state != "countdown":
            return
        if n == 0:
            self._do_start(options)
            return
        self._set_status(f"Starting in {n}…", AMBER)
        self.after(1000, lambda: self._countdown(options, n - 1))

    def _do_start(self, options: RecordingOptions):
        folder = Path(self.folder_path).expanduser()
        folder.mkdir(parents=True, exist_ok=True)
        stamp = datetime.datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        path = folder / f"ScreenRec_{stamp}.{options.ext}"
        n = 1
        while path.exists():
            path = folder / f"ScreenRec_{stamp}_{n}.{options.ext}"
            n += 1
        self._output_path = path
        # start blocks for ~1-2 s while capture devices initialize -> thread it
        self._state = "starting"
        self.record_circle.set_enabled(False)
        self._set_status("Starting…", AMBER)

        def work():
            try:
                self._recorder.start(options, path)
                self._queue.put(("started", path))
            except Exception as exc:
                self._queue.put(("error", str(exc)))
        threading.Thread(target=work, daemon=True).start()

    def _finalize_recording(self):
        try:
            result = self._recorder.stop()
            self._queue.put(("stopped", result))
        except Exception as exc:
            self._queue.put(("error", str(exc)))

    def _set_recording_ui(self, recording: bool):
        self._set_controls_enabled(not recording)
        self.record_circle.set_mode("stop" if recording else "record")
        if recording:
            self.pause_circle.set_mode("pause")
            self.pause_circle.pack(side="left", padx=(0, 16), before=self.record_circle)
            self._set_status("● Recording", RED_H)
        else:
            self.pause_circle.pack_forget()
            self.record_circle.set_enabled(True)

    def _set_controls_enabled(self, enabled: bool):
        state = "normal" if enabled else "disabled"

        def walk(widget):
            for child in widget.winfo_children():
                if isinstance(child, (ctk.CTkSwitch, ctk.CTkOptionMenu,
                                      ctk.CTkSegmentedButton, ctk.CTkButton, ctk.CTkEntry)):
                    child.configure(state=state)
                walk(child)
        walk(self.controls)
        if enabled:
            self._update_format_state()

    # -------------------------------------------------------------- tray/hotkeys

    def _setup_hotkeys(self):
        try:
            import keyboard
            keyboard.add_hotkey(HOTKEY_RECORD, lambda: self._queue.put(("hotkey_record", None)))
            keyboard.add_hotkey(HOTKEY_PAUSE, lambda: self._queue.put(("hotkey_pause", None)))
        except Exception:
            pass

    def _show_tray(self):
        try:
            import pystray
            from PIL import Image, ImageDraw
        except Exception:
            return
        try:
            img = Image.new("RGB", (64, 64), (20, 20, 24))
            d = ImageDraw.Draw(img)
            d.ellipse((12, 12, 52, 52), fill=RED)
            menu = pystray.Menu(
                pystray.MenuItem("Show", lambda: self._queue.put(("tray_show", None)), default=True),
                pystray.MenuItem("Stop && Save", lambda: self._queue.put(("hotkey_record", None))),
            )
            self._tray_icon = pystray.Icon("screen-recorder", img, "Recording…", menu)
            threading.Thread(target=self._tray_icon.run, daemon=True).start()
        except Exception:
            self._tray_icon = None

    def _hide_tray(self):
        if self._tray_icon:
            try:
                self._tray_icon.stop()
            except Exception:
                pass
            self._tray_icon = None

    # ------------------------------------------------------------------ misc

    def _collect_options(self) -> RecordingOptions:
        opts = RecordingOptions()
        opts.fps = int(self.fps_menu.get())
        opts.fmt = self.format_menu.get()
        opts.crf = QUALITY_CRF[self.quality_menu.get()]
        opts.encoder = ENCODERS[self.encoder_menu.get()]
        opts.draw_cursor = bool(self.cursor_switch.get())

        def pick(menu: ctk.CTkOptionMenu) -> str | None:
            v = menu.get()
            if v in ("None", "", "(refresh list)", "(no windows found)", "(no camera found)"):
                return None
            return v

        mode_name = self.mode_var.get()
        if mode_name == "Full Screen":
            opts.mode = "fullscreen"
            idx = [m.label for m in self._monitors].index(self.monitor_menu.get()) \
                if self._monitors else -1
            if idx >= 0:
                m = self._monitors[idx]
                opts.x, opts.y, opts.width, opts.height = m.x, m.y, m.width, m.height
            else:
                x, y, w, h = get_virtual_screen()
                opts.x, opts.y, opts.width, opts.height = x, y, w - (w % 2), h - (h % 2)
        elif mode_name == "Region":
            if not self._region:
                raise ValueError('Click "Select area" and drag over the region to record.')
            opts.mode = "region"
            opts.x, opts.y, opts.width, opts.height = self._region
        else:
            title = self.window_menu.get()
            if not title or title.startswith("("):
                raise ValueError("Select a window to record (use ↻ to refresh the list).")
            opts.mode = "window"
            opts.window_title = title

        if self.cam_switch.get() and opts.fmt != "GIF":
            opts.webcam_device = pick(self.cam_menu)
            if not opts.webcam_device:
                raise ValueError("Webcam is on, but no camera device is selected in Advanced options.")
            opts.webcam_position = self.cam_pos.get()
            opts.webcam_size = WEBCAM_SIZES[self.cam_size.get()]
        if self.mic_switch.get() and opts.fmt != "GIF":
            opts.mic_device = pick(self.mic_menu)
            if not opts.mic_device:
                raise ValueError("Mic is on, but no microphone is selected in Advanced options.")
        if self.sys_switch.get() and opts.fmt != "GIF":
            opts.system_audio_device = pick(self.sys_menu)
            if not opts.system_audio_device:
                raise ValueError("System audio is on, but no device is selected in Advanced options.")
        return opts

    def _set_status(self, text: str, color: str = SUBTLE):
        self.status_label.configure(text=text, text_color=color)

    def _poll_queue(self):
        try:
            while True:
                kind, payload = self._queue.get_nowait()
                if kind == "error":
                    self._state = "idle"
                    self._set_recording_ui(False)
                    self._set_status("Error", RED_H)
                    self._hide_tray()
                    self.deiconify()
                    messagebox.showerror("Screen Recorder", payload)
                elif kind == "warning":
                    self._set_status(f"⚠ {payload}", AMBER)
                elif kind == "devices":
                    audio = payload.get("audio", [])
                    video = payload.get("video", [])
                    self.mic_menu.configure(values=["None"] + audio)
                    self.sys_menu.configure(values=["None"] + audio)
                    if audio:
                        self.mic_menu.set(audio[0])
                    self.cam_menu.configure(values=["None"] + video)
                    if video:
                        self.cam_menu.set(video[0])
                elif kind == "progress":
                    done, total = payload
                    self.progress.set(done / total if total else 0)
                    self._set_status(f"Downloading FFmpeg… {done // (1 << 20)} MB", SUBTLE)
                elif kind == "ffmpeg_ready":
                    self.progress.pack_forget()
                    self._set_status("Ready")
                    self._begin_countdown_or_record(payload)
                elif kind == "stopped":
                    self._state = "idle"
                    self._set_recording_ui(False)
                    self._hide_tray()
                    self.deiconify()
                    if payload:
                        self._set_status(f"Saved · {payload.name}", GREEN)
                        if messagebox.askyesno("Recording saved",
                                               f"Saved to:\n{payload}\n\nOpen folder?"):
                            self._open_folder()
                    else:
                        self._set_status("Nothing was recorded", AMBER)
                elif kind == "started":
                    self._state = "recording"
                    self._set_recording_ui(True)
                    if self.tray_switch.get():
                        self.iconify()
                        self._show_tray()
                elif kind == "resumed":
                    if self._state == "resuming":
                        self._state = "recording"
                        self.pause_circle.set_mode("pause")
                        self._set_status("● Recording", RED_H)
                elif kind == "hotkey_record":
                    self._on_record_toggle()
                elif kind == "hotkey_pause":
                    self._on_pause_clicked()
                elif kind == "tray_show":
                    self.deiconify()
                    self.lift()
        except queue.Empty:
            pass
        self.after(100, self._poll_queue)

    def _tick_timer(self):
        if self._recorder.is_recording or self._state == "paused":
            secs = int(self._recorder.elapsed)
            h, rem = divmod(secs, 3600)
            m, s = divmod(rem, 60)
            self.timer_label.configure(text=f"{h:02d}:{m:02d}:{s:02d}")
        self.after(250, self._tick_timer)

    def _on_close(self):
        if self._state in ("recording", "paused"):
            if not messagebox.askyesno("Quit", "A recording is in progress. Stop and quit?"):
                return
            try:
                self._recorder.stop()
            except Exception:
                pass
        self._hide_tray()
        self.destroy()


def main():
    app = App()
    app.mainloop()
