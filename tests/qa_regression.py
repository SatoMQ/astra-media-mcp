"""Run against a captured trial using python -m tests.qa_regression <folder>."""

import csv
import itertools
import sys
from pathlib import Path

from tests.qa_pair import evaluate


def check(folder):
    _, result = evaluate(folder)
    with (folder / "trial-frames.csv").open() as stream:
        rows = list(csv.DictReader(stream))
    window = [r for r in rows if 6960 <= int(r["scene_ms"]) < 7620]
    ids = {r["draw_id"] for r in window}
    assert len(ids) >= 20, "insufficient distinct draws"
    assert int(window[0]["scene_ms"]) < 7010 and int(window[-1]["scene_ms"]) >= 7570
    assert max(int(b["scene_ms"]) - int(a["scene_ms"]) for a, b in itertools.pairwise(window)) <= 60
    flags = result["positive_pts_ms"]
    print(
        "Sampled",
        len(window),
        "frames,",
        len(ids),
        "draws. Chord detections:",
        len(flags["curve_area"]),
    )
    for key in ("missing", "ring_off", "jump"):
        assert flags[key], "lost independent positive control " + key
    assert len(result["1240_ms"]) == 14 and len(result["410_ms"]) == 1
    assert not flags["curve_area"], "curve replaced by a chord at PTS ms " + str(
        flags["curve_area"]
    )


if __name__ == "__main__":
    check(Path(sys.argv[1]))
