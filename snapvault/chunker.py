"""Cut a byte stream into chunks at places chosen by the content.

A cut depends only on the last 32 bytes before it and on the distance to the previous cut. After an
insertion the old cuts are therefore found again a little later, and the chunks between them are
the same as before.

The rolling hash is Gear, and the two thresholds are the "normalized chunking" of FastCDC:

    hash = (hash << 1) + GEAR[byte]     modulo 2**32

Each step shifts older bytes one bit further out, so after 32 steps a byte has no influence. That
makes the hash a plain sum over a window of 32 bytes, and a sum can be built by doubling:

    H1[i]  = GEAR[byte i]
    H2n[i] = Hn[i] + (Hn[i - n] << n)

Five doublings give the full window for a whole block at once, which is what numpy is good at.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any

import numpy as np

WINDOW = 32
BLOCK = 1 << 16  # hashed at once, small enough for the processor's cache
READ = 1 << 18

Words = np.ndarray[Any, np.dtype[np.uint32]]


@dataclass(frozen=True)
class ChunkSizes:
    """`normal` must be a power of two. The measured average is a little above it."""

    smallest: int = 128 << 10
    normal: int = 512 << 10
    largest: int = 2 << 20

    def __post_init__(self) -> None:
        if self.normal.bit_count() != 1 or not 64 <= self.normal <= 1 << 26:
            raise ValueError("the normal chunk size must be a power of two from 64 bytes to 64 MiB")
        if not WINDOW <= self.smallest < self.normal < self.largest <= 1 << 28:
            raise ValueError(
                "chunk sizes must satisfy 32 <= smallest < normal < largest <= 256 MiB"
            )


class Chunker:
    def __init__(self, sizes: ChunkSizes, gear: bytes) -> None:
        """`gear` is 1024 secret random bytes, so that cuts say little about known content."""
        self.sizes = sizes
        self._gear: Words = np.frombuffer(gear, dtype="<u4").astype(np.uint32)
        if len(self._gear) != 256:
            raise ValueError("the gear table needs 1024 bytes")
        bits = sizes.normal.bit_length() - 1
        # Before the normal size a cut is four times harder than average, after it four times
        # easier. Only the top bits of the hash have seen the whole window.
        self._hard = _top_bits(bits + 2)
        self._easy = _top_bits(bits - 2)

    def split(self, read: Callable[[int], bytes]) -> Iterator[bytes]:
        """Yield the chunks of a stream. `read(n)` returns at most n bytes, and b"" at the end."""
        buffer = bytearray()  # starts at the last cut
        while True:
            while len(buffer) < self.sizes.largest and (block := read(READ)):
                buffer += block
            if not buffer:
                return
            cut = self._cut(buffer)
            yield bytes(buffer[:cut])
            del buffer[:cut]

    def _cut(self, buffer: bytearray) -> int:
        """Length of the next chunk: the first hard cut, or after the normal size any cut."""
        end = min(len(buffer), self.sizes.largest)
        at = self.sizes.smallest  # nothing before it is looked at, which also saves a fifth
        for mask, limit in ((self._hard, min(self.sizes.normal, end)), (self._easy, end)):
            while at < limit:
                until = min(at + BLOCK, limit)
                hashes = self._hashes(buffer[at - WINDOW : until - 1])
                found = np.flatnonzero((hashes & mask) == 0)
                if len(found):
                    return at + int(found[0])
                at = until
        return end

    def _hashes(self, data: bytearray) -> Words:
        """The hash of every full window in `data`."""
        hashes = self._gear[np.frombuffer(data, dtype=np.uint8)]
        width = 1
        while width < WINDOW:
            hashes[width:] += hashes[:-width] << np.uint32(width)
            width *= 2
        return hashes[WINDOW - 1 :]


def _top_bits(count: int) -> np.uint32:
    return np.uint32((0xFFFFFFFF << (32 - count)) & 0xFFFFFFFF)
