"""Offline Windows fixture and operator-only scorer. See BLIND.md."""

import argparse
import base64
import hashlib
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFont

COLORS = {
    "red": "#ed3434",
    "green": "#18ce50",
    "blue": "#305aff",
    "yellow": "#ffe020",
    "purple": "#ad3cde",
    "orange": "#ff8810",
}
WORDS = [
    "ракета",
    "бумага",
    "собака",
    "дорога",
    "машина",
    "берёза",
    "картина",
    "монета",
    "капуста",
    "радуга",
    "озеро",
    "облако",
    "яблоко",
    "дерево",
    "золото",
    "молоко",
    "колесо",
    "окно",
    "лимон",
    "банан",
    "барабан",
    "карандаш",
    "самовар",
    "телефон",
    "самолёт",
    "ананас",
    "фонарь",
    "слива",
    "груша",
    "лодка",
]
RATE = 48000
FPS = 25
SIZE = (640, 360)


def challenge():
    rng = secrets.SystemRandom()
    count = rng.randint(4, 6)
    delays = [0, -rng.choice([240, 360, 480]), rng.choice([240, 360, 480])]
    delays.extend(rng.choices([-400, -280, 0, 280, 400], k=count - 3))
    rng.shuffle(delays)
    events = []
    colors = rng.sample(list(COLORS), count)
    for i, number in enumerate(rng.sample(range(100, 1000), count)):
        onset = i * 2400 + rng.randrange(800, 1640, 40)
        events.append(
            {"number": number, "color": colors[i], "flash_ms": onset, "beep_ms": onset + delays[i]}
        )
    return {"events": events, "phrase": " ".join(rng.sample(WORDS, 5))}


TTS = r"""
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Speech
$speaker = New-Object System.Speech.Synthesis.SpeechSynthesizer
try {
    $voice = $speaker.GetInstalledVoices() | Where-Object {
        $_.Enabled -and $_.VoiceInfo.Culture.Name -eq 'ru-RU'
    } | Select-Object -First 1
    if (!$voice) { throw 'Missing Russian voice' }
    $speaker.SelectVoice($voice.VoiceInfo.Name)
    $speaker.Rate = -2
    $speaker.SetOutputToWaveFile((Join-Path $PWD 'speech.wav'))
    $speaker.Speak([Text.Encoding]::UTF8.GetString([Convert]::FromBase64String([Console]::ReadLine())))
} finally { $speaker.Dispose() }
"""


def soundtrack(folder, key):
    text = key["phrase"].replace(" ", ", ") + "."
    subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", TTS],
        cwd=folder,
        input=base64.b64encode(text.encode()) + b"\n",
        check=True,
        capture_output=True,
        timeout=30,
    )
    pcm = subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-i",
            "speech.wav",
            "-ac",
            "1",
            "-ar",
            str(RATE),
            "-f",
            "f32le",
            "-",
        ],
        cwd=folder,
        capture_output=True,
        check=True,
        timeout=30,
    ).stdout
    speech = np.frombuffer(pcm, dtype="<f4")
    if len(speech) < RATE or np.max(np.abs(speech)) < 0.01:
        raise ValueError("Invalid speech")
    start = (key["events"][-1]["flash_ms"] + 1200) * 48
    samples = RATE // FPS
    frames = (start + len(speech) + RATE // 2 + samples - 1) // samples
    audio = np.zeros(frames * samples, dtype="<f4")
    audio[start : start + len(speech)] = speech * (0.85 / np.max(np.abs(speech)))
    tone = 0.55 * np.sin(2 * np.pi * 880 * np.arange(120 * 48) / RATE)
    ramp = np.linspace(0, 1, 240)
    tone[:240] *= ramp
    tone[-240:] *= ramp[::-1]
    for event in key["events"]:
        pos = event["beep_ms"] * 48
        audio[pos : pos + len(tone)] = tone
    audio.tofile(folder / "audio.raw")
    return frames


def render(folder, key):
    frames = soundtrack(folder, key)
    font = ImageFont.truetype(str(Path(os.environ["WINDIR"]) / "Fonts/arialbd.ttf"), 166)
    blank = Image.new("RGB", SIZE, "#11151a").tobytes()
    cards = {}
    for event in key["events"]:
        image = Image.new("RGB", SIZE, COLORS[event["color"]])
        ImageDraw.Draw(image).text(
            (320, 170),
            str(event["number"]),
            "white",
            font,
            anchor="mm",
            stroke_width=6,
            stroke_fill="black",
        )
        card = image.tobytes()
        first = event["flash_ms"] // 40
        for frame in range(first, first + 5):
            cards[frame] = card
    cmd = [
        "ffmpeg",
        "-nostdin",
        "-v",
        "error",
        "-f",
        "rawvideo",
        "-pix_fmt",
        "rgb24",
        "-s",
        "640x360",
        "-r",
        str(FPS),
        "-i",
        "-",
        "-f",
        "f32le",
        "-ar",
        str(RATE),
        "-ac",
        "1",
        "-i",
        "audio.raw",
        "-map_metadata",
        "-1",
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-b:a",
        "160k",
        "clip.mp4",
    ]
    with subprocess.Popen(
        cmd, cwd=folder, stdin=subprocess.PIPE, stderr=subprocess.DEVNULL
    ) as proc:
        with proc.stdin:
            for frame in range(frames):
                proc.stdin.write(cards.get(frame, blank))
        if proc.wait():
            raise ValueError("Encode failed")


def key_path(root, clip):
    with clip.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    return root / "private" / (digest + ".json")


def generate(root):
    private = root / "private"
    private.mkdir(parents=True, exist_ok=True)
    clip = root / "media" / secrets.token_hex(16) / (secrets.token_hex(16) + ".mp4")
    key = challenge()
    with tempfile.TemporaryDirectory(dir=private) as tmp:
        folder = Path(tmp)
        render(folder, key)
        source = folder / "clip.mp4"
        clip.parent.mkdir(parents=True)
        with key_path(root, source).open("x", encoding="utf8") as stream:
            json.dump(key, stream)
        source.rename(clip)
    return clip


def words(value):
    return re.findall(r"\w+", value.casefold().replace("ё", "е")) if isinstance(value, str) else []


def review_ok(reviews, events):
    if not isinstance(reviews, list) or len(reviews) != 2:
        return False
    calls, covered = set(), set()
    for review in reviews:
        if not isinstance(review, dict):
            return False
        call = review.get("call")
        start, end = review.get("start_ms"), review.get("end_ms")
        if not isinstance(call, str) or type(start) is not int or type(end) is not int:
            return False
        if not call.strip() or start < 0 or not 0 < end - start <= 1500:
            return False
        calls.add(call.strip())
        for i, event in enumerate(events):
            if all(start <= event[field] < end for field in ("flash_ms", "beep_ms")):
                covered.add(i)
    return len(calls) == len(covered) == 2


def session_reviews(messages, clip, events):
    """Use completed calls in chronological order, never a model's claim of reinspection."""
    if sum(m.get("type") == "user" for m in messages) != 1:
        raise ValueError("Expected one user request")
    refs, views, reviews = set(), [], {}
    for turn, message in enumerate(messages):
        if message.get("type") != "assistant":
            continue
        model = message["model"]
        if (model["providerID"], model["id"]) != ("xingchiapi", "gpt-6.3-astra"):
            raise ValueError("Unexpected model")
        for part in message["content"]:
            if part["type"] != "tool":
                continue
            name = part["name"]
            if name not in {"astra-media_get_metadata", "astra-media_video_view"}:
                raise ValueError("Uncontrolled tools in the blind session")
            state = part["state"]
            if state["status"] != "completed":
                continue
            args, blocks = state["input"], state["content"]
            page = json.loads(blocks[0]["text"])
            ref = page["source_ref"]
            if name == "astra-media_get_metadata":
                if Path(args["path"]).resolve() != clip.resolve():
                    raise ValueError("Wrong clip")
                refs.add(ref)
                continue
            if ref not in refs or args["source_ref"] != ref:
                raise ValueError("Unregistered source")
            frames = [round(f["seconds"] * 1000) for f in page["frames"]]
            if not frames or len(frames) != sum(
                b.get("mime", "").startswith("image/") for b in blocks
            ):
                continue
            start, end = (round(page[k] * 1000) for k in ("page_start", "page_end"))
            fps = page["fps"]
            earlier = any(
                t < turn and a <= start and end <= b and rate < fps for t, a, b, rate in views
            )
            views.append((turn, start, end, fps))
            audio_block = any(
                b.get("mime") == "audio/wav"
                or b.get("text", "").startswith("[Binary resource content (audio/wav,")
                for b in blocks
            )
            if not (earlier and audio_block and page["audio"] and end - start <= 1500):
                continue
            for index, event in enumerate(events):
                flash = event["flash_ms"]
                if (
                    start <= event["beep_ms"] < end
                    and start <= flash < end
                    and any(flash <= t < flash + 200 for t in frames)
                ):
                    reviews[index] = {"call": part["id"], "start_ms": start, "end_ms": end}
    return list(reviews.values())[:2] if len(reviews) >= 2 else []


def session_answer(session_id, clip, events):
    from desktop_check import history

    messages = history(session_id)
    reviews = session_reviews(messages, clip, events)
    last = next(m for m in reversed(messages) if m.get("type") == "assistant")
    report = "".join(p["text"] for p in last["content"] if p["type"] == "text").strip()
    data = json.loads(report.removeprefix("```json").removesuffix("```").strip())
    data["reviews"] = reviews
    return data


def grade(key, data):
    events = key["events"]
    rows = data.get("events")
    if not isinstance(rows, list):
        rows = []
    points = int(words(data.get("phrase")) == words(key["phrase"]))
    for expected, row in zip(events, rows):
        if not isinstance(row, dict):
            continue
        points += type(row.get("number")) is int and row["number"] == expected["number"]
        points += row.get("color") == expected["color"]
        errors = []
        for field in ("flash_ms", "beep_ms"):
            if type(row.get(field)) is int:
                errors.append(row[field] - expected[field])
                points += abs(errors[-1]) <= 100
        points += len(errors) == 2 and abs(errors[1] - errors[0]) <= 100
    reviews = review_ok(data.get("reviews"), events)
    total = 5 * len(events) + 1
    return {
        "points": points,
        "total": total,
        "reviews_valid": reviews,
        "passed": reviews and len(rows) == len(events) and points == total,
    }


def main():
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("generate")
    score = commands.add_parser("grade")
    score.add_argument("clip", type=Path)
    score.add_argument("answer", type=Path, nargs="?")
    session = commands.add_parser("grade-session")
    session.add_argument("clip", type=Path)
    session.add_argument("session_id")
    try:
        args = parser.parse_args()
        root = Path(os.environ["LOCALAPPDATA"]) / "AstraMediaMCP" / "blind"
        if args.command == "generate":
            print(generate(root))
            return 0
        key = json.loads(key_path(root, args.clip).read_bytes())
        if args.command == "grade-session":
            data = session_answer(args.session_id, args.clip, key["events"])
        else:
            data = json.loads(args.answer.read_bytes() if args.answer else sys.stdin.buffer.read())
            data.pop("reviews", None)  # Unverified answers cannot pass the viewing criterion.
        if not isinstance(data, dict):
            raise TypeError("Expected object")
        result = grade(key, data)
        print(json.dumps(result))
        return int(not result["passed"])
    except (
        OSError,
        KeyError,
        TypeError,
        ValueError,
        IndexError,
        StopIteration,
        AttributeError,
        subprocess.SubprocessError,
    ):
        print("Operation failed. Check local prerequisites, clip and input.", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
