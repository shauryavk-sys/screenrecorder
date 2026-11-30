"""FFmpeg-based screen recording engine with pause/resume support.

Architecture — one lightweight FFmpeg process per track:
  screen  : gdigrab (Windows) / avfoundation screen (macOS) -> libx264 ultrafast
  audio   : dshow (Windows) / avfoundation (macOS) -> AAC
  webcam  : dshow (Windows) / avfoundation (macOS) -> libx264

Running a device capture in the same process as the screen capture starves
the screen on weaker hardware (jerky video, dropped audio), so every track
records independently. The screen encode uses ultrafast specifically to
leave CPU headroom for the audio process.

A/V sync: audio and webcam processes run with -flush_packets 1, and a
poller records the moment the first media data lands in each track's file —
the track's true capture start. At finalization, audio segments are
trimmed (or padded with silence) and webcam segments trimmed (or padded
with a frozen first frame) so all tracks align with the screen track.

Speed: recordings without a webcam overlay are finalized by stream copy
(no re-encode). Only webcam overlay, WebM/GIF, or a hardware encoder
choice triggers a re-encode pass. Pause/resume splits tracks into segments
which are losslessly concatenated before combining.
"""

from __future__ import annotations

import subprocess
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from . import ffmpeg_manager

CREATE_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0
HIGH_PRIORITY = 0x00000080 if sys.platform == "win32" else 0

FORMAT_EXT = {"MP4": "mp4", "MKV": "mkv", "WebM": "webm", "GIF": "gif"}

# encoder -> extra video args (appended after -c:v) for re-encode passes
_ENCODER_ARGS = {
    "libx264": ["-preset", "veryfast"],
    "h264_nvenc": ["-preset", "p4"],
    "h264_qsv": ["-preset", "veryfast"],
    "h264_amf": ["-quality", "speed"],
    "h264_videotoolbox": [],
}

# VideoToolbox has no CRF; map quality levels to bitrates
_VT_BITRATE = {20: "8M", 23: "5M", 28: "2.5M"}

OVERLAY_POSITIONS = {
    "Top Left": "20:20",
    "Top Right": "main_w-overlay_w-20:20",
    "Bottom Left": "20:main_h-overlay_h-20",
    "Bottom Right": "main_w-overlay_w-20:main_h-overlay_h-20",
}

AUDIO_BITRATE = "192k"
CAPTURE_CRF = "20"         # ultrafast intermediate; balanced size/quality
WEBCAM_FPS = 15            # cheap PiP encode keeps the screen capture smooth
MIN_SHIFT = 0.05           # ignore A/V offsets below 50 ms


@dataclass
class RecordingOptions:
    mode: str = "fullscreen"            # fullscreen | region | window
    x: int = 0
    y: int = 0
    width: int = 1920
    height: int = 1080
    window_title: str = ""
    fps: int = 30
    fmt: str = "MP4"
    crf: int = 23
    encoder: str = "libx264"
    draw_cursor: bool = True
    mic_device: str | None = None
    system_audio_device: str | None = None
    webcam_device: str | None = None
    webcam_position: str = "Top Right"
    webcam_size: int = 320

    @property
    def ext(self) -> str:
        return FORMAT_EXT[self.fmt]

    @property
    def has_audio(self) -> bool:
        return self.fmt != "GIF" and bool(self.mic_device or self.system_audio_device)

    @property
    def has_webcam(self) -> bool:
        return self.fmt != "GIF" and bool(self.webcam_device)


class _Track:
    """One capture track (screen / audio / webcam) with its own process."""

    def __init__(self, name: str):
        self.name = name
        self.proc: subprocess.Popen | None = None
        self.segments: list[Path] = []
        self.seg_start: list[float] = []   # data-start time per segment (monotonic)
        self.stderr_tail: deque[str] = deque(maxlen=30)
        self.warned = False

    def reset(self):
        self.proc = None
        self.segments = []
        self.seg_start = []
        self.stderr_tail.clear()
        self.warned = False


class Recorder:
    def __init__(
        self,
        on_error: Callable[[str], None] | None = None,
        on_finished: Callable[[Path], None] | None = None,
        on_warning: Callable[[str], None] | None = None,
    ):
        self.on_error = on_error
        self.on_finished = on_finished
        self.on_warning = on_warning
        self._options: RecordingOptions | None = None
        self._output: Path | None = None
        self._screen = _Track("screen")
        self._audio = _Track("audio")
        self._webcam = _Track("webcam")
        self._paused = False
        self._elapsed = 0.0
        self._started_at: float | None = None
        self._lock = threading.Lock()
        self._stop_requested = False

    # ------------------------------------------------------------------ API

    @property
    def is_recording(self) -> bool:
        return self._screen.proc is not None

    @property
    def is_paused(self) -> bool:
        return self._paused

    @property
    def elapsed(self) -> float:
        total = self._elapsed
        if self._started_at is not None:
            total += time.monotonic() - self._started_at
        return total

    def start(self, options: RecordingOptions, output: Path) -> None:
        with self._lock:
            if self._screen.proc is not None:
                raise RuntimeError("Already recording.")
            self._options = options
            self._output = output
            for t in self._tracks():
                t.reset()
            self._paused = False
            self._elapsed = 0.0
            self._stop_requested = False
            self._start_all()

    def pause(self) -> None:
        with self._lock:
            if self._screen.proc is None or self._paused:
                return
            self._elapsed += time.monotonic() - (self._started_at or time.monotonic())
            self._started_at = None
            # audio first: stop the track that must not over-record earliest
            for t in (self._audio, self._webcam, self._screen):
                self._finalize_proc(t)
            self._paused = True

    def resume(self) -> None:
        with self._lock:
            if not self._paused:
                return
            self._paused = False
            self._start_all()

    def stop(self) -> Path | None:
        """Stop recording and produce the final file (align + concat + combine)."""
        with self._lock:
            self._stop_requested = True
            if self._screen.proc is not None:
                self._elapsed += time.monotonic() - (self._started_at or time.monotonic())
                self._started_at = None
            for t in (self._audio, self._webcam, self._screen):
                self._finalize_proc(t)
            self._paused = False
        result = self._assemble_output()
        if result and self.on_finished:
            self.on_finished(result)
        return result

    # ------------------------------------------------------------- capture

    def _tracks(self) -> list[_Track]:
        return [self._screen, self._audio, self._webcam]

    def _track_path(self, track: _Track, index: int) -> Path:
        assert self._output
        ext = "m4a" if track.name == "audio" else "mp4"
        return self._output.with_name(f"{self._output.stem}.{track.name}_part{index}.{ext}")

    def _start_all(self) -> None:
        """Start one segment of every enabled track, in sync.

        Audio and webcam devices take ~1 s to initialize. They are launched
        first and we block until real media data lands in their files, then
        the screen capture starts. Every track's true capture start is known
        (data-start), so lead-ins can be trimmed precisely at finalization.
        """
        assert self._options and self._output
        self._output.parent.mkdir(parents=True, exist_ok=True)
        ffmpeg = ffmpeg_manager.ffmpeg_path()
        if not ffmpeg:
            raise RuntimeError("FFmpeg is not installed.")
        index = len(self._screen.segments)
        plan: list[tuple[_Track, list[str]]] = []
        if self._options.has_audio:
            plan.append((self._audio, self._build_audio_args(self._options, self._track_path(self._audio, index))))
        if self._options.has_webcam:
            plan.append((self._webcam, self._build_webcam_args(self._options, self._track_path(self._webcam, index))))
        for track, args in plan:
            self._start_proc(track, ffmpeg, args, index)
            self._await_data_start(track, index)
        self._start_proc(self._screen, ffmpeg,
                         self._build_screen_args(self._options, self._track_path(self._screen, index)),
                         index)
        if self._screen.proc is None:
            raise RuntimeError("Screen capture failed to start:\n" + "\n".join(self._screen.stderr_tail))
        self._await_data_start(self._screen, index)
        self._started_at = time.monotonic()

    def _await_data_start(self, track: _Track, index: int, timeout: float = 5.0) -> bool:
        """Block until the first media data lands in the track's file.

        Capture processes run with -flush_packets 1, so the file grows with
        every encoded packet; crossing the threshold means the first frame /
        audio packet is on disk — the track's true capture start.
        """
        path = self._track_path(track, index)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                if path.exists() and path.stat().st_size > 512:
                    track.seg_start[index] = time.monotonic()
                    return True
            except OSError:
                pass
            time.sleep(0.01)
        return False

    def _start_proc(self, track: _Track, ffmpeg: str, args: list[str], index: int) -> None:
        try:
            # audio capture gets high priority so screen encoding can't starve it
            # (a starved dshow reader silently drops audio chunks)
            flags = CREATE_NO_WINDOW | (HIGH_PRIORITY if track.name == "audio" else 0)
            track.proc = subprocess.Popen(
                [ffmpeg, *args],
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                creationflags=flags,
            )
            track.seg_start.append(time.monotonic())  # fallback; _await_data_start refines
            threading.Thread(target=self._pump, args=(track, track.proc), daemon=True).start()
        except Exception as exc:
            track.proc = None
            if track is self._screen:
                raise
            self._warn(track, f"{track.name.capitalize()} capture could not start: {exc}")

    def _pump(self, track: _Track, proc: subprocess.Popen) -> None:
        """Drain stderr (prevents pipe blocking); report unexpected exits."""
        assert proc.stderr
        try:
            for line in proc.stderr:
                track.stderr_tail.append(line.rstrip())
        except ValueError:
            pass
        proc.wait()
        with self._lock:
            unexpected = (
                track.proc is proc
                and not self._stop_requested
                and not self._paused
                and proc.returncode not in (0, None)
            )
            if unexpected:
                track.proc = None
        if unexpected:
            tail = "\n".join(list(track.stderr_tail)[-8:])
            if track is self._screen:
                with self._lock:
                    self._started_at = None
                if self.on_error:
                    self.on_error(f"Screen capture stopped unexpectedly.\n{tail}")
            else:
                self._warn(track, f"{track.name.capitalize()} capture stopped unexpectedly.")

    def _warn(self, track: _Track, message: str) -> None:
        if not track.warned:
            track.warned = True
            if self.on_warning:
                self.on_warning(message)

    def _finalize_proc(self, track: _Track) -> None:
        proc, track.proc = track.proc, None
        if proc is None:
            return
        try:
            if proc.stdin:
                proc.stdin.write(b"q")
                proc.stdin.flush()
        except (OSError, ValueError):
            pass
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
        seg = self._track_path(track, len(track.segments))
        if seg.exists() and seg.stat().st_size > 1024:
            track.segments.append(seg)
        else:
            seg.unlink(missing_ok=True)
            # keep seg_start[] aligned with segments[]
            if len(track.seg_start) > len(track.segments):
                track.seg_start.pop()

    # -------------------------------------------------------------- assembly

    def _assemble_output(self) -> Path | None:
        assert self._output and self._options
        stem = self._output.stem
        screen = self._output.with_name(stem + ".capture.mp4")
        audio = self._output.with_name(stem + ".capture.m4a")
        webcam = self._output.with_name(stem + ".capture.webcam.mp4")
        final = self._output
        try:
            screen_ok = self._assemble_track(self._screen, screen)
            if not screen_ok:
                return None
            audio_ok = self._assemble_track(self._audio, audio, ref=self._screen)
            webcam_ok = self._assemble_track(self._webcam, webcam, ref=self._screen)
            self._combine(screen_ok, audio_ok, webcam_ok, final)
            return final
        finally:
            for p in (screen, audio, webcam):
                if p != final:
                    p.unlink(missing_ok=True)

    def _assemble_track(self, track: _Track, dest: Path, ref: _Track | None = None) -> Path | None:
        """Align segments to the reference (screen) track, then concat."""
        segs = [s for s in track.segments if s.exists()]
        if not segs:
            return None
        work: list[Path] = []
        for i, seg in enumerate(segs):
            shift = 0.0
            if ref is not None and i < len(track.seg_start) and i < len(ref.seg_start):
                # positive shift: this track started capturing later than screen
                shift = track.seg_start[i] - ref.seg_start[i]
            work.append(self._align_segment(seg, shift, track.name))
        work = [w for w in work if w is not None]
        if not work:
            return None

        if len(work) == 1:
            if work[0] != dest:
                work[0].replace(dest)
            return dest

        concat_list = dest.with_suffix(".concat.txt")
        merged = dest.with_name(dest.stem + ".merged" + dest.suffix)
        with open(concat_list, "w", encoding="utf-8") as fh:
            for seg in work:
                fh.write(f"file '{seg.as_posix()}'\n")
        try:
            self._run([ffmpeg_manager.ffmpeg_path(), "-hide_banner", "-loglevel", "error", "-y",
                       "-f", "concat", "-safe", "0", "-i", str(concat_list),
                       "-c", "copy", str(merged)], timeout=600)
            for seg in work:
                seg.unlink(missing_ok=True)
            merged.replace(dest)
            return dest
        finally:
            concat_list.unlink(missing_ok=True)
            merged.unlink(missing_ok=True)

    def _align_segment(self, seg: Path, shift: float, kind: str) -> Path:
        """Shift a segment in time so it aligns with the screen segment."""
        if abs(shift) <= MIN_SHIFT or kind == "screen":
            return seg
        ffmpeg = ffmpeg_manager.ffmpeg_path()
        aligned = seg.with_name(seg.stem + ".aligned" + seg.suffix)
        base = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y"]
        try:
            if kind == "audio":
                if shift > 0:
                    # audio started late -> prepend silence
                    ms = round(shift * 1000)
                    self._run([*base, "-i", str(seg), "-af", f"adelay={ms}:all=1",
                               "-c:a", "aac", "-b:a", AUDIO_BITRATE, str(aligned)])
                else:
                    # audio started early -> trim the lead-in
                    self._run([*base, "-ss", f"{-shift:.3f}", "-i", str(seg),
                               "-c", "copy", str(aligned)])
            elif kind == "webcam":
                enc = ["-c:v", "libx264", "-preset", "ultrafast", "-crf", "30",
                       "-pix_fmt", "yuv420p", "-an"]
                if shift > 0:
                    # webcam started late -> clone its first frame to fill the gap
                    frames = max(1, round(shift * WEBCAM_FPS))
                    self._run([*base, "-i", str(seg),
                               "-vf", f"tpad=start={frames}:start_mode=clone,fps={WEBCAM_FPS}",
                               *enc, str(aligned)])
                else:
                    # webcam started early -> trim the lead-in (re-encode for accuracy)
                    self._run([*base, "-ss", f"{-shift:.3f}", "-i", str(seg),
                               "-vf", f"fps={WEBCAM_FPS}", *enc, str(aligned)])
            else:
                return seg
            if aligned.exists():
                seg.unlink(missing_ok=True)
                return aligned
            return seg
        except RuntimeError:
            aligned.unlink(missing_ok=True)
            return seg  # keep the unaligned segment rather than dropping it

    def _combine(self, screen: Path, audio: Path | None, webcam: Path | None, out: Path) -> None:
        assert self._options
        opts = self._options
        tmp = out.with_name(out.stem + ".finalizing" + out.suffix)

        if opts.fmt == "GIF":
            self._run([
                ffmpeg_manager.ffmpeg_path(), "-hide_banner", "-loglevel", "error", "-y",
                "-i", str(screen),
                "-filter_complex",
                f"[0:v]fps={opts.fps},scale='min(720,iw)':-2:flags=lanczos,"
                f"split[ga][gb];[ga]palettegen=max_colors=128[pal];[gb][pal]paletteuse=dither=bayer[v]",
                "-map", "[v]", str(tmp),
            ], timeout=3600)
            tmp.replace(out)
            return

        inputs = ["-i", str(screen)]
        audio_idx = webcam_idx = None
        if audio:
            audio_idx = len(inputs) // 2
            inputs += ["-i", str(audio)]
        if webcam:
            webcam_idx = len(inputs) // 2
            inputs += ["-i", str(webcam)]

        def build(encoder: str) -> list[str]:
            args = [ffmpeg_manager.ffmpeg_path(), "-hide_banner", "-loglevel", "error", "-y", *inputs]
            if webcam_idx is not None:
                pos = OVERLAY_POSITIONS.get(opts.webcam_position, OVERLAY_POSITIONS["Top Right"])
                args += ["-filter_complex",
                         f"[{webcam_idx}:v]scale={opts.webcam_size}:-2[cam];"
                         f"[0:v][cam]overlay={pos}:eof_action=pass[v]",
                         "-map", "[v]"]
            else:
                args += ["-map", "0:v"]
            if audio_idx is not None:
                args += ["-map", f"{audio_idx}:a"]
            args += self._final_video_args(opts, encoder=encoder, overlay=webcam_idx is not None)
            if audio_idx is not None:
                args += ["-c:a", "libopus" if opts.fmt == "WebM" else "aac", "-b:a", AUDIO_BITRATE]
            else:
                args += ["-an"]
            args += ["-shortest"]
            if opts.fmt == "MP4":
                args += ["-movflags", "+faststart"]
            args += [str(tmp)]
            return args

        if webcam_idx is None and opts.encoder == "libx264" and opts.fmt in ("MP4", "MKV"):
            # pure remux, no re-encode
            args = [ffmpeg_manager.ffmpeg_path(), "-hide_banner", "-loglevel", "error", "-y",
                    *inputs, "-map", "0:v"]
            if audio_idx is not None:
                args += ["-map", f"{audio_idx}:a"]
            args += ["-c", "copy"]
            if audio_idx is not None:
                # gdigrab can over-record while a congested pipeline drains;
                # trim the tail to the audio length
                args += ["-shortest"]
            if opts.fmt == "MP4":
                args += ["-movflags", "+faststart"]
            args += [str(tmp)]
            self._run(args, timeout=7200)
        else:
            try:
                self._run(build(opts.encoder), timeout=7200)
            except RuntimeError:
                if opts.encoder == "libx264" or opts.fmt == "WebM":
                    raise
                # hardware encoder unavailable -> retry with software x264
                self._run(build("libx264"), timeout=7200)
        tmp.replace(out)

    def _final_video_args(self, opts: RecordingOptions, encoder: str, overlay: bool = False) -> list[str]:
        if opts.fmt == "WebM":
            return ["-c:v", "libvpx-vp9", "-crf", str(opts.crf), "-b:v", "0",
                    "-row-mt", "1", "-pix_fmt", "yuv420p"]
        if encoder == "libx264" and overlay:
            # overlay pass: favor finalization speed (slightly lower CRF keeps quality)
            return ["-c:v", "libx264", "-preset", "ultrafast",
                    "-crf", str(max(16, opts.crf - 3)), "-pix_fmt", "yuv420p"]
        args = ["-c:v", encoder, *_ENCODER_ARGS.get(encoder, [])]
        if encoder == "libx264":
            args += ["-crf", str(opts.crf)]
        elif encoder == "h264_nvenc":
            args += ["-cq", str(opts.crf)]
        elif encoder == "h264_qsv":
            args += ["-global_quality", str(opts.crf)]
        elif encoder == "h264_videotoolbox":
            args += ["-b:v", _VT_BITRATE.get(opts.crf, "5M")]
        else:  # h264_amf
            args += ["-rc", "cqp", "-qp_i", str(opts.crf), "-qp_p", str(opts.crf)]
        args += ["-pix_fmt", "yuv420p"]
        return args

    def _run(self, args: list[str], timeout: int = 600) -> None:
        proc = subprocess.run(args, capture_output=True, text=True, timeout=timeout,
                              creationflags=CREATE_NO_WINDOW)
        if proc.returncode != 0:
            raise RuntimeError(f"FFmpeg failed:\n{proc.stderr[-800:]}")

    # ------------------------------------------------------------- arguments

    def _build_screen_args(self, opts: RecordingOptions, outfile: Path) -> list[str]:
        args: list[str] = ["-hide_banner", "-loglevel", "warning", "-y"]
        if sys.platform == "darwin":
            screen_idx = ffmpeg_manager.avfoundation_screen_index()
            args += ["-f", "avfoundation",
                     "-capture_cursor", "1" if opts.draw_cursor else "0",
                     "-framerate", str(opts.fps),
                     "-i", f"{screen_idx}:none"]
            filters = []
            if opts.mode == "region":
                # avfoundation has no offset/video_size; crop after capture
                filters.append(f"crop={opts.width}:{opts.height}:{opts.x}:{opts.y}")
        elif opts.mode == "window":
            args += ["-f", "gdigrab", "-framerate", str(opts.fps),
                     "-draw_mouse", "1" if opts.draw_cursor else "0",
                     "-i", f"title={opts.window_title}"]
            filters = []
        else:
            args += ["-f", "gdigrab", "-framerate", str(opts.fps),
                     "-offset_x", str(opts.x), "-offset_y", str(opts.y),
                     "-video_size", f"{opts.width}x{opts.height}",
                     "-draw_mouse", "1" if opts.draw_cursor else "0",
                     "-i", "desktop"]
            filters = []
        # ultrafast: low CPU so the audio process never starves;
        # pad guarantees even dimensions for yuv420p
        filters.append("pad=ceil(iw/2)*2:ceil(ih/2)*2:0:0")
        args += ["-vf", ",".join(filters),
                 "-c:v", "libx264", "-preset", "ultrafast", "-crf", CAPTURE_CRF,
                 "-pix_fmt", "yuv420p", "-an", "-flush_packets", "1", str(outfile)]
        return args

    def _build_audio_args(self, opts: RecordingOptions, outfile: Path) -> list[str]:
        args: list[str] = ["-hide_banner", "-loglevel", "warning", "-y"]
        devices = [d for d in (opts.mic_device, opts.system_audio_device) if d]
        for dev in devices:
            if sys.platform == "darwin":
                idx = ffmpeg_manager.avfoundation_index(dev, "audio")
                args += ["-f", "avfoundation", "-i", f":{idx if idx is not None else 0}"]
            else:
                # large device buffer absorbs scheduling gaps so no audio is dropped
                args += ["-f", "dshow", "-audio_buffer_size", "500", "-rtbufsize", "100M",
                         "-i", f"audio={dev}"]
        if len(devices) == 2:
            args += ["-filter_complex",
                     "[0:a][1:a]amix=inputs=2:duration=longest:dropout_transition=0[a]",
                     "-map", "[a]"]
        args += ["-c:a", "aac", "-b:a", AUDIO_BITRATE, "-flush_packets", "1", str(outfile)]
        return args

    def _build_webcam_args(self, opts: RecordingOptions, outfile: Path) -> list[str]:
        # low fps + high CRF keeps the PiP encode cheap so screen capture
        # keeps its full frame rate on weaker hardware
        if sys.platform == "darwin":
            idx = ffmpeg_manager.avfoundation_index(opts.webcam_device, "video")
            input_args = ["-f", "avfoundation", "-framerate", str(WEBCAM_FPS),
                          "-i", f"{idx if idx is not None else 0}:none"]
        else:
            input_args = ["-f", "dshow", "-rtbufsize", "256M",
                          "-i", f"video={opts.webcam_device}"]
        return [
            "-hide_banner", "-loglevel", "error", "-y",
            *input_args,
            "-vf", f"fps={WEBCAM_FPS}",
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "30",
            "-pix_fmt", "yuv420p", "-an", "-flush_packets", "1",
            str(outfile),
        ]
