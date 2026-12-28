from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from snapvault import cli
from snapvault.crypto import ScryptCost
from tests.support import CHEAP, look_at, write


@pytest.fixture
def run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> Run:
    monkeypatch.setenv("SNAPVAULT_REPO", str(tmp_path / "repo"))
    monkeypatch.setenv("SNAPVAULT_PASSWORD", "from the environment")
    monkeypatch.setattr("snapvault.repository.ScryptCost", lambda: CHEAP)
    return Run(capsys)


class Run:
    def __init__(self, capsys: pytest.CaptureFixture[str]) -> None:
        self.capsys = capsys

    def __call__(self, *arguments: object, code: int = 0) -> str:
        self.capsys.readouterr()
        got = cli.main([str(argument) for argument in arguments])
        out, err = self.capsys.readouterr()
        assert got == code, out + err
        return out + err


def test_a_whole_life(run: Run, tmp_path: Path) -> None:
    folder = write(tmp_path / "files", {"a": b"a" * 5000, "ü/b": b"b"})
    assert "Created" in run("init")
    assert "2 files (0 unchanged)" in run("backup", folder)
    write(folder, {"c": b"c"})
    run("backup", folder)
    assert "2 snapshots" in run("snapshots")
    assert "Restored 3 files" in run("restore", "latest", tmp_path / "out")
    assert look_at(tmp_path / "out") == look_at(folder)
    assert "every chunk" in run("check", "--read-data")
    assert "would remove" in run("forget", "--keep-last", 1, "--dry-run")
    assert "1 kept, 1 removed" in run("forget", "--keep-last", 1)
    assert "Would drop" in run("prune", "--dry-run", "--max-unused", 0)
    assert "Dropped" in run("prune", "--max-unused", 0)
    assert "No damage" in run("check")
    assert "New index" in run("rebuild-index")
    first = run("snapshots").split()[0]
    assert "Removed 1" in run("forget", first)
    assert "0 snapshots" in run("snapshots")


def test_passwords(run: Run, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    run("init")
    new, wrong = tmp_path / "new", tmp_path / "wrong"
    new.write_text("new password\n", encoding="utf-8")
    wrong.write_text("wrong", encoding="utf-8")
    assert "wrong password" in run("--password-file", wrong, "snapshots", code=1)
    run("password", "add", "--new-password-file", new)
    assert run("password", "list").count("\n") == 2
    run("--password-file", new, "snapshots")
    keys = run("--password-file", new, "password", "list").splitlines()
    (old,) = [key.split()[0] for key in keys if "in use" not in key]
    run("--password-file", new, "password", "remove", old)
    assert "wrong password" in run("snapshots", code=1)
    monkeypatch.delenv("SNAPVAULT_PASSWORD")
    assert "no password" in run("snapshots", code=1)


def test_problems_have_an_exit_code(run: Run, tmp_path: Path) -> None:
    run("init")
    run("backup", tmp_path / "missing", code=1)
    run("backup", write(tmp_path / "files", {"a": b"a" * 200, "b": b"b"}))
    write(tmp_path / "out", {"a": b"mine"})
    assert "problem: a:" in run("restore", "latest", tmp_path / "out", code=3)
    run("restore", "latest", tmp_path / "out", "--overwrite")
    run("restore", "ffff", tmp_path / "out", code=1)
    run("forget", code=1)
    run("forget", "--keep-last", "-1", code=1)
    run("forget", "abc", "--keep-last", 1, code=1)
    (pack,) = (tmp_path / "repo" / "packs").iterdir()
    content = bytearray(pack.read_bytes())
    content[50] ^= 1
    pack.write_bytes(content)
    output = run("check", "--read-data", code=3)
    assert "is damaged" in output and ":a:" in output
    run("init", code=1)
    run("--repo", tmp_path / "nowhere", "snapshots", code=1)


def test_init_leaves_other_files_alone(run: Run, tmp_path: Path) -> None:
    write(tmp_path / "repo", {"holiday.jpg": b"precious"})
    run("init", code=1)
    assert [path.name for path in (tmp_path / "repo").iterdir()] == ["holiday.jpg"]


def test_as_a_command() -> None:
    done = subprocess.run(
        [sys.executable, "-m", "snapvault", "--help"], capture_output=True, text=True
    )
    assert done.returncode == 0 and "exit codes" in done.stdout
    assert ScryptCost() != CHEAP
