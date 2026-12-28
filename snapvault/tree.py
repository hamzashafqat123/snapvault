"""Folders as data: one line of JSON per entry, sorted by name.

The listing of a folder is a byte stream like any file. It goes through the chunker too, so one
new file in a folder of 100,000 stores one new piece of the listing and not all of it.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from snapvault.errors import Damaged

FILE, FOLDER, LINK = "file", "folder", "link"
MAX_DEPTH = 200


@dataclass(frozen=True)
class Entry:
    name: str
    kind: str
    mode: int  # permission bits only
    mtime_ns: int
    size: int = 0
    content: tuple[bytes, ...] = ()  # chunks of a file, or of the listing of a folder
    target: str = ""  # of a link
    to_folder: bool = False  # Windows needs to know what a link points to
    identity: tuple[int, int] = (0, 0)  # see `scan.identity`
    changing: bool = False  # it did not stay still while it was read

    def encode(self) -> dict[str, Any]:
        row: dict[str, Any] = {
            "name": self.name,
            "kind": self.kind,
            "mode": self.mode,
            "mtime": self.mtime_ns,
        }
        if self.kind == LINK:
            row |= {"target": self.target, "to_folder": self.to_folder}
        else:
            row["content"] = [part.hex() for part in self.content]
        if self.kind == FILE:
            row |= {"size": self.size, "identity": self.identity}
        if self.changing:
            row["changing"] = True
        return row

    @staticmethod
    def decode(row: dict[str, Any]) -> Entry:
        try:
            inode, stamp = row.get("identity", (0, 0))
            entry = Entry(
                name=row["name"],
                kind=row["kind"],
                mode=int(row["mode"]) & 0o777,
                mtime_ns=int(row["mtime"]),
                size=int(row.get("size", 0)),
                content=tuple(bytes.fromhex(part) for part in row.get("content", ())),
                target=row.get("target", ""),
                to_folder=bool(row.get("to_folder", False)),
                identity=(int(inode), int(stamp)),
                changing=bool(row.get("changing", False)),
            )
        except (KeyError, TypeError, ValueError, AttributeError):
            raise Damaged("a folder listing has a broken entry") from None
        if entry.kind not in (FILE, FOLDER, LINK) or not isinstance(entry.name, str):
            raise Damaged("a folder listing has an unknown kind of entry")
        return entry


def encode_folder(entries: Iterable[Entry]) -> bytes:
    # Escaped to ASCII: names that are not valid Unicode, which both Linux and Windows allow,
    # survive as lone surrogates.
    lines = [json.dumps(entry.encode(), separators=(",", ":")) for entry in entries]
    return "".join(line + "\n" for line in lines).encode("ascii")


def decode_folder(content: bytes) -> list[Entry]:
    """Parse and distrust. A listing with a repeated or odd name could lead a restore elsewhere."""
    try:
        entries = [Entry.decode(json.loads(line)) for line in content.splitlines()]
    except ValueError:
        raise Damaged("a folder listing cannot be parsed") from None
    before = ""
    for entry in entries:
        if entry.name in ("", ".", "..") or "/" in entry.name or "\0" in entry.name:
            raise Damaged(f"a folder listing has an impossible name: {entry.name!r}")
        if entry.name <= before:
            raise Damaged(f"a folder listing has a repeated or unsorted name: {entry.name!r}")
        before = entry.name
    return entries
