import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest


def test_restore_checks_all_files_before_writing(tmp_path):
    root = Path(__file__).resolve().parents[1]
    backup = Path(os.environ["LOCALAPPDATA"]) / "AstraMediaMCP/backup-desktop-20261214"
    if not backup.is_dir():
        pytest.skip("Requires the local pre-installation backup")
    target = tmp_path / "astra-media-mcp"
    (target / "tests").mkdir(parents=True)
    names = ["../opencode.json", "server.py", "tests/test_server.py", "README.md"]
    for name in names:
        shutil.copyfile(root / name, target / name)
    script = root / "rollback_desktop.py"
    assert script.exists()
    shutil.copyfile(script, target / script.name)
    cmd = [sys.executable, str(target / script.name)]
    config = (target.parent / "opencode.json").read_bytes()
    subprocess.run(cmd, check=True)
    (target / "README.md").write_text("later changes")
    assert subprocess.run([*cmd, "--apply"], check=False).returncode != 0
    assert (target.parent / "opencode.json").read_bytes() == config
    shutil.copyfile(root / "README.md", target / "README.md")
    subprocess.run([*cmd, "--apply"], check=True)
    for name in names:
        assert (target / name).read_bytes() == (backup / Path(name).name).read_bytes()
    subprocess.run([*cmd, "--apply"], check=True)


def test_restore_unwinds_failed_replacement(tmp_path, monkeypatch):
    import rollback_desktop as rollback

    paths = [tmp_path / name for name in ("server.py", "README.md", "opencode.json")]
    for path in paths:
        path.write_bytes(b"installed")
    replace = os.replace

    def fail_second(src, dst):
        if dst == paths[1]:
            raise PermissionError("busy")
        replace(src, dst)

    monkeypatch.setattr(os, "replace", fail_second)
    with pytest.raises(PermissionError):
        rollback.replace_all({path: (b"installed", b"backup") for path in paths})
    assert [path.read_bytes() for path in paths] == [b"installed"] * 3


def test_guard_reverts_only_confirmed_incompatibility(monkeypatch):
    import rollback_desktop as rollback

    applied = []
    monkeypatch.setattr(rollback, "restore", lambda apply: applied.append(apply))
    for status in ("verified", "transport_ok_new_version", "retest", "unavailable"):
        rollback.guard(status)
    assert True not in applied
    rollback.guard("incompatible")
    assert applied.count(True) == 1


def test_guard_contract_failure_restores_sandbox(monkeypatch, tmp_path):
    import desktop_check
    import rollback_desktop

    target = tmp_path / "media"
    (target / "tests").mkdir(parents=True)
    for name in rollback_desktop.FILES:
        shutil.copyfile(rollback_desktop.ROOT / name, target / name)
    monkeypatch.setattr(rollback_desktop, "ROOT", target)
    monkeypatch.setattr(sys, "argv", ["desktop_check.py", "guard"])
    monkeypatch.setattr(desktop_check, "log", lambda report: None)
    monkeypatch.setattr(desktop_check, "check", lambda directory, passed: {
        "status": desktop_check.compatibility("2.5.2", True, passed)})
    for exit_code in (1, 42):
        monkeypatch.setattr(subprocess, "run", lambda *a, code=exit_code, **kw: subprocess.CompletedProcess(a, code))
        assert desktop_check.main() != 0
        for name in rollback_desktop.FILES:
            expected = (rollback_desktop.BACKUP / Path(name).name if exit_code == 42
                        else desktop_check.ROOT / name)
            assert (target / name).read_bytes() == expected.read_bytes()
