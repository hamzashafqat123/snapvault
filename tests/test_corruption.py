"""Damage a small repository everywhere. Wrong bytes must never come back without an error."""

from __future__ import annotations

import itertools
import random
from collections.abc import Iterator
from pathlib import Path

import pytest

from snapvault.backup import back_up
from snapvault.check import check
from snapvault.chunker import ChunkSizes
from snapvault.errors import SnapVaultError
from snapvault.prune import prune, rebuild_index
from snapvault.repository import Repository
from snapvault.restore import restore
from tests.support import FakeDisk, Model, look_at, new_repository, reopen, stored, write

FILES = {
    "text": b"some text that compresses well " * 20,
    "sub/noise": random.Random(1).randbytes(90),
    "sub/empty": b"",
}


class Vault:
    def __init__(self, folder: Path) -> None:
        self.disk = FakeDisk()
        repository = new_repository(self.disk)
        self.models: dict[str, Model] = {}
        for change in ({}, {"sub/noise": b"now readable"}):
            write(folder, FILES | change)
            self.models[back_up(repository, folder).snapshot] = look_at(folder)

    def damaged(self, path: str, content: bytes) -> FakeDisk:
        disk = self.disk.copy()
        disk.files[path].content = content
        return disk


@pytest.fixture(scope="module")
def vault(tmp_path_factory: pytest.TempPathFactory) -> Vault:
    return Vault(tmp_path_factory.mktemp("damage") / "files")


def is_noticed_when_reading(vault: Vault, disk: FakeDisk) -> bool:
    """Read all snapshots. Anything that is returned has to be right."""
    noticed = False
    try:
        repository = reopen(disk)
        found, problems = repository.snapshots()
    except SnapVaultError:
        return True
    noticed = bool(problems)
    for snapshot in found:
        try:
            assert stored(repository, snapshot) == vault.models[snapshot.id]
        except SnapVaultError:
            noticed = True
    return noticed


def is_found_by_check(disk: FakeDisk) -> bool:
    try:
        return not check(reopen(disk), read_data=True).ok
    except SnapVaultError:
        return True


def every_flip(vault: Vault) -> Iterator[tuple[str, int, bytes]]:
    for path, file in vault.disk.files.items():
        for at in range(len(file.content)):
            changed = bytearray(file.content)
            changed[at] ^= 1 << (at % 8)
            yield path, at, bytes(changed)


def test_every_flipped_bit_is_found(vault: Vault) -> None:
    tried = 0
    for path, at, content in every_flip(vault):
        disk = vault.damaged(path, content)
        assert is_found_by_check(disk), (path, at)
        is_noticed_when_reading(vault, disk)
        tried += 1
    assert tried == sum(len(file.content) for file in vault.disk.files.values()) > 3000


def test_every_cut_is_found(vault: Vault) -> None:
    for path, file in vault.disk.files.items():
        for length in range(len(file.content)):
            disk = vault.damaged(path, file.content[:length])
            assert is_found_by_check(disk), (path, length)
            is_noticed_when_reading(vault, disk)


def test_added_bytes_are_found(vault: Vault) -> None:
    for path, file in vault.disk.files.items():
        assert is_found_by_check(vault.damaged(path, file.content + b"\0")), path


def test_every_swap_of_neighbours_is_found(vault: Vault) -> None:
    for path, file in vault.disk.files.items():
        for at in range(len(file.content) - 1):
            changed = bytearray(file.content)
            changed[at], changed[at + 1] = changed[at + 1], changed[at]
            if changed == file.content:
                continue
            disk = vault.damaged(path, bytes(changed))
            assert is_found_by_check(disk), (path, at)
            is_noticed_when_reading(vault, disk)


def test_swapped_blobs_are_found(vault: Vault) -> None:
    """Both blobs are genuine and only stand in each other's place."""
    repository = reopen(vault.disk)
    repository.load_index()
    everything = [(name, b) for name, info in repository.index.packs.items() for b in info.blobs]
    swaps = 0
    for (pack, one), (other, two) in itertools.combinations(everything, 2):
        length = min(one.stored, two.stored)
        disk = vault.disk.copy()
        first, second = disk.files[f"packs/{pack}"], disk.files[f"packs/{other}"]
        a = first.content[one.offset : one.offset + length]
        b = second.content[two.offset : two.offset + length]
        for file, at, new in ((first, one.offset, b), (second, two.offset, a)):
            file.content = file.content[:at] + new + file.content[at + length :]
        assert is_found_by_check(disk)
        assert is_noticed_when_reading(vault, disk)
        swaps += 1
    assert swaps > 10


def test_swapped_and_missing_files_are_found(vault: Vault) -> None:
    for one, two in itertools.permutations(vault.disk.files, 2):
        disk = vault.damaged(one, vault.disk.files[two].content)
        assert is_found_by_check(disk), (one, two)
        is_noticed_when_reading(vault, disk)
    for path in vault.disk.files:
        disk = vault.disk.copy()
        del disk.files[path]
        assert is_noticed_when_reading(vault, disk) or path.startswith("snapshots/")


def test_restores_from_a_damaged_repository(vault: Vault, tmp_path: Path) -> None:
    """The same on a real disk: a restored file is right, or it is reported and not there."""
    flips = [flip for flip in every_flip(vault) if flip[0].startswith(("packs/", "index/"))]
    loud = 0
    for number, (path, _, content) in enumerate(flips[::23]):
        repository = reopen(vault.damaged(path, content))
        for snapshot in repository.snapshots()[0]:
            target = tmp_path / f"{number}-{snapshot.short}"
            model = vault.models[snapshot.id]
            try:
                report = restore(repository, snapshot, target)
            except SnapVaultError:
                loud += 1
                continue
            there = look_at(target)
            assert all(there[name][:2] == model[name][:2] for name in there)
            missing = {name for name in model if name not in there}
            named = {problem.where for problem in report.problems}
            assert all(name in named or f"{name.split('/')[0]}" in named for name in missing)
            loud += bool(named)
    assert loud > 20


def test_prune_refuses_to_work_on_damaged_snapshots(vault: Vault) -> None:
    for path, file in vault.disk.files.items():
        if path.startswith("packs/"):
            continue
        disk = vault.damaged(path, file.content[:-1])
        packs = disk.list("packs")
        with pytest.raises(SnapVaultError):
            prune(reopen(disk), max_unused=0)
        assert disk.list("packs") == packs


def test_prune_never_drops_a_chunk_it_could_not_copy(vault: Vault) -> None:
    for path in vault.disk.files:
        if not path.startswith("packs/"):
            continue
        for lost in (True, False):
            disk = vault.disk.copy()
            repository = reopen(disk)
            repository.delete_snapshots([repository.snapshots()[0][0].id])
            if lost:
                del disk.files[path]
            else:
                content = bytearray(disk.files[path].content)
                content[60] ^= 1  # inside the first chunk
                disk.files[path].content = bytes(content)
            before = set(disk.files)
            try:
                prune(repository, max_unused=0)
            except SnapVaultError:
                assert before <= set(disk.files)
            else:
                # Either the chunk was not needed any more, or its pack was not touched.
                snapshot = repository.snapshots()[0][0]
                if path not in disk.files:
                    assert stored(reopen(disk), snapshot) == vault.models[snapshot.id]


@pytest.mark.parametrize("left", [None, 0, -1])
def test_prune_gives_up_when_file_content_is_missing(tmp_path: Path, left: int | None) -> None:
    """All listings can be read, but a pack with only file content is gone or cut short."""
    disk = FakeDisk()
    repository = new_repository(disk, ChunkSizes())
    folder = write(tmp_path / "files", {"a": b"a" * 500})
    first = back_up(repository, folder).snapshot
    (path,) = (name for name in disk.files if name.startswith("packs/"))
    back_up(repository, write(folder, {"b": b"b"}))
    repository.delete_snapshots([first])
    if left is None:
        del disk.files[path]
    else:
        disk.files[path].content = disk.files[path].content[:left]
    before = set(disk.files)
    with pytest.raises(SnapVaultError, match="missing, so nothing was removed"):
        prune(reopen(disk), max_unused=0)
    assert set(disk.files) == before


def test_the_next_backup_repairs_what_the_files_still_have(tmp_path: Path) -> None:
    disk = FakeDisk()
    repository = new_repository(disk)
    folder = write(tmp_path / "files", {"a": random.Random(2).randbytes(3000), "b": b"b" * 400})
    first = back_up(repository, folder)
    model = look_at(folder)
    (path,) = (name for name in disk.files if name.startswith("packs/"))
    content = bytearray(disk.files[path].content)
    content[100] ^= 4
    disk.files[path].content = bytes(content)

    report = check(repository, read_data=True)
    assert [problem.where for problem in report.affected] == [f"{first.snapshot[:12]}:a"]
    assert len(rebuild_index(repository, read_data=True).problems) == 1
    assert check(repository).affected
    back_up(repository, folder)
    assert check(repository, read_data=True).ok
    assert stored(reopen(disk), repository.snapshot(first.snapshot)) == model


def test_the_index_can_be_rebuilt_from_the_packs(vault: Vault) -> None:
    disk = vault.disk.copy()
    before = reopen(disk)
    before.load_index()
    for name in list(disk.list("index")):
        del disk.files[f"index/{name}"]
    with pytest.raises(SnapVaultError, match="missing from the index"):
        stored(reopen(disk), before.snapshots()[0][0])
    report = rebuild_index(reopen(disk))
    assert not report.problems
    after: Repository = reopen(disk)
    after.load_index()
    assert after.index.packs == before.index.packs
    assert not is_noticed_when_reading(vault, disk)
