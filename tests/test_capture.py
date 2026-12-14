import io
from pathlib import Path
from types import SimpleNamespace

import pytest

import capture


@pytest.fixture
def windows(monkeypatch):
    titles = {16: "Game [beta]", 32: "Game", 48: "Game", 64: "16"}
    monkeypatch.setattr(capture, "_visible_windows", lambda: list(titles))
    monkeypatch.setattr(capture, "_title", titles.__getitem__)

    def pid(hwnd):
        if hwnd not in titles:
            raise ValueError("not a live window")
        return hwnd + 1

    monkeypatch.setattr(capture, "_window_pid", pid)
    return titles


def test_literal_title_only_and_ambiguous_rejected(windows):
    assert capture._resolve_window("Game [beta]") == (16, 17)
    assert capture._resolve_window("title:16") == (64, 65)
    with pytest.raises(ValueError, match="ambiguous"):
        capture._resolve_window("Game")
    for selector in ("game", "Game.*", "Game b", "Gam"):
        with pytest.raises(ValueError, match="not found"):
            capture._resolve_window(selector)


@pytest.mark.parametrize("selector", ["32", "0x20", "hwnd:32", "hwnd:0x20"])
def test_hwnd_does_not_require_title_match(windows, selector):
    assert capture._resolve_window(selector) == (32, 33)


@pytest.mark.parametrize("selector", ["", " ", "0", "hwnd:999", "hwnd:no", "title:", "a\x00b"])
def test_invalid_or_missing_target(windows, selector):
    with pytest.raises(ValueError):
        capture._resolve_window(selector)


@pytest.mark.parametrize(
    "seconds,fps",
    [
        (float("nan"), 60),
        (float("inf"), 60),
        (0, 60),
        (-1, 60),
        (99999, 60),
        (1, 0),
        (1, 999),
    ],
)
def test_bad_limits_fail_before_window_lookup(seconds, fps, tmp_path, monkeypatch):
    monkeypatch.setattr(capture, "_resolve_window", lambda _: pytest.fail("window lookup"))
    with pytest.raises(ValueError):
        capture.record_window("fixture", seconds, tmp_path / "out.mp4", fps)
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("seconds,fps", [(True, 60), (1, True), (1, 30.5)])
def test_wrong_limit_types_are_rejected(seconds, fps, tmp_path, monkeypatch):
    monkeypatch.setattr(capture, "_resolve_window", lambda _: pytest.fail("window lookup"))
    with pytest.raises(TypeError):
        capture.record_window("fixture", seconds, tmp_path / "out.mp4", fps)


def test_existing_output_is_never_overwritten(tmp_path: Path):
    dest = tmp_path / "out.mp4"
    dest.write_bytes(b"original")
    with pytest.raises(FileExistsError):
        capture.record_window("fixture", 1, dest)
    assert dest.read_bytes() == b"original"


def test_audio_source_is_wasapi_process_tree_without_rerouting():
    calls = {}

    class AudioApi:
        @staticmethod
        def process(pid, **options):
            calls["process"] = (pid, options)
            return "process target"

        @staticmethod
        def OutputConverter(**options):
            calls["converter"] = options
            return "converter"

        @staticmethod
        def capture(target, **options):
            calls["capture"] = (target, options)
            return "stream"

    assert capture._audio_stream(AudioApi, 4812) == "stream"
    assert calls["process"] == (
        4812,
        {"scope": "tree", "on_root_exit": "stop", "backend": "wasapi"},
    )
    assert calls["converter"] == {
        "rate": 48000,
        "channels": 2,
        "sample_format": "f32",
        "byte_order": "little",
    }
    assert calls["capture"] == (
        "process target",
        {
            "tree_strategy": "native_kernel_capture",
            "output_converter": "converter",
            "overflow": "fail",
            "on_input_failure": "fail",
            "silence_on_idle": True,
            "allow_reroute": False,
            "request_permissions": False,
        },
    )


def test_audio_pre_roll_is_discarded_and_final_block_is_trimmed(tmp_path, monkeypatch, windows):
    output = io.BytesIO()
    ready = tmp_path / "marker"
    ready.write_bytes(b"frame:0")
    clock = iter([0, 0, 0.3, 0.31, 0.32])
    blocks = iter([b"x" * 3840, b"a" * 3840, b"b" * 3840])
    monkeypatch.setattr(capture.time, "perf_counter", lambda: next(clock))
    monkeypatch.setattr(capture, "_read_audio", lambda _: next(blocks))
    with ready.open("rb") as marker:
        capture._collect_audio(
            None, SimpleNamespace(poll=lambda: None), marker, io.BytesIO(), output, 32, 33, 0.015
        )
    assert output.getvalue() == b"a" * 3840 + b"b" * 1920


def test_audio_failure_aborts_without_publishing_video(tmp_path, monkeypatch, windows):
    launched = []
    stopped = []

    class FakeEncoder:
        def __init__(self, *args, **kwargs):
            launched.append(True)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def poll(self):
            return None

        def kill(self):
            stopped.append(True)

        def wait(self, timeout):
            pass

    def fail_open(*args):
        assert launched, 'WASAPI would queue data while waiting for FFmpeg startup'
        raise OSError("WASAPI unavailable")

    monkeypatch.setattr(capture.subprocess, 'Popen', FakeEncoder)
    monkeypatch.setattr(capture, "_audio_stream", fail_open)
    monkeypatch.setattr(capture.shutil, "which", lambda _: "ffmpeg")
    with pytest.raises(RuntimeError, match="WASAPI"):
        capture.record_window("32", 1, tmp_path / "out.mp4")
    assert stopped
    assert not list(tmp_path.iterdir())


def test_reject_explicit_malformed_handle_even_if_title_matches(windows):
    windows[32] = "hwnd:no"
    with pytest.raises(ValueError):
        capture._resolve_window("hwnd:no")
    assert capture._resolve_window("title:hwnd:no") == (32, 33)
