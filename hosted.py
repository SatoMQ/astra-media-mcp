"""One stateless Responses request using temporary Files API uploads."""

import base64
import binascii
import io
import math
import re
import wave
from collections import Counter
from pathlib import Path
from urllib.parse import quote

import httpx
from PIL import Image, UnidentifiedImageError

MODEL = "gpt-6.3-astra"


def _seconds(value):
    return type(value) in (int, float) and value >= 0 and math.isfinite(value)


def _decoded_url(value, prefix):
    if not isinstance(value, str) or not value.startswith(prefix):
        return
    try:
        return base64.b64decode(value.split(",", 1)[1], validate=True)
    except (ValueError, binascii.Error, IndexError):
        return


def _valid_image(value):
    payload = _decoded_url(value, "data:image/")
    if not payload:
        return False
    try:
        with Image.open(io.BytesIO(payload)) as image:
            valid = image.format in ("JPEG", "PNG") and image.width > 0 and image.height > 0
            image.verify()
            return valid
    except (OSError, ValueError, UnidentifiedImageError):
        return False


def _audio_duration(url: str, payload: bytes) -> float:
    mime = url.split(";", 1)[0][5:].lower()
    if mime == "audio/pcm" and len(payload) % 2 == 0:
        return len(payload) / 48_000
    if mime in ("audio/wav", "audio/wave", "audio/x-wav"):
        with wave.open(io.BytesIO(payload), "rb") as wav:
            frames = wav.getnframes()
            expected = frames * wav.getnchannels() * wav.getsampwidth()
            if expected <= len(payload) and len(wav.readframes(frames)) == expected:
                return frames / wav.getframerate()
    return 0


def read_evidence(items: list[dict], videos: dict[str, str]) -> tuple[list, list]:
    """Pair server calls with returned timestamps. Never infer an audio end from a request."""
    outputs = {}
    call_counts = Counter()
    for item in items:
        if not isinstance(item, dict):
            continue
        key = item.get("call_id")
        if not isinstance(key, str) or not key.strip():
            continue
        if item.get("type") in ("video_metadata_call", "video_read_call"):
            call_counts[key] += 1
        elif item.get("type") == "video_read_call_output":
            outputs[key] = item if key not in outputs else None

    calls, coverage = [], []
    for call in items:
        if not isinstance(call, dict):
            continue
        if call.get("type") not in ("video_metadata_call", "video_read_call"):
            continue
        video = videos.get(call.get("file_id"))
        calls.append({"type": call["type"], "video_id": video, "call_id": call.get("call_id")})
        if call["type"] != "video_read_call" or not video:
            continue
        key = call.get("call_id")
        if not isinstance(key, str) or call_counts[key] != 1:
            continue
        result = outputs.get(key)
        if not result or any(
            i.get("status") != "completed" or i.get("execution") != "server" for i in (call, result)
        ):
            continue
        media = result.get("output")
        if not isinstance(media, dict):
            continue
        start, end = call.get("start_seconds"), call.get("end_seconds")
        if not _seconds(start) or not _seconds(end) or end <= start:
            continue
        evidence = {"video_id": video, "call_id": call["call_id"]}
        frames = media.get("frames")
        if isinstance(frames, list):
            times = []
            for frame in frames:
                timestamp = frame.get("timestamp_seconds") if isinstance(frame, dict) else None
                image = _valid_image(frame.get("image_url")) if isinstance(frame, dict) else False
                if (
                    not _seconds(timestamp)
                    or not start <= timestamp < end
                    or not image
                    or (times and timestamp <= times[-1])
                ):
                    times = []
                    break
                times.append(timestamp)
            if times:
                evidence["frame_timestamps_seconds"] = times
        audio = media.get("audio")
        if isinstance(audio, dict):
            audio_start = audio.get("start_seconds")
            audio_url = audio.get("audio_url")
            payload = _decoded_url(audio_url, "data:audio/")
            if _seconds(audio_start) and start <= audio_start < end and payload:
                try:
                    duration = _audio_duration(audio_url, payload)
                    audio_end = audio_start + duration
                    if duration >= 0.0125 and audio_end <= end + 1e-6:
                        evidence["audio_start_seconds"] = audio_start
                        evidence["audio_end_seconds"] = round(audio_end, 6)
                        evidence["audio_bytes"] = len(payload)
                except (wave.Error, EOFError, OSError, ZeroDivisionError):
                    pass
        if len(evidence) > 2:
            coverage.append(evidence)
    return calls, coverage


def _read(client: httpx.Client, videos: dict[str, str], question: str) -> dict:
    content = [
        {"type": "input_video_reference", "execution": "server", "file_id": file_id}
        for file_id in videos
    ]
    content.append({"type": "input_text", "text": question})
    response = (
        client.post(
            "responses",
            json={
                "model": MODEL,
                "store": False,
                "reasoning": {"effort": "high"},
                "tools": [{"type": "video_read", "execution": "server"}],
                "input": [{"role": "user", "content": content}],
            },
        )
        .raise_for_status()
        .json()
    )
    if (
        response.get("status") != "completed"
        or response.get("error")
        or not isinstance(response.get("output"), list)
        or not all(isinstance(item, dict) for item in response["output"])
    ):
        raise RuntimeError("Hosted video response was incomplete.")
    items = response["output"]
    calls, coverage = read_evidence(items, videos)
    answer = "\n".join(
        part["text"]
        for item in items
        if item.get("type") == "message"
        for part in item["content"]
        if part.get("type") == "output_text"
    )
    if not answer.strip():
        raise RuntimeError("Hosted video returned no answer.")
    return {
        "answer": answer,
        "request_count": 1,
        "calls": calls,
        "coverage": coverage,
        "usage": response.get("usage") or {},
    }


def analyze_video(paths: list[Path], question: str, *, client: httpx.Client) -> dict:
    """Upload in input order as clip1/clip2. Empty coverage means unknown."""
    if not 1 <= len(paths) <= 2 or not question.strip():
        raise ValueError("Provide one or two clips and a question.")
    videos = {}
    try:
        for index, path in enumerate(paths, 1):
            with path.open("rb") as stream:
                upload = (
                    client.post(
                        "files",
                        data={"purpose": "user_data"},
                        files={
                            "file": (f"clip{index}.mp4", stream, "video/mp4"),
                        },
                    )
                    .raise_for_status()
                    .json()
                )
            file_id = upload.get("id")
            if isinstance(file_id, str) and file_id and len(file_id) <= 256 and file_id.isascii():
                videos.setdefault(file_id, f"clip{index}")
            if (
                not isinstance(file_id, str)
                or not re.fullmatch(r"file-[A-Za-z0-9_-]{1,64}", file_id)
                or file_id not in videos
                or list(videos).count(file_id) > 1
            ):
                raise RuntimeError("Invalid upload identifier.")
            if len(videos) != index:
                raise RuntimeError("Duplicate upload identifier.")
        return _read(client, videos, question)
    except httpx.HTTPStatusError as error:
        raise RuntimeError(f"Hosted video HTTP {error.response.status_code}.") from None
    except (httpx.HTTPError, OSError, ValueError, KeyError, TypeError, AttributeError):
        raise RuntimeError("Hosted video upload or response failed.") from None
    finally:
        failed = []
        for file_id, label in videos.items():
            try:
                deletion = client.delete(f"files/{quote(file_id, safe='')}").raise_for_status()
                if deletion.status_code != 204 and deletion.json().get("deleted") is not True:
                    failed.append(label)
            except (httpx.HTTPError, ValueError, AttributeError):
                failed.append(label)
        if failed:
            raise RuntimeError(f"File deletion unconfirmed for {', '.join(failed)}.") from None
