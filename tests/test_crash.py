"""Stop after every single write, rename and delete. No snapshot may suffer."""

from __future__ import annotations

import random
from collections.abc import Callable
from pathlib import Path

import pytest

from snapvault.backup import back_up
from snapvault.check import check
from snapvault.errors import SnapVaultError
from snapvault.prune import forget, prune, rebuild_index
from snapvault.repository import Repository
from snapvault.retention import Policy
from tests.support import (
    CHEAP,
    PASSWORD,
    Crash,
    FakeDisk,
    Model,
    in_an_hour,
    look_at,
    new_repository,
    stored,
    write,
)

HOWS = ("before", "torn", "after", "error")


class World:
    """A repository with two snapshots, and a folder that has changed since."""

    def __init__(self, folder: Path) -> None:
        rng = random.Random(3)
        big = rng.randbytes(6000)
        self.folder = write(folder, {"big": big, "a/one": b"1" * 700, "a/two": rng.randbytes(900)})
        self.disk = FakeDisk()
        repository = small_packs(new_repository(self.disk))
        self.models: dict[str, Model] = {}
        self.models[back_up(repository, folder, clock=in_an_hour).snapshot] = look_at(folder)
        write(folder, {"big": b"new" + big[500:], "b/three": rng.randbytes(1500)})
        (folder / "a/two").unlink()
        self.models[back_up(repository, folder, clock=in_an_hour).snapshot] = look_at(folder)
        write(folder, {"big": big[:3000] + b"!" + big[3000:], "a/four": rng.randbytes(2500)})
        self.now = look_at(folder)
        self.disk = self.disk.copy()


def small_packs(repository: Repository) -> Repository:
    repository.pack_size = 1500
    repository.packs_per_index = 2
    return repository


def open_small(disk: FakeDisk, password: str = PASSWORD) -> Repository:
    return small_packs(Repository.open(disk, password))


@pytest.fixture(scope="module")
def world(tmp_path_factory: pytest.TempPathFactory) -> World:
    return World(tmp_path_factory.mktemp("crash") / "files")


def survivors(disk: FakeDisk) -> list[FakeDisk]:
    """What the disk can look like after a killed process, and after a power cut."""
    cuts = [disk.after_power_cut(None)]
    cuts += [disk.after_power_cut(random.Random(seed)) for seed in range(3)]
    return [disk.copy(), *cuts]


def crash_everywhere(
    disk: FakeDisk,
    action: Callable[[Repository], object],
    judge: Callable[[FakeDisk], None],
) -> int:
    """Run `action`, stopping at each step in turn. `judge` looks at everything that can be left."""
    complete = disk.copy()
    action(open_small(complete))
    judge(complete.copy())
    judge(complete.after_power_cut(None))  # nothing may be reported as done and then vanish
    for step in range(1, len(complete.steps) + 1):
        for how in HOWS:
            broken = disk.copy()
            repository = open_small(broken)
            broken.stop_at, broken.how = step, how
            with pytest.raises((Crash, SnapVaultError, OSError)):
                action(repository)
            for left in survivors(broken):
                judge(left)
    return len(complete.steps)


def assert_healthy(disk: FakeDisk) -> None:
    report = check(open_small(disk), read_data=True)
    assert report.ok, (report.damage, report.affected)


def test_crash_during_backup(world: World) -> None:
    def action(repository: Repository) -> None:
        back_up(repository, world.folder)

    def judge(disk: FakeDisk) -> None:
        assert_healthy(disk)
        repository = open_small(disk)
        found, problems = repository.snapshots()
        assert not problems
        for snapshot in found:
            # The new snapshot may be there or not. If it is, it is complete.
            assert stored(repository, snapshot) == world.models.get(snapshot.id, world.now)
        assert world.models.keys() <= {snapshot.id for snapshot in found}

        # The next run works, and prune leaves nothing behind of the one that failed.
        again = back_up(repository, world.folder).snapshot
        prune(open_small(disk), max_unused=0)
        repository = open_small(disk)
        assert stored(repository, repository.snapshot(again)) == world.now
        report = check(repository, read_data=True)
        assert report.ok and not report.notes

    steps = crash_everywhere(world.disk, action, judge)
    assert steps > 20


def test_what_an_interrupted_backup_stored_is_not_stored_again(world: World) -> None:
    whole = world.disk.copy()
    needed = back_up(open_small(whole), world.folder).new_chunks
    # Stop when everything but the snapshot is there.
    disk = world.disk.copy()
    repository = open_small(disk)
    last_write = len(whole.steps) - whole.steps[::-1].index("write")
    disk.stop_at, disk.how = last_write, "before"
    with pytest.raises(Crash):
        back_up(repository, world.folder)
    assert needed > 0
    assert back_up(open_small(disk.after_power_cut(None)), world.folder).new_chunks == 0


def test_crash_during_forget(world: World) -> None:
    newest = open_small(world.disk.copy()).snapshot("latest").id

    def action(repository: Repository) -> None:
        forget(repository, Policy(last=1))

    def judge(disk: FakeDisk) -> None:
        assert_healthy(disk)
        repository = open_small(disk)
        for snapshot in repository.snapshots()[0]:
            assert stored(repository, snapshot) == world.models[snapshot.id]
        action(repository)
        assert [snapshot.id for snapshot in repository.snapshots()[0]] == [newest]

    assert crash_everywhere(world.disk, action, judge) == 2


@pytest.mark.parametrize("max_unused", [0, 0.2, 1])
def test_crash_during_prune(world: World, max_unused: float) -> None:
    before = world.disk.copy()
    repository = open_small(before)
    # Leave rubbish of an interrupted backup as well.
    before.stop_at, before.how = 12, "torn"
    with pytest.raises(Crash):
        back_up(repository, world.folder)
    before = before.copy()
    forget(open_small(before), Policy(last=1))
    (snapshot,) = open_small(before).snapshots()[0]

    def action(repository: Repository) -> None:
        prune(repository, max_unused=max_unused)

    def judge(disk: FakeDisk) -> None:
        assert_healthy(disk)
        repository = open_small(disk)
        assert stored(repository, snapshot) == world.models[snapshot.id]
        action(repository)
        repository = open_small(disk)
        assert stored(repository, snapshot) == world.models[snapshot.id]
        report = check(repository, read_data=True)
        assert report.ok and not report.notes
        if max_unused == 0:
            listed = {
                (blob.kind, blob.id)
                for info in repository.index.packs.values()
                for blob in info.blobs
            }
            assert len(listed) == sum(len(i.blobs) for i in repository.index.packs.values())
        # A backup finds everything in order too.
        again = back_up(repository, world.folder).snapshot
        assert stored(repository, repository.snapshot(again)) == world.now

    steps = crash_everywhere(before.copy(), action, judge)
    assert steps > (10 if max_unused == 0 else 5)


def test_crash_during_rebuild_index(world: World) -> None:
    def judge(disk: FakeDisk) -> None:
        assert_healthy(disk)
        repository = open_small(disk)
        for snapshot in repository.snapshots()[0]:
            assert stored(repository, snapshot) == world.models[snapshot.id]

    assert crash_everywhere(world.disk, rebuild_index, judge) > 5


def test_crash_during_password_change(world: World) -> None:
    def judge(disk: FakeDisk) -> None:
        opened = 0
        for password in (PASSWORD, "new"):
            try:
                repository = open_small(disk, password)
            except SnapVaultError:
                continue
            opened += 1
            for snapshot in repository.snapshots()[0]:
                assert stored(repository, snapshot) == world.models[snapshot.id]
        assert opened

    steps = crash_everywhere(world.disk, lambda r: r.change_password("new", CHEAP), judge)
    assert steps == 6


def test_crash_while_a_repository_is_created() -> None:
    def judge(disk: FakeDisk) -> None:
        if disk.list("keys"):
            Repository.open(disk, PASSWORD)
        else:
            new_repository(disk)  # can simply be tried again

    complete = FakeDisk()
    new_repository(complete)
    for step in range(1, len(complete.steps) + 1):
        for how in HOWS:
            disk = FakeDisk()
            disk.stop_at, disk.how = step, how
            with pytest.raises((Crash, SnapVaultError)):
                new_repository(disk)
            for left in survivors(disk):
                judge(left)


def test_a_full_disk_is_an_error_and_not_an_unreadable_file(world: World) -> None:
    disk = world.disk.copy()
    repository = open_small(disk)
    disk.stop_at, disk.how = 1, "error"
    with pytest.raises(SnapVaultError, match="No space left"):
        back_up(repository, world.folder)
    assert not disk.list("tmp")
