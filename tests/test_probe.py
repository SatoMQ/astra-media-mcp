import base64
import io
import json
import sys
import wave

import httpx
import pytest
from PIL import Image


def mock_client(handler):
    return httpx.Client(
        base_url="https://example.invalid/v1/", transport=httpx.MockTransport(handler)
    )


def message(answer):
    return {
        "type": "message",
        "role": "assistant",
        "status": "completed",
        "content": [{"type": "output_text", "text": answer}],
    }


def response(*items):
    return httpx.Response(
        200, json={"status": "completed", "output": items, "usage": {"total_tokens": 100}}
    )


def image_url():
    image = Image.new("RGB", (2, 2), "blue")
    buffer = io.BytesIO()
    image.save(buffer, format="JPEG")
    return "data:image/jpeg;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")


AUDIO_URL = "data:audio/pcm;base64," + base64.b64encode(bytes(600)).decode("ascii")


def read_call(index):
    return {
        "type": "video_read_call",
        "call_id": f"c{index}",
        "file_id": f"file-{index}",
        "execution": "server",
        "status": "completed",
        "modalities": ["audio", "frames"],
        "start_seconds": 0,
        "end_seconds": 4,
    }


def read_output(index, output):
    return {
        "type": "video_read_call_output",
        "execution": "server",
        "status": "completed",
        "call_id": f"c{index}",
        "output": output,
    }


@pytest.fixture
def clips(tmp_path):
    paths = [tmp_path / f"private-{i}.mp4" for i in (1, 2)]
    for path in paths:
        path.write_bytes(b"synthetic fixture")
    return paths


def test_hosted_measures_only_matching_returned_media(clips):
    import hosted

    uploaded, deleted = [], []

    def handle(request):
        if request.url.path == "/v1/files":
            assert request.method == "POST"
            assert b"user_data" in request.content and b"synthetic fixture" in request.content
            assert b"private" not in request.content
            uploaded.append(f"file-{len(uploaded) + 1}")
            return httpx.Response(200, json={"id": uploaded[-1]})
        if request.method == "DELETE":
            deleted.append(request.url.path)
            return httpx.Response(200, json={"deleted": True})
        assert request.url.path == "/v1/responses"
        body = json.loads(request.content)
        assert body["model"] == "gpt-6.3-astra" and body["store"] is False
        assert body["tools"] == [{"type": "video_read", "execution": "server"}]
        content = body["input"][0]["content"]
        assert content == [
            {"type": "input_video_reference", "execution": "server", "file_id": i} for i in uploaded
        ] + [{"type": "input_text", "text": "Compare"}]
        return response(
            read_call(1),
            read_call(2),
            read_output(2, {"audio": {"start_seconds": 0.2, "audio_url": AUDIO_URL}}),
            read_output(1, {"frames": [{"timestamp_seconds": 1.25, "image_url": image_url()}]}),
            message("Check this manually"),
        )

    with mock_client(handle) as client:
        result = hosted.analyze_video(clips, "Compare", client=client)
    assert sorted(deleted) == ["/v1/files/file-1", "/v1/files/file-2"]
    assert result["answer"] == "Check this manually" and result["request_count"] == 1
    assert result["usage"]["total_tokens"] == 100
    assert result["coverage"] == [
        {"video_id": "clip1", "call_id": "c1", "frame_timestamps_seconds": [1.25]},
        {
            "video_id": "clip2",
            "call_id": "c2",
            "audio_start_seconds": 0.2,
            "audio_end_seconds": 0.2125,
            "audio_bytes": 600,
        },
    ]
    assert "base64" not in json.dumps(result)


@pytest.mark.parametrize(
    "extra",
    [
        [],
        [read_output(1, "cannot decode")],
        [read_output(2, {"audio": {"start_seconds": 0}})],
        [read_output(1, {"frames": [{"timestamp_seconds": True}]})],
    ],
)
def test_hosted_does_not_infer_coverage_from_answer_or_request(clips, extra):
    import hosted

    def handle(request):
        if request.url.path == "/v1/responses":
            return response(read_call(1), *extra, message("I listened to the whole clip"))
        return httpx.Response(200, json={"id": "file-1", "deleted": True})

    with mock_client(handle) as client:
        result = hosted.analyze_video(clips[:1], "Describe", client=client)
    assert result["coverage"] == [] and result["calls"]


def test_duplicate_call_id_cannot_credit_either_clip():
    import hosted

    media = {"frames": [{"timestamp_seconds": 1, "image_url": image_url()}]}
    items = [
        read_call(1),
        {**read_call(2), "call_id": "c1"},
        read_output(1, media),
        {**read_call(2), "call_id": "c3"},
        read_output(3, media),
    ]
    _, coverage = hosted.read_evidence(items, {"file-1": "clip1", "file-2": "clip2"})
    assert coverage == [{"video_id": "clip2", "call_id": "c3", "frame_timestamps_seconds": [1]}]


@pytest.mark.parametrize("truncate", [False, True])
def test_wav_coverage_requires_every_declared_sample(truncate):
    import hosted

    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as stream:
        stream.setparams((1, 2, 24000, 0, "NONE", ""))
        stream.writeframes(bytes(48000))
    payload = buffer.getvalue()
    if truncate:
        payload = payload[:-2]
    url = "data:audio/wav;base64," + base64.b64encode(payload).decode()
    media = {
        "audio": {"start_seconds": 1.5, "audio_url": url},
        "frames": [{"timestamp_seconds": 2, "image_url": image_url()}],
    }
    _, coverage = hosted.read_evidence([read_call(1), read_output(1, media)], {"file-1": "clip1"})
    assert coverage[0]["frame_timestamps_seconds"] == [2]
    if truncate:
        assert "audio_start_seconds" not in coverage[0] and "audio_end_seconds" not in coverage[0]
    else:
        assert coverage[0]["audio_end_seconds"] == 2.5


@pytest.mark.parametrize("failure", ["upload2", "model", "delete", "invalid_json"])
def test_hosted_cleans_up_every_upload_no_retries_or_private_errors(clips, failure):
    import hosted

    uploads, models, deletes = [], [], []

    def handle(request):
        if request.method == "DELETE":
            deletes.append(request.url.path)
            if failure == "delete" and len(deletes) == 1:
                return httpx.Response(500, text="private detail")
            return httpx.Response(204)
        if request.url.path == "/v1/files":
            uploads.append(request.url.path)
            if failure == "upload2" and len(uploads) == 2:
                raise httpx.ReadTimeout("private detail")
            return httpx.Response(200, json={"id": f"file-{len(uploads)}"})
        models.append(request.url.path)
        if failure == "model":
            return httpx.Response(429, text="private detail")
        if failure == "invalid_json":
            return httpx.Response(200, text="private detail")
        return response(message("ok"))

    with mock_client(handle) as client, pytest.raises(RuntimeError) as error:
        hosted.analyze_video(clips, "Compare", client=client)
    assert "private" not in str(error.value)
    assert len(uploads) == 2
    assert models == ([] if failure == "upload2" else ["/v1/responses"])
    expected = ["/v1/files/file-1"]
    if failure != "upload2":
        expected.append("/v1/files/file-2")
    assert sorted(deletes) == expected


def test_invalid_clip_counts_do_not_upload(clips):
    import hosted

    with mock_client(lambda _: pytest.fail("unexpected upload")) as client:
        for paths in ([], clips * 2):
            with pytest.raises(ValueError):
                hosted.analyze_video(paths, "Describe", client=client)


def test_default_cli_decodes_fixture_offline(monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "provider", None)
    monkeypatch.setitem(sys.modules, "native_api", None)
    import probe

    assert probe.main([]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["mode"] == "offline" and report["model_requests"] == 0
    assert (
        report["expected"]
        == report["measured"]
        == {
            "duration_seconds": 4,
            "colors": ["blue", "yellow"],
            "tones_hz": [330, 990],
            "change_seconds": 2,
        }
    )
    with pytest.raises(SystemExit):
        probe.main(["--li"])


def test_fixture_verification_catches_muted_audio(tmp_path):
    import probe

    video, audio = probe.make_fixture(tmp_path)
    with wave.open(str(audio), "rb") as stream:
        assert stream.getnchannels() == 1 and stream.getnframes() == 4 * stream.getframerate()
        params = stream.getparams()
    with wave.open(str(audio), "wb") as stream:
        stream.setparams(params)
        stream.writeframes(bytes(params.nframes * 2))
    with pytest.raises(ValueError):
        probe.verify_fixture(video, audio)


def test_request_budget_allows_exactly_eight_model_posts():
    import probe

    with mock_client(lambda _: httpx.Response(200)) as client:
        budget = probe.RequestBudget(8)
        budget.attach(client)
        for _ in range(8):
            client.post("responses")
        with pytest.raises(RuntimeError, match="request budget"):
            client.post("responses")
        client.post("files")
    assert budget.used == 8


def test_function_call_is_validated_and_replayed_without_media_names():
    import probe

    requests = []
    called = {
        "type": "function_call",
        "call_id": "fc_1",
        "name": "record_observation",
        "arguments": '{"change":"blue_to_yellow","timestamp_seconds":2}',
    }

    def handle(request):
        body = json.loads(request.content)
        requests.append(body)
        assert body["model"] == "gpt-6.3-astra" and body["store"] is False
        if len(requests) == 1:
            assert body["tools"][0]["name"] == "record_observation"
            assert {"type": "video_read", "execution": "client"} in body["tools"]
            assert body["input"][0]["content"][0]["type"] == "input_video_reference"
            return response(called)
        assert body["input"][-1] == {
            "type": "function_call_output",
            "call_id": "fc_1",
            "output": '{"accepted":true}',
        }
        return response(message("Observation recorded."))

    with mock_client(handle) as client:
        result = probe.probe_function_calling(client, probe.EXPECTED)
    assert len(requests) == 2 and result["called"] is True
    assert result["answer"] == "Observation recorded."
    assert requests[1]["tools"] == requests[0]["tools"]
    assert "private-" not in json.dumps(requests)
    assert result["followup_status"] == "completed" and "error" not in result


def test_function_calling_refuses_unexpected_tool_arguments():
    import probe

    def handle(_):
        return response(
            {"type": "function_call", "call_id": "fc_1", "name": "other", "arguments": "{}"}
        )

    with mock_client(handle) as client:
        result = probe.probe_function_calling(client, probe.EXPECTED)
    assert result["called"] is False and result["answer"] is None
    assert result["followup_status"] == "untested" and result["error"]


def test_live_report_explains_rejections_without_raw_data(monkeypatch, tmp_path):
    import probe
    import provider

    video, audio = probe.make_fixture(tmp_path)

    def handle(request):
        return httpx.Response(
            400, json={"error": {"message": "private payload", "code": "unsupported_value"}}
        )

    monkeypatch.setattr(provider, "get_client", lambda: mock_client(handle))
    report = probe.run_live(video, audio, probe.EXPECTED)
    assert report["model_requests"] == 3
    assert [item["http"] for item in report["transactions"]] == [400] * 4
    assert report["transactions"][1]["endpoint"] == "files"
    assert "private" not in json.dumps(report)
    assert set(report["failures"]) == {
        "input_audio",
        "client_video",
        "hosted_video",
        "function_calling",
    }
    assert report["acceptance"]["hosted_video"]["status"] == "untested"
    assert report["acceptance"]["function_calling"]["status"] == "rejected"
    assert report["acceptance"]["function_calling"]["followup_status"] == "untested"


@pytest.mark.parametrize("failure", ["http", "timeout", "incomplete", "empty"])
def test_followup_failure_keeps_first_call_in_report(monkeypatch, tmp_path, failure):
    import probe
    import provider

    video, audio = probe.make_fixture(tmp_path)

    def handle(request):
        if request.url.path == "/v1/files":
            return httpx.Response(404)
        body = json.loads(request.content)
        if not body.get("tool_choice"):
            return response(message("No read"))
        if body["tool_choice"] != "none":
            return response(
                {
                    "type": "function_call",
                    "call_id": "fc_1",
                    "name": "record_observation",
                    "arguments": '{"change":"blue_to_yellow","timestamp_seconds":2}',
                }
            )
        if failure == "http":
            return httpx.Response(403, text="private detail")
        if failure == "timeout":
            raise httpx.ReadTimeout("private detail")
        if failure == "empty":
            return response()
        return httpx.Response(200, json={"status": "incomplete", "output": []})

    monkeypatch.setattr(provider, "get_client", lambda: mock_client(handle))
    report = probe.run_live(video, audio, probe.EXPECTED)
    result = report["acceptance"]["function_calling"]
    assert result["function_called"] and result["arguments_valid"] and not result["answer_present"]
    assert result["followup_status"] == ("rejected" if failure == "http" else "failed")
    assert "function_calling" in report["failures"] and "private" not in json.dumps(report)
    assert report["acceptance"]["client_video"]["status"] == "completed"
    assert not report["acceptance"]["client_video"]["read_output_verified"]


def test_report_distinguishes_hosted_frames_from_client_audio(monkeypatch, tmp_path):
    import probe
    import provider

    video, audio = probe.make_fixture(tmp_path)

    def handle(request):
        if request.method == "DELETE":
            return httpx.Response(200, json={"deleted": True})
        if request.url.path == "/v1/files":
            return httpx.Response(200, json={"id": "file-1"})
        body = json.loads(request.content)
        if body.get("tool_choice"):
            return httpx.Response(403)
        if not body.get("tools"):
            return response(message("Listen"))
        if body["tools"][0]["execution"] == "server":
            frames = [{"timestamp_seconds": t, "image_url": image_url()} for t in (1.5, 2)]
            return response(read_call(1), read_output(1, {"frames": frames}), message("Both"))
        if len(body["input"]) == 1:
            return response(
                {
                    "id": "vrc_1",
                    "type": "video_read_call",
                    "call_id": "r1",
                    "execution": "client",
                    "status": "completed",
                    "video_id": "A",
                    "modalities": ["audio"],
                    "start_seconds": 1,
                    "end_seconds": 2,
                }
            )
        return response(message("Both"))

    monkeypatch.setattr(provider, "get_client", lambda: mock_client(handle))
    report = probe.run_live(video, audio, probe.EXPECTED)
    hosted = report["acceptance"]["hosted_video"]
    client = report["acceptance"]["client_video"]
    assert hosted["frames_verified"] and not hosted["audio_verified"]
    assert client["audio_verified"] and not client["frames_verified"]
    assert hosted["frames_span_change"] and not client["audio_spans_change"]
    for result in (hosted, client):
        assert result["change_seconds"] == 2 and result["answer_present"]
        assert not result["read_output_verified"] and not result["change_covered"]


@pytest.mark.parametrize("second_start, spans", [(2, True), (2.1, False)])
def test_video_change_coverage_requires_audio_without_a_gap(second_start, spans):
    import probe

    result = probe.video_acceptance(
        {
            "coverage": [
                {
                    "frame_timestamps_seconds": [1.5],
                    "audio_start_seconds": 1,
                    "audio_end_seconds": 2,
                },
                {
                    "frame_timestamps_seconds": [2],
                    "audio_start_seconds": second_start,
                    "audio_end_seconds": 3,
                },
            ]
        },
        2,
    )
    assert result["read_output_verified"] and result["frames_span_change"]
    assert result["audio_spans_change"] is spans and result["change_covered"] is spans
