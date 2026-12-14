"""Deterministic local analysis of audio/video files."""

from __future__ import annotations

import json
import math
import subprocess
from pathlib import Path
from typing import Any

import av
import numpy as np
from PIL import Image, ImageDraw

INPUT_OPTIONS = [
    "-protocol_whitelist",
    "file",
    "-format_whitelist",
    "mov,mp4,m4a,3gp,3g2,mj2,matroska,webm,wav,mp3,flac,ogg,avi,aac",
]


def _probe(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise ValueError("Select a local media file")
    completed = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            *INPUT_OPTIONS,
            "-show_entries",
            "stream=codec_type,duration,width,height,avg_frame_rate:format=duration",
            "-of",
            "json",
            str(path),
        ],
        capture_output=True,
        check=True,
        timeout=20,
    )

    info = json.loads(completed.stdout)
    streams = info.get("streams", [])
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    duration = float(
        (video or audio or {}).get("duration", info.get("format", {}).get("duration", 0))
    )
    if not math.isfinite(duration) or duration <= 0:
        raise ValueError("media has no readable duration")
    return {"duration": duration, "video": video, "audio": audio}


def _range(meta: dict[str, Any], start: float, end: float | None) -> tuple[float, float]:
    if not math.isfinite(start) or start < 0:
        raise ValueError("start must be finite and non-negative")
    finish = meta["duration"] if end is None else end
    if (
        not math.isfinite(finish)
        or finish <= start
        or start >= meta["duration"]
        or finish > meta["duration"] + 0.001
    ):
        raise ValueError("end must be after start and within the recording")
    if finish - start > 600.001:
        raise ValueError("Select at most 600 seconds per call")
    return float(start), min(float(finish), meta["duration"])


def _frames(path: Path, start: float, end: float, count: int):
    """Select frames around equally spaced targets. Keep actual presentation times."""
    with av.open(
        str(path), options={"protocol_whitelist": "file", "format_whitelist": INPUT_OPTIONS[-1]}
    ) as source:
        stream = source.streams.video[0]
        origin = (source.start_time or 0) / av.time_base
        for i in range(count):
            target = start + (end - start) * (i + 0.5) / count
            source.seek(int((origin + target) * av.time_base))
            nearest = None
            for frame in source.decode(stream):
                if frame.time is None or frame.time - origin < start:
                    continue
                stamp = frame.time - origin
                if stamp >= end:
                    break
                if nearest is None or abs(stamp - target) < abs(nearest[0] - target):
                    nearest = stamp, frame
                if stamp >= target:
                    break
            if nearest is None:
                raise ValueError("No frame in range. Select a longer interval.")
            stamp, frame = nearest
            image = frame.to_image()
            image.thumbnail((480, 270))
            yield stamp, image


def _extract_frames(path: Path, start: float, end: float, preview: Path | None):
    count = min(8, math.ceil((end - start) * 2))
    sheet = (
        Image.new("RGB", (960 if count > 1 else 480, 294 * ((count + 1) // 2)), "#161616")
        if preview
        else None
    )
    rows = []
    for index, (stamp, image) in enumerate(_frames(path, start, end, count)):
        rows.append(
            {"seconds": round(stamp, 6), "rgb": list(image.resize((1, 1)).getpixel((0, 0)))}
        )
        if sheet:
            x, y = index % 2 * 480, index // 2 * 294
            sheet.paste(image, (x + (480 - image.width) // 2, y + (270 - image.height) // 2))
            ImageDraw.Draw(sheet).text((x + 12, y + 272), f"{stamp:.3f} s", fill="white")
    if sheet:
        sheet.save(preview)
    return rows


def _audio(path: Path, start: float, end: float) -> dict[str, Any]:
    rate = 16000
    cmd = [
        "ffmpeg",
        "-nostdin",
        "-loglevel",
        "error",
        *INPUT_OPTIONS,
        "-ss",
        str(start),
        "-i",
        str(path),
        "-t",
        str(end - start),
        "-map",
        "0:a:0",
        "-ac",
        "1",
        "-ar",
        str(rate),
        "-f",
        "s16le",
        "pipe:1",
    ]
    data = subprocess.run(cmd, capture_output=True, check=True, timeout=90).stdout
    pcm = np.frombuffer(data, dtype="<i2").astype(np.float32) / 32768
    if len(pcm) == 0:
        raise ValueError("audio interval is empty")
    rms = float(np.sqrt(np.mean(pcm**2)))
    rms_dbfs = None if rms < 1e-8 else round(20 * math.log10(rms), 2)
    if rms > 0 and len(pcm) >= rate // 4:
        size = min(len(pcm), rate)
        blocks = pcm[: len(pcm) // size * size].reshape(-1, size)
        spectrum = np.zeros(size // 2 + 1)
        window = np.hanning(size)
        for block in blocks:
            spectrum += np.abs(np.fft.rfft(block * window))
        frequency = round(float(np.argmax(spectrum) * rate / size), 2)
    else:
        frequency = None
    return {
        "start_seconds": start,
        "end_seconds": end,
        "sample_rate": rate,
        "rms_dbfs": rms_dbfs,
        "dominant_hz": frequency,
    }


def analyze_video(
    path: str, *, start: float = 0, end: float | None = None, preview: Path | None = None
) -> dict[str, Any]:
    source = Path(path).expanduser().resolve(strict=True)
    meta = _probe(source)
    begin, finish = _range(meta, start, end)
    if not meta["video"]:
        raise ValueError("recording has no video stream")
    video = {
        "width": meta["video"].get("width"),
        "height": meta["video"].get("height"),
        "fps": meta["video"].get("avg_frame_rate"),
        "samples": _extract_frames(source, begin, finish, preview),
    }
    audio = _audio(source, begin, finish) if meta["audio"] else None
    return {
        "duration": meta["duration"],
        "start": begin,
        "end": finish,
        "video": video,
        "audio": audio,
    }


def analyze_audio(path: str, *, start: float = 0, end: float | None = None) -> dict[str, Any]:
    source = Path(path).expanduser().resolve(strict=True)
    meta = _probe(source)
    if not meta["audio"]:
        raise ValueError("recording has no audio stream")
    begin, finish = _range(meta, start, end)
    return {
        "duration": meta["duration"],
        "start": begin,
        "end": finish,
        "audio": _audio(source, begin, finish),
    }


def extract_video(path: Path, start: float, end: float, destination: Path) -> Path:
    """Write a metadata-stripped, interval-only MP4 for an explicitly requested remote read."""
    path, destination = Path(path).resolve(strict=True), Path(destination)
    meta = _probe(path)
    if not meta["video"]:
        raise ValueError("recording has no video stream")
    begin, finish = _range(meta, start, end)
    destination.parent.mkdir(parents=True, exist_ok=True)
    command = [
        "ffmpeg",
        "-nostdin",
        "-n",
        "-loglevel",
        "error",
        *INPUT_OPTIONS,
        "-ss",
        f"{begin:.6f}",
        "-i",
        str(path),
        "-t",
        f"{finish - begin:.6f}",
        "-map",
        "0:v:0",
        "-map",
        "0:a:0?",
        "-map_metadata",
        "-1",
        "-map_chapters",
        "-1",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-crf",
        "22",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-movflags",
        "+faststart",
        str(destination),
    ]
    try:
        subprocess.run(command, capture_output=True, check=True, timeout=120)
    except (OSError, subprocess.SubprocessError):
        raise ValueError("Could not prepare the selected video interval") from None
    return destination


def extract_audio(path: Path, start: float, end: float, destination: Path) -> Path:
    """Write only selected mono PCM audio without container tags or unselected samples."""
    path, destination = Path(path).resolve(strict=True), Path(destination)
    meta = _probe(path)
    if not meta["audio"]:
        raise ValueError("recording has no audio stream")
    begin, finish = _range(meta, start, end)
    destination.parent.mkdir(parents=True, exist_ok=True)
    command = [
        "ffmpeg",
        "-nostdin",
        "-n",
        "-loglevel",
        "error",
        *INPUT_OPTIONS,
        "-ss",
        f"{begin:.6f}",
        "-i",
        str(path),
        "-t",
        f"{finish - begin:.6f}",
        "-vn",
        "-map",
        "0:a:0",
        "-map_metadata",
        "-1",
        "-ac",
        "1",
        "-ar",
        "16000",
        "-c:a",
        "pcm_s16le",
        str(destination),
    ]
    try:
        subprocess.run(command, capture_output=True, check=True, timeout=120)
    except (OSError, subprocess.SubprocessError):
        raise ValueError("Could not prepare the selected audio interval") from None
    return destination


def compare_recordings(
    reference: str,
    candidate: str,
    *,
    start: float = 0,
    end: float | None = None,
    candidate_start: float | None = None,
) -> dict[str, Any]:
    first, second = (
        Path(reference).expanduser().resolve(strict=True),
        Path(candidate).expanduser().resolve(strict=True),
    )
    a, b = _probe(first), _probe(second)
    b0 = start if candidate_start is None else candidate_start
    if end is None:
        end = min(a["duration"], start + b["duration"] - b0)
    a0, a1 = _range(a, start, end)
    b0, b1 = _range(b, b0, b0 + a1 - a0)
    count = min(12, max(1, math.ceil((a1 - a0) * 2)))
    pairs = []
    if a["video"] and b["video"]:
        for (ta, x), (tb, y) in zip(_frames(first, a0, a1, count), _frames(second, b0, b1, count)):
            pairs.append(
                (np.asarray(x.resize((320, 180))), np.asarray(y.resize((320, 180))), ta, tb)
            )
    distances = [
        float(np.mean(np.abs(x.astype(np.float64) - y.astype(np.float64))) / 255)
        for x, y, _, _ in pairs
    ]
    changes = [
        {"a_seconds": round(ta, 3), "b_seconds": round(tb, 3), "mean_pixel_difference": round(d, 4)}
        for (_, _, ta, tb), d in zip(pairs, distances)
    ]
    audio_a = _audio(first, a0, a1) if a["audio"] else None
    audio_b = _audio(second, b0, b1) if b["audio"] else None
    delta = None
    if audio_a and audio_b:

        def amplitude(track):
            return 0 if track["rms_dbfs"] is None else 10 ** (track["rms_dbfs"] / 20)

        delta = abs(amplitude(audio_a) - amplitude(audio_b))
    return {
        "reference": {"start": a0, "end": a1},
        "candidate": {"start": b0, "end": b1},
        "visual_difference": round(float(np.mean(distances)), 5) if distances else None,
        "largest_changes": sorted(
            changes, key=lambda row: row["mean_pixel_difference"], reverse=True
        )[:3],
        "reference_audio": audio_a,
        "candidate_audio": audio_b,
        "audio_difference": delta,
    }
