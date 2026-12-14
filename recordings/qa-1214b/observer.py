"""Operator only. One paid prompt per approved stage, with an exclusive local lock."""

import hashlib
import json
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
import desktop_check as host

BASE = Path(__file__).parent
stage = sys.argv[1]
assert stage in ("first", "second")
clips = [
    Path(f).resolve()
    for f in json.loads(
        (BASE / ("blind-input.json" if stage == "first" else "second-input.json")).read_text()
    )
]
assert len(clips) == (3 if stage == "first" else 2)
assert all(
    p.is_relative_to(host.LOCAL / "AstraMediaMCP/qa-1214") and p.suffix == ".mp4" for p in clips
)
hashes = [hashlib.sha256(p.read_bytes()).hexdigest() for p in clips]
lock = BASE / (stage + ".lock")
if sys.argv[2] == "--approved":
    with tempfile.TemporaryDirectory(
        dir=ROOT.parent, prefix="astra-control-", ignore_cleanup_errors=True
    ) as tmp:
        project = Path(tmp)
        assert host.check(project)["status"] != "incompatible"
        rules = [
            {"action": a, "resource": "*", "effect": "deny" if a == "*" else "allow"}
            for a in ("*", host.META, host.VIEW)
        ]
        prompt = (
            """Проведи слепую QA-проверку синтетических записей одного и того же сценария приложения. Сравни изображение в движении и звук, найди воспроизводимые отличия и возможные дефекты в каждом файле. Записи могут быть исправны. Роли и число дефектов неизвестны. Небольшая разница времени запуска и служебный счётчик вверху допустимы. Самостоятельно выбери частоту и окна, просмотри каждый файл, перепроверь подозрительные моменты с большей детализацией. Учитывай, что при редкой выборке краткие события могут не попасть в кадр. Для каждой находки назови файл, время в секундах от начала MP4, наблюдаемый симптом, сравнение, уверенность и проверяемую инженерную гипотезу. Отдельно укажи ограничения и какие различия можно подтвердить. Отвечай на русском кратко, до 1200 слов. Используй только astra-media_get_metadata по одному разу на файл и СУММАРНО не более 8 вызовов astra-media_video_view на все файлы, включая повторы и пагинацию. Лимит шага 48 кадров, до 24 кадров на страницу. Сохраняй наблюдения текстом до следующего вызова. Файлы по порядку обозначь A, B, C при наличии третьего.\n"""
            + "\n".join(f"{chr(65 + i)} {p}" for i, p in enumerate(clips))
        )
        with lock.open("x") as out:
            sid = host.api(
                "/api/session",
                {
                    "title": "Astra QA " + stage,
                    "model": host.MODEL,
                    "location": {"directory": tmp},
                    "permissions": rules,
                },
                directory=project,
            )["data"]["id"]
            out.write(sid)
        route = "/api/session/" + sid
        try:
            host.api(route + "/prompt", {"text": prompt}, directory=project)
            host.api(
                f"/api/experimental/session/{sid}/wait",
                directory=project,
                method="post",
                timeout=540,
            )
        except subprocess.TimeoutExpired:
            host.api(route + "/interrupt", {"resume": False})
            raise
else:
    assert sys.argv[2] == "--history"
    sid = lock.read_text()
ms = host.history(sid)
turns = [m for m in ms if m["type"] == "assistant"]
assert sum(m["type"] == "user" for m in ms) == 1
assert all(
    m["model"]["id"] == host.MODEL["id"] and m["model"]["providerID"] == host.MODEL["providerID"]
    for m in turns
)
last = turns[-1]
print("finish", last.get("finish"), "steps", len(turns), flush=True)
answer = "".join(p["text"] for p in last["content"] if p["type"] == "text")
if last.get("finish") != "stop":
    print("incomplete", list(last.keys()))
    sys.exit(2)
for clip in clips:
    answer = answer.replace(str(clip), clip.name)
dest = ROOT / "docs" / ("qa-" + stage + ".md")
if not dest.exists():
    with dest.open("x", encoding="utf8") as f:
        f.write(answer + "\n")
assert dest.read_text(encoding="utf8").strip() == answer.strip()
print("saved", hashlib.sha256(dest.read_bytes()).hexdigest(), flush=True)
stats = host.metrics(ms)
refs = {}
pages = []
durations = []
for i, m in enumerate(turns):
    for p in m["content"]:
        if p["type"] != "tool":
            continue
        assert p["name"] in (host.META, host.VIEW)
        t = p["time"]
        durations.append(t["completed"] - t["ran"])
        state = p["state"]
        if state["status"] != "completed":
            continue
        blocks = state["content"]
        q = json.loads(blocks[0]["text"])
        if p["name"] == host.META:
            refs[q["source_ref"]] = chr(65 + clips.index(Path(state["input"]["path"]).resolve()))
        else:
            frames = [round(j["seconds"], 6) for j in q["frames"]]
            assert sum(b.get("mime") == "image/jpeg" for b in blocks) == len(frames)
            pages.append(
                {
                    "file": refs[q["source_ref"]],
                    "step": i + 1,
                    "fps": q["fps"],
                    "interval": [q["page_start"], q["page_end"]],
                    "crop": q.get("crop"),
                    "jpeg_pts": frames,
                    "wav": q.get("audio"),
                }
            )
tokens = [m["tokens"] for m in turns]
usage = {k: sum(t[k] for t in tokens) for k in ("input", "output", "reasoning")}
usage.update({"cache_" + k: sum(t["cache"][k] for t in tokens) for k in ("read", "write")})
usage.update(
    responses=len({m["native"]["responseId"] for m in turns}),
    wall_ms=last["time"]["completed"] - turns[0]["time"]["created"],
    stream_ms=sum(m["time"]["streamed"] - m["time"]["created"] for m in turns),
    tool_sum_ms=sum(durations),
    cost_usd=None,
)
result = {
    "answer_sha256": hashlib.sha256(dest.read_bytes()).hexdigest(),
    "sha256": hashes,
    "metrics": stats,
    "usage": usage,
    "pages": pages,
}
(ROOT / "docs" / ("qa-" + stage + ".json")).write_text(json.dumps(result, indent=2))
print(stats, usage, answer, sep="\n")
