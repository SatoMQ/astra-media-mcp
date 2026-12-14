import base64
import io
import json
import math
import struct
import wave
from fractions import Fraction

import av
import httpx
import pytest
from PIL import Image

import native_api


def client_for(requests, *outputs):
    def respond(request):
        assert request.method == "POST"
        assert str(request.url) == "https://example.invalid/v1/responses"
        body = json.loads(request.content)
        assert body["model"] == "gpt-6.3-astra"
        assert body["reasoning"]["effort"] == "high"
        assert body["store"] is False
        assert "previous_response_id" not in body
        requests.append(body)
        output = outputs[len(requests) - 1]
        if isinstance(output, httpx.Response):
            return output
        if isinstance(output, Exception):
            raise output
        return httpx.Response(
            200,
            json={
                "id": f"resp_{len(requests)}",
                "status": "completed",
                "output": output,
                "usage": {
                    "input_tokens": 10,
                    "output_tokens": 3,
                    "total_tokens": 13,
                    "input_tokens_details": {"cached_tokens": 2},
                },
            },
        )

    return httpx.Client(
        base_url="https://example.invalid/v1/", transport=httpx.MockTransport(respond)
    )


ANSWER = [
    {
        "type": "message",
        "role": "assistant",
        "status": "completed",
        "content": [{"type": "output_text", "text": "The right side is blue."}],
    }
]


def wav(tmp_path, samples=16000, channels=1):
    path = tmp_path / "private-recording.wav"
    with wave.open(str(path), "wb") as audio:
        audio.setparams((channels, 2, 16000, 0, "NONE", ""))
        audio.writeframes(b"\x01\x02" * samples * channels)
    return path


def decode(url, mime):
    prefix, data = url.split(",", 1)
    assert prefix == f"data:{mime};base64"
    return base64.b64decode(data, validate=True)


def test_audio_sends_inline_wav_and_reports_duration(tmp_path):
    path = wav(tmp_path)
    requests = []
    with client_for(requests, ANSWER) as client:
        result = native_api.analyze_audio(path, "What happens?", client=client)
    [request] = requests
    assert not request.get("tools")
    audio, text = request["input"][0]["content"]
    assert text == {"type": "input_text", "text": "What happens?"}
    assert audio["type"] == "input_audio"
    assert decode(audio["audio_url"], "audio/wav") == path.read_bytes()
    assert result["answer"] == "The right side is blue."
    assert result["request_count"] == 1
    assert result["calls"] == []
    assert result["coverage"] == [{"audio_start_seconds": 0, "audio_end_seconds": 1}]
    assert result["usage"]["total_tokens"] == 13
    assert "private-recording" not in json.dumps([requests, result])
    assert "base64" not in json.dumps(result)


@pytest.mark.parametrize("samples,channels", [(199, 1), (16000, 2), (16000 * 1201, 1)])
def test_rejects_invalid_wav_before_post(tmp_path, samples, channels):
    with client_for([]) as client, pytest.raises(ValueError):
        native_api.analyze_audio(wav(tmp_path, samples, channels), "listen", client=client)


@pytest.mark.parametrize(
    "failure",
    [
        httpx.Response(403, text="private detail"),
        httpx.Response(200, text="private detail"),
        httpx.Response(200, json={"status": "incomplete", "output": ANSWER}),
        httpx.ConnectError("private detail"),
        [],
    ],
)
def test_audio_sanitizes_failures(tmp_path, failure):
    with client_for([], failure) as client, pytest.raises(RuntimeError) as error:
        native_api.analyze_audio(wav(tmp_path), "listen", client=client)
    assert "private" not in str(error.value)


def video(path, sound=False, *, samples=32000, delay=0, gap=0):
    with av.open(str(path), "w") as container:
        stream = container.add_stream("mpeg4", rate=4)
        stream.codec_context.width, stream.codec_context.height = 96, 64
        if sound:
            audio = container.add_stream("aac", rate=16000)
            audio.codec_context.layout = "mono"
        for i in range(8):
            image = Image.new("RGB", (96, 64), "red")
            image.paste("blue" if i < 4 else "green", (48, 0, 96, 64))
            frame = av.VideoFrame.from_image(image)
            frame.pts = i
            container.mux(stream.encode(frame))
        container.mux(stream.encode())
        if sound:
            tone = av.AudioFrame(format="s16", layout="mono", samples=samples)
            tone.pts, tone.time_base, tone.sample_rate = delay, Fraction(1, 16000), 16000
            tone.planes[0].update(
                b"".join(
                    struct.pack("<h", int(12000 * math.sin(i * math.pi / 8)))
                    if i < 16000
                    else b"\0\0"
                    for i in range(samples)
                )
            )
            for packet in [*audio.encode(tone), *audio.encode()]:
                if packet.pts >= 8192:
                    packet.pts += gap
                    packet.dts += gap
                container.mux(packet)
    return path


@pytest.fixture(scope="module")
def clips(tmp_path_factory):
    directory = tmp_path_factory.mktemp("synthetic")
    return [video(directory / "private-A.mp4", True), video(directory / "private-B.mp4")]


def read(**changes):
    return {
        "id": "vrc_1",
        "type": "video_read_call",
        "call_id": "read1",
        "video_id": "A",
        "execution": "client",
        "status": "completed",
        "start_seconds": 0.5,
        "end_seconds": 1.5,
        "modalities": ["frames", "audio"],
        "frames": {"fps": 2},
        "compression": 0.05,
        **changes,
    }


def test_stateless_replay_and_actual_coverage(clips):
    metadata = [
        {
            "type": "video_metadata_call",
            "execution": "client",
            "id": f"vmc_{v}",
            "video_id": v,
            "call_id": f"meta{v}",
        }
        for v in "AB"
    ]
    reason = {"type": "reasoning", "id": "rs_1", "encrypted_content": "cipher", "summary": []}
    call = read(
        frames={
            "fps": 2,
            "crop": {"x": 48, "y": 0, "width": 48, "height": 64},
            "size": {"width": 24, "height": 32},
        }
    )
    del call["execution"]
    second = read(id="vrc_2", call_id="read2", video_id="B", start_seconds=1.4, end_seconds=3)
    requests = []
    with client_for(requests, [reason, *metadata], [call, second], ANSWER) as client:
        result = native_api.analyze_video(clips, "Compare.", client=client)
    first, middle, last = requests
    for req in requests:
        assert req["include"] == ["reasoning.encrypted_content"]
        assert req["tools"] == [{"type": "video_read", "execution": "client"}]
    assert first["input"] == [
        {
            "role": "user",
            "content": [
                {"type": "input_video_reference", "execution": "client", "video_id": "A"},
                {"type": "input_video_reference", "execution": "client", "video_id": "B"},
                {"type": "input_text", "text": "Compare."},
            ],
        }
    ]
    assert middle["input"][:-2] == [*first["input"], reason, *metadata]
    for item, label in zip(middle["input"][-2:], "AB"):
        assert item == {
            "type": "video_metadata_call_output",
            "execution": "client",
            "call_id": "meta" + label,
            "output": {
                "duration_seconds": 2,
                "width": 96,
                "height": 64,
                "source_fps": 4,
                "has_audio": label == "A",
            },
        }
    assert last["input"][:-2] == [*middle["input"], {**call, "execution": "client"}, second]
    a, b = last["input"][-2:]
    assert a == {
        "type": "video_read_call_output",
        "execution": "client",
        "status": "completed",
        "call_id": "read1",
        "output": a["output"],
    }
    assert [f["timestamp_seconds"] for f in a["output"]["frames"]] == [0.5, 1]
    blue, green = [
        Image.open(io.BytesIO(decode(f["image_url"], "image/jpeg"))) for f in a["output"]["frames"]
    ]
    assert blue.size == green.size == (24, 32)
    assert blue.getpixel((1, 1))[2] > 220
    assert green.getpixel((1, 1))[1] > 100
    assert b["call_id"] == "read2" and "audio" not in b["output"]
    assert [f["timestamp_seconds"] for f in b["output"]["frames"]] == [1.5]
    audio = a["output"]["audio"]
    assert audio["start_seconds"] == 0.5
    with wave.open(io.BytesIO(decode(audio["audio_url"], "audio/wav"))) as wavfile:
        rate = wavfile.getframerate()
        assert wavfile.getnchannels() == 1 and wavfile.getnframes() == rate
        samples = struct.unpack(f"<{rate}h", wavfile.readframes(rate))
        assert max(samples[: rate // 4]) > 8000
        assert max(samples[-rate // 4 :]) < 100
    assert result["answer"] == "The right side is blue."
    assert result["request_count"] == 3
    assert result["usage"]["total_tokens"] == 39
    assert result["usage"]["input_tokens_details"]["cached_tokens"] == 6
    assert [c["call_id"] for c in result["calls"]] == ["metaA", "metaB", "read1", "read2"]
    assert result["coverage"] == [
        {
            "video_id": "A",
            "call_id": "read1",
            "frame_timestamps_seconds": [0.5, 1],
            "audio_start_seconds": 0.5,
            "audio_end_seconds": 1.5,
        },
        {"video_id": "B", "call_id": "read2", "frame_timestamps_seconds": [1.5]},
    ]
    assert "private-" not in json.dumps([requests, result])
    assert "base64" not in json.dumps(result) and "cipher" not in json.dumps(result)


def test_audio_only_and_replayed_media(clips):
    requests = []
    call = read(modalities=["audio"], frames=None)
    with client_for(requests, [call], [read(call_id="read2", id="vrc_2")], ANSWER) as client:
        result = native_api.analyze_video(clips[:1], "listen", client=client)
    assert requests[2]["input"][:-2] == requests[1]["input"]
    assert set(requests[1]["input"][-1]["output"]) == {"audio"}
    assert "frame_timestamps_seconds" not in result["coverage"][0]


def test_audio_track_clips_at_eof(clips):
    requests = []
    call = read(modalities=["audio"], frames=None, start_seconds=0.5, end_seconds=3)
    with client_for(requests, [call], ANSWER) as client:
        result = native_api.analyze_video(clips[:1], "listen", client=client)
    audio = requests[1]["input"][-1]["output"]["audio"]
    with wave.open(io.BytesIO(decode(audio["audio_url"], "audio/wav"))) as wavfile:
        assert wavfile.getnframes() == wavfile.getframerate() * 3 // 2
    assert result["coverage"][0]["audio_end_seconds"] == 2


def test_digital_silence_is_covered_audio(clips):
    requests = []
    call = read(modalities=["audio"], frames=None, start_seconds=1.5, end_seconds=2)
    with client_for(requests, [call], ANSWER) as client:
        result = native_api.analyze_video(clips[:1], "listen", client=client)
    audio = requests[1]["input"][-1]["output"]["audio"]
    with wave.open(io.BytesIO(decode(audio["audio_url"], "audio/wav"))) as wavfile:
        assert wavfile.readframes(12000) == bytes(24000)
    assert result["coverage"][0]["audio_start_seconds"] == 1.5
    assert result["coverage"][0]["audio_end_seconds"] == 2


def test_resampler_rounding_reports_only_decoded_samples(tmp_path):
    path = video(tmp_path / "rounding.mp4", True, samples=31999)
    requests = []
    call = read(modalities=["audio"], frames=None, start_seconds=0, end_seconds=2)
    with client_for(requests, [call], ANSWER) as client:
        result = native_api.analyze_video([path], "listen", client=client)
    audio = requests[1]["input"][-1]["output"]["audio"]
    with wave.open(io.BytesIO(decode(audio["audio_url"], "audio/wav"))) as wavfile:
        assert wavfile.getnframes() == 47999
    assert result["coverage"][0]["audio_end_seconds"] == 47999 / 24000


@pytest.mark.parametrize("options", [{"samples": 12000}, {"delay": 8000}, {"gap": 4000}])
def test_missing_audio_is_unavailable(tmp_path, options):
    path = video(tmp_path / "partial.mp4", True, **options)
    requests = []
    call = read(modalities=["audio"], frames=None, start_seconds=0, end_seconds=1)
    with client_for(requests, [call], ANSWER) as client:
        result = native_api.analyze_video([path], "listen", client=client)
    assert result["coverage"] == []
    assert isinstance(requests[1]["input"][-1]["output"], str)
    assert not result["calls"][0]["fulfilled"]


@pytest.mark.parametrize(
    "change",
    [
        {"frames": {"fps": -1}},
        {"frames": {"fps": 10000}},
        {"frames": {"fps": 1, "size": {"width": 99999, "height": 99999}}},
        {"frames": {"fps": 1, "crop": {"x": 10, "y": 0, "width": 96, "height": 1}}},
        {"start_seconds": True},
        {"start_seconds": -0.01},
        {"start_seconds": 2.1},
        {"modalities": ["invalid"]},
        {"modalities": ["audio"], "frames": None, "video_id": "B"},
        {"modalities": ["audio"], "frames": None, "end_seconds": 0.51},
    ],
)
def test_unavailable_reads_return_diagnostic_without_claiming_coverage(clips, change):
    requests = []
    with client_for(requests, [read(**change)], ANSWER) as client:
        result = native_api.analyze_video(clips, "compare", client=client)
    output = requests[-1]["input"][-1]
    assert output["status"] == "completed" and output["call_id"] == "read1"
    assert isinstance(output["output"], str) and "private" not in output["output"]
    assert not result["coverage"] and len(result["calls"]) == 1


@pytest.mark.parametrize(
    "calls",
    [
        [read(video_id="../private.mp4")],
        [read(file_id="private")],
        [read(execution="server")],
        [read(call_id="")],
        [read(status="incomplete")],
        [read(), read()],
        [read(type="function_call")],
        [read(compression=3)],
    ],
)
def test_rejects_ambiguous_or_unsupported_calls(clips, calls):
    with client_for([], calls) as client, pytest.raises(RuntimeError) as error:
        native_api.analyze_video(clips, "what?", client=client)
    assert "private" not in str(error.value)


def test_request_limit_and_unread_video(clips):
    with client_for([], [read()]) as client, pytest.raises(RuntimeError):
        native_api.analyze_video(clips, "what?", client=client, max_requests=1)
    with client_for([], ANSWER) as client:
        result = native_api.analyze_video(clips, "what?", client=client)
    assert result["calls"] == result["coverage"] == []


def test_validates_inputs_before_request(clips, tmp_path):
    with client_for([]) as client:
        for paths, question, limit in [
            ([], "q", 4),
            (clips * 2, "q", 4),
            (clips, "q", 0),
            (clips, " ", 1),
            ([tmp_path / "private.mp4"], "q", 4),
        ]:
            with pytest.raises(ValueError) as error:
                native_api.analyze_video(paths, question, client=client, max_requests=limit)
            assert "private" not in str(error.value)


def test_inline_budget_counts_replayed_data(clips, monkeypatch):
    # One second of mono 24 kHz PCM fits once, but not twice.
    monkeypatch.setattr(native_api, "MAX_VIDEO_INLINE_BYTES", 90_000)
    requests = []
    with client_for(requests, [read()], [read(id="vrc_2", call_id="read2")], ANSWER) as client:
        result = native_api.analyze_video(clips, "what?", client=client)
    assert isinstance(requests[2]["input"][-1]["output"], str)
    assert [c["call_id"] for c in result["coverage"]] == ["read1"]


@pytest.mark.parametrize(
    "limit,cap", [("MAX_VIDEO_INLINE_BYTES", 1450), ("MAX_REQUEST_BYTES", 3000)]
)
def test_frame_budget_stops_encoding_when_history_fills_request(clips, monkeypatch, limit, cap):
    monkeypatch.setattr(native_api, limit, cap)
    encoded = []
    save = Image.Image.save

    def count_jpegs(image, *args, **kwargs):
        encoded.append(image.size)
        return save(image, *args, **kwargs)

    monkeypatch.setattr(Image.Image, "save", count_jpegs)
    first = read(modalities=["frames"], frames={"fps": 1})
    second = read(
        id="vrc_2",
        call_id="read2",
        modalities=["frames"],
        frames={"fps": 4},
        start_seconds=0,
        end_seconds=2,
    )
    requests = []
    with client_for(requests, [first], [second], ANSWER) as client:
        result = native_api.analyze_video(clips[:1], "inspect", client=client)
    assert [c["call_id"] for c in result["coverage"]] == ["read1"]
    assert isinstance(requests[2]["input"][-1]["output"], str)
    # One frame in history and at most one attempted JPEG before rejecting the new read.
    assert len(encoded) <= 2
