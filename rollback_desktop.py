"""Verify the pinned pre-install snapshot before touching any project file."""

import argparse
import hashlib
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
BACKUP = Path(os.environ["LOCALAPPDATA"]) / "AstraMediaMCP/backup-desktop-20261214"
# Installed and original SHA-256, respectively. Switch the watched config last.
FILES = {
    "server.py": (
        "1cf0febbe0687a7649e8cdcc7df62f5c085a330c385714e274d67fb98f5be3bd",
        "151b4c7adae2817183225a14ce19b9fdf282b12456b98710df8cb7b568e6f198",
    ),
    "tests/test_server.py": (
        "69d3bc6ac5b630ddb42527a387b951c53cd7d144ab38677bc504738dc418b89c",
        "0d30e91a30bb546280882b64a3e30c5a4e7d9ddb2a7b17245ebe40324acd02f5",
    ),
    "README.md": (
        "6904ef41b34a75053b4eda06ea08abd719b9269dd39928bd594ccd978d5aa017",
        "c78a6a032131a1ab94d6d01a7d3c48afb9c113dcd4fde63ff738629acf1594cc",
    ),
    "../opencode.json": (
        "506b6646d5818ebfc9921be1161c24a13fcee40798f79fd9392031c8c92da017",
        "ddba60b8eaf4c4fce08f74eb255041e9fe08a11f69858228184827ef83f1b5e8",
    ),
}


def write(path, expected, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temp = Path(stream.name)
        try:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
            stream.close()
            if path.is_symlink() or path.read_bytes() != expected:
                raise ValueError(f"Changed during restore: {path.name}")
            os.replace(temp, path)
        finally:
            stream.close()
            temp.unlink(missing_ok=True)


def replace_all(changes):
    done = []
    try:
        for path, (before, after) in changes.items():
            write(path, before, after)
            done.append(path)
    except BaseException as error:
        failures = []
        for path in reversed(done):
            try:
                write(path, *reversed(changes[path]))
            except (OSError, ValueError) as exc:
                failures.append(exc)
        if failures:
            raise BaseExceptionGroup("Incomplete recovery", [error, *failures])
        raise


def restore(apply=False):
    changes = {}
    for name, (installed, original) in FILES.items():
        path = ROOT / name
        snapshot = BACKUP / path.name
        if path.is_symlink() or snapshot.is_symlink() or path.parent.is_junction():
            raise ValueError(f"Redirected path: {path.name}")
        before, after = path.read_bytes(), snapshot.read_bytes()
        if hashlib.sha256(after).hexdigest() != original:
            raise ValueError(f"Invalid backup: {path.name}")
        if before == after:
            continue
        if hashlib.sha256(before).hexdigest() != installed:
            raise ValueError(f"Local changes: {path.name}")
        changes[path] = before, after
    if apply:
        replace_all(changes)
    return len(changes)


def guard(status):
    if status == "incompatible":
        return restore(True)
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    try:
        print("Restored" if args.apply else "Verified, pending", restore(args.apply))
    except (ValueError, OSError) as exc:
        sys.exit(f"Restore aborted: {exc}")
