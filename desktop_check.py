"""Desktop diagnostics and operator-only blind controls. Never print session content."""

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import quote

import blind_acceptance as blind

ROOT = Path(__file__).resolve().parent
LOCAL = Path(os.environ["LOCALAPPDATA"])
BLIND = LOCAL / "AstraMediaMCP/blind"
MODEL = {"providerID": "xingchiapi", "id": "gpt-6.3-astra"}
META, VIEW = "astra-media_get_metadata", "astra-media_video_view"


def cli():
    version = (
        (LOCAL / "Programs/ai.opencode.desktop/resources/opencode-cli.version").read_text().strip()
    )
    if not re.fullmatch(r"\d+\.\d+\.\d+", version):
        raise ValueError("Unexpected version")
    return Path(os.environ["APPDATA"]) / f"ai.opencode.desktop/cli/{version}-x64/opencode-cli.exe"


def api(path, payload=None, *, directory=ROOT, timeout=60, method=None):
    args = [
        cli(),
        "api",
        method or ("post" if payload is not None else "get"),
        path,
        "--header",
        f"x-opencode-directory:{directory}",
    ]
    if payload is not None:
        args.extend(["--data", json.dumps(payload)])
    reply = subprocess.run(args, capture_output=True, check=True, timeout=timeout)
    return json.loads(reply.stdout) if reply.stdout.strip() else None


def history(sid):
    if not re.fullmatch(r"ses_[a-zA-Z0-9_-]+", sid):
        raise ValueError("Invalid session")
    route = f"/api/session/{sid}/message?"
    page = api(route + "order=asc&limit=200")
    result, visited = [], set()
    while page["data"]:
        result.extend(page["data"])
        cursor = (page.get("cursor") or {}).get("next")
        if not cursor:
            break
        if cursor in visited or len(visited) >= 50:
            raise ValueError("Incomplete history")
        visited.add(cursor)
        page = api(route + "cursor=" + quote(cursor, safe=""))
    return result


def metrics(messages):
    seen, inputs = [], []
    jpeg = wav = frames = revisits = failed = over_budget = 0
    for msg in messages:
        if msg.get("type") != "assistant":
            continue
        tokens = msg.get("tokens") or {}
        cache = tokens.get("cache") or {}
        if "input" in tokens:
            inputs.append(tokens["input"] + cache.get("read", 0) + cache.get("write", 0))
        group = []
        step_frames = step_bytes = 0
        for part in msg["content"]:
            if part.get("type") != "tool" or part.get("name") != VIEW:
                continue
            state = part["state"]
            if state["status"] != "completed":
                failed += 1
                continue
            page = json.loads(state["content"][0]["text"])
            if not page["frames"] and not page["audio"]:
                continue
            ref, start, end = page["source_ref"], page["page_start"], page["page_end"]
            revisits += any(r == ref and a < end and start < b for r, a, b in seen)
            group.append((ref, start, end))
            frames += len(page["frames"])
            step_frames += len(page["frames"])
            for frame in page["frames"]:
                step_bytes += 23 + 4 * ((frame["bytes"] + 2) // 3)
            if page["audio"]:
                step_bytes += 22 + 4 * ((page["audio"]["bytes"] + 2) // 3)
            jpeg += sum(f["bytes"] for f in page["frames"])
            wav += (page["audio"] or {}).get("bytes", 0)
        seen.extend(group)
        over_budget += len(group) > 6 or step_frames > 48 or step_bytes > 12 * 1024 * 1024
    return {
        "steps": len(inputs),
        "peak_input_tokens": max(inputs, default=None),
        "sum_input_tokens": sum(inputs),
        "frames": frames,
        "jpeg_bytes": jpeg,
        "wav_bytes": wav,
        "views": len(seen),
        "revisits": revisits,
        "failed_views": failed,
        "over_budget_steps": over_budget,
    }


def compatibility(version, registered, transport):
    if not registered or transport is False:
        return "incompatible"
    if transport is None or version != "2.5.1":
        return "retest" if transport is None else "transport_ok_new_version"
    return "verified"


def check(directory, transport=None):
    deadline = time.monotonic() + 20
    while True:
        result = snapshot(directory, transport)
        if (result["active"] and result["connected"]) or time.monotonic() >= deadline:
            return result
        time.sleep(0.3)


def snapshot(directory, transport=None):
    version = api("/api/info")["version"]
    plugins = api("/api/plugin", directory=directory)
    servers = api("/api/mcp", directory=directory)
    active = any(
        p["id"] == "astra-media-desktop" and p["state"]["status"] == "active"
        for p in plugins["data"]
    )
    connected = any(
        s["name"] == "astra-media" and s["status"]["status"] == "connected" for s in servers["data"]
    )
    location = all(Path(r["location"]["directory"]) == directory for r in (plugins, servers))
    status = compatibility(version, location and active and connected, transport)
    return {
        "version": version,
        "active": active,
        "connected": connected,
        "location": location,
        "status": status,
    }


def control(mode, key, answer):
    rows = answer.get("events", [])
    fields = {
        "frames": ["number", "color", "flash_ms"],
        "audio": ["beep_ms"],
        "av": ["number", "color", "flash_ms", "beep_ms", "offset_ms"],
    }[mode]
    scores = {field: 0 for field in fields}
    if mode != "frames":
        scores["phrase"] = int(blind.words(answer.get("phrase")) == blind.words(key["phrase"]))
    for expect, row in zip(key["events"], rows):
        for field in fields:
            if field == "offset_ms":
                if any(type(row.get(k)) is not int for k in ("flash_ms", "beep_ms")):
                    continue
                delta = row["beep_ms"] - row["flash_ms"]
                scores[field] += (
                    row.get(field, delta) == delta
                    and abs(delta - expect["beep_ms"] + expect["flash_ms"]) <= 100
                )
            elif field.endswith("_ms"):
                scores[field] += (
                    type(row.get(field)) is int and abs(row[field] - expect[field]) <= 100
                )
            else:
                scores[field] += row.get(field) == expect[field] and type(row[field]) is type(
                    expect[field]
                )
    total = len(fields) * len(key["events"]) + int(mode != "frames")
    points = sum(scores.values())
    return {
        "points": points,
        "total": total,
        "scores": scores,
        "passed": len(rows) == len(key["events"]) and points == total,
    }


def trial(mode, project, *, fresh=False):
    if mode == "blind":
        clip = blind.generate(BLIND) if fresh else next((BLIND / "media").glob("b55f*/3e2f*.mp4"))
        prompt = next(
            line[2:]
            for line in (ROOT / "BLIND.md").read_text(encoding="utf8").splitlines()
            if line.startswith("> ")
        ).replace("<путь к MP4>", str(clip))
    else:
        clip = blind.generate(BLIND)
        task = {
            "frames": 'Только modalities=["frames"]. Все числа, цвета фона и начало вспышек. '
            "Поля событий number, color (английский в нижнем регистре), flash_ms.",
            "audio": 'Только modalities=["audio"]. Дословно запиши русскую речь в поле phrase и '
            "найди начала всех коротких тонов. Поле событий beep_ms.",
            "av": "Используй изображение и звук. Дословно запиши речь в поле phrase. Найди все "
            "числа, цвета фона, начало вспышек и звуков, их сдвиг. Поля событий number, "
            "color (английский в нижнем регистре), flash_ms, beep_ms, offset_ms=beep_ms-flash_ms.",
        }[mode]
        prompt = (
            f"Проанализируй {clip}. {task} Верни JSON с массивом events по порядку. "
            "Время и числа целые, время в миллисекундах от начала. Выбирай окна самостоятельно."
        )
    prompt += (
        " Используй только astra-media_get_metadata и astra-media_video_view. "
        "Не более 16 просмотров. Записывай промежуточные наблюдения перед новым вызовом, "
        "так как медиа доступны только на один шаг. Последнее сообщение — только JSON."
    )
    rules = [
        {"action": a, "resource": "*", "effect": "deny" if a == "*" else "allow"}
        for a in ("*", META, VIEW)
    ]
    sid = api(
        "/api/session",
        {
            "title": "Astra control " + mode,
            "model": MODEL,
            "location": {"directory": str(project)},
            "permissions": rules,
        },
        directory=project,
    )["data"]["id"]
    route = f"/api/session/{sid}"
    try:
        api(route + "/prompt", {"text": prompt}, directory=project)
        api(f"/api/experimental/session/{sid}/wait", directory=project, method="post", timeout=540)
        messages = history(sid)
    except subprocess.TimeoutExpired:
        api(route + "/interrupt", {"resume": False})
        raise
    report = metrics(messages)
    report.update(mode=mode, passed=False, fresh=fresh)
    if (
        not report["views"]
        or (mode == "frames" and report["wav_bytes"])
        or (mode == "audio" and report["frames"])
    ):
        return dict(report, status="invalid_modality_or_no_media")
    last = next(m for m in reversed(messages) if m["type"] == "assistant")
    raw = "".join(p["text"] for p in last["content"] if p["type"] == "text").strip()
    if last.get("finish") != "stop":
        return dict(report, status="incomplete")
    try:
        answer = json.loads(raw.removeprefix("```json").removesuffix("```").strip())
        key = json.loads(blind.key_path(BLIND, clip).read_bytes())
        reviews = blind.session_reviews(messages, clip, key["events"])
        report.update(control("av" if mode == "blind" else mode, key, answer))
        if mode in ("blind", "av"):
            report["reviews_valid"] = blind.review_ok(reviews, key["events"])
            if mode == "blind":
                report["passed"] &= report["reviews_valid"]
    except (ValueError, TypeError, KeyError, AttributeError):
        return dict(report, status="invalid_answer_or_history", passed=False)
    if report["over_budget_steps"]:
        report["passed"] = False
    return dict(report, status="graded")


def log(data):
    line = json.dumps(data, sort_keys=True)
    print(line, flush=True)
    with (ROOT / "docs/release-results.jsonl").open("a", encoding="utf8") as stream:
        print(line, file=stream)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["doctor", "guard", "stats", "live"])
    parser.add_argument("argument", nargs="?")
    parser.add_argument("--fresh", action="store_true")
    args = parser.parse_args()
    if args.command == "stats":
        print(json.dumps(metrics(history(args.argument))))
        return 0
    if args.command in {"doctor", "guard"}:
        import rollback_desktop

        try:
            proc = subprocess.run(
                [sys.executable, ROOT / "tests/offline_desktop.py", "--contract"],
                cwd=ROOT,
                capture_output=True,
                timeout=250,
                check=False,
            )
            result = check(ROOT, {0: True, 42: False}.get(proc.returncode))
            if proc.returncode not in (0, 42):
                result["status"] = "unavailable"
            if args.command == "guard":
                # A slow registration or temporary outage alone must never undo an installation.
                result["restored"] = (
                    rollback_desktop.guard(result["status"]) if proc.returncode == 42 else 0
                )
        except (OSError, subprocess.SubprocessError, KeyError, ValueError):
            result = {"status": "unavailable"}
        log(dict(result, mode=args.command))
        return int(result["status"] != "verified")
    modes = [args.argument] if args.argument else ["blind", "frames", "audio", "av"]
    if not set(modes) <= {"blind", "frames", "audio", "av"}:
        parser.error("Expected blind, frames, audio or av")
    failed = False
    with tempfile.TemporaryDirectory(
        dir=ROOT.parent, prefix="astra-control-", ignore_cleanup_errors=True
    ) as temp:
        project = Path(temp)
        status = check(project)
        log(dict(status, mode="new_project"))
        if status["status"] == "incompatible":
            return 2
        for mode in modes:
            try:
                report = trial(mode, project, fresh=args.fresh)
            except (subprocess.SubprocessError, ValueError, KeyError, OSError) as exc:
                report = {"mode": mode, "passed": False, "status": type(exc).__name__}
            log(report)
            failed |= not report["passed"]
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
