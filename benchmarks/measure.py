"""Measure on this machine, in a temporary folder, with generated data.

python benchmarks/measure.py backup [MIB]    first, unchanged, small insert, restore
python benchmarks/measure.py chunks [MIB]    content-defined against fixed-size chunks
python benchmarks/measure.py chunker         the loop in plain Python against the one with numpy
python benchmarks/measure.py small [FILES]   very many small files
python benchmarks/measure.py index           memory for the index
"""

from __future__ import annotations

import hashlib
import json
import platform
import random
import shutil
import statistics
import sys
import tempfile
import time
import tracemalloc
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from io import BytesIO
from pathlib import Path
from typing import Any

from snapvault import BackupReport, ChunkSizes, LocalDisk, Repository, back_up, check, restore
from snapvault.chunker import Chunker
from snapvault.packs import Blob, PackInfo, decode_index, encode_index
from snapvault.repository import Index

MIB = 1 << 20
RUNS = 5


@contextmanager
def scratch() -> Iterator[Path]:
    folder = Path(tempfile.mkdtemp(prefix="snapvault-bench-"))
    try:
        yield folder
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def new_repository(folder: Path) -> Repository:
    disk = LocalDisk(folder)
    disk.make_folder(".")
    return Repository.create(disk, "benchmark")


def seconds(action: Callable[[], Any]) -> tuple[float, Any]:
    start = time.perf_counter()
    result = action()
    return time.perf_counter() - start, result


def middle(times: list[float]) -> str:
    return f"{statistics.median(times):.2f} s ({min(times):.2f} to {max(times):.2f})"


def log_lines(rng: random.Random, size: int) -> bytes:
    """Text that compresses like a log or a database dump."""
    lines, length = [], 0
    while length < size:
        row = {
            "time": rng.randrange(10**10),
            "user": rng.randrange(5000),
            "path": "/orders",
            "ms": round(rng.expovariate(0.02), 2),
            "token": f"{rng.getrandbits(64):x}",
        }
        lines.append(json.dumps(row).encode() + b"\n")
        length += len(lines[-1])
    return b"".join(lines)[:size]


def one_life(folder: Path, contents: dict[str, bytes]) -> Iterator[tuple[str, float, Any]]:
    files = folder / "files"
    files.mkdir()
    for name, content in contents.items():
        (files / name).write_bytes(content)
    repository = new_repository(folder / "repo")
    yield "first backup", *seconds(lambda: back_up(repository, files))
    time.sleep(2.1)  # so that the files are old enough to be trusted, see ADR 4
    back_up(repository, files)
    yield "unchanged", *seconds(lambda: back_up(repository, files))
    yield "unchanged, --reread", *seconds(lambda: back_up(repository, files, reread=True))
    for name, content in contents.items():
        (files / name).write_bytes(b"a small insert" + content)
    yield "14 bytes inserted in both", *seconds(lambda: back_up(repository, files))
    yield "check", *seconds(lambda: check(repository))
    yield "check --read-data", *seconds(lambda: check(repository, read_data=True))
    latest = repository.snapshot("latest")
    yield "restore", *seconds(lambda: restore(repository, latest, folder / "one"))
    unread = seconds(lambda: restore(repository, latest, folder / "two", verify=False))
    yield "restore --no-verify", *unread


def measure_backup(size: int) -> None:
    rng = random.Random(1)
    half = size * MIB // 2
    contents = {"noise.bin": rng.randbytes(half), "log.json": log_lines(rng, half)}
    times: dict[str, list[float]] = {}
    stored: dict[str, str] = {}
    for _ in range(RUNS):
        with scratch() as folder:
            for name, took, report in one_life(folder, contents):
                times.setdefault(name, []).append(took)
                if isinstance(report, BackupReport):
                    stored[name] = f"{report.stored_bytes / MIB:.2f} MiB stored"
    print(f"2 files with {size} MiB together, half random and half JSON lines, {RUNS} runs")
    for name, took_all in times.items():
        print(f"  {name:26} {middle(took_all):28} {stored.get(name, '')}")


def measure_chunks(size: int) -> None:
    """What a change costs in chunks of the same average size, before compression."""
    rng = random.Random(2)
    sizes = ChunkSizes()
    chunker = Chunker(sizes, rng.randbytes(1024))
    data = rng.randbytes(size * MIB)
    lengths = [len(chunk) for chunk in chunker.split(BytesIO(data).read)]
    average = sum(lengths) // len(lengths)
    print(
        f"{size} MiB of random bytes, {len(lengths)} chunks of {average / 1024:.0f} KiB on average"
    )

    def cut(content: bytes) -> list[bytes]:
        return list(chunker.split(BytesIO(content).read))

    def fixed(content: bytes) -> list[bytes]:
        return [content[at : at + average] for at in range(0, len(content), average)]

    half = len(data) // 2
    changes = {
        "1 byte inserted at the start": b"x" + data,
        "1 byte inserted in the middle": data[:half] + b"x" + data[half:],
        "1 KiB removed in the middle": data[:half] + data[half + 1024 :],
        "1 byte replaced in the middle": data[:half] + bytes([data[half] ^ 1]) + data[half + 1 :],
        "1 MiB appended": data + rng.randbytes(MIB),
    }
    for name, changed in changes.items():
        costs = []
        for split in (cut, fixed):
            seen = {hashlib.sha256(chunk).digest() for chunk in split(data)}
            new = [c for c in split(changed) if hashlib.sha256(c).digest() not in seen]
            costs.append(sum(map(len, new)) / MIB)
        print(f"  {name:32} content-defined {costs[0]:7.2f} MiB   fixed {costs[1]:7.2f} MiB")


def plain_python(data: bytes, sizes: ChunkSizes, gear: bytes) -> list[int]:
    """The same cuts with an ordinary loop, which also skips what is below the smallest size."""
    table = [int.from_bytes(gear[4 * i : 4 * i + 4], "little") for i in range(256)]
    bits = sizes.normal.bit_length() - 1
    hard, easy = 1 << (30 - bits), 1 << (34 - bits)
    cuts, start = [], 0
    while start < len(data):
        end = min(len(data), start + sizes.largest)
        cut, value, limit = end, 0, hard
        turn = start + sizes.normal
        for at in range(start + sizes.smallest - 32, end - 1):
            value = ((value << 1) + table[data[at]]) & 0xFFFFFFFF
            if at + 1 >= turn:
                limit = easy
            if value < limit and at + 1 >= start + sizes.smallest:
                cut = at + 1
                break
        cuts.append(cut - start)
        start = cut
    return cuts


def measure_chunker() -> None:
    rng = random.Random(3)
    gear, data = rng.randbytes(1024), rng.randbytes(64 * MIB)
    chunker = Chunker(ChunkSizes(), gear)
    part = data[: 8 * MIB]
    expected = [len(chunk) for chunk in chunker.split(BytesIO(part).read)]
    slow = []
    for _ in range(3):
        took, cuts = seconds(lambda: plain_python(part, ChunkSizes(), gear))
        assert cuts == expected
        slow.append(took)
    fast = [
        seconds(lambda: sum(len(c) for c in chunker.split(BytesIO(data).read)))[0]
        for _ in range(RUNS)
    ]
    print(f"plain Python {8 / statistics.median(slow):.1f} MiB/s, "
          f"numpy {64 / statistics.median(fast):.0f} MiB/s (medians)")  # fmt: skip


def many_files(folder: Path, count: int, rng: random.Random) -> Path:
    for number in range(count):
        path = folder / f"{number % 50:02}" / f"{number}.txt"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(rng.randbytes(rng.randrange(4000)))
    return folder


def measure_small(count: int) -> None:
    rng = random.Random(4)
    with scratch() as folder:
        files = many_files(folder / "files", count, rng)
        other = many_files(folder / "other", count, rng)
        repository = new_repository(folder / "repo")
        time.sleep(2.1)
        print(f"{count} files of up to 4 KB in 50 folders, 1 run")
        for name in ("first backup", "unchanged"):
            took, report = seconds(lambda: back_up(repository, files))
            print(f"  {name:14} {took:6.2f} s, {count / took:6.0f} files/s, "
                  f"{report.new_chunks} new chunks")  # fmt: skip
        took, _ = seconds(lambda: restore(repository, repository.snapshot("latest"), folder / "o"))
        print(f"  {'restore':14} {took:6.2f} s, {count / took:6.0f} files/s")
        took, _ = seconds(lambda: shutil.copytree(other, folder / "copy"))
        print(f"  {'a plain copy':14} {took:6.2f} s, {count / took:6.0f} files/s, to compare")


def measure_index() -> None:
    count = 100_000
    rng = random.Random(5)
    packs = []
    for number in range(100):
        blobs = [Blob(1, 1, rng.randbytes(32), at * 9000, 9000, 9999) for at in range(count // 100)]
        packs.append((f"{number:064x}", PackInfo(1 << 24, tuple(blobs))))
    content = encode_index(packs)
    del packs, blobs
    tracemalloc.start()
    index = Index()
    for name, info in decode_index(content).items():
        index.add(name, info)
    size = tracemalloc.get_traced_memory()[0]
    print(f"index of {len(index.places)} chunks: {size / count:.0f} bytes of memory per chunk, "
          f"{len(content) / count:.0f} on disk")  # fmt: skip


def main() -> int:
    what, *rest = sys.argv[1:] or [""]
    print(f"Python {platform.python_version()}, {platform.system()} {platform.release()}")
    if what == "backup":
        measure_backup(int(rest[0]) if rest else 64)
    elif what == "chunks":
        measure_chunks(int(rest[0]) if rest else 64)
    elif what == "chunker":
        measure_chunker()
    elif what == "index":
        measure_index()
    elif what == "small":
        measure_small(int(rest[0]) if rest else 2000)
    else:
        print(__doc__)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
