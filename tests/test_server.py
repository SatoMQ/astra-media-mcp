import asyncio
import base64
import hashlib
import io
import json
import math
import subprocess
import sys
import wave
from pathlib import Path

import httpx
import numpy as np
import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


@pytest.fixture(scope="module")
def recording(tmp_path_factory):
    path = tmp_path_factory.mktemp("input") / "цвет и звук.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=red:s=160x90:d=1:r=12[r];color=blue:s=160x90:d=1:r=12[b];[r][b]concat=n=2",
            "-f",
            "lavfi",
            "-i",
            "sine=f=500:d=2",
            "-af",
            "volume=0:enable=lt(t\\,1)",
            "-c:v",
            "libx264",
            "-c:a",
            "aac",
            str(path),
        ],
        check=True,
    )
    return path


def test_tools_over_stdio(recording):
    async def check():
        config = StdioServerParameters(
            command=sys.executable, args=[str(Path(__file__).parents[1] / "server.py")]
        )
        async with (
            stdio_client(config) as (reader, writer),
            ClientSession(reader, writer) as session,
        ):
            await session.initialize()
            assert {t.name for t in (await session.list_tools()).tools} == {
                "record_window",
                "analyze_audio",
                "analyze_video",
                "compare_recordings",
                "get_metadata",
                "video_view",
            }
            result = await session.call_tool(
                "analyze_video", {"path": str(recording), "start": 1.2}
            )
            assert not result.isError, result.content
            data = json.loads(result.content[0].text)
            assert data["start"] == 1.2 and data["end"] == pytest.approx(2, abs=0.03)
            assert data["video"]["samples"][0]["rgb"][2] > 240
            result = await session.call_tool("record_window", {"window": "", "duration": -1})
            assert result.isError

    asyncio.run(check())


def test_timestamped_media_over_stdio(recording):
    from PIL import Image

    async def check():
        config = StdioServerParameters(
            command=sys.executable, args=[str(Path(__file__).parents[1] / "server.py")]
        )
        async with stdio_client(config) as streams, ClientSession(*streams) as session:
            await session.initialize()
            meta = await session.call_tool("get_metadata", {"path": str(recording)})
            ref = json.loads(meta.content[0].text)["source_ref"]
            args = {"source_ref": ref, "start": 0.5, "end": 2, "fps": 4, "max_frames": 2}
            page = await session.call_tool("video_view", args)
            assert not page.isError, page.content[0].text
            assert [p.type for p in page.content] == [
                "text",
                "text",
                "image",
                "text",
                "image",
                "text",
                "audio",
            ]
            data = json.loads(page.content[0].text)
            assert data["source_ref"] == ref
            assert [f["seconds"] for f in data["frames"]] == [0.5, 0.75]
            assert "0.75" in page.content[3].text
            with Image.open(io.BytesIO(base64.b64decode(page.content[2].data))) as frame:
                assert frame.getpixel((40, 40))[0] > 230
            wav = base64.b64decode(page.content[-1].data)
            assert data["audio"]["sha256"] == hashlib.sha256(wav).hexdigest()
            with wave.open(io.BytesIO(wav)) as sound:
                assert sound.getnframes() == sound.getframerate() // 2
            args["cursor"] = data["next_cursor"]
            page = await session.call_tool("video_view", args)
            assert json.loads(page.content[0].text)["page_start"] == 1
            with Image.open(io.BytesIO(base64.b64decode(page.content[2].data))) as frame:
                assert frame.getpixel((40, 40))[2] > 230
            audio = await session.call_tool(
                "video_view", {"source_ref": ref, "modalities": ["audio"]}
            )
            assert [p.type for p in audio.content] == ["text", "text", "audio"]
            invalid = await session.call_tool("video_view", {"source_ref": ref, "fps": 61})
            assert invalid.isError

    asyncio.run(check())


def test_intervals_and_alignment(recording):
    import server

    quiet = server.analyze_audio(str(recording), start=0, end=0.8)
    tone = server.analyze_audio(str(recording), start=1.2, end=1.9)
    assert quiet["audio"]["rms_dbfs"] is None
    assert tone["audio"]["dominant_hz"] == pytest.approx(500, abs=3)
    assert -25 < tone["audio"]["rms_dbfs"] < -15
    same = server.compare_recordings(str(recording), str(recording))
    assert same["visual_difference"] == 0
    diff = server.compare_recordings(str(recording), str(recording), end=0.8, candidate_start=1.1)
    assert diff["visual_difference"] > 0.5
    assert diff["largest_changes"][0]["b_seconds"] >= 1.1
    assert diff["audio_difference"] > 0


def test_bad_intervals_and_missing_stream(recording, tmp_path):
    import server

    for start, end in [(-1, 1), (1, 1), (3, None), (0, 3), (0, float("nan"))]:
        with pytest.raises(ValueError):
            server.analyze_audio(str(recording), start=start, end=end)
    silent = tmp_path / "silent.mp4"
    subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-i", str(recording), "-an", "-c:v", "copy", str(silent)],
        check=True,
    )
    assert server.analyze_video(str(silent))["audio"] is None
    with pytest.raises(ValueError, match="audio"):
        server.analyze_audio(str(silent))


def test_network_requires_opt_in(recording, monkeypatch):
    import server

    monkeypatch.delenv("ASTRA_ENABLE_REMOTE", raising=False)
    with pytest.raises(ValueError, match="ASTRA_ENABLE_REMOTE"):
        server.analyze_video(str(recording), mode="client")


def test_provider_uses_only_matching_credentials(monkeypatch):
    import provider

    monkeypatch.setenv("ASTRA_ENABLE_REMOTE", "1")
    monkeypatch.setenv("ASTRA_PROVIDER", "openai")
    monkeypatch.setenv("XINGCHIAPI_API_KEY", "mock-xingchi")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    with pytest.raises(ValueError, match="OPENAI_API_KEY"):
        provider.get_client()
    monkeypatch.setenv("OPENAI_API_KEY", "mock-openai")
    with provider.get_client() as client:
        assert client.base_url.host == "api.openai.com"
        assert client.headers["authorization"] == "Bearer mock-openai"
    monkeypatch.setenv("ASTRA_PROVIDER", "xingchiapi")
    with provider.get_client() as client:
        assert client.base_url.host == "api.xingchiapi.com"
        assert client.headers["authorization"] == "Bearer mock-xingchi"
    monkeypatch.setenv("ASTRA_PROVIDER", "other")
    with pytest.raises(ValueError):
        provider.get_client()


def test_local_previews_can_be_opened(recording, tmp_path, monkeypatch):
    from PIL import Image

    import server

    monkeypatch.setenv("ASTRA_MEDIA_DIR", str(tmp_path))
    result = server.analyze_video(str(recording), preview=True)
    with Image.open(result["preview_path"]) as sheet:
        assert sheet.width >= 320 and sheet.height >= 180
    sound = server.analyze_audio(str(recording), start=1, end=1.5, preview=True)
    with wave.open(sound["preview_path"], "rb") as audio:
        assert audio.getnframes() == audio.getframerate() // 2


def test_recording_gets_unique_mp4_paths(tmp_path, monkeypatch):
    import capture
    import server

    monkeypatch.setenv("ASTRA_MEDIA_DIR", str(tmp_path))

    def write(window, duration, output, fps):
        assert output.parent == tmp_path and output.suffix == ".mp4"
        output.touch(exist_ok=False)
        return {"path": str(output)}

    monkeypatch.setattr(capture, "record_window", write)
    assert server.record_window("fixture")["path"] != server.record_window("fixture")["path"]


def test_remote_clips_are_trimmed_and_retimed_to_selected_interval(recording, tmp_path):
    import media

    clip = tmp_path / "selected.mp4"
    audio = tmp_path / "selected.wav"
    media.extract_video(recording, 1.2, 1.9, clip)
    media.extract_audio(recording, 1.2, 1.9, audio)
    details = media.analyze_video(str(clip))
    assert details["duration"] == pytest.approx(0.7, abs=0.05)
    assert details["video"]["samples"][0]["rgb"][2] > 240
    with wave.open(str(audio), "rb") as stream:
        assert stream.getnframes() / stream.getframerate() == pytest.approx(0.7, abs=0.005)
        samples = np.frombuffer(stream.readframes(stream.getnframes()), dtype="<i2")
        peak = np.fft.rfftfreq(len(samples), 1 / stream.getframerate())[
            np.abs(np.fft.rfft(samples * np.hanning(len(samples)))).argmax()
        ]
        assert math.isclose(peak, 500, abs_tol=8)


def test_sent_clip_only_and_cleanup(recording, monkeypatch):
    import provider
    import server

    monkeypatch.setenv("ASTRA_ENABLE_REMOTE", "1")

    def receive(request):
        import base64
        import io

        content = json.loads(request.content)["input"]
        item = next(
            c
            for m in content
            if m.get("role") == "user"
            for c in m["content"]
            if c["type"] == "input_audio"
        )
        with wave.open(io.BytesIO(base64.b64decode(item["audio_url"].split(",")[1]))) as f:
            assert f.getnframes() / f.getframerate() == pytest.approx(0.5, abs=0.002)
            assert max(f.readframes(f.getnframes())) == 0
        return httpx.Response(
            200,
            json={
                "status": "completed",
                "output": [
                    {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": "quiet"}],
                    }
                ],
            },
        )

    monkeypatch.setattr(
        provider,
        "get_client",
        lambda: httpx.Client(
            base_url="https://example.invalid/v1/", transport=httpx.MockTransport(receive)
        ),
    )
    result = server.analyze_audio(str(recording), start=0.1, end=0.6, mode="client")
    assert "quiet" in json.dumps(result["native"])
