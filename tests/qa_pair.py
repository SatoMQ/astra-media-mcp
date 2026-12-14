"""Operator-only checks for the 800x450 scene. Uses the recorded counter, not defect times."""

import csv
import json
import subprocess
import sys
import time
from pathlib import Path

import av
import numpy as np

from media import compare_recordings


def evaluate(folder):
    start = time.perf_counter()
    (file,) = folder.glob("*.mp4")
    (table,) = folder.glob("*-frames.csv")
    with table.open() as csvfile:
        rows = list(csv.DictReader(csvfile))
    flags = {name: [] for name in ("missing", "ring_off", "jump", "curve_pixel", "curve_area")}
    offsets = []
    with av.open(str(file)) as video:
        for frame, row in zip(video.decode(video=0), rows, strict=True):
            ms = int(row["scene_ms"])
            assert abs(float(row["pts_s"]) - frame.time) < 1e-6
            offsets.append(ms / 1000 - frame.time)
            phase = (ms % 4000) / 4000
            cx = round(90 + 610 * phase)
            cy = round(235 - 110 * np.sin(2 * np.pi * phase))
            image = frame.to_ndarray(format="rgb24")
            r, g, b = image[cy - 36 : cy + 37, cx - 36 : cx + 37].transpose(2, 0, 1)
            dot = (r > 220) & (b > 210) & (g > 220)
            ring = (r > 210) & (g > 160) & (b < 155)
            other = image[cy - 5 : cy + 6, cx + 101 : cx + 112]
            shifted = other.size and (other.min(axis=2) > 215).sum() > 90
            r, g, b = image[238:288, 452:593].transpose(2, 0, 1)
            segment = (r < 45) & (g > 55) & (b < 80) & (g < 80)
            checks = {
                "missing": dot.sum() < 100 and not shifted,
                "ring_off": ring.sum() < 55 and not shifted,
                "jump": shifted,
                "curve_pixel": image[345, 548, 2] > 76,
                "curve_area": segment.sum() > 1000,
            }
            for key, value in checks.items():
                if value:
                    flags[key].append(round(frame.time * 1000))
    result = {"scene_minus_pts_s": float(np.median(offsets)), "positive_pts_ms": flags}
    pcm = subprocess.check_output(
        ["ffmpeg", "-v", "error", "-i", str(file), "-ac", "1", "-ar", "48000", "-f", "f32le", "-"]
    )
    x = np.frombuffer(pcm, dtype="<f4")
    frames = np.lib.stride_tricks.sliding_window_view(x, 480)[::48]
    for hz in (1240, 410):
        kernel = np.hanning(480) * np.exp(-2j * np.pi * hz * np.arange(480) / 48000)
        ids = np.flatnonzero(abs(frames @ kernel) / 120 > 0.085)
        result[f"{hz}_ms"] = (ids[np.diff(ids, prepend=-100) > 10] + 5).tolist()
    result["seconds"] = time.perf_counter() - start
    return file, result


def main(reference, candidate, output):
    ref, a = evaluate(reference)
    trial, b = evaluate(candidate)
    start = time.perf_counter()
    comparison = compare_recordings(
        ref,
        trial,
        start=1,
        end=8,
        candidate_start=1 + a["scene_minus_pts_s"] - b["scene_minus_pts_s"],
    )
    comparison["seconds"] = time.perf_counter() - start
    with output.open("x") as stream:
        json.dump({"reference": a, "candidate": b, "comparison": comparison}, stream, indent=2)
    for item in (a, b):
        print(
            {k: len(v) for k, v in item["positive_pts_ms"].items()},
            item["1240_ms"],
            item["410_ms"],
            item["seconds"],
        )
    print(comparison)


if __name__ == "__main__":
    main(*map(Path, sys.argv[1:]))
