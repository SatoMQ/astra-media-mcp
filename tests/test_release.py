import json

import pytest


def test_terminal_cursor_and_multiple_pages(monkeypatch):
    import desktop_check as check

    pages = iter(
        [
            {"data": [1], "cursor": {"next": "first"}},
            {"data": [2], "cursor": {"next": "last"}},
            {"data": [], "cursor": {}},
        ]
    )
    monkeypatch.setattr(check, "api", lambda path: next(pages))
    assert check.history("ses_test") == [1, 2]


def test_context_counts_concurrent_calls_once_and_hides_content():
    from desktop_check import metrics

    def view(start, end):
        page = {
            "source_ref": "secret",
            "frames": [{"bytes": 123}],
            "audio": {"bytes": 200},
            "page_start": start,
            "page_end": end,
            "fps": 2,
        }
        return {
            "type": "tool",
            "name": "astra-media_video_view",
            "state": {"status": "completed", "content": [{"text": json.dumps(page)}]},
        }

    def turn(*parts):
        return {
            "type": "assistant",
            "content": parts,
            "tokens": {"input": 52, "output": 8, "cache": {"read": 100, "write": 4}},
        }

    result = metrics([turn(view(0, 2), view(1, 3)), turn(view(2, 4), view(4, 5))])
    assert result["peak_input_tokens"] == 156
    assert result["views"] == 4 and result["revisits"] == 1
    assert result["jpeg_bytes"] == 492 and result["wav_bytes"] == 800
    assert "secret" not in json.dumps(result)


def test_upgrade_requires_transport_confirmation():
    from desktop_check import compatibility

    assert compatibility("2.5.1", True, True) == "verified"
    assert compatibility("2.5.2", True, None) == "retest"
    assert compatibility("2.5.2", True, False) == "incompatible"
    assert compatibility("2.5.1", False, True) == "incompatible"


def test_budget_warns_when_parallel_views_exceed_host_capacity():
    from desktop_check import metrics

    page = {
        "source_ref": "R",
        "frames": [{"bytes": 100}] * 24,
        "audio": None,
        "page_start": 0,
        "page_end": 1,
    }
    part = {
        "type": "tool",
        "name": "astra-media_video_view",
        "state": {"status": "completed", "content": [{"text": json.dumps(page)}]},
    }
    report = metrics([{"type": "assistant", "content": [part] * 3}])
    assert report["over_budget_steps"] == 1
    assert report["frames"] == 72


@pytest.mark.parametrize("mode,points", [("frames", 3), ("audio", 2), ("av", 6)])
def test_control_grade_only_uses_allowed_modalities(mode, points):
    from desktop_check import control

    key = {
        "phrase": "private",
        "events": [{"number": 321, "color": "blue", "flash_ms": 500, "beep_ms": 605}],
    }
    result = control(mode, key, key)
    assert result["passed"] and result["points"] == result["total"] == points
    assert "private" not in json.dumps(result)
    assert not control(mode, key, {"events": []})["passed"]


def test_wrong_offset_cannot_pass_sync_control():
    from desktop_check import control

    row = {"number": 321, "color": "blue", "flash_ms": 500, "beep_ms": 605}
    key = {"phrase": "private", "events": [row]}
    assert not control("av", key, dict(key, events=[dict(row, offset_ms=-105)]))["passed"]
