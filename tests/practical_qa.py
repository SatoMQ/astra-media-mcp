"""Local measurements for isolated synthetic QA only. See docs/practical-qa.md."""

import asyncio
import json
import os
import subprocess
import sys
import time
from contextlib import AsyncExitStack
from pathlib import Path
from uuid import uuid4

import av
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
CLOCK = time.perf_counter


def gaps(ids):
    steps = np.diff(ids)
    if np.any(steps < 0):
        raise ValueError("non-monotonic frame IDs")
    return int(sum(steps == 0)), int(np.maximum(steps - 1, 0).sum())


def amplitude(x, hz):
    window = np.hanning(len(x))
    return float(
        2
        * abs(np.sum(x * window * np.exp(-2j * np.pi * hz * np.arange(len(x)) / 48000)))
        / window.sum()
    )


def coverage(ids, windows):
    unique = set(ids)
    return [sum(a <= i < b for i in unique) for a, b in windows]


def pulses(x):
    # Independent 4 ms band-limited detector, stride 1 ms.
    bank = np.hanning(192) * np.exp(-2j * np.pi * 2100 * np.arange(192) / 48000)
    frames = np.lib.stride_tricks.sliding_window_view(x, 192)[::48]
    level = 2 * abs(frames @ bank) / np.hanning(192).sum()
    active = np.flatnonzero(level > 0.035)
    return ((active[np.diff(active, prepend=-1000) > 100] + 2) / 1000).tolist()


def decode(file):
    ids, pts, light, rect, foreign, child = [], [], [], [], [], []
    with av.open(str(file)) as source:
        for f in source.decode(video=0):
            pts.append(f.time)
            x = f.to_ndarray(format="rgb24")
            r, g, b = x[::8, ::8].transpose(2, 0, 1)
            foreign.append(float(((r > 200) & (b > 190) & (g < 50)).mean()))
            child.append(float(((r > 200) & (b < 50) & (g > 80) & (g < 160)).mean()))
            if f.width == 800:
                ids.append(int((x[8, 8:256:16, 0] > 128) @ (1 << np.arange(16))))
                light.append(bool(x[390, 740, 1] > 180))
                rect.append(bool(x[52, 650, 0] > 190))
    pcm = subprocess.check_output(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-i",
            str(file),
            "-ac",
            "1",
            "-ar",
            "48000",
            "-f",
            "f32le",
            "-",
        ]
    )
    x = np.frombuffer(pcm, dtype="<f4")
    summary = {
        "frames": len(pts),
        "fps": (len(pts) - 1) / (pts[-1] - pts[0]),
        "max_dt_ms": max(np.diff(pts)) * 1000,
        "foreign_fraction": max(foreign),
        "child_fraction": max(child),
        "tone_amplitude": {hz: amplitude(x[24000:72000], hz) for hz in [701, 977, 1319]},
    }
    return summary, ids, pts, light, rect, x


def measure(folder, role, file):
    from qa_window import MARKERS, WINDOWS

    start = CLOCK()
    s, ids, pts, light, rect, x = decode(file)
    if ids:
        log = json.loads((folder / (role + ".json")).read_text())["log"]
        drawn = [log[i][0] for i in ids]
        dup, skip = gaps(ids)
        s.update(
            duplicates=dup,
            skipped_draws=skip,
            states_s=(len(ids) - dup) * s["fps"] / len(ids),
            max_draw_gap_ms=int(max(np.diff(drawn))),
            first_ms=drawn[0],
            last_ms=drawn[-1],
        )
        flash = [p for i, p in enumerate(pts) if light[i] and (not i or not light[i - 1])]
        s["light_s"] = flash
        if role == "probe":
            onsets = pulses(x)
            s["pulse_s"] = onsets
            if len(flash) == len(onsets) == len(MARKERS):
                s["offset_ms"] = [round((a - v) * 1000, 2) for a, v in zip(onsets, flash)]
        if role in ("trial", "reference", "timbre"):
            s["raw_artifact_pts"] = [t for i, t in enumerate(pts) if rect[i]]
            s["windows"] = WINDOWS
            s["unique_covered"] = coverage(drawn, WINDOWS)
        (folder / (role + "-frames.csv")).write_text(
            "pts_s,draw_id,scene_ms,marker,artifact\n"
            + "".join(
                f"{t:.9f},{i},{ms},{int(l)},{int(r)}\n"
                for t, i, ms, l, r in zip(pts, ids, drawn, light, rect)
            )
        )
    s["analysis_s"] = CLOCK() - start
    return s


async def run(sessions, folder, role, fps):
    import psutil

    folder.mkdir(parents=True)
    windows = {}
    procs = []

    def launch(kind):
        p = subprocess.Popen(
            [sys.executable, str(ROOT / "tests/qa_window.py"), kind, str(folder)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        procs.append(p)
        for _ in range(2 if kind == "probe" else 1):
            row = json.loads(p.stdout.readline())
            windows[row["role"]] = row

    async def capture(name, sec):
        session = sessions[{"child": 1, "foreign": 2}.get(name, 0)]
        w = windows[name]
        path = folder / (uuid4().hex + ".mp4")
        start = CLOCK()
        result = await session.call_tool(
            "record_window",
            {"window": "hwnd:" + str(w["hwnd"]), "duration": sec, "fps": fps, "output": str(path)},
        )
        elapsed = CLOCK() - start
        if result.isError:
            raise RuntimeError(str(result.content)[:400])
        data = result.structuredContent or json.loads(result.content[0].text)
        data = data.get("result", data)
        assert (data["pid"], data["hwnd"]) == (w["pid"], w["hwnd"])
        return name, {"file": path.name, "record_s": sec, "call_s": elapsed, "start": start}

    try:
        launch(role)
        if role == "probe":
            launch("foreign")
            parent = windows["probe"]["pid"]
            windows["child"]["parent_pid"] = psutil.Process(windows["child"]["pid"]).ppid()
            chain = [p.pid for p in psutil.Process(windows["child"]["pid"]).parents()]
            windows["child"]["chain_to_root"] = chain[: chain.index(parent) + 1]
            assert parent in [p.pid for p in psutil.Process(windows["child"]["pid"]).parents()]
            assert parent not in [
                p.pid for p in psutil.Process(windows["foreign"]["pid"]).parents()
            ]
        for p in procs:
            p.stdin.write("go\n")
            p.stdin.flush()
        recordings = {}
        if fps:
            if role == "probe":
                recordings = dict(
                    await asyncio.gather(
                        capture("probe", 6), capture("foreign", 3), capture("child", 3)
                    )
                )
            else:
                recordings = dict([await capture(role, 9)])
        for p in procs:
            assert p.wait(timeout=15) == 0
        out = {"windows": windows, "recordings": recordings}
        log = json.loads((folder / (role + ".json")).read_text())
        times = np.array([r[1] for r in log["log"] if 1000 <= r[0] < 8000])
        out.update(
            draw_hz=1000 / np.diff(times).mean(),
            p50_p95_p99_ms=np.percentile(np.diff(times), [50, 95, 99]).tolist(),
            audio_issues=log["issues"],
        )
        for name, row in recordings.items():
            row.update(measure(folder, name, folder / row["file"]))
        (folder / "results.json").write_text(json.dumps(out, indent=2))
        print(folder.name, json.dumps(out), flush=True)
    finally:
        for p in procs:
            p.stdin.close()
            if p.poll() is None:
                p.wait(timeout=15)


async def main():
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    server = StdioServerParameters(
        command=str(Path(os.environ["LOCALAPPDATA"]) / "AstraMediaMCP/venv/Scripts/python.exe"),
        args=["-u", str(ROOT / "server.py")],
        cwd=str(ROOT),
        env={"LOCALAPPDATA": os.environ["LOCALAPPDATA"]},
    )
    async with AsyncExitStack() as stack:
        sessions = []
        for _ in range(3 if any(x.startswith("probe-") for x in sys.argv[2:]) else 1):
            r, w = await stack.enter_async_context(stdio_client(server))
            s = await stack.enter_async_context(ClientSession(r, w))
            await s.initialize()
            sessions.append(s)
        for spec in sys.argv[2:]:
            role, fps = spec.split("-")
            await run(sessions, ROOT / "recordings" / sys.argv[1] / spec, role, int(fps))


if __name__ == "__main__":
    asyncio.run(main())
