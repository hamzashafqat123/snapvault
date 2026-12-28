"""A disk that can fail anywhere, and simple models to compare with."""

from __future__ import annotations

import errno
import os
import random
import stat
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from snapvault.chunker import ChunkSizes
from snapvault.crypto import ScryptCost
from snapvault.disk import Disk
from snapvault.packs import DATA
from snapvault.repository import Repository, Snapshot
from snapvault.tree import FILE, FOLDER, Entry

CHEAP = ScryptCost(n=2, r=1, p=1)  # only for tests: opening is almost free
TINY = ChunkSizes(smallest=64, normal=256, largest=1024)
PASSWORD = "correct horse"

CLOCK = 100 if sys.platform == "win32" else 1


class Crash(BaseException):
    """The process is gone. Not an Exception, so no handler can carry on."""


@dataclass
class _File:
    content: bytes
    synced: bool = False


class FakeDisk:
    """A disk in memory that knows what would survive.

    Step `stop_at` is the last one: with "before" it does not happen, with "torn" half of a write
    happens, with "after" it is complete. With "error" the disk is full from that step on, but
    the program lives and may clean up.
    """

    def __init__(self) -> None:
        self.files: dict[str, _File] = {}
        self.safe: dict[str, _File] = {}  # names that survive a power cut
        self.unsafe: list[tuple[str, str, _File | None]] = []  # folder, path, new file or None
        self.steps: list[str] = []
        self.stop_at = 0
        self.how = ""
        self.stopped = False
        self.holders: list[bool] = []

    # What the repository uses

    def make_folder(self, path: str) -> None:
        pass

    def write(self, path: str, content: bytes) -> None:
        assert path not in self.files
        half = content[: len(content) // 2]
        self._do("write", lambda: self._create(path, content), lambda: self._create(path, half))

    def sync(self, path: str) -> None:
        self._do("sync", lambda: setattr(self.files[path], "synced", True))

    def rename(self, source: str, target: str) -> None:
        def act() -> None:
            file = self.files.pop(source)
            self.files[target] = file
            self._change(target, file)
            self._change(source, None)

        assert target not in self.files
        self._do("rename", act)

    def delete(self, path: str) -> None:
        def act() -> None:
            del self.files[path]
            self._change(path, None)

        if path not in self.files:
            raise FileNotFoundError(errno.ENOENT, "no such file", path)
        self._do("delete", act)

    def sync_folder(self, path: str) -> None:
        def act() -> None:
            for folder, name, file in self.unsafe:
                if folder == path:
                    self._settle(self.safe, name, file)
            self.unsafe = [change for change in self.unsafe if change[0] != path]

        self._do("sync_folder", act)

    def read(self, path: str, offset: int = 0, length: int = -1) -> bytes:
        if path not in self.files:
            raise FileNotFoundError(errno.ENOENT, "no such file", path)
        content = self.files[path].content
        return content[offset:] if length < 0 else content[offset : offset + length]

    def list(self, path: str) -> dict[str, int]:
        start = path + "/"
        return {
            name[len(start) :]: len(file.content)
            for name, file in self.files.items()
            if name.startswith(start)
        }

    def try_lock(self, path: str, exclusive: bool) -> Callable[[], None] | None:
        if self.holders and (exclusive or True in self.holders):
            return None
        self.holders.append(exclusive)
        return lambda: self.holders.remove(exclusive)

    # What the tests use

    def copy(self) -> FakeDisk:
        """The same after a clean shutdown: everything is safe."""
        disk = FakeDisk()
        disk.files = {name: _File(file.content, True) for name, file in self.files.items()}
        disk.safe = dict(disk.files)
        return disk

    def after_power_cut(self, rng: random.Random | None) -> FakeDisk:
        """What is left. Without `rng` everything that was not synced is lost, else some of it."""
        names = dict(self.safe)
        for _, name, file in self.unsafe:
            if rng and rng.random() < 0.5:
                self._settle(names, name, file)
        disk = FakeDisk()
        for name, file in names.items():
            content = file.content
            if not file.synced:
                content = content[: rng.randint(0, len(content))] if rng else b""
            disk.files[name] = _File(content, True)
        disk.safe = dict(disk.files)
        return disk

    def _do(
        self, what: str, act: Callable[[], None], half: Callable[[], None] | None = None
    ) -> None:
        if self.stopped:
            if self.how == "error" and what == "delete":
                return act()
            raise self._failure()
        self.steps.append(what)
        self.stopped = len(self.steps) == self.stop_at
        if not self.stopped:
            return act()
        if self.how == "after":
            act()
        elif half and self.how in ("torn", "error"):
            half()
        raise self._failure()

    def _failure(self) -> BaseException:
        if self.how == "error":
            return OSError(errno.ENOSPC, "No space left on device")
        return Crash()

    def _create(self, path: str, content: bytes) -> None:
        self.files[path] = _File(content)
        self._change(path, self.files[path])

    def _change(self, path: str, file: _File | None) -> None:
        self.unsafe.append((path.partition("/")[0], path, file))

    @staticmethod
    def _settle(names: dict[str, _File], path: str, file: _File | None) -> None:
        if file:
            names[path] = file
        else:
            names.pop(path, None)


def new_repository(disk: Disk, sizes: ChunkSizes = TINY) -> Repository:
    return Repository.create(disk, PASSWORD, sizes, CHEAP)


def reopen(disk: Disk) -> Repository:
    return Repository.open(disk, PASSWORD)


def in_an_hour() -> int:
    """A clock that is ahead, so that files made just now count as old and are not read twice."""
    return time.time_ns() + 3600 * 10**9


# path -> kind, content or target, mode, time
Model = dict[str, tuple[str, bytes | str, int, int]]


def look_at(folder: Path) -> Model:
    """What is in a real folder, seen without any code of SnapVault."""
    found: Model = {}

    def visit(path: str, shown: str) -> None:
        for name in os.listdir(path):
            here, where = os.path.join(path, name), f"{shown}{name}"
            info = os.lstat(here)
            time_ns = info.st_mtime_ns // CLOCK
            mode = info.st_mode & 0o777
            if stat.S_ISLNK(info.st_mode):
                found[where] = ("link", os.readlink(here), 0, 0)
            elif stat.S_ISDIR(info.st_mode):
                found[where] = ("folder", b"", mode, time_ns)
                visit(here, f"{where}/")
            else:
                with open(here, "rb") as file:
                    found[where] = ("file", file.read(), mode, time_ns)

    text = str(folder.absolute())
    long = sys.platform == "win32" and not text.startswith("\\\\?\\")
    visit(f"\\\\?\\{text}" if long else text, "")
    return found


def stored(repository: Repository, snapshot: Snapshot) -> Model:
    """What a snapshot holds, read back through the same checked functions as a restore uses."""
    found: Model = {}

    def visit(folder: Entry, shown: str) -> None:
        for entry in repository.read_folder(folder):
            where = f"{shown}{entry.name}"
            time_ns = entry.mtime_ns // CLOCK
            if entry.kind == FOLDER:
                found[where] = ("folder", b"", entry.mode, time_ns)
                visit(entry, f"{where}/")
            elif entry.kind == FILE:
                content = b"".join(repository.read_blob(DATA, part) for part in entry.content)
                assert len(content) == entry.size
                found[where] = ("file", content, entry.mode, time_ns)
            else:
                found[where] = ("link", entry.target, 0, 0)

    repository.load_index()
    visit(snapshot.root, "")
    return found


def write(folder: Path, files: dict[str, bytes]) -> Path:
    for name, content in files.items():
        path = folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    return folder
