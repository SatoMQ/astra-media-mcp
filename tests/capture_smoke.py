"""Opt-in Windows smoke test using a synthetic Tk window and generated tones only."""

from __future__ import annotations

import math
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import wave
from pathlib import Path
from uuid import uuid4

import av

from capture import record_window

_WINDOW_TITLE = f"Astra synthetic capture smoke window {uuid4()}"
_TARGET_HZ = 701
_UNRELATED_HZ = 1319
_TARGET_WINDOW = r"""
import sys, tkinter as tk, winsound
root = tk.Tk()
root.title(sys.argv[1])
root.geometry('480x270+70+70')
label = tk.Label(root, text='Synthetic target application', font=('Segoe UI', 22))
label.pack(expand=True, fill='both')
winsound.PlaySound(sys.argv[2], winsound.SND_FILENAME | winsound.SND_ASYNC)
def tick(n=0):
    label.configure(bg='#%02x%02x%02x' % ((n * 17) % 256, (n * 29) % 256, (n * 41) % 256))
    root.after(50, tick, n + 1)
tick()
root.update()
print('ready', flush=True)
root.after(12000, root.destroy)
root.mainloop()
"""
_PLAY_TONE = "import sys,winsound; winsound.PlaySound(sys.argv[1], winsound.SND_FILENAME)"


def _write_tone(path: Path, frequency: int, seconds: float = 10.0) -> None:
    rate = 48_000
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(2)
        wav.setsampwidth(2)
        wav.setframerate(rate)
        samples = bytearray()
        for frame in range(round(rate * seconds)):
            sample = round(5500 * math.sin(2 * math.pi * frequency * frame / rate))
            samples.extend(struct.pack("<hh", sample, sample))
        wav.writeframes(samples)


def _goertzel_power(samples: list[float], frequency: int, rate: int = 48_000) -> float:
    omega = 2 * math.pi * round(frequency * len(samples) / rate) / len(samples)
    coefficient = 2 * math.cos(omega)
    previous = previous_previous = 0.0
    for sample in samples:
        current = sample + coefficient * previous - previous_previous
        previous_previous, previous = previous, current
    return (
        previous * previous
        + previous_previous * previous_previous
        - (coefficient * previous * previous_previous)
    )


def main() -> None:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("FFmpeg is required for the capture smoke test")
    with tempfile.TemporaryDirectory(prefix="astra-capture-smoke-") as scratch:
        temp = Path(scratch)
        target_tone = temp / "target.wav"
        unrelated_tone = temp / "unrelated.wav"
        output = temp / "capture.mp4"
        _write_tone(target_tone, _TARGET_HZ)
        _write_tone(unrelated_tone, _UNRELATED_HZ)

        target = subprocess.Popen(
            [sys._base_executable, "-c", _TARGET_WINDOW, _WINDOW_TITLE, str(target_tone)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        unrelated = None
        try:
            if target.stdout is None or target.stdout.readline().strip() != "ready":
                detail = target.stderr.read() if target.stderr else ""
                raise RuntimeError(f"synthetic window did not start: {detail}")
            unrelated = subprocess.Popen(
                [sys._base_executable, "-c", _PLAY_TONE, str(unrelated_tone)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
            )
            time.sleep(0.15)
            result = record_window(_WINDOW_TITLE, 2.0, output, fps=20)
            assert result["pid"] == target.pid
            assert unrelated.poll() is None
            with av.open(str(output)) as video:
                frames = list(video.decode(video=0))
                assert len(frames) == 40
                assert len({frame.to_image().getpixel((10, 10)) for frame in frames}) > 5
                assert abs(video.duration / av.time_base - 2.0) < 0.05

            details = subprocess.run(
                [
                    ffmpeg,
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-i",
                    str(output),
                    "-map",
                    "0:a:0",
                    "-ac",
                    "1",
                    "-ar",
                    "48000",
                    "-f",
                    "f32le",
                    "pipe:1",
                ],
                capture_output=True,
                timeout=15,
                check=True,
            ).stdout
            samples = [item[0] for item in struct.iter_unpack("<f", details)]
            assert abs(len(samples) - 96000) < 1024
            segment = samples[4800 : 4800 + 48_000]
            target_power = _goertzel_power(segment, _TARGET_HZ)
            unrelated_power = _goertzel_power(segment, _UNRELATED_HZ)
            if target_power < 1:
                raise AssertionError("synthetic target-process tone was not captured")
            if target_power < unrelated_power * 100:
                raise AssertionError(
                    "audio from the unrelated synthetic process leaked into the recording"
                )
            print(
                f"PASS: {frames[0].width}x{frames[0].height} at {result['fps']} fps; "
                f"captured target tone, unrelated-tone rejection verified; {output.stat().st_size} bytes"
            )
        finally:
            if unrelated is not None and unrelated.poll() is None:
                unrelated.terminate()
                unrelated.wait(timeout=3)
            if target.poll() is None:
                target.terminate()
                target.wait(timeout=3)


if __name__ == "__main__":
    main()
