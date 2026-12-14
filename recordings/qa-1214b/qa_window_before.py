"""Isolated synthetic window. Only the operator sees this file and the event log."""

import ctypes
import json
import math
import os
import subprocess
import sys
import time
import tkinter as tk
from pathlib import Path

import numpy as np

clock = time.perf_counter
RATE = 48000
WINDOWS = [
    (1320, 1337),
    (1960, 1993),
    (2690, 2740),
    (3340, 3440),
    (3920, 4120),
    (4560, 4930),
    (5180, 5260),
    (5350, 5430),
    (5520, 5600),
    (6010, 6360),
    (6960, 7620),
]
BEATS = list(range(1100, 8200, 500))
MARKERS = [1150, 3100, 5050]


def soundtrack(role):
    sound = np.zeros(12 * RATE, dtype="float32")

    def add(ms, hz, length, gain, hit=False):
        t = np.arange(length * 48) / RATE
        v = np.sin(2 * np.pi * hz * t)
        if hit:
            partial = 3 if role == "timbre" and ms == 7100 else 1.83
            v += 0.55 * np.sin(2 * np.pi * hz * partial * t)
            v *= np.exp(-t * 32)
        v *= np.minimum(1, np.minimum(t, length / 1000 - t) * 1000)
        sound[ms * 48 : ms * 48 + len(t)] += gain * v

    if role in ("child", "foreign", "probe"):
        add(0, {"child": 977, "foreign": 1319, "probe": 701}[role], 12000, 0.025)
        if role == "probe":
            for ms in MARKERS:
                add(ms, 2100, 75, 0.1)
    else:
        for n in range(32):
            add(500 + n * 250, [165, 220, 196, 247][n % 4], 245, 0.017)
        for ms in BEATS:
            if role == "trial" and ms == 5100:
                continue
            add(ms, 410 if role == "trial" and ms == 7100 else 1240, 135, 0.14, True)
            if role == "trial" and ms == 2600:
                add(ms + 40, 1240, 135, 0.14, True)
    return sound


def track(t):
    return (90 + 610 * t, 235 - 110 * math.sin(2 * math.pi * t))


def main(role, folder):
    import sounddevice as sd

    ctypes.windll.user32.SetProcessDPIAware()
    ctypes.windll.winmm.timeBeginPeriod(1)
    child = None
    if role == "probe":
        # Start a direct child without the Windows venv launcher between both PIDs.
        env = dict(os.environ, PYTHONPATH=os.pathsep.join(sys.path))
        executable = sys.executable if os.getenv("QA_VENV_CHILD") == "1" else sys._base_executable
        child = subprocess.Popen(
            [executable, __file__, "child", str(folder)],
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        print(child.stdout.readline().strip(), flush=True)
    app = tk.Tk()
    app.overrideredirect(True)
    app.title("Synthetic optical timing check")
    small = role in ("foreign", "child")
    app.geometry(
        {"foreign": "260x150+290+160", "child": "260x150+580+300"}.get(role, "800x450+50+50")
    )
    if small:
        app.attributes("-topmost", True)
    bg = {"foreign": "#fe00fd", "child": "#ff7600"}.get(role, "#101923")
    c = tk.Canvas(app, bg=bg, highlightthickness=0)
    c.pack(fill="both", expand=True)
    if small:
        c.create_text(130, 75, text=role.upper(), font=("Consolas", 18, "bold"))
    else:
        for x in range(0, 800, 40):
            c.create_line(x, 0, x, 450, fill="#1a2632")
        for y in range(0, 450, 40):
            c.create_line(0, y, 800, y, fill="#1a2632")
        c.create_text(
            38,
            55,
            anchor="w",
            text="ORBIT   /   120 BPM",
            font=("Consolas", 14, "bold"),
            fill="#9bb8c9",
        )
        for x, y, n in [
            (90, 235, 1),
            (242, 125, 2),
            (395, 235, 3),
            (548, 345, 4),
            (700, 235, 5),
            (595, 104, 6),
        ]:
            c.create_oval(
                x - 31, y - 31, x + 31, y + 31, fill="#274156", outline="#85cdec", width=3
            )
            c.create_text(x, y, text=n, font=("Consolas", 17, "bold"), fill="#eef9ff")
        c.create_rectangle(0, 0, 260, 18, fill="black", outline="")
        bits = [c.create_rectangle(i * 16, 0, i * 16 + 15, 16, outline="") for i in range(16)]
        line = [track(i / 80) for i in range(81)]
        curves = [
            c.create_line(*line, width=w, fill=color, capstyle="round")
            for w, color in [(22, "#7cd5cc"), (17, "#164345")]
        ]
        ring = c.create_oval(0, 0, 0, 0, outline="#f2cf79", width=3)
        ball = c.create_oval(0, 0, 0, 0, fill="white", outline="")
        flag = c.create_rectangle(500, 30, 765, 78, fill="#fd3b63", outline="")
        marker = c.create_rectangle(710, 365, 780, 430, fill="white", outline="")
        meter = c.create_rectangle(40, 412, 40, 417, fill="#7cd5cc", outline="")
    app.update()
    hwnd = ctypes.windll.user32.GetAncestor(app.winfo_id(), 2)
    signal = soundtrack(role)
    started = None
    position = 0
    log = []
    issues = []

    def callback(out, n, t, status):
        nonlocal position
        if status and started is not None:
            issues.append(str(status))
        out.fill(0)
        if started is None:
            return
        data = signal[position : position + n]
        out[: len(data)] = data[:, None]
        position += n

    def draw():
        ms = int((clock() - started) * 1000)
        if ms >= 10400:
            app.destroy()
            return
        i = len(log)
        if small:
            c.configure(bg=bg if i % 2 else ("#f800f9" if role == "foreign" else "#f97700"))
        else:
            for k, b in enumerate(bits):
                c.itemconfig(b, fill="white" if (i >> k) & 1 else "black")
            bad = role == "trial"
            flags = [bad and a <= ms < b for a, b in WINDOWS]
            phase = (ms % 4000) / 4000
            x, y = track(phase)
            if flags[9]:
                x += 106
            c.coords(ball, x - 10, y - 10, x + 10, y + 10)
            c.coords(ring, x - 31, y - 31, x + 31, y + 31)
            c.itemconfig(ball, state="hidden" if flags[5] else "normal")
            c.itemconfig(ring, state="hidden" if any(flags[6:9]) else "normal")
            c.itemconfig(flag, state="normal" if any(flags[:5]) else "hidden")
            for obj in curves:
                pts = line[:38] + line[72:] if flags[10] else line
                c.coords(obj, *[v for pt in pts for v in pt])
            active = MARKERS if role == "probe" else BEATS
            c.itemconfig(
                marker, state="normal" if any(0 <= ms - t < 100 for t in active) else "hidden"
            )
            c.coords(meter, 40, 412, 40 + 640 * phase, 417)
        app.update_idletasks()
        log.append([ms, round((clock() - started) * 1000, 3)])
        app.after(max(1, round((i + 1) * 1000 / 120 - log[-1][1])), draw)

    device = next(
        x["default_output_device"] for x in sd.query_hostapis() if x["name"] == "Windows WASAPI"
    )
    try:
        with sd.OutputStream(
            device=device, samplerate=RATE, channels=2, latency="low", callback=callback
        ):
            print(json.dumps({"role": role, "pid": os.getpid(), "hwnd": hwnd}), flush=True)
            if not sys.stdin.readline():
                return
            if child:
                child.stdin.write("go\n")
                child.stdin.flush()
            started = clock()
            draw()
            app.mainloop()
        (folder / (role + ".json")).write_text(
            json.dumps({"start": started, "log": log, "issues": issues, "samples": position})
        )
    finally:
        if child:
            child.stdin.close()
            child.wait(timeout=12)
        ctypes.windll.winmm.timeEndPeriod(1)


if __name__ == "__main__":
    main(sys.argv[1], Path(sys.argv[2]))
