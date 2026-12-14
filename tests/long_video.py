"""Exercise sparse long inputs and page through the entire audio locally."""

import json
import subprocess
import sys
import tempfile
from pathlib import Path

import desktop_check as host
import server


def run(folder, seconds):
    clip = folder / f"long-{seconds}.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-nostdin",
            "-f",
            "lavfi",
            "-i",
            f"testsrc2=s=192x108:r=6:d={seconds}",
            "-f",
            "lavfi",
            "-i",
            f"sine=f=445:r=16000:d={seconds}",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-g",
            "60",
            "-c:a",
            "aac",
            str(clip),
        ],
        check=True,
        timeout=90,
    )
    meta = server.get_metadata(str(clip))
    assert abs(meta["duration"] - seconds) < 0.1
    ref = meta["source_ref"]
    overview = server.video_view(ref, end=seconds, fps=10 / seconds, modalities=["frames"])
    page = json.loads(overview.content[0].text)
    assert len(page["frames"]) == 10 and page["frames"][-1]["seconds"] >= seconds * 0.899
    assert page["next_cursor"] is None and not page["audio"]
    cursor, start, peak, count = None, 0, 0, 0
    while True:
        blocks = server.video_view(ref, end=seconds, fps=0.2, cursor=cursor).content
        manifest = json.loads(blocks[0].text)
        assert manifest["page_start"] == start and manifest["page_end"] == start + 30
        assert len(manifest["frames"]) == 6 and manifest["audio"]["bytes"] == 960044
        size = sum(len(getattr(block, "data", "")) for block in blocks)
        peak = max(peak, size)
        assert 0 < size < 12 * 1024 * 1024
        count += 1
        start = manifest["page_end"]
        cursor = manifest["next_cursor"]
        if not cursor:
            break
    assert start == seconds and count == seconds // 30
    host.log(
        {
            "mode": "long_local",
            "seconds": seconds,
            "overview_frames": 10,
            "av_pages": count,
            "peak_base64_bytes": peak,
            "passed": True,
        }
    )
    return clip


def live(clip, seconds):
    rules = [
        {"action": a, "resource": "*", "effect": "deny" if a == "*" else "allow"}
        for a in ("*", host.META, host.VIEW)
    ]
    sid = host.api(
        "/api/session",
        {
            "title": "Astra long input",
            "model": host.MODEL,
            "location": {"directory": str(host.ROOT)},
            "permissions": rules,
        },
    )["data"]["id"]
    prompt = (
        f"Inspect synthetic video {clip} via astra-media_get_metadata and astra-media_video_view only. "
        "Read metadata once, then get a frames-only overview across the entire duration using "
        "explicit end and fps=10/duration. Next request the last 2 seconds with frames and sound. "
        "Summarize briefly what you saw and heard. Stop after three tool calls."
    )
    host.api(f"/api/session/{sid}/prompt", {"text": prompt})
    host.api(f"/api/experimental/session/{sid}/wait", method="post", timeout=240)
    messages = host.history(sid)
    report = host.metrics(messages)
    turns = [m for m in messages if m["type"] == "assistant"]
    pages = [
        json.loads(p["state"]["content"][0]["text"])
        for m in turns
        for p in m["content"]
        if p.get("name") == host.VIEW and p["state"]["status"] == "completed"
    ]
    passed = bool(
        turns
        and turns[-1].get("finish") == "stop"
        and report["peak_input_tokens"]
        and report["peak_input_tokens"] < 1050000 - 128000
        and any(
            not p["audio"]
            and p["frames"]
            and p["page_start"] == 0
            and p["page_end"] >= seconds - 0.1
            and p["frames"][-1]["seconds"] >= seconds * 0.85
            for p in pages
        )
        and any(
            p["audio"]
            and p["frames"]
            and p["page_end"] >= seconds - 0.1
            and p["page_start"] >= seconds - 3
            for p in pages
        )
    )
    host.log(dict(report, mode="long_live", seconds=seconds, passed=passed))
    return passed


if __name__ == "__main__":
    ok = True
    with tempfile.TemporaryDirectory(dir=host.LOCAL / "Temp/opencode") as path:
        for duration in (300, 900, 1800):
            if len(sys.argv) == 3 and int(sys.argv[2]) != duration:
                continue
            video = run(Path(path), duration)
            if "--live" in sys.argv:
                ok &= live(video, duration)
    sys.exit(int(not ok))
