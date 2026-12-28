"""Real processes on a real disk, held at a chosen step or killed there. Nothing is timed."""

from __future__ import annotations

import json
import random
import shutil
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from snapvault.backup import back_up
from snapvault.check import check
from snapvault.disk import LocalDisk
from snapvault.errors import Busy
from snapvault.prune import forget_these, prune
from snapvault.restore import restore
from tests.support import look_at, new_repository, reopen, write
from tests.test_crash import small_packs

pytestmark = pytest.mark.processes

ROOT = Path(__file__).resolve().parent.parent


class Worker:
    def __init__(self, root: Path, hold: str, action: str, *arguments: object) -> None:
        self.process = subprocess.Popen(
            [sys.executable, "-m", "tests.worker", str(root), "1", hold, action,
             *map(str, arguments)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, cwd=ROOT,
        )  # fmt: skip

    def line(self) -> str:
        assert self.process.stdout
        return self.process.stdout.readline().strip()

    def wait_until_held(self) -> None:
        assert self.line() == "held"

    def go_on(self) -> None:
        assert self.process.stdin
        self.process.stdin.write("\n")
        self.process.stdin.flush()

    def answer(self) -> dict[str, Any]:
        answer: dict[str, Any] = json.loads(self.line())
        assert self.process.wait() == 0
        return answer

    def kill(self) -> None:
        self.process.kill()
        self.process.wait()
        # In a virtual environment on Windows this was only a launcher, and Python itself dies
        # a moment later. The pipe ends when the last process that could write to it is gone.
        assert self.process.stdout
        self.process.stdout.read()

    def close(self) -> None:
        if self.process.poll() is None:
            self.kill()
        assert self.process.stdin and self.process.stdout
        self.process.stdin.close()
        self.process.stdout.close()


class Place:
    """A repository on the real disk with one snapshot that is only half needed any more."""

    def __init__(self, folder: Path) -> None:
        rng = random.Random(1)
        self.temporary = folder
        self.root = folder / "repo"
        self.root.mkdir()
        self.workers: list[Worker] = []
        self.repository = small_packs(new_repository(LocalDisk(self.root)))
        self.files = write(folder / "files", {"big": rng.randbytes(6000), "a/b": b"b" * 900})
        self.first = back_up(self.repository, self.files).snapshot
        write(self.files, {"big": rng.randbytes(3000) + (self.files / "big").read_bytes()[3000:]})
        self.second = back_up(self.repository, self.files).snapshot
        self.models = {self.second: look_at(self.files)}
        forget_these(self.repository, [self.first])
        self.other = write(folder / "other", {"new": rng.randbytes(5000), "same": b"b" * 900})

    def start(self, hold: str, action: str, *arguments: object) -> Worker:
        worker = Worker(self.root, hold, action, *arguments)
        self.workers.append(worker)
        return worker

    def assert_all_restore(self) -> None:
        repository = small_packs(reopen(LocalDisk(self.root)))
        found, problems = repository.snapshots()
        assert not problems
        assert {snapshot.id for snapshot in found} == self.models.keys()
        report = check(repository, read_data=True)
        assert report.ok, report
        for snapshot in found:
            target = self.temporary / f"out-{random.randrange(10**9)}"
            assert not restore(repository, snapshot, target).problems
            assert look_at(target) == self.models[snapshot.id]


@pytest.fixture
def place(tmp_path: Path) -> Iterator[Place]:
    place = Place(tmp_path)
    yield place
    for worker in place.workers:
        worker.close()


def test_two_backups_at_once(place: Place) -> None:
    """Both have loaded the index and stored chunks before either finishes."""
    one = place.start("rename-index:1", "backup", place.other)
    two = place.start("rename-index:1", "backup", place.other)
    one.wait_until_held()
    two.wait_until_held()
    two.go_on()
    second = two.answer()
    one.go_on()
    first = one.answer()
    assert first["new"] == second["new"] > 0  # neither could know about the other
    model = look_at(place.other)
    place.models |= {first["snapshot"]: model, second["snapshot"]: model}
    place.assert_all_restore()

    before = sum(LocalDisk(place.root).list("packs").values())
    prune(small_packs(reopen(LocalDisk(place.root))), max_unused=0)
    assert sum(LocalDisk(place.root).list("packs").values()) < before - 5000  # one copy is gone
    place.assert_all_restore()


@pytest.mark.parametrize("hold", ["locked:1", "rename-packs:2", "rename-index:1",
                                  "rename-snapshots:1"])  # fmt: skip
def test_prune_does_not_start_during_a_backup(place: Place, hold: str) -> None:
    backup = place.start(hold, "backup", place.other)
    backup.wait_until_held()
    assert place.start("", "prune").answer()["error"] == "Busy"
    backup.go_on()
    place.models[backup.answer()["snapshot"]] = look_at(place.other)
    place.assert_all_restore()


@pytest.mark.parametrize("hold", ["locked:1", "rename-index:1", "delete-index:1",
                                  "delete-packs:1"])  # fmt: skip
def test_a_backup_waits_for_prune(place: Place, hold: str) -> None:
    pruning = place.start(hold, "prune")
    pruning.wait_until_held()
    assert place.start("", "backup", place.other).answer()["error"] == "Busy"
    assert place.start("", "check").answer()["error"] == "Busy"
    patient = place.start("busy:1", "backup", place.other)
    patient.wait_until_held()  # it has found the lock taken, and will try again
    patient.go_on()
    pruning.go_on()
    assert pruning.answer()["after"] > 0
    place.models[patient.answer()["snapshot"]] = look_at(place.other)
    place.assert_all_restore()


def test_backup_check_and_forget_can_run_together(place: Place) -> None:
    backup = place.start("rename-index:1", "backup", place.other)
    backup.wait_until_held()
    assert place.start("", "check").answer()["ok"]
    assert place.start("", "forget", place.second).answer()["gone"] == [place.second]
    place.models.clear()
    backup.go_on()
    place.models[backup.answer()["snapshot"]] = look_at(place.other)
    place.assert_all_restore()


def test_a_killed_process_leaves_no_lock(place: Place) -> None:
    pruning = place.start("delete-index:1", "prune")
    pruning.wait_until_held()
    with pytest.raises(Busy):
        prune(place.repository)
    pruning.kill()
    prune(place.repository)
    place.assert_all_restore()


@pytest.mark.parametrize("action", ["backup", "prune", "forget"])
def test_killed_at_every_step(place: Place, action: str) -> None:
    """`kill -9`, or its equal on Windows, before each write, rename and delete."""
    arguments = {"backup": [str(place.other)], "forget": [place.second]}.get(action, [])
    start, killed = place.root, 0
    while True:
        place.root = place.temporary / f"repo-{killed}"
        shutil.copytree(start, place.root)
        worker = place.start(f"step:{killed + 1}", action, *arguments)
        if worker.line() != "held":
            break  # there are no more steps, so this time it has finished
        worker.kill()
        killed += 1
        place.assert_all_restore()
    assert killed >= {"backup": 10, "prune": 8, "forget": 1}[action]


def test_locks_of_threads_and_handles_exclude_each_other(tmp_path: Path) -> None:
    disk = LocalDisk(tmp_path)
    one = disk.try_lock("lock", False)
    two = disk.try_lock("lock", False)
    assert one and two
    assert disk.try_lock("lock", True) is None
    one()
    assert disk.try_lock("lock", True) is None
    two()
    alone = disk.try_lock("lock", True)
    assert alone
    assert disk.try_lock("lock", False) is None
    assert disk.try_lock("lock", True) is None
    alone()
