"""The few file operations a repository is built on.

They are this small on purpose. The crash tests replace this class with one that can stop after
any single call, or forget everything that was not yet synced, as a power cut does.
"""

from __future__ import annotations

import os
import random
import sys
import time
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from typing import Protocol

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl

_SLOTS = 1024  # how many can share the lock on Windows


class Disk(Protocol):
    """Paths are relative to the repository, with "/" between the parts."""

    def make_folder(self, path: str) -> None: ...

    def write(self, path: str, content: bytes) -> None:
        """Create a new file. It may be lost or cut short by a crash until it is synced."""

    def sync(self, path: str) -> None: ...

    def rename(self, source: str, target: str) -> None: ...

    def delete(self, path: str) -> None: ...

    def sync_folder(self, path: str) -> None:
        """Make creations, renames and deletions in this folder survive a power cut."""

    def read(self, path: str, offset: int = 0, length: int = -1) -> bytes: ...

    def list(self, path: str) -> dict[str, int]:
        """Names and sizes of the files in a folder. Empty if there is no such folder."""

    def try_lock(self, path: str, exclusive: bool) -> Callable[[], None] | None:
        """Take the lock and return the function that gives it back, or None if it is held."""


class LocalDisk:
    def __init__(self, root: str | Path) -> None:
        self.root = Path(root).absolute()

    def make_folder(self, path: str) -> None:
        (self.root / path).mkdir(mode=0o700, parents=True, exist_ok=True)

    def write(self, path: str, content: bytes) -> None:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        if sys.platform == "win32":
            flags |= os.O_BINARY
        with open(os.open(self.root / path, flags, 0o600), "wb", buffering=0) as file:
            view = memoryview(content)
            while view:
                view = view[file.write(view) :]

    def sync(self, path: str) -> None:
        with open(self.root / path, "r+b") as file:
            os.fsync(file.fileno())

    def rename(self, source: str, target: str) -> None:
        _patiently(lambda: os.replace(self.root / source, self.root / target))

    def delete(self, path: str) -> None:
        _patiently(lambda: os.unlink(self.root / path))

    def sync_folder(self, path: str) -> None:
        # Windows has no way to sync a folder. NTFS keeps a journal of such changes, in order.
        if sys.platform != "win32":
            handle = os.open(self.root / path, os.O_RDONLY)
            try:
                os.fsync(handle)
            finally:
                os.close(handle)

    def read(self, path: str, offset: int = 0, length: int = -1) -> bytes:
        with open(self.root / path, "rb", buffering=0) as file:
            if offset:
                file.seek(offset)
            if length < 0:
                return file.readall()
            parts = []
            while length > 0 and (part := file.read(length)):
                parts.append(part)
                length -= len(part)
            return b"".join(parts)

    def list(self, path: str) -> dict[str, int]:
        sizes = {}
        with suppress(FileNotFoundError), os.scandir(self.root / path) as found:
            for item in found:
                with suppress(FileNotFoundError):  # another process may have just deleted it
                    if item.is_file():
                        sizes[item.name] = item.stat().st_size
        return sizes

    def try_lock(self, path: str, exclusive: bool) -> Callable[[], None] | None:
        try:
            handle = os.open(self.root / path, os.O_RDWR | os.O_CREAT, 0o600)
        except OSError:  # a repository on read-only media can still be restored from
            handle = os.open(self.root / path, os.O_RDONLY)
        if _lock(handle, exclusive):
            return lambda: os.close(handle)  # closing gives the lock back
        os.close(handle)
        return None


if sys.platform == "win32":

    def _lock(handle: int, exclusive: bool) -> bool:
        # Python only offers exclusive locks on byte ranges here. Sharing: hold any one byte.
        # Exclusive: hold all of them.
        start = random.randrange(_SLOTS)
        places = [0] if exclusive else [(start + i) % _SLOTS for i in range(_SLOTS)]
        for place in places:
            os.lseek(handle, place, os.SEEK_SET)
            try:
                msvcrt.locking(handle, msvcrt.LK_NBLCK, _SLOTS if exclusive else 1)
                return True
            except OSError:
                continue
        return False

    def _patiently[T](action: Callable[[], T]) -> T:
        # A virus scanner or the search indexer may hold a new file for a moment.
        for pause in (0.01, 0.05, 0.2, 0.5, 1.0):
            try:
                return action()
            except PermissionError:
                time.sleep(pause)
        return action()

else:

    def _lock(handle: int, exclusive: bool) -> bool:
        try:
            fcntl.flock(handle, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            return False

    def _patiently[T](action: Callable[[], T]) -> T:
        return action()
