"""Record one Windows Graphics Capture window and its WASAPI process tree."""

from __future__ import annotations

import ctypes
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import BinaryIO

_RATE = 48_000
_FRAME_BYTES = 8  # two 32-bit float channels
_FFMPEG_FLAGS = ["-nostdin", "-hide_banner", "-loglevel", "error", "-n"]


def _visible_windows() -> list[int]:
    user32 = ctypes.windll.user32
    handles = []

    @ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_ssize_t)
    def collect(hwnd, _):
        if user32.IsWindowVisible(ctypes.c_void_p(hwnd)):
            handles.append(hwnd)
        return 1

    if not user32.EnumWindows(collect, 0):
        raise RuntimeError("Windows could not enumerate visible windows")
    return handles


def _title(hwnd: int) -> str:
    user32 = ctypes.windll.user32
    handle = ctypes.c_void_p(hwnd)
    # Leave room for an extra character to avoid matching a truncated title.
    text = ctypes.create_unicode_buffer(user32.GetWindowTextLengthW(handle) + 2)
    user32.GetWindowTextW(handle, text, len(text))
    return text.value


def _window_pid(hwnd: int) -> int:
    user32 = ctypes.windll.user32
    handle = ctypes.c_void_p(hwnd)
    pid = ctypes.c_ulong()
    if (
        not user32.IsWindowVisible(handle)
        or not user32.GetWindowThreadProcessId(handle, ctypes.byref(pid))
        or not pid.value
    ):
        raise ValueError("Window not found or no longer visible")
    if user32.IsIconic(handle):
        raise ValueError("Restore the minimized window before recording")
    return pid.value


def _resolve_window(window: str) -> tuple[int, int]:
    if not isinstance(window, str) or not window.strip() or "\0" in window:
        raise ValueError("Specify an exact window title or HWND")
    match = re.fullmatch(r"(?:hwnd:)?(0[xX][0-9a-fA-F]+|[0-9]+)", window)
    if match:
        value = match[1]
        hwnd = int(value, 16 if value.lower().startswith("0x") else 10)
        if not 0 < hwnd <= 0xFFFFFFFF:
            raise ValueError("Invalid HWND")
    else:
        title = window.removeprefix("title:")
        if window.startswith("hwnd:") or not title.strip():
            raise ValueError("Specify an exact title or a decimal or hexadecimal HWND")
        matches = [handle for handle in _visible_windows() if _title(handle) == title]
        if not matches:
            raise ValueError("Window not found with that exact title")
        if len(matches) > 1:
            raise ValueError("Window title is ambiguous. Specify the HWND instead.")
        hwnd = matches[0]
    return hwnd, _window_pid(hwnd)


def _audio_stream(cspa, pid: int):
    target = cspa.process(pid, scope="tree", on_root_exit="stop", backend="wasapi")
    return cspa.capture(
        target,
        tree_strategy="native_kernel_capture",
        output_converter=cspa.OutputConverter(
            rate=_RATE, channels=2, sample_format="f32", byte_order="little"
        ),
        overflow="fail",
        on_input_failure="fail",
        silence_on_idle=True,
        allow_reroute=False,
        request_permissions=False,
    )


def _open_audio(pid: int):
    try:
        import capture_system_or_process_audio as cspa
    except ImportError as exc:
        raise RuntimeError("Install capture-system-or-process-audio==1.4.2 for WASAPI") from exc
    try:
        return _audio_stream(cspa, pid)
    except (OSError, RuntimeError, ValueError) as exc:
        raise RuntimeError(f"WASAPI process loopback failed to start for PID {pid}: {exc}") from exc


def _read_audio(audio) -> bytes:
    try:
        result = audio.read(480, timeout_ms=50)
    except (OSError, RuntimeError, ValueError) as exc:
        raise RuntimeError(f"WASAPI process loopback failed: {exc}") from exc
    if result.failure or result.reason.value in {"failure", "eof", "cancelled"}:
        raise RuntimeError(f"WASAPI process loopback stopped: {result.failure or result.reason}")
    data = b"".join(block.to_bytes() for block in result.blocks)
    if len(data) != result.frames * _FRAME_BYTES:
        raise RuntimeError("Incomplete WASAPI audio block")
    return data


def _record_tracks(
    ffmpeg: str, hwnd: int, pid: int, duration: float, fps: int, work: Path
) -> None:
    # Windows Graphics Capture timestamps frames relative to the first repaint.
    # Emit a single synchronous marker here, before conversion and encoder latency.
    graph = (
        f"gfxcapture=hwnd={hwnd}:max_framerate={fps}:capture_cursor=0:display_border=1:"
        "width=-2:height=-2,hwdownload,format=bgra,"
        "metadata=mode=add:key=ready:value=1:enable=not(n),"
        "metadata=mode=print:key=ready:file=-:direct=1,format=yuv420p"
    )
    # Flush each independently framed NUT packet. A static WGC source may wait
    # indefinitely for the next redraw even after FFmpeg receives a quit command.
    # fmt: off
    command = [
        ffmpeg, *_FFMPEG_FLAGS, '-filter_complex', graph, '-an', '-fps_mode', 'vfr',
        '-c:v', 'libx264', '-preset', 'ultrafast', '-tune', 'zerolatency', '-crf', '14',
        '-flush_packets', '1', '-t', str(duration + 1), str(work / 'video.nut'),
    ]
    # fmt: on
    if _window_pid(hwnd) != pid:
        raise RuntimeError("Window owner changed before capture")
    with (
        (work / "ready").open("wb") as ready,
        (work / "log").open("w+b") as log,
        (work / "audio.f32").open("wb") as pcm,
        subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=ready, stderr=log) as video,
    ):
        try:
            # Start draining WASAPI immediately after opening it. Launching FFmpeg
            # can otherwise block the reader long enough to fill the audio queue.
            with _open_audio(pid) as audio:
                _collect_audio(audio, video, ready, log, pcm, hwnd, pid, duration)
        finally:
            if video.poll() is None:
                video.kill()
            video.wait(timeout=5)


def _collect_audio(
    audio,
    video,
    ready: BinaryIO,
    log: BinaryIO,
    pcm: BinaryIO,
    hwnd: int,
    pid: int,
    duration: float,
) -> None:
    started = None
    deadline = time.perf_counter() + 8
    last_audio = time.perf_counter()
    required = round(duration * _RATE) * _FRAME_BYTES
    while True:
        data = _read_audio(audio)
        now = time.perf_counter()
        if video.poll() is not None:
            log.seek(0)
            detail = log.read().decode(errors="replace")[-1500:].strip()
            raise RuntimeError(f"FFmpeg gfxcapture stopped early: {detail or 'window closed'}")
        if _window_pid(hwnd) != pid:
            raise RuntimeError("Window owner changed while recording")
        if data:
            last_audio = now
        elif now - last_audio > 1:
            raise RuntimeError("WASAPI process loopback stopped delivering audio blocks")
        if started is None:
            if now > deadline:
                raise RuntimeError("Timed out waiting for the first FFmpeg gfxcapture frame")
            if os.fstat(ready.fileno()).st_size:
                # Discard pre-roll. Keep subsequent contiguous PCM blocks intact to
                # avoid introducing gaps from scheduler jitter on individual reads.
                started = now
                deadline = started + duration
            continue
        pcm.write(data[: required - pcm.tell()])
        if now >= deadline:
            missing = required - pcm.tell()
            if missing > _FRAME_BYTES * _RATE * 0.1 or missing == required:
                raise RuntimeError("WASAPI process audio fell behind the video clock")
            pcm.write(bytes(missing))
            return


def _mux(ffmpeg: str, work: Path, duration: float, fps: int) -> None:
    # Pad before the fps filter so even a single static frame covers the interval.
    graph = f"tpad=stop_mode=clone:stop_duration={duration:.6f},fps={fps}"
    # fmt: off
    command = [
        ffmpeg, *_FFMPEG_FLAGS, '-abort_on', 'empty_output_stream',
        '-i', str(work / 'video.nut'), '-f', 'f32le', '-ar', str(_RATE), '-ac', '2',
        '-i', str(work / 'audio.f32'), '-map', '0:v:0', '-map', '1:a:0', '-vf', graph,
        '-t', f'{duration:.6f}', '-c:v', 'libx264', '-preset', 'veryfast', '-crf', '18',
        '-c:a', 'aac', '-b:a', '192k', '-movflags', '+faststart', str(work / 'final.mp4'),
    ]
    # fmt: on
    try:
        result = subprocess.run(
            command, check=False, capture_output=True, timeout=30 + duration * 2
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("FFmpeg timed out encoding the recording") from exc
    if result.returncode:
        detail = result.stderr.decode(errors="replace")[-1500:].strip()
        raise RuntimeError(f"FFmpeg failed to encode the captured window: {detail}")


def record_window(window: str, duration: float, output: Path, fps: int = 60) -> dict:
    """Capture a visible window by exact title, decimal HWND, or hexadecimal HWND.

    Use title: for literal numeric titles. Audio includes the owning process and
    its descendants, including any other windows that share that process tree.
    """
    if type(duration) not in (int, float) or type(fps) is not int:
        raise TypeError("Expected numeric duration and integer fps")
    if not 1 <= fps <= 120 or not 1 / fps <= duration <= 300:
        raise ValueError("Use 1–120 fps and a duration from one frame to 300 seconds")
    output = Path(output)
    if output.suffix.lower() != ".mp4":
        raise ValueError("Output must be an MP4 path")
    if output.exists():
        raise FileExistsError(output)
    if sys.platform != "win32" or sys.getwindowsversion().build < 20348:
        raise RuntimeError("WASAPI process loopback requires Windows build 20348 or newer")
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("FFmpeg with gfxcapture HWND support is required on PATH")
    hwnd, pid = _resolve_window(window)
    with tempfile.TemporaryDirectory(prefix=".capture-", dir=output.parent) as scratch:
        work = Path(scratch)
        _record_tracks(ffmpeg, hwnd, pid, duration, fps, work)
        _mux(ffmpeg, work, duration, fps)
        # Windows rename fails if another caller has created the destination.
        (work / "final.mp4").rename(output)
    return {
        "path": str(output),
        "duration": duration,
        "fps": fps,
        "hwnd": hwnd,
        "pid": pid,
        "audio_scope": "target_process_tree",
        "audio_backend": "wasapi_application_loopback",
    }
