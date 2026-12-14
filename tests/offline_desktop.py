"""Local-only Responses double for OpenCode Desktop. Uses no real account or clip."""

import base64
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

TESTS = Path(__file__).resolve().parent
ROOT = TESTS.parent
VERSION = (
    (
        Path(os.environ["LOCALAPPDATA"])
        / "Programs/ai.opencode.desktop/resources/opencode-cli.version"
    )
    .read_text()
    .strip()
)
CLI = Path(os.environ["APPDATA"]) / f"ai.opencode.desktop/cli/{VERSION}-x64/opencode-cli.exe"
MODEL = "gpt-6.3-astra"
VIEW = "astra-media_video_view"
META = "astra-media_get_metadata"


def reply(folder, requests, body):
    assert body["model"] == MODEL and not body["store"] and body["stream"]
    assert {VIEW, META} <= {t.get("name") for t in body["tools"]}
    step = len(requests)
    requests.append(body)
    assert step < 5
    if step == 0:
        name, args = META, {"path": str(folder / "synthetic.mp4")}
    elif step in (1, 2):
        output = next(i["output"] for i in body["input"] if i.get("type") == "function_call_output")
        ref = json.loads(output if isinstance(output, str) else output[0]["text"])["source_ref"]
        name, args = VIEW, {"source_ref": ref, "start": 0, "end": 2, "fps": 2}
        if step == 2:
            args.update(start=0.9, end=1.1, fps=60, crop=[0, 0, 96, 96])
    if step < 3:
        item = {
            "type": "function_call",
            "name": name,
            "id": f"fc_{step}",
            "call_id": f"call_{step}",
            "arguments": json.dumps(args),
            "status": "completed",
        }
    else:
        item = {
            "type": "message",
            "role": "assistant",
            "id": f"msg_done_{step}",
            "status": "completed",
            "content": [{"type": "output_text", "text": "offline-finished", "annotations": []}],
        }
    response = {
        "id": f"resp_{step}",
        "object": "response",
        "model": MODEL,
        "status": "completed",
        "output": [item],
        "usage": {"input_tokens": 100, "output_tokens": 20, "total_tokens": 120},
    }
    return [
        {"type": "response.output_item.done", "output_index": 0, "item": item},
        {"type": "response.completed", "response": response},
    ]


def run(folder, adapter, use_plugin):
    requests, errors = [], []

    class Local(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            try:
                assert self.path == "/v1/responses"
                events = reply(
                    folder,
                    requests,
                    json.loads(self.rfile.read(int(self.headers["Content-Length"]))),
                )
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                for event in events:
                    self.wfile.write(f"data: {json.dumps(event)}\n\n".encode())
            except (ValueError, KeyError, AssertionError, StopIteration, TypeError) as exc:
                errors.append(exc)
                self.send_error(400)

    with HTTPServer(("127.0.0.1", 0), Local) as server:
        url = f"http://127.0.0.1:{server.server_port}/v1"
        env = {
            k: os.environ[k]
            for k in (
                "PATH",
                "SystemRoot",
                "LOCALAPPDATA",
                "APPDATA",
                "TEMP",
                "TMP",
                "USERPROFILE",
                "WINDIR",
                "COMSPEC",
                "PATHEXT",
            )
        }
        for part in ("DATA", "STATE", "CONFIG", "CACHE"):
            env[f"XDG_{part}_HOME"] = str(folder / part)
        env.update(
            ASTRA_BASELINE="0" if use_plugin else "1",
            OPENCODE_DISABLE_MODELS_FETCH="1",
            OPENCODE_DISABLE_AUTOUPDATE="1",
            OPENCODE_DB=str(folder / "state.db"),
            OPENCODE_CONFIG_DIR=str(folder / "config/opencode"),
            OPENCODE_TEST_HOME=str(folder),
            ASTRA_FIXTURE_DIR=str(folder),
            ASTRA_FIXTURE_URL=url,
        )
        config = json.loads((ROOT.parent / "opencode.json").read_bytes())
        mcp = config["mcp"]["servers"]["astra-media"]
        assert mcp["codemode"] is False and mcp["environment"]["ASTRA_ENABLE_REMOTE"] == "0"
        plugins = [str(TESTS / "host-fixture")]
        if use_plugin:
            plugin = (ROOT.parent / config["plugins"][0]).resolve()
            assert plugin == ROOT / "desktop"
            source = (plugin / "index.js").read_text(encoding="utf-8")
            plugin = folder / "transport"
            plugin.mkdir()
            (plugin / "index.js").write_text(
                source.replace("https://api.xingchiapi.com/v1/responses", url + "/responses"),
                encoding="utf-8",
            )
            plugins.append(str(plugin))
        isolated = {
            "plugins": plugins,
            "mcp": {"servers": {"astra-media": mcp}},
            "update": "disable",
            "permissions": [{"action": "astra-media_*", "resource": "*", "effect": "allow"}],
            "providers": {
                "xingchiapi": {
                    "name": "Offline simulation",
                    "package": f"@opencode/ai/providers/{adapter}/responses",
                    "settings": {
                        "baseURL": url,
                        "apiKey": "dummy-offline-only",
                        "transport": "http",
                    },
                    "body": {"store": False},
                    "models": {MODEL: {"name": "Offline synthetic"}},
                }
            },
        }
        (folder / "opencode.json").write_text(json.dumps(isolated), encoding="utf-8")
        subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "testsrc2=s=320x180:r=60:d=2",
                "-f",
                "lavfi",
                "-i",
                "sine=f=500:d=2",
                "-c:v",
                "libx264",
                "-c:a",
                "aac",
                str(folder / "synthetic.mp4"),
            ],
            check=True,
            timeout=30,
        )
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            result = subprocess.run(
                [
                    str(CLI),
                    "run",
                    "--standalone",
                    "--title",
                    "Offline",
                    "-m",
                    "xingchiapi/" + MODEL,
                    f"Проанализируй видео {folder / 'synthetic.mp4'} и сопоставь звук с изображением.",
                ],
                cwd=folder,
                env=env,
                capture_output=True,
                timeout=65,
                check=False,
            )
            if use_plugin and result.returncode == 0 and len(requests) == 4:
                follow = subprocess.run(
                    [
                        str(CLI),
                        "run",
                        "--standalone",
                        "--continue",
                        "-m",
                        "xingchiapi/" + MODEL,
                        "Continue without opening media.",
                    ],
                    cwd=folder,
                    env=env,
                    capture_output=True,
                    timeout=65,
                    check=True,
                )
                assert b"offline-finished" in follow.stdout
                assert len(requests) == 5
                continuation = json.dumps(requests.pop()["input"])
                assert "call_1" in continuation and "call_2" in continuation
                leaked = any(
                    tag in continuation
                    for tag in (
                        "input_audio",
                        "input_image",
                        "input_file",
                        "base64,",
                        "Binary resource content",
                    )
                )
                if leaked and "--contract" in sys.argv:
                    sys.exit(42)
                assert not leaked
                print("reopened dialogue: historical media = 0", flush=True)
        finally:
            server.shutdown()
            thread.join()
    if errors:
        raise errors[0]
    shape = folder / "shape.json"
    if len(requests) != 4 or result.returncode:
        raise RuntimeError(
            (len(requests), (result.stdout + result.stderr).decode(errors="replace")[-700:])
        )
    body = requests[-1]
    pages = [
        i["content"]
        for i in body["input"]
        if i.get("role") == "user"
        and isinstance(i.get("content"), list)
        and any(p["type"] == "input_audio" for p in i["content"])
    ]
    types = [
        p["type"]
        for item in body["input"]
        for field in ("content", "output")
        if isinstance(item.get(field), list)
        for p in item[field]
    ]
    print(
        adapter,
        use_plugin,
        {t: types.count(t) for t in ("input_image", "input_audio", "input_file")},
        flush=True,
    )
    if use_plugin:
        # Distinct exit only on confirmed loss or duplication in a completed exchange.
        if "--contract" in sys.argv and (
            types.count("input_audio") != 1
            or types.count("input_image") != 12
            or "input_file" in types
        ):
            sys.exit(42)
        previous = [
            i["content"]
            for i in requests[2]["input"]
            if i.get("role") == "user"
            and isinstance(i.get("content"), list)
            and any(p["type"] == "input_audio" for p in i["content"])
        ]
        assert [sum(p["type"] == "input_image" for p in page) for page in previous] == [4]
        assert [sum(p["type"] == "input_image" for p in page) for page in pages] == [12]
        assert types.count("input_audio") == 1 and "input_file" not in types
        assert previous[0][-1]["audio_url"] not in json.dumps(body)
        pages = previous + pages
        assert all(page[-1]["audio_url"].startswith("data:audio/wav;base64,UklG") for page in pages)
        manifests = [
            json.loads(i["output"])
            for step in (1, 2)
            for i in requests[step + 1]["input"]
            if i.get("type") == "function_call_output" and i["call_id"] == f"call_{step}"
        ]
        for page, manifest in zip(pages, manifests, strict=True):
            wav = base64.b64decode(page[-1]["audio_url"].split(",", 1)[1])
            assert hashlib.sha256(wav).hexdigest() == manifest["audio"]["sha256"]
        assert "Binary resource content" not in json.dumps(body)
        env["ASTRA_STDIO_PAGE"] = str(folder / "page.json")
        subprocess.run(
            ["node", "--permission", "--allow-fs-read=*", str(TESTS / "transport.test.mjs")],
            env=env,
            check=True,
            timeout=30,
        )
    else:
        assert shape.exists() and "Binary resource content (audio/wav" in shape.read_text()
        assert types.count("input_image") == 16 and "input_audio" not in types


if __name__ == "__main__":
    cases = [
        ("openai", False),
        ("openai-compatible", False),
        ("openai-compatible", True),
    ]
    for adapter, enabled in cases[-1:] if "--contract" in sys.argv else cases:
        with tempfile.TemporaryDirectory(
            dir=Path(os.environ["LOCALAPPDATA"]) / "Temp/opencode"
        ) as tmp:
            run(Path(tmp), adapter, enabled)
