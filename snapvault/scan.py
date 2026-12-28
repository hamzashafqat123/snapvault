"""Look at the files of the user: what is there, and did it change since last time?"""

from __future__ import annotations

import io
import os
import stat
import sys
from collections.abc import Callable

from snapvault.tree import Entry

# Two writes closer together than the clock of a file system can tell apart leave the same time.
# FAT is the worst with 2 seconds. A file that was this fresh when it was read is read again.
FRESH_NS = 2_000_000_000


def native(path: str) -> str:
    """The absolute path, on Windows in the form that allows more than 260 characters."""
    path = os.path.abspath(path)
    if sys.platform == "win32" and not path.startswith("\\\\?\\"):
        if path.startswith("\\\\"):
            return "\\\\?\\UNC\\" + path[2:]
        return "\\\\?\\" + path
    return path


def identity(info: os.stat_result) -> tuple[int, int]:
    """File number, and the time that is hardest to fake.

    On Linux and macOS that is ctime: it moves with every change and no program can set it back.
    Windows only offers the creation time here, which does not move when the content changes.
    """
    if sys.platform == "win32":
        return info.st_ino, info.st_birthtime_ns
    return info.st_ino, info.st_ctime_ns


def looks_unchanged(before: Entry | None, info: os.stat_result, read_at: int) -> bool:
    """Whether a file still has the content that was stored when a backup began at `read_at`."""
    if before is None or before.changing:
        return False
    newest = info.st_mtime_ns
    if sys.platform != "win32":
        newest = max(newest, info.st_ctime_ns)
    return (
        before.size == info.st_size
        and before.mtime_ns == info.st_mtime_ns
        and before.identity == identity(info)
        and newest < read_at - FRESH_NS
    )


def is_link(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode)


def odd_kind(info: os.stat_result) -> str | None:
    """Why this is neither a file nor a folder nor a link, or None if it is one of them."""
    if sys.platform == "win32":
        if info.st_reparse_tag == stat.IO_REPARSE_TAG_MOUNT_POINT:
            return "a junction or mount point"
    mode = info.st_mode
    if stat.S_ISREG(mode) or stat.S_ISDIR(mode) or stat.S_ISLNK(mode):
        return None
    if stat.S_ISFIFO(mode):
        return "a named pipe"
    if stat.S_ISSOCK(mode):
        return "a socket"
    return "a device or something else that is not a file"


class _UpTo:
    """Reads no further than the size a file had at first. A log may grow as fast as we read."""

    def __init__(self, file: io.FileIO, size: int) -> None:
        self.file = file
        self.left = size

    def read(self, length: int) -> bytes:
        block = self.file.read(min(length, self.left))
        self.left -= len(block)
        return block


def read_steadily[T](
    path: str, consume: Callable[[Callable[[int], bytes]], T], attempts: int = 3
) -> tuple[T, os.stat_result, bool]:
    """Read a file, again if it changed meanwhile. Returns the result, its data and "steady"."""
    flags = os.O_RDONLY
    if sys.platform == "win32":
        flags |= os.O_BINARY | os.O_SEQUENTIAL
    else:
        # The file may have been swapped for a link or a pipe since we looked.
        flags |= os.O_NOFOLLOW | os.O_NONBLOCK
    while True:
        with open(os.open(path, flags), "rb", buffering=0) as file:
            before = os.fstat(file.fileno())
            if not stat.S_ISREG(before.st_mode):
                raise OSError("it is no longer a file")
            part = _UpTo(file, before.st_size)
            result = consume(part.read)
            after = os.fstat(file.fileno())
        attempts -= 1
        steady = (
            part.left == 0
            and (before.st_size, before.st_mtime_ns) == (after.st_size, after.st_mtime_ns)
            and identity(before) == identity(after)
        )
        if steady or attempts == 0:
            return result, before, steady
