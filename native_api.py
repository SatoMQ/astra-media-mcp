"""Stateless Astra Responses requests for already trimmed local clips."""

import base64
import io
import json
import math
import wave
from fractions import Fraction
from pathlib import Path

import av
import httpx
from av.stream import Disposition
from PIL import Image

MIB = 1024 * 1024
MODEL = "gpt-6.3-astra"
MAX_AUDIO_URL = 50 * MIB
MAX_REQUEST_BYTES = 64 * MIB
MAX_RESPONSE_BYTES = 4 * MIB
MAX_VIDEO_INLINE_BYTES = 64 * MIB
MAX_VIDEO_FRAMES = 16_384
MAX_VIDEO_FPS = 60
MAX_FRAME_EDGE = 4096
MAX_FRAME_PIXELS = 16_000_000
MAX_SOURCE_EDGE = 16_384
MAX_SOURCE_PIXELS = 64_000_000
VIDEO_AUDIO_RATE = 24_000
VIDEO_ID_PREFIXES = ("A", "B")


def _request(content: list[dict], question: str) -> dict:
    if not isinstance(question, str) or not question.strip() or len(question) > 32_000:
        raise ValueError("Provide a question of up to 32,000 characters.")
    return {
        "model": MODEL,
        "reasoning": {"effort": "high"},
        "store": False,
        "instructions": "Give timestamps relative to the start of each supplied clip.",
        "input": [
            {"role": "user", "content": [*content, {"type": "input_text", "text": question}]}
        ],
    }


def _video_request(history: list[dict]) -> dict:
    return {
        "model": MODEL,
        "reasoning": {"effort": "high"},
        "store": False,
        "instructions": "Give timestamps relative to the start of each supplied clip.",
        "input": history,
        "tools": [{"type": "video_read", "execution": "client"}],
        "parallel_tool_calls": False,
        "include": ["reasoning.encrypted_content"],
    }


def _post(client: httpx.Client, payload: dict, usage: dict) -> list[dict]:
    try:
        body = json.dumps(payload, separators=(",", ":"), allow_nan=False).encode()
        if len(body) > MAX_REQUEST_BYTES:
            raise RuntimeError("Astra request too large. Use a shorter clip.")
        with client.stream(
            "POST",
            "responses",
            content=body,
            headers={"Content-Type": "application/json"},
            follow_redirects=False,
        ) as response:
            if not response.is_success:
                raise RuntimeError(f"Astra request failed (HTTP {response.status_code}).")
            data = bytearray()
            for chunk in response.iter_bytes():
                if len(data) + len(chunk) > MAX_RESPONSE_BYTES:
                    raise RuntimeError("Astra response too large.")
                data.extend(chunk)
            result = json.loads(data)
    except (httpx.HTTPError, OSError, ValueError, RecursionError):
        raise RuntimeError("Could not complete Astra request.") from None
    if (
        not isinstance(result, dict)
        or result.get("status") != "completed"
        or result.get("error")
        or not isinstance(result.get("output"), list)
        or not all(isinstance(item, dict) for item in result["output"])
    ):
        raise RuntimeError("Astra returned an incomplete or invalid response.")
    _sum_usage(usage, result.get("usage"))
    return result["output"]


def _sum_usage(totals: dict, usage: dict | None) -> None:
    if isinstance(usage, dict):
        for key, value in usage.items():
            if key in ("input_tokens_details", "output_tokens_details") and isinstance(value, dict):
                _sum_usage(totals.setdefault(key, {}), value)
            elif key.endswith("_tokens") and type(value) is int and value >= 0:
                totals[key] = totals.get(key, 0) + value


def _answer(output: list[dict]) -> str:
    text = []
    for item in output:
        if item.get("type") == "reasoning":
            continue
        if item.get("type") != "message" or not isinstance(item.get("content"), list):
            raise RuntimeError("Unexpected Astra output.")
        for part in item["content"]:
            if (
                isinstance(part, dict)
                and part.get("type") == "output_text"
                and isinstance(part.get("text"), str)
            ):
                text.append(part["text"])
            elif (
                isinstance(part, dict)
                and part.get("type") == "refusal"
                and isinstance(part.get("refusal"), str)
            ):
                text.append(part["refusal"])
    answer = "\n".join(text).strip()
    if not answer:
        raise RuntimeError("Astra returned no answer.")
    return answer


def _wav(path: Path) -> tuple[str, float]:
    prefix = "data:audio/wav;base64,"
    try:
        if len(prefix) + 4 * ((path.stat().st_size + 2) // 3) > MAX_AUDIO_URL:
            raise ValueError
        with wave.open(str(path), "rb") as wav:
            frames, rate = wav.getnframes(), wav.getframerate()
            if (
                not rate
                or wav.getnchannels() != 1
                or wav.getsampwidth() not in (1, 2, 3, 4)
                or not 0.0125 <= frames / rate <= 1200
            ):
                raise ValueError
            width = wav.getsampwidth()
            samples = wav.readframes(frames)
            if len(samples) != frames * width:
                raise ValueError
        # Rewrap PCM so local tags and trailing file data never leave the machine.
        buf = io.BytesIO()
        with wave.open(buf, "wb") as out:
            out.setparams((1, width, rate, frames, "NONE", ""))
            out.writeframes(samples)
        return prefix + base64.b64encode(buf.getbuffer()).decode("ascii"), frames / rate
    except (OSError, wave.Error, EOFError, ValueError, OverflowError):
        raise ValueError(
            "Provide a valid mono PCM WAV (12.5 ms–20 min, 50 MiB inline limit)."
        ) from None


def analyze_audio(path: Path, question: str, *, client: httpx.Client) -> dict:
    """Send one inline WAV. Coverage records the submitted clip interval in seconds."""
    url, duration = _wav(path)
    payload = _request([{"type": "input_audio", "audio_url": url}], question)
    usage = {}
    return {
        "answer": _answer(_post(client, payload, usage)),
        "request_count": 1,
        "calls": [],
        "coverage": [{"audio_start_seconds": 0, "audio_end_seconds": duration}],
        "usage": usage,
    }


def _safe_call_id(call: dict) -> str:
    value = call.get("call_id")
    if not isinstance(value, str) or not value or len(value) > 256:
        raise RuntimeError("Astra returned an invalid tool call.")
    return value


class _Video:
    """Metadata and interval decoder for one caller-selected local MP4."""

    def __init__(self, path: Path):
        try:
            if not path.is_file():
                raise ValueError
            self.path = path
            with self._open() as container:
                videos = [
                    s
                    for s in container.streams.video
                    if not s.disposition & Disposition.attached_pic
                ]
                if not videos:
                    raise ValueError
                video = next((s for s in videos if s.disposition & Disposition.default), videos[0])
                audio = list(container.streams.audio)
                audio_stream = next(
                    (s for s in audio if s.disposition & Disposition.default),
                    audio[0] if audio else None,
                )
                self.video_index = video.index
                self.audio_index = audio_stream.index if audio_stream else None
                self.origin = Fraction(container.start_time or 0, av.time_base)
                duration = (
                    float(video.duration * video.time_base)
                    if video.duration is not None and video.time_base
                    else 0
                )
                if not duration and container.duration:
                    duration = container.duration / av.time_base
                rate = float(video.average_rate or video.guessed_rate or video.base_rate or 0)
                first = next(container.decode(video), None)
                if (
                    duration <= 0
                    or not math.isfinite(duration)
                    or rate <= 0
                    or not math.isfinite(rate)
                    or first is None
                    or first.width <= 0
                    or first.height <= 0
                ):
                    raise ValueError
                self.rotation = int(getattr(first, "rotation", 0) or 0) % 360
                if self.rotation not in (0, 90, 180, 270):
                    raise ValueError
                width, height = first.width, first.height
                if self.rotation % 180:
                    width, height = height, width
                self.width, self.height = width, height
                self.duration = duration
                self.fps = rate
                self.metadata = {
                    "duration_seconds": duration,
                    "width": width,
                    "height": height,
                    "source_fps": rate,
                    "has_audio": audio_stream is not None,
                }
        except (av.FFmpegError, OSError, ValueError, TypeError, OverflowError):
            raise ValueError(
                "Provide a decodable local MP4 with video and measurable duration."
            ) from None

    def _open(self):
        return av.open(
            str(self.path),
            options={
                "protocol_whitelist": "file",
                "format_whitelist": "mov,mp4,m4a,3gp,3g2,mj2",
            },
        )

    @staticmethod
    def _stamp(frame) -> Fraction:
        if frame.pts is None or frame.time_base is None:
            raise ValueError("The requested source interval is unavailable.")
        return frame.pts * frame.time_base

    def read(self, call: dict, inline_left: int, body_left: int) -> tuple[dict | str, dict]:
        """Decode one validated read and return its payload plus truthful coverage."""
        call_id = _safe_call_id(call)
        start, end = call.get("start_seconds"), call.get("end_seconds")
        modalities = call.get("modalities")
        options = call.get("frames")
        if (
            type(start) not in (int, float)
            or type(end) not in (int, float)
            or not 0 <= start < self.duration
            or not start < end
            or (isinstance(end, float) and not math.isfinite(end))
            or not isinstance(modalities, list)
            or not modalities
            or not all(isinstance(modality, str) for modality in modalities)
            or len(modalities) != len(set(modalities))
            or set(modalities) - {"frames", "audio"}
            or (("frames" in modalities) != isinstance(options, dict))
        ):
            return "The requested interval or modalities are unavailable.", {}
        # Keep the original call intact for replay, but stop decoding at the clip boundary.
        end = min(end, self.duration)
        output: dict = {}
        coverage: dict = {"video_id": call["video_id"], "call_id": call_id}
        try:
            # Reserve the WAV and the JSON envelope before allocating any frame payloads.
            audio_size = 0
            if "audio" in modalities and self.audio_index is not None:
                samples = round((end - start) * VIDEO_AUDIO_RATE)
                audio_size = len("data:audio/wav;base64,") + 4 * ((44 + 2 * samples + 2) // 3)
                output["audio"] = {"start_seconds": start, "audio_url": ""}
            if "frames" in modalities:
                output["frames"] = []
            inline_left -= audio_size
            body_left -= _json_size(output) + audio_size
            if audio_size > MAX_AUDIO_URL or min(inline_left, body_left) < 0:
                raise ValueError
            if "frames" in modalities:
                frames = self._frames(start, end, options, inline_left, body_left)
                if not frames:
                    return "No frame is available in that interval. Try a wider interval.", {}
                output["frames"] = frames
                coverage["frame_timestamps_seconds"] = [
                    frame["timestamp_seconds"] for frame in frames
                ]
            if "audio" in modalities and self.audio_index is not None:
                audio = self._audio(start, end)
                if audio is None:
                    return "Continuous audio is unavailable for that interval.", {}
                output["audio"] = {"start_seconds": start, "audio_url": audio[0]}
                coverage["audio_start_seconds"] = start
                coverage["audio_end_seconds"] = start + audio[1]
            if not output:
                return "This interval has no available media. Try a wider interval.", {}
            return output, coverage
        except (
            av.FFmpegError,
            OSError,
            ValueError,
            OverflowError,
            MemoryError,
            Image.DecompressionBombError,
        ):
            return (
                "The requested interval could not be decoded. Try a shorter interval or smaller frames.",
                {},
            )

    def _frame_options(self, start: float, end: float, options: dict):
        fps = options.get("fps")
        if type(fps) not in (int, float) or not 0 < fps <= MAX_VIDEO_FPS or not math.isfinite(fps):
            raise ValueError
        count = math.ceil((end - start) * fps)
        if count <= 0 or count > MAX_VIDEO_FRAMES:
            raise ValueError
        crop = options.get("crop")
        if crop is None:
            x, y, width, height = 0, 0, self.width, self.height
        elif not isinstance(crop, dict) or any(
            type(crop.get(key)) is not int for key in ("x", "y", "width", "height")
        ):
            raise ValueError
        else:
            x, y, width, height = crop["x"], crop["y"], crop["width"], crop["height"]
        if (
            x < 0
            or y < 0
            or width <= 0
            or height <= 0
            or x + width > self.width
            or y + height > self.height
        ):
            raise ValueError
        size = options.get("size")
        if size is None:
            out_width, out_height = width, height
        elif not isinstance(size, dict) or any(
            type(size.get(key)) is not int for key in ("width", "height")
        ):
            raise ValueError
        else:
            out_width, out_height = size["width"], size["height"]
        if (
            min(out_width, out_height) <= 0
            or max(out_width, out_height) > MAX_FRAME_EDGE
            or out_width * out_height > MAX_FRAME_PIXELS
        ):
            raise ValueError
        if (
            max(self.width, self.height) > MAX_SOURCE_EDGE
            or self.width * self.height > MAX_SOURCE_PIXELS
        ):
            raise ValueError
        return float(fps), count, (x, y, x + width, y + height), (out_width, out_height)

    def _frames(
        self, start: float, end: float, options: dict, inline_left: int, body_left: int
    ) -> list[dict]:
        fps, count, box, size = self._frame_options(start, end, options)
        images = []
        targets = (
            Fraction(str(start)) + Fraction(index, 1) / Fraction(str(fps)) for index in range(count)
        )
        with self._open() as container:
            stream = container.streams[self.video_index]
            decoder = iter(container.decode(stream))
            current = next(decoder, None)
            last_stamp = -math.inf
            tick = float(stream.time_base or Fraction(1, 1) / Fraction(str(self.fps)))
            for target in targets:
                while current is not None:
                    timestamp = self._stamp(current) - self.origin
                    stamp = float(timestamp)
                    if stamp >= end:
                        current = None
                        break
                    if stamp + tick / 2 >= target and stamp >= start and stamp > last_stamp:
                        frame = {"timestamp_seconds": stamp, "image_url": ""}
                        body_left -= _json_size(frame) + int(bool(images))
                        if min(inline_left, body_left) <= len("data:image/jpeg;base64,"):
                            raise ValueError
                        image = current.to_image()
                        if self.rotation:
                            image = image.rotate(self.rotation, expand=True)
                        image = image.crop(box)
                        if image.size != size:
                            image = image.resize(size, Image.Resampling.LANCZOS)
                        encoded = io.BytesIO()
                        image.save(encoded, format="JPEG", quality=80)
                        raw = encoded.getvalue()
                        url_size = len("data:image/jpeg;base64,") + 4 * math.ceil(len(raw) / 3)
                        if url_size > min(50 * MIB, inline_left, body_left):
                            raise ValueError
                        inline_left -= url_size
                        body_left -= url_size
                        frame["image_url"] = "data:image/jpeg;base64," + base64.b64encode(
                            raw
                        ).decode("ascii")
                        images.append(frame)
                        last_stamp = stamp
                        current = next(decoder, None)
                        break
                    current = next(decoder, None)
        return images

    def _audio(self, start: float, end: float) -> tuple[str, float] | None:
        samples = round((end - start) * VIDEO_AUDIO_RATE)
        if samples < 300 or samples * 2 > 64 * MIB:
            raise ValueError
        # Extend only the contiguous range of decoded samples. A zero sample is valid audio.
        pcm = bytearray()
        first_sample = round(start * VIDEO_AUDIO_RATE)
        with self._open() as container:
            stream = container.streams[self.audio_index]
            resampler = av.AudioResampler(format="s16", layout="mono", rate=VIDEO_AUDIO_RATE)

            def copy_frames(frames):
                for frame in frames:
                    offset = (
                        round((self._stamp(frame) - self.origin) * VIDEO_AUDIO_RATE) - first_sample
                    )
                    covered = len(pcm) // 2
                    if covered >= samples or offset + frame.samples <= covered:
                        continue
                    # Conversion between stream ticks and output samples may round by one.
                    if offset > covered + 1:
                        raise ValueError
                    begin = max(0, covered - offset)
                    finish = min(frame.samples, begin + samples - covered)
                    pcm.extend(memoryview(frame.planes[0])[2 * begin : 2 * finish])

            for frame in container.decode(stream):
                if float(self._stamp(frame) - self.origin) >= end + 0.1:
                    break
                copy_frames(resampler.resample(frame))
            copy_frames(resampler.resample(None))
        decoded = len(pcm) // 2
        if decoded < max(300, samples - 1):
            return None
        buffer = io.BytesIO()
        with wave.open(buffer, "wb") as wav:
            wav.setparams((1, 2, VIDEO_AUDIO_RATE, decoded, "NONE", ""))
            wav.writeframes(pcm)
        raw = buffer.getvalue()
        url = "data:audio/wav;base64," + base64.b64encode(raw).decode("ascii")
        if len(url) >= MAX_AUDIO_URL:
            raise ValueError
        return url, decoded / VIDEO_AUDIO_RATE


def _video_inputs(paths: list[Path], question: str, max_requests: int):
    if (
        not isinstance(paths, list)
        or not 1 <= len(paths) <= 2
        or type(max_requests) is not int
        or not 1 <= max_requests <= 20
        or not isinstance(question, str)
        or not question.strip()
        or len(question) > 32_000
    ):
        raise ValueError(
            "Choose one or two local MP4 clips, a question, and 2–20 maximum requests."
        )
    try:
        clips = [_Video(Path(path)) for path in paths]
    except (TypeError, ValueError, OSError):
        raise ValueError("Provide one or two decodable local MP4 clips.") from None
    return clips


def _call_summary(call: dict) -> dict:
    return {
        key: call[key]
        for key in ("type", "call_id", "video_id", "start_seconds", "end_seconds", "modalities")
        if key in call
    }


def _inline_size(value) -> int:
    if isinstance(value, str):
        if value.startswith(("data:image/", "data:audio/")):
            return len(value)
        return 0
    if isinstance(value, dict):
        return sum(_inline_size(item) for item in value.values())
    if isinstance(value, list):
        return sum(_inline_size(item) for item in value)
    return 0


def _json_size(value) -> int:
    # The wire encoding in _post uses compact, ASCII-only JSON.
    return len(json.dumps(value, separators=(",", ":"), allow_nan=False))


def analyze_video(
    paths: list[Path], question: str, *, client: httpx.Client, max_requests: int = 4
) -> dict:
    """Fulfill Astra client-side video reads for one or two caller-selected MP4 clips.

    Returns ``answer``, sanitized ``calls`` evidence, actual ``coverage``, summed
    token ``usage``, and ``request_count``. All timestamps are clip-relative.
    """
    clips = _video_inputs(paths, question, max_requests)
    labels = {label: clip for label, clip in zip(VIDEO_ID_PREFIXES, clips)}
    initial = [
        {"type": "input_video_reference", "execution": "client", "video_id": label}
        for label in labels
    ]
    history = [{"role": "user", "content": [*initial, {"type": "input_text", "text": question}]}]
    usage: dict = {}
    calls: list[dict] = []
    coverage: list[dict] = []
    seen_call_ids = set()
    response_count = 0
    # The 64 MiB request ceiling also bounds decoded mono WAV bytes, including replay.
    inline_left = MAX_VIDEO_INLINE_BYTES - 1
    body_left = MAX_REQUEST_BYTES - _json_size(_video_request(history))

    while response_count < max_requests:
        response_count += 1
        output = _post(client, _video_request(history), usage)
        service_calls = [
            item
            for item in output
            if item.get("type") in ("video_metadata_call", "video_read_call")
        ]
        if not service_calls:
            return {
                "answer": _answer(output),
                "request_count": response_count,
                "calls": calls,
                "coverage": coverage,
                "usage": usage,
            }
        if response_count == max_requests:
            raise RuntimeError("Astra requested more reads than the request limit allows.")
        for call in service_calls:
            call_id = _safe_call_id(call)
            video_id = call.get("video_id")
            if not isinstance(video_id, str) or video_id not in labels or call_id in seen_call_ids:
                raise RuntimeError("Astra returned an unexpected or repeated video call.")
            seen_call_ids.add(call_id)
            if call.get("type") == "video_metadata_call":
                if call.get("execution") != "client" or "file_id" in call:
                    raise RuntimeError("Astra returned an unsupported video metadata call.")
            else:
                if (
                    call.get("execution") not in (None, "client")
                    or "file_id" in call
                    or call.get("status") != "completed"
                ):
                    raise RuntimeError("Astra returned an unsupported video read call.")
                compression = call.get("compression")
                if compression is not None and (
                    type(compression) not in (int, float)
                    or not math.isfinite(compression)
                    or not 0 <= compression <= 1
                ):
                    raise RuntimeError("Astra returned invalid video compression options.")
        replay_output = [
            (
                {**item, "execution": "client"}
                if item.get("type") == "video_read_call" and item.get("execution") is None
                else item
            )
            for item in output
        ]
        history.extend(replay_output)
        inline_left -= _inline_size(replay_output)
        # Each additional input item requires one comma in the existing JSON array.
        body_left -= sum(_json_size(item) + 1 for item in replay_output)
        for call in service_calls:
            call_id, video_id = call["call_id"], call["video_id"]
            if call["type"] == "video_metadata_call":
                result = {
                    "type": "video_metadata_call_output",
                    "execution": "client",
                    "call_id": call_id,
                    "output": labels[video_id].metadata,
                }
                calls.append(
                    {"type": "video_metadata_call", "call_id": call_id, "video_id": video_id}
                )
            else:
                requested = _call_summary(call)
                result = {
                    "type": "video_read_call_output",
                    "execution": "client",
                    "status": "completed",
                    "call_id": call_id,
                    "output": None,
                }
                envelope = 1 + _json_size(result) - len("null")
                media, found = labels[video_id].read(call, inline_left, body_left - envelope)
                result["output"] = media
                inline_left -= _inline_size(media)
                calls.append({**requested, "fulfilled": isinstance(media, dict)})
                if found:
                    coverage.append(found)
            body_left -= _json_size(result) + 1
            history.append(result)

    raise RuntimeError("Astra did not finish within the request limit.")
