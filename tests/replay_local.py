"""Isolated Replay Studio E2E fixture. Only numeric aggregates leave this process."""

import contextlib
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

import numpy as np
import requests
from scipy.signal import find_peaks

ROOT = Path(__file__).resolve().parents[1]
LAB = Path(os.environ["LOCALAPPDATA"]) / "Temp/opencode/media-uat-1214"


def load():
    sys.path.insert(0, str(LAB))
    import drive

    assert hashlib.sha256(drive.app.read_bytes()).hexdigest() == (
        "dc95c388d90bbaabce1713c444127d8abc95a82f24fca470e385a5684f130689"
    )
    with tempfile.TemporaryDirectory(dir=LAB, ignore_cleanup_errors=True) as folder:
        drive.root = Path(folder)
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                drive.init()
            result = drive.js("""return (async()=>{
                const invoke=window.__TAURI_INTERNALS__.invoke;
                const entries=await invoke('library_list');
                if(entries.length!==1) return null;
                const d=await invoke('library_open',{id:entries[0].id,force:false});
                return {frames:d.frames, objects:d.objects, inputs:d.input_events,
                        file:d.audio_filename, cs:d.circle_size, rate:d.clock_rate,
                        game:d.analytics.gameplay?.reconstructed, circles:d.analytics.circles};
            })()""")
        finally:
            drive.close()
    assert result and result["rate"] == 1
    with zipfile.ZipFile(drive.build / "map.osz") as archive:
        song = next(
            n
            for n in archive.namelist()
            if Path(n).name.casefold() == Path(result["file"]).name.casefold()
        )
        pcm = subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-i",
                "pipe:0",
                "-ac",
                "1",
                "-ar",
                "16000",
                "-f",
                "f32le",
                "pipe:1",
            ],
            input=archive.read(song),
            capture_output=True,
            check=True,
            timeout=60,
        ).stdout
    return result, np.frombuffer(pcm, dtype="<f4")


def onsets(samples):
    windows = np.lib.stride_tricks.sliding_window_view(samples, 512)[::80]
    energy = np.log1p(abs(np.fft.rfft(windows * np.hanning(512), axis=1)))
    flux = np.maximum(0, np.diff(energy, axis=0)).sum(axis=1)
    return find_peaks(flux, distance=14, prominence=np.percentile(flux, 75))[0] * 5 + 21


def ask(session, prompt):
    reply = session.post(
        "http://127.0.0.1:11434/api/generate",
        json={
            "model": "qwen3:4b-instruct",
            "prompt": prompt,
            "format": "json",
            "stream": False,
            "options": {"temperature": 0, "num_ctx": 8192, "num_predict": 900},
        },
        timeout=170,
        allow_redirects=False,
    )
    reply.raise_for_status()
    return json.loads(reply.json()["response"])


def evaluate(data, music):
    frames = data["frames"]
    xy = np.array([[f["x"], f["y"]] for f in frames])
    times = np.array([f["time_ms"] for f in frames])
    press = [e for e in data["inputs"] if e["edge"] == "press"]
    beats = onsets(music)
    offsets = [int(e["time_ms"] - beats[np.argmin(abs(beats - e["time_ms"]))]) for e in press]
    radius = 54.4 - 4.48 * data["cs"]
    rows, details = [], {}
    for circle in data["circles"]:
        i, t = circle["object_index"], circle["time_ms"]
        obj = data["objects"][i]
        center = np.array([obj["x"], obj["y"]])
        local = [j for j, e in enumerate(press) if abs(e["time_ms"] - t) <= 150]
        taps = [
            [
                press[j]["time_ms"] - t,
                round(float(np.linalg.norm(xy[press[j]["frame_index"]] - center) / radius), 2),
                offsets[j],
            ]
            for j in local
        ]
        segment = np.where(abs(times - t) <= 125)[0]
        if len(segment) < 2:
            continue
        movement = xy[segment[-1]] - xy[segment[0]]
        rows.append([i, taps, *np.rint(movement).astype(int).tolist()])
        details[i] = [
            [int(times[k] - t), *np.rint(xy[k] - center).astype(int).tolist()] for k in segment
        ]
    assert rows and offsets and data.get("game")
    # Select uniformly across time, independently of the judgements.
    sample = rows[:: max(1, (len(rows) + 59) // 60)]
    intro = (
        "Analyze osu! circles. Rows are [id, list of [press minus object ms, cursor distance "
        "in radii at press, press minus nearest music transient ms], cursor dx, dy over 250ms]. "
        "Positive x is right, positive y is down. A press beyond radius 1 cannot hit. "
        "Transients are approximate. Data: " + json.dumps(sample, separators=(",", ":"))
    )
    with requests.Session() as session:
        session.trust_env = False
        first = ask(
            session,
            intro + ' Return JSON {"misses":[ids],"review":[ids]}. '
            "Optionally choose up to 4 difficult objects for detailed cursor review.",
        )
        chosen = [k for k in dict.fromkeys(first.get("review", [])) if k in {r[0] for r in sample}][
            :4
        ]
        extra = {k: details[k] for k in chosen}
        final = ask(
            session,
            intro
            + " Your requested extra frames [relative ms,x,y] relative to center: "
            + json.dumps(extra)
            + ' Return JSON {"misses":[ids],"fastest_id":integer,'
            '"horizontal":"left" or "right","music":"early" or "late"}. '
            "Pick the largest net displacement, its horizontal direction and whether the "
            "median press vs nearest music transient is early or late across all shown taps.",
        )
    game = data["game"]
    truth = {e["objectIndex"] for e in game["playback"] if e["result"] == "Miss"}
    subset = truth.intersection(r[0] for r in sample)
    predicted = set(final.get("misses", []))
    fastest = max(sample, key=lambda r: r[2] ** 2 + r[3] ** 2)
    median = float(np.median([tap[2] for r in sample for tap in r[1]]))
    return {
        "mode": "local_telemetry_qwen3_4b",
        "isolated": True,
        "frames": len(times),
        "presses": len(press),
        "transients": len(beats),
        "sample": len(sample),
        "complete": game["completed"],
        "mismatch": game["mismatch"]["detected"],
        "true_positive": len(predicted & subset),
        "false_positive": len(predicted - subset),
        "false_negative": len(subset - predicted),
        "reviews": len(chosen),
        "motion_ok": final.get("fastest_id") == fastest[0]
        and final.get("horizontal") == ("right" if fastest[2] > 0 else "left"),
        "music_sign_ok": final.get("music") == ("early" if median < 0 else "late")
        if median
        else None,
        "median_abs_transient_delta_ms": float(np.median(np.abs(offsets))),
    }


if __name__ == "__main__":
    try:
        report = evaluate(*load())
    except Exception as exc:  # noqa: BLE001 - never expose a private path or input in a traceback
        print(type(exc).__name__, exc.__traceback__.tb_next.tb_lineno)
        sys.exit(2)
    line = json.dumps(report, sort_keys=True)
    with (ROOT / "docs/release-results.jsonl").open("a", encoding="utf8") as output:
        print(line, file=output)
    print(line)
