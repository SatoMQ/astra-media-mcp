"""Post-trial check of synthetic WAV artifacts. Emit only aggregate timing errors."""
import hashlib
import io
import json
import re
import wave
from pathlib import Path

import numpy as np

import desktop_check as host


def audit(messages):
    clip = None
    artifacts = []
    for message in messages:
        if message["type"] != "assistant":
            continue
        for part in message["content"]:
            if part.get("type") != "tool" or part["state"]["status"] != "completed":
                continue
            state = part["state"]
            if part["name"] == host.META:
                clip = Path(state["input"]["path"]).resolve()
                assert clip.is_relative_to((host.BLIND / "media").resolve())
            if part["name"] != host.VIEW:
                continue
            blocks = state["content"]
            info = json.loads(blocks[0]["text"])
            if not info["audio"]:
                continue
            path = re.fullmatch(r"\[Binary resource content \(audio/wav, \d+ bytes\) saved to (.+)\]",
                                blocks[-1]["text"])
            assert path
            file = Path(path[1]).resolve()
            assert file.parent == (Path.home()/".local/share/opencode/tool-output").resolve()
            data = file.read_bytes()
            assert hashlib.sha256(data).hexdigest() == info["audio"]["sha256"]
            with wave.open(io.BytesIO(data), "rb") as audio:
                assert audio.getframerate() == 16000 and audio.getnchannels() == 1
                pcm = np.frombuffer(audio.readframes(audio.getnframes()), dtype="<i2").astype(float)
            artifacts.append((info["page_start"]*1000, pcm/32768))
    if not artifacts:
        return None
    events = json.loads(host.blind.key_path(host.BLIND, clip).read_bytes())["events"]
    errors, covered = [], 0
    for row in events:
        present = False
        for start, signal in artifacts:
            at = round((row["beep_ms"]-start)*16)
            if 160 <= at < len(signal)-160:
                crossings = np.flatnonzero(abs(signal[at-160:at+160]) > 0.05)
                if len(crossings):
                    errors.append(abs(int(crossings[0])-160)/16)
                    present = True
        covered += present
    return {"tones":len(events), "covered":covered, "checks":len(errors),
            "max_error_ms":max(errors, default=None), "verified_wavs":len(artifacts)}


if __name__ == "__main__":
    for session in host.api("/api/session?limit=50")["data"]:
        if session["title"] not in ("Astra control blind", "Astra control av", "Astra control audio"):
            continue
        result = audit(host.history(session["id"]))
        if result:
            host.log(dict(result, mode="wav_audit_"+session["title"].split()[-1]))
