"""Compatibility probe using only a disposable, locally generated fixture."""

import argparse
import json
import subprocess
import tempfile
import wave
from collections.abc import Mapping
from pathlib import Path

import av
import httpx
import numpy as np

EXPECTED = {
    "duration_seconds": 4,
    "colors": ["blue", "yellow"],
    "tones_hz": [330, 990],
    "change_seconds": 2,
}
MAX_MODEL_REQUESTS = 8


def make_fixture(directory: Path) -> tuple[Path, Path]:
    video, audio = directory / "clip.mp4", directory / "sample.wav"
    ffmpeg = ["ffmpeg", "-nostdin", "-v", "error", "-n"]
    subprocess.run(
        [
            *ffmpeg,
            "-f",
            "lavfi",
            "-i",
            "color=blue:s=320x180:r=10:d=2",
            "-f",
            "lavfi",
            "-i",
            "sine=f=330:r=24000:d=2",
            "-f",
            "lavfi",
            "-i",
            "color=yellow:s=320x180:r=10:d=2",
            "-f",
            "lavfi",
            "-i",
            "sine=f=990:r=24000:d=2",
            "-filter_complex",
            "[0:v][1:a][2:v][3:a]concat=n=2:v=1:a=1",
            "-map_metadata",
            "-1",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            video,
        ],
        check=True,
        timeout=30,
    )
    # Extract from the encoded file so verifying the WAV also checks the muxed soundtrack.
    subprocess.run(
        [
            *ffmpeg,
            "-i",
            video,
            "-vn",
            "-ac",
            "1",
            "-ar",
            "24000",
            "-t",
            "4",
            "-map_metadata",
            "-1",
            "-c:a",
            "pcm_s16le",
            audio,
        ],
        check=True,
        timeout=30,
    )
    return video, audio


def verify_fixture(video: Path, audio: Path) -> dict:
    colors = []
    with av.open(str(video)) as container:
        for i, frame in enumerate(container.decode(video=0)):
            if frame.time != i / 10:
                raise ValueError("Unexpected frame timestamp")
            r, g, b = frame.to_image().resize((1, 1)).getpixel((0, 0))
            if r < 20 and g < 20 and b > 235:
                colors.append("blue")
            elif r > 235 and g > 235 and b < 20:
                colors.append("yellow")
            else:
                raise ValueError("Unexpected frame color")

    with wave.open(str(audio), "rb") as stream:
        if stream.getparams()[:4] != (1, 2, 24000, 96000):
            raise ValueError("Invalid mono WAV format or duration")
        samples = np.frombuffer(stream.readframes(96000), dtype="<i2").reshape(40, 2400)
    peaks = np.abs(np.fft.rfft(samples, axis=1)).argmax(axis=1) * 10
    if len(colors) != 40 or np.any(peaks == 0):
        raise ValueError("Incomplete picture or sound")
    change = next((i for i, color in enumerate(colors) if color != colors[0]), 40)
    measured = {
        "duration_seconds": len(colors) / 10,
        "colors": [colors[0], colors[-1]],
        "tones_hz": [int(peaks[0]), int(peaks[-1])],
        "change_seconds": change / 10,
    }
    if (
        measured != EXPECTED
        or colors[change:] != [colors[-1]] * (40 - change)
        or np.any(peaks[:change] != peaks[0])
        or np.any(peaks[change:] != peaks[-1])
    ):
        raise ValueError("Fixture differs from expected picture or sound")
    return measured


class RequestBudget:
    """Count Responses POST attempts at the httpx boundary and stop before request nine."""

    def __init__(self, limit: int):
        self.limit = limit
        self.used = 0

    def attach(self, client) -> None:
        def before_request(request):
            if request.method == "POST" and request.url.path.rstrip("/").endswith("/responses"):
                if self.used >= self.limit:
                    raise RuntimeError("Model request budget exhausted.")
                self.used += 1

        client.event_hooks["request"].append(before_request)


FUNCTION_TOOL = {
    "type": "function",
    "name": "record_observation",
    "description": "Record the provided synthetic fixture observation.",
    "parameters": {
        "type": "object",
        "properties": {
            "change": {"type": "string", "enum": ["blue_to_yellow"]},
            "timestamp_seconds": {"type": "number"},
        },
        "required": ["change", "timestamp_seconds"],
        "additionalProperties": False,
    },
    "strict": True,
}


def _answer(items) -> str | None:
    if not isinstance(items, list):
        return None
    parts = [
        part["text"]
        for item in items
        if isinstance(item, dict)
        and item.get("type") == "message"
        and isinstance(item.get("content"), list)
        for part in item["content"]
        if isinstance(part, dict)
        and part.get("type") == "output_text"
        and isinstance(part.get("text"), str)
    ]
    answer = "\n".join(parts).strip()
    return answer or None


def probe_function_calling(client, verified: Mapping) -> dict:
    """Make a strict synthetic observation function call and one stateless follow-up."""
    question = (
        "Record this verified observation: the picture changes from blue to yellow at "
        "2 seconds and the sound changes from 330 Hz to 990 Hz. Call record_observation."
    )
    original = [
        {
            "role": "user",
            "content": [
                {"type": "input_video_reference", "video_id": "A", "execution": "client"},
                {
                    "type": "input_text",
                    "text": question
                    + " Use the provided observation directly without reading the video.",
                },
            ],
        }
    ]
    tools = [FUNCTION_TOOL, {"type": "video_read", "execution": "client"}]
    result = {
        "called": False,
        "arguments_valid": False,
        "answer": None,
        "followup_status": "untested",
    }
    try:
        first = (
            client.post(
                "responses",
                json={
                    "model": "gpt-6.3-astra",
                    "reasoning": {"effort": "high"},
                    "store": False,
                    "tools": tools,
                    "tool_choice": {"type": "function", "name": "record_observation"},
                    "include": ["reasoning.encrypted_content"],
                    "input": original,
                },
            )
            .raise_for_status()
            .json()
        )
        items = first.get("output")
        calls = (
            [
                item
                for item in items
                if isinstance(item, dict) and item.get("type") == "function_call"
            ]
            if isinstance(items, list)
            else []
        )
        if first.get("status") != "completed" or first.get("error") or len(calls) != 1:
            return {**result, "answer": _answer(items), "error": "MissingFunctionCall"}
        call = calls[0]
        if (
            call.get("name") != "record_observation"
            or not isinstance(call.get("call_id"), str)
            or not call["call_id"].strip()
        ):
            return {**result, "error": "UnexpectedFunctionCall"}
        result["called"] = True
        arguments = json.loads(call.get("arguments", ""))
        if arguments != {"change": "blue_to_yellow", "timestamp_seconds": 2}:
            return {**result, "error": "InvalidFunctionArguments"}
        result["arguments_valid"] = True
        tool_output = json.dumps({"accepted": verified == EXPECTED}, separators=(",", ":"))
        follow_up_input = [
            *original,
            *items,
            {"type": "function_call_output", "call_id": call["call_id"], "output": tool_output},
        ]
        second = (
            client.post(
                "responses",
                json={
                    "model": "gpt-6.3-astra",
                    "reasoning": {"effort": "high"},
                    "store": False,
                    "tools": tools,
                    "tool_choice": "none",
                    "input": follow_up_input,
                },
            )
            .raise_for_status()
            .json()
        )
        answer = _answer(second.get("output"))
        if second.get("status") != "completed" or second.get("error") or not answer:
            return {**result, "followup_status": "failed", "error": "IncompleteFunctionFollowup"}
        return {**result, "followup_status": "completed", "answer": answer}
    except (httpx.HTTPError, OSError, ValueError, TypeError, AttributeError, RuntimeError) as error:
        if result["arguments_valid"]:
            rejected = isinstance(error, httpx.HTTPStatusError) and error.response.is_client_error
            result["followup_status"] = "rejected" if rejected else "failed"
        return {**result, "error": type(error).__name__}


def video_acceptance(result: dict, change: float) -> dict:
    """Summarize actual reads of the single fixture, whose second segment starts at change."""
    coverage = result.get("coverage", [])
    times = [t for row in coverage for t in row.get("frame_timestamps_seconds", [])]
    intervals = [
        (row["audio_start_seconds"], row["audio_end_seconds"])
        for row in coverage
        if "audio_start_seconds" in row
        and "audio_end_seconds" in row
        and row["audio_start_seconds"] < row["audio_end_seconds"]
    ]
    frames_span = bool(times) and min(times) < change <= max(times)
    # Half-open intervals can meet at the change, but a gap there hides the transition.
    audio_span = any(start < change <= end for start, end in intervals) and any(
        start <= change < end for start, end in intervals
    )
    return {
        "answer_present": bool(result.get("answer")),
        "frames_verified": bool(times),
        "audio_verified": bool(intervals),
        "read_output_verified": bool(times and intervals),
        "change_seconds": change,
        "frames_span_change": frames_span,
        "audio_spans_change": audio_span,
        "change_covered": frames_span and audio_span,
    }


def run_live(video: Path, audio: Path, verified: dict) -> dict:
    """Use only the parent's configured client and the fixed synthetic clip prompts."""
    import hosted
    import native_api
    from provider import get_client

    budget = RequestBudget(MAX_MODEL_REQUESTS)
    results = {}
    transactions = []

    def note(response):
        row = {
            "probe": name,
            "endpoint": "files" if "/files" in response.request.url.path else "responses",
            "method": response.request.method,
            "http": response.status_code,
        }
        transactions.append(row)
        if "application/json" in response.headers.get("content-type", ""):
            response.read()
            try:
                body = response.json()
            except ValueError:
                return
            if not isinstance(body, dict):
                return
            if isinstance(body.get("output"), list):
                row["output_types"] = [
                    item.get("type") for item in body["output"] if isinstance(item, dict)
                ]
            if isinstance(body.get("usage"), dict):
                row["tokens"] = {
                    key: body["usage"][key]
                    for key in ("input_tokens", "output_tokens")
                    if key in body["usage"]
                }
            if isinstance(body.get("error"), dict):
                code = body["error"].get("code")
                if isinstance(code, str) and code.isidentifier() and len(code) < 48:
                    row["error_code"] = code
            if response.request.method == "DELETE":
                row["deleted"] = body.get("deleted") is True

    with get_client() as client:
        budget.attach(client)
        client.event_hooks["response"].append(note)
        probes = (
            (
                "input_audio",
                lambda: native_api.analyze_audio(
                    audio,
                    "Describe the sound and when it changes. Estimate pitches if possible. Be concise.",
                    client=client,
                ),
            ),
            (
                "hosted_video",
                lambda: hosted.analyze_video(
                    [video],
                    "Read both picture and sound. Describe changes with timestamps. Be concise.",
                    client=client,
                ),
            ),
            (
                "client_video",
                lambda: native_api.analyze_video(
                    [video],
                    "Read frames and audio together at 2 fps. Describe changes with timestamps. Be concise.",
                    client=client,
                    max_requests=4,
                ),
            ),
            ("function_calling", lambda: probe_function_calling(client, verified)),
        )
        for name, run in probes:
            before = budget.used
            try:
                results[name] = run()
            except Exception as error:  # noqa: BLE001 - keep independent probes isolated
                results[name] = {"error": type(error).__name__}
            result = results[name]
            if budget.used == before:
                result["status"] = "untested"
            elif any(
                row["probe"] == name and row["endpoint"] == "responses" and 400 <= row["http"] < 500
                for row in transactions
            ):
                result["status"] = "rejected"
            else:
                result["status"] = "failed" if "error" in result else "completed"
            if (
                name == "function_calling"
                and result.get("arguments_valid")
                and budget.used == before + 1
            ):
                result["followup_status"] = "untested"
    audio_result = results["input_audio"]
    function_result = results["function_calling"]
    acceptance = {
        "input_audio": {
            "answer_present": bool(audio_result.get("answer")),
            "submitted_interval_verified": bool(audio_result.get("coverage")),
        },
        "hosted_video": video_acceptance(results["hosted_video"], verified["change_seconds"]),
        "client_video": video_acceptance(results["client_video"], verified["change_seconds"]),
        "function_calling": {
            "function_called": function_result.get("called", False),
            "arguments_valid": function_result.get("arguments_valid", False),
            "followup_status": function_result.get("followup_status", "untested"),
            "answer_present": bool(function_result.get("answer")),
        },
    }
    for name, entry in acceptance.items():
        entry["status"] = results[name]["status"]
    return {
        "mode": "live",
        "model": "gpt-6.3-astra",
        "model_requests": budget.used,
        "request_budget": MAX_MODEL_REQUESTS,
        "ground_truth": verified,
        "transactions": transactions,
        "failures": {key: data["error"] for key, data in results.items() if "error" in data},
        "verified_read_outputs": {
            name: results[name].get("coverage", [])
            for name in ("input_audio", "hosted_video", "client_video")
        },
        "acceptance": acceptance,
        "semantic_answers_for_manual_check": {
            name: data.get("answer") for name, data in results.items()
        },
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument(
        "--live",
        action="store_true",
        help="opt in to synthetic-only provider checks (up to eight model requests)",
    )
    args = parser.parse_args(argv)
    with tempfile.TemporaryDirectory() as directory:
        video, audio = make_fixture(Path(directory))
        measured = verify_fixture(video, audio)
        report = (
            run_live(video, audio, measured)
            if args.live
            else {
                "mode": "offline",
                "model_requests": 0,
                "expected": EXPECTED,
                "measured": measured,
            }
        )
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
