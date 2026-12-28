"""The format of stored files. No I/O here.

A pack holds many blobs. A blob is one chunk, compressed if that helps, then sealed.

    "SNAPPACK" | salt (32) | blob | blob | ... | sealed directory | its length (4)

The directory lists every blob, so an index can always be rebuilt from the packs alone. The other
files (index, snapshots) are one sealed part after the same kind of beginning. The name of every
file is its salt in hex: under any other name it does not open.
"""

from __future__ import annotations

import secrets
import struct
from collections.abc import Callable, Iterable
from typing import NamedTuple

import zstandard

from snapvault.crypto import SALT, TAG, Keys
from snapvault.errors import Damaged

DATA, TREE = 1, 2  # kinds of blobs
PLAIN, ZSTD = 0, 1  # codecs

HEAD = 8 + SALT
_ROW = struct.Struct("<BB32sIII")
_LENGTH = struct.Struct("<I")
_PACK = struct.Struct("<32sQI")
_BINDING = struct.Struct("<BBI32s")

BlobKey = tuple[int, bytes]  # kind and id


class Blob(NamedTuple):
    """Where a blob is inside its pack."""

    kind: int
    codec: int
    id: bytes
    offset: int
    stored: int
    raw: int

    @property
    def key(self) -> BlobKey:
        return (self.kind, self.id)

    @property
    def binding(self) -> bytes:
        return _BINDING.pack(self.kind, self.codec, self.raw, self.id)


class PackInfo(NamedTuple):
    size: int
    blobs: tuple[Blob, ...]


class PackBuilder:
    """Collects blobs in memory until the pack is written in one go."""

    def __init__(self, keys: Keys) -> None:
        salt = secrets.token_bytes(SALT)
        self.name = salt.hex()
        self._keys = keys
        self._cipher = keys.for_file("packs", salt)
        self._bytes = bytearray(b"SNAPPACK" + salt)
        self._squeeze = zstandard.ZstdCompressor(level=3)
        self.blobs: list[Blob] = []

    @property
    def size(self) -> int:
        return len(self._bytes)

    def add(self, kind: int, blob_id: bytes, data: bytes) -> Blob:
        body, codec = self._squeeze.compress(data), ZSTD
        if len(body) >= len(data):
            body, codec = data, PLAIN
        blob = Blob(kind, codec, blob_id, self.size, len(body) + TAG, len(data))
        self._bytes += self._cipher.seal(blob.offset, body, blob.binding)
        self.blobs.append(blob)
        return blob

    def finish(self) -> bytes:
        rows = b"".join(_ROW.pack(*blob) for blob in self.blobs)
        sealed = self._cipher.seal(self.size, rows, b"directory")
        return bytes(self._bytes) + sealed + _LENGTH.pack(len(sealed))


class PackReader:
    """Reads parts of a pack through `read(offset, length)`."""

    def __init__(self, keys: Keys, name: str, read: Callable[[int, int], bytes]) -> None:
        self._keys = keys
        self._read = read
        self._cipher = keys.for_file("packs", bytes.fromhex(name))
        self._name = name

    def blob(self, blob: Blob) -> bytes:
        body = self._cipher.open(blob.offset, self._read(blob.offset, blob.stored), blob.binding)
        if blob.codec == ZSTD:
            try:
                body = zstandard.ZstdDecompressor().decompress(body, max_output_size=blob.raw)
            except zstandard.ZstdError:
                raise Damaged("a chunk cannot be decompressed") from None
        # Sealing proves that these bytes were written here. This proves that they are the chunk
        # that was asked for, whatever went wrong in memory before they were sealed.
        if len(body) != blob.raw or self._keys.blob_id(blob.kind, body) != blob.id:
            raise Damaged("a chunk does not match its name")
        return body

    def directory(self, size: int) -> PackInfo:
        if size < HEAD + TAG + _LENGTH.size:
            raise Damaged("a pack is too short")
        if self._read(0, HEAD) != b"SNAPPACK" + bytes.fromhex(self._name):
            raise Damaged("a pack has a wrong beginning")
        (length,) = _LENGTH.unpack(self._read(size - _LENGTH.size, _LENGTH.size))
        start = size - _LENGTH.size - length
        if start < HEAD:
            raise Damaged("a pack has a wrong directory length")
        rows = self._cipher.open(start, self._read(start, length), b"directory")
        blobs = tuple(Blob(*row) for row in _ROW.iter_unpack(rows))
        place = HEAD
        for blob in blobs:
            if blob.offset != place:
                raise Damaged("a pack directory has a gap")
            place += blob.stored
        if place != start:
            raise Damaged("a pack directory does not cover the pack")
        return PackInfo(size, blobs)


def seal_file(keys: Keys, area: str, content: bytes) -> tuple[str, bytes]:
    """Name and bytes of a file that is one sealed part."""
    salt = secrets.token_bytes(SALT)
    head = b"SNAPFILE" + salt
    return salt.hex(), head + keys.for_file(area, salt).seal(HEAD, content, head)


def open_file(keys: Keys, area: str, name: str, content: bytes) -> bytes:
    head = b"SNAPFILE" + bytes.fromhex(name)
    if content[:HEAD] != head:
        raise Damaged("the file has a wrong beginning")
    return keys.for_file(area, bytes.fromhex(name)).open(HEAD, content[HEAD:], head)


def encode_index(packs: Iterable[tuple[str, PackInfo]]) -> bytes:
    parts = []
    for name, info in packs:
        parts.append(_PACK.pack(bytes.fromhex(name), info.size, len(info.blobs)))
        parts += [_ROW.pack(*blob) for blob in info.blobs]
    return b"".join(parts)


def decode_index(content: bytes) -> dict[str, PackInfo]:
    packs = {}
    at = 0
    try:
        while at < len(content):
            name, size, count = _PACK.unpack_from(content, at)
            at += _PACK.size
            end = at + count * _ROW.size
            rows = _ROW.iter_unpack(content[at:end])
            packs[name.hex()] = PackInfo(size, tuple(Blob(*row) for row in rows))
            at = end
    except struct.error:
        raise Damaged("an index file cannot be parsed") from None
    return packs
