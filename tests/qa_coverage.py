"""Operator-only local JPEG sampling. Never forwards clips to a provider."""

import csv
import hashlib
import io
import json
import sys
import time
from pathlib import Path

import numpy as np
from PIL import Image

import video_view


def sample(file, frames, windows):
    begin = time.perf_counter()
    meta = video_view.get_metadata(str(file.resolve()))
    out = {}
    for fps in (1, 5, 10, 15, 30, 60):
        shots = []
        cursor = None
        pages = 0
        while True:
            page, images, _ = video_view.video_view(
                meta["source_ref"], fps=fps, max_frames=24, include_audio=False, cursor=cursor
            )
            pages += 1
            for item, image in zip(page["frames"], images, strict=True):
                stamp = item["seconds"]
                row = frames[round(stamp * meta["fps"])]
                assert abs(float(row["pts_s"]) - stamp) < 1e-6
                pix = np.asarray(Image.open(io.BytesIO(image)))
                draw = int((pix[8, 8:256:16, 0] > 128) @ (1 << np.arange(16)))
                assert draw == int(row["draw_id"])
                flag = int(pix[52, 650, 0] > 190)
                assert flag == int(row["artifact"])
                shots.append((stamp, draw, int(row["scene_ms"]), flag))
            cursor = page["next_cursor"]
            if not cursor:
                break
        hits = [len({d for _, d, t, f in shots if f and a <= t < b}) for a, b in windows[:5]]
        out[fps] = {
            "pages": pages,
            "frames": len(shots),
            "states_per_s": round(len({d for _, d, _, _ in shots}) / meta["duration"], 3),
            "visible_states": hits,
            "visible_pts": [round(t, 6) for t, _, _, f in shots if f],
        }
    return {
        "sha256": hashlib.sha256(file.read_bytes()).hexdigest(),
        "samples": out,
        "seconds": time.perf_counter() - begin,
    }


def main(root):
    result = {}
    for file in sorted(root.glob("*/results.json")):
        role = file.parent.name.split("-")[0]
        r = json.loads(file.read_text())["recordings"].get(role)
        if not r or "windows" not in r:
            continue
        with (file.parent / (role + "-frames.csv")).open() as csvfile:
            frames = list(csv.DictReader(csvfile))
        row = sample(file.parent / r["file"], frames, r["windows"])
        result[file.parent.name] = row
        print(
            file.parent.name,
            [
                (k, v["frames"], v["states_per_s"], v["visible_states"])
                for k, v in row["samples"].items()
            ],
            round(row["seconds"], 2),
        )
    (root / "coverage.json").write_text(json.dumps(result, indent=2))


if __name__ == "__main__":
    main(Path(sys.argv[1]))
