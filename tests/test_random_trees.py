"""Random folders, random edits, a backup after each. Then restore all and compare everything."""

from __future__ import annotations

import os
import random
import shutil
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

from snapvault.backup import back_up
from snapvault.check import check
from snapvault.packs import DATA
from snapvault.prune import prune
from snapvault.repository import Repository
from snapvault.restore import restore
from snapvault.scan import native
from tests.support import FakeDisk, Model, in_an_hour, look_at, new_repository, reopen
from tests.test_chunker import simple_cuts

NAMES = [
    "a",
    "b.txt",
    "ü",
    "日本語",
    "e\u0301",
    "with space",
    "UPPER",
    "x" * 180,
    "émoji-\U0001f600",
]
if sys.platform == "win32":
    NAMES.append("half-\ud800")  # Windows allows half of a surrogate pair
elif sys.platform == "linux":
    NAMES += ["bytes-\udcff", "back\\slash", "CON", "new\nline", "dot."]


class Author:
    """Creates and edits files. Every edit gets its own time, so none depends on the clock."""

    def __init__(self, folder: Path, seed: int) -> None:
        self.folder = Path(native(str(folder)))  # paths get longer than Windows likes
        self.rng = random.Random(seed)
        self.now = 1_000_000_000 * 10**9
        folder.mkdir()

    def all(self, kind: Callable[[Path], bool]) -> list[Path]:
        return sorted(path for path in self.folder.rglob("*") if kind(path))

    def edit(self) -> None:
        rng = self.rng
        folders = [self.folder, *self.all(Path.is_dir)]
        files = self.all(Path.is_file)
        choice = rng.randrange(8)
        if choice <= 2 or not files:
            path = rng.choice(folders) / rng.choice(NAMES)
            if not path.is_dir():
                self.write(path, self.content())
        elif choice == 3:
            path = rng.choice(folders) / rng.choice(NAMES)
            if len(path.parts) - len(self.folder.parts) < 4 and not path.exists():
                path.mkdir()
        elif choice == 4:
            path = rng.choice(files)
            data = path.read_bytes()
            at = rng.randint(0, len(data))
            self.write(path, data[:at] + rng.randbytes(rng.randint(1, 9)) + data[at:])
        elif choice == 5:
            path = rng.choice(files)  # same size, other content
            self.write(path, rng.randbytes(path.stat().st_size))
        elif choice == 6:
            path = rng.choice(files)
            target = path.with_name(rng.choice(NAMES))
            if not target.exists():
                path.rename(target)
        elif rng.random() < 0.3 and len(folders) > 1:
            shutil.rmtree(rng.choice(folders[1:]))
        else:
            rng.choice(files).unlink()

    def content(self) -> bytes:
        size = self.rng.choice([0, 1, 63, 64, 65, 300, 5000, 20_000])
        if self.rng.random() < 0.3:
            return b"\0" * size
        return self.rng.randbytes(size)

    def write(self, path: Path, content: bytes) -> None:
        path.write_bytes(content)
        self.now += self.rng.randint(1, 10**12)
        os.utime(path, ns=(self.now, self.now))
        if sys.platform != "win32":
            path.chmod(self.rng.choice([0o600, 0o644, 0o755, 0o400, 0o666]))
            path.chmod(path.stat().st_mode | 0o200)


@pytest.mark.parametrize("seed", range(25))
def test_every_snapshot_comes_back_exactly(seed: int, tmp_path: Path) -> None:
    rng = random.Random(seed)
    author = Author(tmp_path / "files", seed)
    disk = FakeDisk()
    repository = new_repository(disk)
    repository.pack_size = rng.choice([500, 5000, 16 << 20])
    models: dict[str, Model] = {}
    chunks: set[bytes] = set()  # what a perfect deduplication would have stored so far
    for _ in range(6):
        for _ in range(rng.randint(0, 12)):
            author.edit()
        report = back_up(repository, author.folder, clock=in_an_hour)
        assert not report.problems and not report.skipped
        models[report.snapshot] = look_at(author.folder)
        for kind, content, _, _ in models[report.snapshot].values():
            if kind == "file":
                assert isinstance(content, bytes)
                chunks |= set(simple_cuts(content, repository.sizes, repository.keys.gear))
        # Exactly the chunks that were never seen before are stored, each once.
        listed = [blob for info in repository.index.packs.values() for blob in info.blobs]
        assert sorted(b.id for b in listed if b.kind == DATA) == sorted(
            repository.keys.blob_id(DATA, chunk) for chunk in chunks
        )

    assert restored(reopen(disk), tmp_path / "out") == models
    gone = rng.sample(sorted(models), 3)
    repository.delete_snapshots(gone)
    for snapshot in gone:
        del models[snapshot]
    prune(reopen(disk), max_unused=rng.choice([0, 0.1, 0.5]))
    assert check(reopen(disk), read_data=True).ok
    assert restored(reopen(disk), tmp_path / "again") == models


def restored(repository: Repository, target: Path) -> dict[str, Model]:
    found = {}
    for snapshot in repository.snapshots()[0]:
        folder = target / snapshot.short
        report = restore(repository, snapshot, folder)
        assert not report.problems
        assert folder.stat().st_mtime_ns // 100 == snapshot.root.mtime_ns // 100
        found[snapshot.id] = look_at(folder)
    return found
