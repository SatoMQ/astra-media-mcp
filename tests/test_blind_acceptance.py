import copy
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import av
import numpy as np
import pytest

import blind_acceptance as blind

KEY = {
    "phrase": "лес дом",
    "events": [
        {"number": 312, "color": "red", "flash_ms": 1200, "beep_ms": 900},
        {"number": 456, "color": "blue", "flash_ms": 4100, "beep_ms": 4100},
    ],
}


def answer():
    return dict(
        copy.deepcopy(KEY),
        phrase="ЛЕС, дом!",
        reviews=[
            {"call": "A", "start_ms": 600, "end_ms": 1700},
            {"call": "B", "start_ms": 3800, "end_ms": 4600},
        ],
    )


def test_score_tolerance_and_no_disclosure():
    data = answer()
    data["events"][0]["flash_ms"] += 80
    score = blind.grade(KEY, data)
    assert score["passed"] and score["points"] == 11
    assert "лес" not in str(score) and "312" not in str(score)
    data["events"][0]["beep_ms"] -= 80
    assert blind.grade(KEY, data)["points"] == 10  # relative timing now off by 160 ms


def test_session_evidence_uses_actual_views(tmp_path):
    clip = tmp_path / "test.mp4"

    def turn(tool, args, result, ident):
        blocks = [{"type": "text", "text": json.dumps(result)}]
        if tool == "video_view":
            blocks += [{"type": "file", "mime": "image/jpeg", "uri": "data:image/jpeg;base64,AA=="}]
            blocks += [{"type": "file", "mime": "audio/wav", "uri": "data:audio/wav;base64,AA=="}]
        return {
            "type": "assistant",
            "model": {"providerID": "xingchiapi", "id": "gpt-6.3-astra"},
            "content": [
                {
                    "type": "tool",
                    "id": ident,
                    "name": "astra-media_" + tool,
                    "state": {"status": "completed", "input": args, "content": blocks},
                }
            ],
        }

    messages = [{"type": "user", "text": str(clip)}]
    messages.append(turn("get_metadata", {"path": str(clip)}, {"source_ref": "R"}, "meta"))
    for ident, start, end, fps, frame in [
        ("overview", 0, 6, 1, 0),
        ("A", 0.6, 1.7, 20, 1.2),
        ("B", 3.8, 4.6, 25, 4.1),
    ]:
        page = {
            "source_ref": "R",
            "page_start": start,
            "page_end": end,
            "fps": fps,
            "audio": {"bytes": 1024},
            "frames": [{"seconds": frame}],
        }
        messages.append(turn("video_view", {"source_ref": "R", "fps": fps}, page, ident))
    assert blind.session_reviews(messages, clip, KEY["events"]) == answer()["reviews"]
    # Two requests in the same assistant turn cannot demonstrate a return based on prior evidence.
    concurrent = copy.deepcopy(messages[:3])
    concurrent[2]["content"].extend(m["content"][0] for m in messages[3:])
    assert not blind.session_reviews(concurrent, clip, KEY["events"])
    messages[-1]["content"][0]["state"]["content"].pop()
    assert not blind.session_reviews(messages, clip, KEY["events"])
    messages.append({"type": "user", "text": "hint"})
    with pytest.raises(ValueError):
        blind.session_reviews(messages, clip, KEY["events"])


@pytest.mark.parametrize(
    "part",
    [
        "number",
        "color",
        "flash_ms",
        "beep_ms",
        "phrase",
        "duplicate",
        "extra",
        "missing",
        "same_call",
        "wide",
        "miss",
    ],
)
def test_refuse_false_pass(part):
    data = answer()
    if part == "phrase":
        data[part] = ""
    elif part == "duplicate":
        data["events"][1] = data["events"][0]
    elif part == "extra":
        data["events"].append(data["events"][0])
    elif part == "missing":
        data["reviews"] = []
    elif part == "same_call":
        data["reviews"][1]["call"] = "A"
    elif part == "wide":
        data["reviews"][0]["end_ms"] = 5000
    elif part == "miss":
        data["reviews"][0]["start_ms"] = 1100
    else:
        data["events"][0][part] = None
    assert not blind.grade(KEY, data)["passed"]


@pytest.fixture
def isolated_root(monkeypatch):
    base = Path(os.environ["LOCALAPPDATA"]) / "AstraMediaMCP" / "blind"
    try:
        base.mkdir(parents=True, exist_ok=True)
        folder = base / os.urandom(16).hex()
        folder.mkdir()
    except PermissionError:
        pytest.skip("No write access to application data")
    try:
        monkeypatch.setenv("LOCALAPPDATA", str(folder))
        yield folder
    finally:
        shutil.rmtree(folder)


@pytest.mark.skipif(os.name != "nt" or not shutil.which("ffmpeg"), reason="Windows + FFmpeg")
def test_offline_roundtrip(isolated_root):
    cmd = [sys.executable, "-B", str(Path(blind.__file__))]
    run = subprocess.run([*cmd, "generate"], capture_output=True, text=True, check=True)
    path = Path(run.stdout.strip())
    assert not run.stderr and path.is_relative_to(isolated_root)
    assert list(path.parent.iterdir()) == [path]
    with av.open(str(path)) as source:
        assert len(source.streams) == 2
        visible = [
            frame.time
            for frame in source.decode(video=0)
            if max(frame.to_image().getpixel((50, 50))) > 100
        ]
    with av.open(str(path)) as source:
        audio = np.concatenate([f.to_ndarray().ravel() for f in source.decode(audio=0)])
        rate = source.streams.audio[0].codec_context.sample_rate
    starts = [t for i, t in enumerate(visible) if not i or t - visible[i - 1] > 0.1]
    assert len(starts) >= 3 and len(visible) < 10 * len(starts)
    for t in starts:
        assert np.max(np.abs(audio[int((t - 0.6) * rate) : int((t + 0.6) * rate)])) > 0.1
    assert np.max(np.abs(audio[int((starts[-1] + 1) * rate) :])) > 0.02
    result = subprocess.run(
        [*cmd, "grade", str(path)], input="{}", check=False, capture_output=True, text=True
    )
    assert result.returncode == 1 and not json.loads(result.stdout)["passed"]
    path.write_bytes(b"changed")
    result = subprocess.run(
        [*cmd, "grade", str(path)], input="{}", check=False, capture_output=True, text=True
    )
    assert result.returncode == 2 and not result.stdout
