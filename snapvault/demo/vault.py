"""One small folder of generated files, and a repository to play with."""

from __future__ import annotations

import hashlib
import json
import os
import random
import secrets
import shutil
import tempfile
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from snapvault.backup import back_up
from snapvault.check import CheckReport, check
from snapvault.chunker import ChunkSizes
from snapvault.crypto import ScryptCost
from snapvault.disk import LocalDisk
from snapvault.errors import Problem, SnapVaultError
from snapvault.packs import DATA
from snapvault.prune import forget, prune, rebuild_index
from snapvault.repository import Repository, Snapshot
from snapvault.restore import restore
from snapvault.retention import Policy
from snapvault.tree import FILE, FOLDER, Entry

SIZES = ChunkSizes(smallest=4 << 10, normal=16 << 10, largest=64 << 10)
MOST_SNAPSHOTS = 12
WORDS = [
    "plan",
    "invoice",
    "client",
    "meeting",
    "draft",
    "budget",
    "review",
    "release",
    "server",
    "backup",
    "photo",
    "summer",
]


class DemoError(Exception):
    """The button makes no sense right now."""


class DemoVault:
    def __init__(self, folder: str | None = None) -> None:
        self._temporary = folder is None
        self.home = Path(folder or tempfile.mkdtemp(prefix="snapvault-demo-"))
        self.files = self.home / "files"
        self._lock = threading.Lock()
        self._memory: dict[str, Any] = {}
        self._result: dict[str, Any] | None = None
        self._bad: dict[str, list[str]] = {}  # snapshot -> paths that the last check named
        self.repository = self._load() or self._create()

    def close(self) -> None:
        if self._temporary:
            shutil.rmtree(self.home, ignore_errors=True)

    # Actions. Each returns the new state

    def state(self) -> dict[str, Any]:
        with self._lock:
            return self._state()

    def reset(self) -> dict[str, Any]:
        with self._lock:
            self.repository = self._create()
            self._result = None
            self._bad = {}
            return self._state()

    def change(self, what: str) -> dict[str, Any]:
        with self._lock:
            rng = random.Random()
            database, notes = self.files / "database.bin", self.files / "notes"
            if what == "insert":
                database.write_bytes(rng.randbytes(12) + database.read_bytes())
                text = "inserted 12 bytes at the start of database.bin"
            elif what == "edit":
                content = bytearray(database.read_bytes())
                at = rng.randrange(len(content) - 100)
                content[at : at + 100] = rng.randbytes(100)
                database.write_bytes(content)
                text = f"changed 100 bytes in database.bin at {at:,}"
            elif what == "copy":
                number = len(list(self.files.glob("copy-*")))
                shutil.copy(database, self.files / f"copy-{number + 1}-of-database.bin")
                text = "copied database.bin"
            else:
                name = f"note-{secrets.token_hex(2)}.txt"
                (notes / name).write_text(_prose(rng, 300), encoding="utf-8")
                text = f"added notes/{name}"
            self._memory["pending"].append(text)
            self._remember()
            return self._state()

    def back_up(self) -> dict[str, Any]:
        with self._lock:
            self._back_up()
            return self._state()

    def restore(self, wanted: str) -> dict[str, Any]:
        """Restore for real and compare with SHA-256 sums taken by the demo at backup time."""
        with self._lock:
            snapshot = self.repository.snapshot(wanted)
            target = self.home / f"restored-{secrets.token_hex(4)}"
            try:
                report = restore(self.repository, snapshot, target)
                there = _sums(target)
            finally:
                shutil.rmtree(target, ignore_errors=True)
            expected = self._memory["sums"].get(snapshot.id, {})
            same = sum(there.get(name) == value for name, value in expected.items())
            wrong = sum(name in there for name in expected) - same
            self._result = _result(
                same == len(expected),
                f"Restored snapshot {snapshot.short}: {same} of {len(expected)} files are "
                f"identical, {wrong} are wrong, {len(report.problems)} are reported as lost.",
                report.problems,
            )
            return self._state()

    def corrupt(self) -> dict[str, Any]:
        """Flip one bit in the middle of a chunk that belongs to a file."""
        with self._lock:
            repository = self.repository
            repository.load_index()
            newest = repository.snapshot("latest")
            chunks = [c for _, entry in self._walk(newest) for c in entry.content]
            pack, blob = repository.index.places[DATA, random.choice(chunks)]
            path = self.home / "repo" / "packs" / pack
            content = bytearray(path.read_bytes())
            at = blob.offset + blob.stored // 2
            content[at] ^= 1
            path.write_bytes(content)
            text = f"Flipped one bit at byte {at:,} of pack {pack[:12]}. Now run a check."
            self._result = _result(False, text)
            return self._state()

    def check(self) -> dict[str, Any]:
        with self._lock:
            self._check()
            return self._state()

    def repair(self) -> dict[str, Any]:
        """Drop damaged chunks from the index, then let a backup store them again."""
        with self._lock:
            lost = rebuild_index(self.repository, read_data=True).problems
            self._back_up()
            left = len(self._check().affected)
            text = f"{len(lost)} damaged chunks were dropped from the index, and a new backup "
            text += "stored what the files still have. "
            text += (
                f"{left} files in snapshots stay damaged." if left else "All snapshots are whole."
            )
            self._result = _result(not left, text)
            return self._state()

    def forget(self, keep: int) -> dict[str, Any]:
        with self._lock:
            _, removed = forget(self.repository, Policy(last=keep))
            report = prune(self.repository, max_unused=0)
            self._result = _result(
                True,
                f"Forgot {len(removed)} snapshots. Prune dropped {report.dropped} packs, rewrote "
                f"{report.repacked}, and freed {(report.before - report.after) / 1024:,.0f} KiB.",
            )
            return self._state()

    # Inside

    def _create(self) -> Repository:
        self.home.mkdir(parents=True, exist_ok=True)
        for item in ("demo.json", "files", "repo"):  # only ever what the demo has made
            path = self.home / item
            if path.is_dir():
                shutil.rmtree(path)
            else:
                path.unlink(missing_ok=True)
        rng = random.Random(8110)
        (self.files / "notes").mkdir(parents=True)
        (self.files / "database.bin").write_bytes(rng.randbytes(1200 << 10))
        (self.files / "photo.raw").write_bytes(rng.randbytes(700 << 10))
        for number in range(1, 7):
            text = _prose(rng, 1500)
            (self.files / "notes" / f"note-{number}.txt").write_text(text, encoding="utf-8")
        disk = LocalDisk(self.home / "repo")
        password = secrets.token_urlsafe(16)
        repository = Repository.create(disk, password, SIZES, ScryptCost(n=1 << 14))
        self._memory = {
            "password": password,  # of a repository with nothing but generated files
            "pending": [],
            "labels": {},
            "stored": {},
            "sums": {},
            "fixed": [],
        }
        self.repository = repository
        self._back_up("first backup")
        return repository

    def _load(self) -> Repository | None:
        try:
            self._memory = json.loads((self.home / "demo.json").read_text(encoding="utf-8"))
            return Repository.open(LocalDisk(self.home / "repo"), self._memory["password"])
        except (OSError, ValueError, KeyError, SnapVaultError):
            return None

    def _remember(self) -> None:
        part = self.home / "demo.json.part"
        part.write_text(json.dumps(self._memory), encoding="utf-8")
        os.replace(part, self.home / "demo.json")

    def _back_up(self, label: str = "") -> None:
        if len(self.repository.disk.list("snapshots")) >= MOST_SNAPSHOTS:
            raise DemoError("There are enough snapshots. Forget some first.")
        report = back_up(self.repository, self.files, host="demo")
        memory = self._memory
        # What a tool with blocks of a fixed size would have stored, for comparison.
        seen, fixed = set(memory["fixed"]), 0
        for path in _paths(self.files):
            content = path.read_bytes()
            for at in range(0, len(content), SIZES.normal):
                block = content[at : at + SIZES.normal]
                name = hashlib.sha256(block).hexdigest()[:24]
                if name not in seen:
                    seen.add(name)
                    fixed += len(block)
        memory["fixed"] = sorted(seen)
        memory["labels"][report.snapshot] = label or "; ".join(memory["pending"]) or "no change"
        memory["stored"][report.snapshot] = [report.new_bytes, report.stored_bytes, fixed]
        memory["sums"][report.snapshot] = _sums(self.files)
        memory["pending"] = []
        self._remember()
        self._result = _result(
            not report.problems,
            f"Backed up {report.files} files, {report.unchanged} of them unchanged and not read. "
            f"{report.new_chunks} new chunks took {report.stored_bytes / 1024:,.1f} KiB.",
            report.problems,
        )

    def _check(self) -> CheckReport:
        report = check(self.repository, read_data=True)
        self._bad = {}
        for problem in report.affected:
            snapshot, _, path = problem.where.partition(":")
            self._bad.setdefault(snapshot, []).append(path)
        text = f"Checked {report.chunks} chunks in {report.packs} packs: "
        if report.ok:
            text += "no damage found."
        else:
            files = {problem.where.partition(":")[2] for problem in report.affected}
            text += f"damage in {len(report.damage)} of them, which affects "
            text += f"{', '.join(sorted(files)) or 'no snapshot'}."
        self._result = _result(report.ok, text, report.damage + report.affected)
        return report

    def _walk(self, snapshot: Snapshot) -> Iterator[tuple[str, Entry]]:
        def visit(folder: Entry, shown: str) -> Iterator[tuple[str, Entry]]:
            for entry in self.repository.read_folder(folder):
                if entry.kind == FOLDER:
                    yield from visit(entry, f"{shown}{entry.name}/")
                elif entry.kind == FILE:
                    yield f"{shown}{entry.name}", entry

        return visit(snapshot.root, "")

    def _state(self) -> dict[str, Any]:
        repository, memory = self.repository, self._memory
        repository.load_index()
        found, _ = repository.snapshots()
        seen: set[bytes] = set()
        rows = []
        for snapshot in found:
            try:
                files = [self._strip(path, entry, seen) for path, entry in self._walk(snapshot)]
            except SnapVaultError:
                files = []  # a damaged listing: the check explains it
            seen |= {bytes.fromhex(part) for file in files for part in file.pop("ids")}
            new, stored, fixed = memory["stored"].get(snapshot.id, [0, 0, 0])
            rows.append(
                {
                    "id": snapshot.short,
                    "time": snapshot.started // 10**6,
                    "label": memory["labels"].get(snapshot.id, ""),
                    "files": files,
                    "size": snapshot.size,
                    "new_bytes": new,
                    "stored_bytes": stored,
                    "fixed_blocks_bytes": fixed,
                    "damaged": self._bad.get(snapshot.short, []),
                }
            )
        return {
            "snapshots": rows,
            "original_bytes": sum(row["size"] for row in rows),
            "stored_bytes": sum(
                sum(repository.disk.list(a).values())
                for a in ("packs", "index", "snapshots", "keys")
            ),
            "packs": len(repository.index.packs),
            "chunks": len(repository.index.places),
            "folder": [
                {"path": path.relative_to(self.files).as_posix(), "size": path.stat().st_size}
                for path in _paths(self.files)
            ],
            "pending": memory["pending"],
            "result": self._result,
        }

    def _strip(self, path: str, entry: Entry, seen: set[bytes]) -> dict[str, Any]:
        """A file as runs of bytes, each either new in this snapshot or there before."""
        runs: list[list[Any]] = []
        for part in entry.content:
            place = self.repository.index.places.get((DATA, part))
            size = place[1].raw if place else SIZES.normal
            new = part not in seen
            if runs and runs[-1][0] == new:
                runs[-1][1] += size
            else:
                runs.append([new, size])
        return {
            "path": path,
            "size": entry.size,
            "runs": runs,
            "ids": [part.hex() for part in entry.content],
        }


def _result(ok: bool, text: str, problems: list[Problem] | None = None) -> dict[str, Any]:
    return {"ok": ok, "text": text, "problems": [list(p) for p in (problems or [])[:20]]}


def _paths(folder: Path) -> list[Path]:
    return sorted(path for path in folder.rglob("*") if path.is_file())


def _sums(folder: Path) -> dict[str, str]:
    return {
        path.relative_to(folder).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in _paths(folder)
    }


def _prose(rng: random.Random, words: int) -> str:
    return " ".join(rng.choice(WORDS) for _ in range(words)) + ".\n"
