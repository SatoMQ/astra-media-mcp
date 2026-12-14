import io
import json
import subprocess
import wave
from contextlib import contextmanager

import numpy as np
import pytest
from PIL import Image

import video_view as backend


@pytest.fixture(scope="module")
def clip(tmp_path_factory):
    path = tmp_path_factory.mktemp("view") / "synthetic.mkv"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=red:s=160x80:r=10:d=3,drawbox=x=80:w=80:h=80:c=blue:t=fill",
            "-itsoffset",
            "0.75",
            "-f",
            "lavfi",
            "-i",
            "sine=sample_rate=48000:d=1",
            "-vf",
            r"select=not(eq(n\,4))",
            "-fps_mode",
            "vfr",
            "-c:v",
            "ffv1",
            "-c:a",
            "pcm_s16le",
            str(path),
        ],
        check=True,
    )
    return str(path)


def pcm(data):
    with wave.open(io.BytesIO(data)) as wav:
        assert (wav.getframerate(), wav.getnchannels(), wav.getsampwidth()) == (16000, 1, 2)
        return np.frombuffer(wav.readframes(wav.getnframes()), dtype="<i2")


def test_metadata_and_reference(clip):
    meta = backend.get_metadata(clip)
    assert clip.split("\\")[-1] not in json.dumps(meta)
    assert (meta["width"], meta["height"], meta["duration"], meta["has_audio"]) == (
        160,
        80,
        3,
        True,
    )
    with pytest.raises(ValueError):
        backend.video_view(clip, 0, 1)


def test_vfr_half_open_and_crop(clip):
    ref = backend.get_metadata(clip)["source_ref"]
    page, images, audio = backend.video_view(
        ref, 0.01, 0.9, 2.5, crop=[80, 0, 80, 80], max_width=40, include_audio=False
    )
    assert [row["seconds"] for row in page["frames"]] == [0.1, 0.5]
    assert [row["pts"] for row in page["frames"]] == [100, 500]
    assert page["time_base"] == "1/1000"
    assert len(images) == 2 and audio is None
    with Image.open(io.BytesIO(images[0])) as image:
        assert image.format == "JPEG" and image.size == (40, 40)
        assert image.getpixel((20, 20))[2] > 230


def test_delayed_audio_and_silent_tail(clip):
    ref = backend.get_metadata(clip)["source_ref"]
    _, _, data = backend.video_view(ref, 0.25, 2.25)
    samples = pcm(data)
    assert len(samples) == 32000
    assert not samples[:8000].any() and samples[8000:8020].any()
    assert samples[23500:23900].any() and not samples[24020:].any()
    # Continuous 440 Hz tone. Millisecond packet rounding must not punch holes in PCM.
    assert np.max(np.abs(np.diff(samples[8050:23950]))) < 800


def test_offset_video_and_budget(tmp_path):
    path = tmp_path / "offset.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=s=1280x720:r=60:d=2",
            "-c:v",
            "mpeg4",
            "-bf",
            "2",
            "-output_ts_offset",
            "5",
            str(path),
        ],
        check=True,
    )
    meta = backend.get_metadata(str(path))
    assert meta["origin_seconds"] == 5 and meta["duration"] == 2
    args = (meta["source_ref"], 1.5, 2, 60)
    page, images, audio = backend.video_view(*args, max_width=1280, max_height=720)
    assert audio is None and len(images) == 8
    assert page["frames"][0]["seconds"] == 1.5
    more, _, _ = backend.video_view(
        *args, max_width=1280, max_height=720, cursor=page["next_cursor"]
    )
    assert more["frames"][0]["seconds"] == pytest.approx(1.5 + 8 / 60)
    path.unlink()
    with pytest.raises(ValueError):
        backend.video_view(*args)


def test_page_continuity_and_cursor_binding(clip):
    ref = backend.get_metadata(clip)["source_ref"]
    page, _, a = backend.video_view(ref, 0.03, 1.5, 3, max_frames=2)
    cursor = page["next_cursor"]
    assert cursor
    with pytest.raises(ValueError):
        backend.video_view(ref, 0.03, 1.5, 4, max_frames=2, cursor=cursor)
    second, _, b = backend.video_view(ref, 0.03, 1.5, 3, max_frames=2, cursor=cursor)
    third, _, c = backend.video_view(ref, 0.03, 1.5, 3, max_frames=2, cursor=second["next_cursor"])
    assert third["next_cursor"] is None
    assert page["page_end"] == second["page_start"]
    assert [f["seconds"] for p in (page, second, third) for f in p["frames"]] == [
        0.1,
        0.5,
        0.7,
        1.1,
        1.4,
    ]
    assert sum(len(pcm(x)) for x in (a, b, c)) == 23520
    assert not pcm(a).any() and pcm(b)[1000:].any()


def test_60fps_no_duplicates_or_end_frame(clip):
    ref = backend.get_metadata(clip)["source_ref"]
    page, imgs, _ = backend.video_view(ref, 0.2, 0.6, 60)
    assert [f["seconds"] for f in page["frames"]] == [0.2, 0.3, 0.5]
    assert len(imgs) == 3


def test_invalid_requests(clip):
    ref = backend.get_metadata(clip)["source_ref"]
    for args in (
        {"fps": 61},
        {"fps": float("nan")},
        {"max_frames": 999},
        {"max_width": 0},
        {"crop": [90, 0, 80, 80]},
        {"cursor": "bad"},
        {"include_frames": 1},
        {"include_audio": "false"},
    ):
        with pytest.raises(ValueError):
            backend.video_view(ref, 0, 1, **args)
    for start, end in [(-1, 1), (1, 1), (0, 4), (0, float("inf"))]:
        with pytest.raises(ValueError):
            backend.video_view(ref, start, end)


@pytest.fixture
def decoded(monkeypatch):
    counts = {"video": 0, "audio": 0}
    original = backend._open

    @contextmanager
    def instrument(path):
        with original(path) as source:

            class Counter:
                def __getattr__(self, key):
                    return getattr(source, key)

                def decode(self, **streams):
                    for frame in source.decode(**streams):
                        counts[next(iter(streams))] += 1
                        yield frame

            yield Counter()

    monkeypatch.setattr(backend, "_open", instrument)
    return counts


def test_defaults_and_source_rate(clip):
    meta = backend.get_metadata(clip)
    page, images, _ = backend.video_view(meta["source_ref"])
    assert page["source_fps"] == meta["source_fps"] == meta["fps"]
    assert page["fps"] == 1 and page["has_audio"] is True
    assert [f["seconds"] for f in page["frames"]] == [0, 1, 2]
    assert len(images) == 3


def test_audio_only_and_metadata_only(clip, decoded):
    ref = backend.get_metadata(clip)["source_ref"]
    page, images, wav = backend.video_view(ref, include_frames=False, include_audio=False)
    assert images == page["frames"] == [] and wav is page["audio"] is None
    assert page["has_audio"] and page["page_end"] == 3 and page["next_cursor"] is None
    assert decoded == {"video": 0, "audio": 0}
    page, images, wav = backend.video_view(ref, 0.5, 1, include_frames=False)
    assert not images and not page["frames"] and decoded["video"] == 0
    samples = pcm(wav)
    assert len(samples) == 8000 and not samples[:4000].any() and samples[4000:].any()
    with pytest.raises(ValueError):
        backend.video_view(ref, start="bad")


@pytest.fixture(scope="module")
def long_clip(tmp_path_factory):
    path = tmp_path_factory.mktemp("long") / "silent.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=s=64x48:r=10:d=650",
            "-c:v",
            "mpeg4",
            "-g",
            "20",
            "-bf",
            "2",
            str(path),
        ],
        check=True,
    )
    return str(path)


def test_sparse_bounded_seeks(long_clip, decoded):
    ref = backend.get_metadata(long_clip)["source_ref"]
    page, images, wav = backend.video_view(ref, 0.01, 400.01, 0.025, include_audio=False)
    assert page["page_end"] == 400.01 and page["next_cursor"] is None
    assert [f["seconds"] for f in page["frames"]] == [40 * i + 0.1 for i in range(10)]
    assert len(images) == 10 and wav is None and decoded["video"] < 300


def test_silent_source_and_sparse_cursor(long_clip, decoded):
    ref = backend.get_metadata(long_clip)["source_ref"]
    page, images, wav = backend.video_view(ref, start=5, include_frames=False)
    assert not page["has_audio"] and not images and wav is None
    assert page["end"] == page["page_end"] == 605 and page["next_cursor"] is None
    assert decoded == {"video": 0, "audio": 0}
    args = {"start": 5, "fps": 0.02, "max_frames": 6}
    first, _, _ = backend.video_view(ref, **args)
    cursor = first["next_cursor"]
    with pytest.raises(ValueError):
        backend.video_view(ref, **args, cursor=cursor, include_frames=False)
    second, _, _ = backend.video_view(ref, **args, cursor=cursor)
    assert first["page_end"] == second["page_start"] == 305
    assert second["next_cursor"] is None
    assert [f["seconds"] for p in (first, second) for f in p["frames"]] == list(range(5, 605, 50))


@pytest.fixture(scope="module")
def gop600(tmp_path_factory):
    folder = tmp_path_factory.mktemp("gop600")
    mp4 = folder / "long.mp4"
    mkv = folder / "long.mkv"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=s=64x48:r=60:d=32",
            "-c:v",
            "libx264",
            "-g",
            "600",
            "-sc_threshold",
            "0",
            str(mp4),
        ],
        check=True,
    )
    subprocess.run(["ffmpeg", "-v", "error", "-i", str(mp4), "-c", "copy", str(mkv)], check=True)
    return {"mp4": str(mp4), "mkv": str(mkv)}


@pytest.mark.parametrize("container", ["mp4", "mkv"])
def test_sparse_long_gop(gop600, container):
    ref = backend.get_metadata(gop600[container])["source_ref"]
    page, images, _ = backend.video_view(ref, 0, 31, 0.1)
    assert [row["seconds"] for row in page["frames"]] == [0, 10, 20, 30]
    assert len(images) == 4 and page["next_cursor"] is None


@pytest.mark.parametrize("start,end", [(0, 1), (0.017, 0.983), (0.0331, 0.5)])
def test_millisecond_pts_across_pages(gop600, start, end):
    meta = backend.get_metadata(gop600["mkv"])
    assert meta["time_base"] == "1/1000"
    cursor, boundary, pts = None, start, []
    for _ in range(10):
        page, images, _ = backend.video_view(
            meta["source_ref"], start, end, 60, max_frames=8, cursor=cursor
        )
        assert page["page_start"] == boundary < page["page_end"] <= end
        assert len(images) == len(page["frames"])
        for row in page["frames"]:
            assert boundary <= row["seconds"] < page["page_end"]
            pts.append(row["pts"])
        cursor, boundary = page["next_cursor"], page["page_end"]
        if cursor is None:
            break
    assert cursor is None and boundary == end
    expected = [round(i * 1000 / 60) for i in range(60)]
    assert pts == [p for p in expected if start <= p / 1000 < end]
