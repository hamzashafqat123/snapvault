from __future__ import annotations

import os
import random
import sys
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from snapvault import scan
from snapvault.backup import back_up
from snapvault.chunker import ChunkSizes
from snapvault.disk import LocalDisk
from snapvault.errors import Damaged, Refused
from snapvault.repository import BlobWriter, Repository
from snapvault.restore import restore
from tests.support import FakeDisk, in_an_hour, look_at, new_repository, stored, write

if sys.platform == "win32":
    import msvcrt


@pytest.fixture
def repository() -> Repository:
    return new_repository(FakeDisk())


def test_unchanged_files_are_not_read(
    repository: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = write(tmp_path / "files", {"a": b"a" * 500, "b": b"b", "sub/c": b"c"})
    back_up(repository, folder, clock=in_an_hour)
    read: list[str] = []
    real = scan.read_steadily

    def spy(path: str, consume: Callable[..., object]) -> object:
        read.append(os.path.basename(path))
        return real(path, consume)

    monkeypatch.setattr(scan, "read_steadily", spy)
    report = back_up(repository, folder, clock=in_an_hour)
    assert (read, report.unchanged, report.new_chunks) == ([], 3, 0)
    write(folder, {"b": b"longer"})
    report = back_up(repository, folder, clock=in_an_hour)
    assert (read, report.unchanged) == (["b"], 2)
    assert stored(repository, repository.snapshot(report.snapshot)) == look_at(folder)
    read.clear()
    assert back_up(repository, folder, clock=in_an_hour, reread=True).unchanged == 0
    assert sorted(read) == ["a", "b", "c"]


def test_a_fresh_file_is_read_again(repository: Repository, tmp_path: Path) -> None:
    """Two edits within one tick of the clock leave the same size and time."""
    folder = write(tmp_path / "files", {"a": b"first"})
    path = folder / "a"
    info = path.stat()
    back_up(repository, folder, clock=lambda: info.st_mtime_ns + 10**9)
    with open(path, "r+b") as file:  # keeps its number and creation time
        file.write(b"other")
    os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))
    report = back_up(repository, folder)
    assert report.unchanged == 0
    assert stored(repository, repository.snapshot(report.snapshot))["a"][1] == b"other"


def test_a_replaced_file_with_the_same_size_and_time_is_noticed(
    repository: Repository, tmp_path: Path
) -> None:
    folder = write(tmp_path / "files", {"a": b"first"})
    write(tmp_path, {"new": b"other"})
    old = 1_000_000_000 * 10**9
    os.utime(folder / "a", ns=(old, old))
    os.utime(tmp_path / "new", ns=(old, old))
    back_up(repository, folder, clock=in_an_hour)
    os.replace(tmp_path / "new", folder / "a")
    report = back_up(repository, folder, clock=in_an_hour)
    assert stored(repository, repository.snapshot(report.snapshot))["a"][1] == b"other"


def test_a_rewritten_file_with_its_old_time(repository: Repository, tmp_path: Path) -> None:
    """The documented blind spot: ctime catches this on Linux, Windows has nothing like it."""
    folder = write(tmp_path / "files", {"a": b"first"})
    path = folder / "a"
    old = 1_000_000_000 * 10**9
    os.utime(path, ns=(old, old))
    before = path.stat()
    back_up(repository, folder, clock=in_an_hour)
    while True:  # until the clock of the file system has moved on
        with open(path, "r+b") as file:
            file.write(b"other")
        os.utime(path, ns=(old, old))
        if sys.platform == "win32" or path.stat().st_ctime_ns != before.st_ctime_ns:
            break
        time.sleep(0.001)
    fast = back_up(repository, folder, clock=in_an_hour)
    full = back_up(repository, folder, clock=in_an_hour, reread=True)
    seen = [
        stored(repository, repository.snapshot(report.snapshot))["a"][1] for report in (fast, full)
    ]
    assert seen == [b"first" if sys.platform == "win32" else b"other", b"other"]


class Restless:
    """Makes a file change each time a part of it has been read."""

    def __init__(self, path: Path, times: int, monkeypatch: pytest.MonkeyPatch) -> None:
        self.path, self.left = path, times
        real = BlobWriter.store

        def store(
            writer: BlobWriter, kind: int, read: Callable[[int], bytes]
        ) -> tuple[tuple[bytes, ...], int]:
            def slowly(length: int) -> bytes:
                block = read(min(length, 1000))
                if block and self.left:
                    self.left -= 1
                    with open(path, "ab") as file:
                        file.write(b"more")
                return block

            return real(writer, kind, slowly)

        monkeypatch.setattr(BlobWriter, "store", store)


def test_a_file_that_changes_once_is_read_again(
    repository: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = write(tmp_path / "files", {"log": b"line\n" * 500})
    Restless(folder / "log", 1, monkeypatch)
    report = back_up(repository, folder)
    assert not report.problems
    assert stored(repository, repository.snapshot(report.snapshot)) == look_at(folder)


def test_a_file_that_never_holds_still_is_reported(
    repository: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = write(tmp_path / "files", {"log": b"line\n" * 500, "calm": b"calm"})
    restless = Restless(folder / "log", 50, monkeypatch)
    report = back_up(repository, folder, clock=in_an_hour)
    assert [problem.where for problem in report.problems] == ["log"]
    snapshot = repository.snapshot(report.snapshot)
    assert snapshot.problems == tuple(report.problems)
    assert not restore(repository, snapshot, tmp_path / "out").problems
    assert (tmp_path / "out" / "log").read_bytes().startswith(b"line\n" * 500)
    # It is never taken for unchanged, whatever its time says.
    restless.left = 0
    assert back_up(repository, folder, clock=in_an_hour).unchanged == 1


def test_unreadable_files_are_reported_and_the_rest_is_stored(
    repository: Repository, tmp_path: Path
) -> None:
    folder = write(tmp_path / "files", {"locked": b"x" * 100, "open": b"o", "z/last": b"z"})
    path = folder / "locked"
    if sys.platform == "win32":
        with open(path, "r+b") as file:  # locks bytes against everyone else
            msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 100)
            report = back_up(repository, folder)
            file.seek(0)
            msvcrt.locking(file.fileno(), msvcrt.LK_UNLCK, 100)
    else:
        if os.geteuid() == 0:
            pytest.skip("root can read everything")
        path.chmod(0)
        report = back_up(repository, folder)
        path.chmod(0o600)
    assert [(p.where, p.why) for p in report.problems] == [("locked", "Permission denied")]
    model = look_at(folder)
    del model["locked"]
    assert stored(repository, repository.snapshot(report.snapshot)) == model


@pytest.mark.skipif(sys.platform == "win32", reason="Windows has no named pipes in folders")
def test_pipes_do_not_block_a_backup(repository: Repository, tmp_path: Path) -> None:
    folder = write(tmp_path / "files", {"a": b"a"})
    if sys.platform != "win32":
        os.mkfifo(folder / "pipe")
    report = back_up(repository, folder)
    assert [tuple(skip) for skip in report.skipped] == [("pipe", "a named pipe")]
    assert report.files == 1 and not report.problems


def test_the_repository_does_not_back_up_itself(tmp_path: Path) -> None:
    folder = write(tmp_path / "files", {"a": b"a"})
    disk = LocalDisk(folder / "repo")
    disk.make_folder(".")
    report = back_up(new_repository(disk), folder)
    assert [skip.where for skip in report.skipped] == ["repo"]
    assert report.files == 1


def test_many_small_files_store_one_piece_of_the_listing_each_time(
    repository: Repository, tmp_path: Path
) -> None:
    folder = write(tmp_path / "files", {f"{i:04}": b"%d" % i for i in range(1500)})
    first = back_up(repository, folder, clock=in_an_hour)
    write(folder, {"0700-new": b"new"})
    second = back_up(repository, folder, clock=in_an_hour)
    assert (first.files, second.unchanged) == (1500, 1500)
    assert second.new_bytes < first.new_bytes / 50
    assert stored(repository, repository.snapshot(second.snapshot)) == look_at(folder)


def test_deep_and_long_paths(repository: Repository, tmp_path: Path) -> None:
    folder = tmp_path / "files"
    deep = scan.native(str(folder))
    for _ in range(12):
        deep = os.path.join(deep, "d" * 50)
    os.makedirs(deep)
    with open(os.path.join(deep, "f" * 200), "wb") as file:
        file.write(b"far down")
    report = back_up(repository, folder)
    assert (report.files, report.folders, report.problems) == (1, 13, [])
    restore(repository, repository.snapshot("latest"), tmp_path / "out")
    assert look_at(tmp_path / "out") == look_at(folder)


def test_random_data_is_stored_with_little_overhead(tmp_path: Path) -> None:
    repository = new_repository(FakeDisk(), ChunkSizes(2048, 8192, 32768))
    write(tmp_path / "files", {"a": random.Random(1).randbytes(100_000), "b": b"b" * 100_000})
    report = back_up(repository, tmp_path / "files")
    assert report.new_bytes < report.size
    assert report.stored_bytes < 102_000


def test_links_are_stored_and_not_followed(repository: Repository, tmp_path: Path) -> None:
    folder = write(tmp_path / "files", {"a": b"a", "sub/b": b"b"})
    write(tmp_path, {"outside/secret": b"secret"})
    try:
        os.symlink("a", folder / "to-file")
        os.symlink(tmp_path / "outside", folder / "to-folder", target_is_directory=True)
        os.symlink("nowhere", folder / "broken")
    except OSError:
        pytest.skip("this Windows account may not create links")
    report = back_up(repository, folder)
    assert (report.files, report.links) == (2, 3)
    assert not restore(repository, repository.snapshot("latest"), tmp_path / "out").problems
    assert look_at(tmp_path / "out") == look_at(folder)


def test_a_missing_source_makes_no_snapshot(repository: Repository, tmp_path: Path) -> None:
    write(tmp_path, {"file": b""})
    for bad in ("nothing", "file"):
        with pytest.raises(Refused):
            back_up(repository, tmp_path / bad)
    assert repository.snapshots() == ([], [])


def test_a_pack_that_vanishes_during_the_backup_is_noticed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    disk = FakeDisk()
    repository = new_repository(disk)
    folder = write(tmp_path / "files", {"a": b"a" * 5000})
    back_up(repository, folder, clock=in_an_hour)
    real = scan.looks_unchanged

    def vanish(*arguments: object) -> bool:
        for name in [name for name in disk.files if name.startswith("packs/")]:
            del disk.files[name]
        return real(*arguments)  # type: ignore[arg-type]

    monkeypatch.setattr(scan, "looks_unchanged", vanish)
    with pytest.raises(Damaged, match="disappeared"):
        back_up(repository, folder, clock=in_an_hour)
    assert len(repository.snapshots()[0]) == 1
