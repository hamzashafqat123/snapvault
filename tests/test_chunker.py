from __future__ import annotations

import hashlib
import random
from collections.abc import Callable
from io import BytesIO

import pytest

from snapvault.chunker import Chunker, ChunkSizes

GEAR = random.Random(7).randbytes(1024)


def simple_cuts(data: bytes, sizes: ChunkSizes, gear: bytes) -> list[bytes]:
    """The definition, one byte at a time. Shares no code with the real one."""
    table = [int.from_bytes(gear[4 * i : 4 * i + 4], "little") for i in range(256)]
    bits = sizes.normal.bit_length() - 1
    hashes = []
    value = 0
    for byte in data:
        value = ((value << 1) + table[byte]) % 2**32
        hashes.append(value)
    chunks, start = [], 0
    while start < len(data):
        length = sizes.smallest
        while start + length < len(data) and length < sizes.largest:
            zeros = bits + 2 if length < sizes.normal else bits - 2
            if hashes[start + length - 1] < 2 ** (32 - zeros):
                break
            length += 1
        chunks.append(data[start : start + length])
        start += len(chunks[-1])
    return chunks


def ragged(data: bytes, rng: random.Random) -> Callable[[int], bytes]:
    """A stream that returns less than asked for, as pipes and network drives do."""
    stream = BytesIO(data)
    return lambda length: stream.read(rng.randint(1, length))


@pytest.mark.parametrize("seed", range(60))
def test_same_cuts_as_the_simple_definition(seed: int) -> None:
    rng = random.Random(seed)
    normal = 2 ** rng.randint(6, 13)
    sizes = ChunkSizes(rng.randint(32, normal - 1), normal, rng.randint(normal + 1, 8 * normal))
    letters = rng.choice([1, 2, 4, 256])
    data = bytes(rng.randrange(letters) for _ in range(rng.choice([0, 1, 31, 33, 5000, 90_000])))
    gear = rng.randbytes(1024)
    assert list(Chunker(sizes, gear).split(ragged(data, rng))) == simple_cuts(data, sizes, gear)


def test_blocks_larger_than_one_hashing_step() -> None:
    # The hash is computed 64 KiB at a time. A cut right at such a border must not be missed.
    sizes = ChunkSizes(40_000, 1 << 17, 400_000)
    data = random.Random(1).randbytes(1_500_000)
    chunks = list(Chunker(sizes, GEAR).split(BytesIO(data).read))
    assert chunks == simple_cuts(data, sizes, GEAR)


def test_the_cuts_never_change() -> None:
    # Any other result, on any system or version, would make old backups useless for new ones.
    data = random.Random(5).randbytes(300_000)
    cuts = [
        len(chunk) for chunk in Chunker(ChunkSizes(512, 2048, 8192), GEAR).split(BytesIO(data).read)
    ]
    assert sum(cuts) == len(data)
    assert hashlib.sha256(repr(cuts).encode()).hexdigest()[:16] == "7ee5851bc290e1ed"


@pytest.mark.parametrize("seed", range(20))
def test_an_edit_only_changes_chunks_around_it(seed: int) -> None:
    rng = random.Random(seed)
    data = rng.randbytes(400_000)
    at = rng.randrange(len(data))
    edited = data[:at] + rng.randbytes(rng.randint(1, 50)) + data[at + rng.randint(0, 50) :]
    chunker = Chunker(ChunkSizes(256, 1024, 4096), GEAR)
    before = set(chunker.split(BytesIO(data).read))
    after = list(chunker.split(BytesIO(edited).read))
    new = [chunk for chunk in after if chunk not in before]
    assert b"".join(after) == edited
    assert 1 <= len(new) <= 12  # of about 350
    assert len(after) > 250


def test_sizes_are_checked() -> None:
    for bad in [(16, 64, 128), (64, 100, 200), (64, 64, 128), (64, 128, 128)]:
        with pytest.raises(ValueError):
            ChunkSizes(*bad)
