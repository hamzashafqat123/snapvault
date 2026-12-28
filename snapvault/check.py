"""Find damage before you need the backup."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field

from snapvault.errors import Damaged, Problem
from snapvault.packs import DATA, PackInfo, PackReader
from snapvault.repository import Repository
from snapvault.tree import FILE, FOLDER, MAX_DEPTH, Entry


@dataclass
class CheckReport:
    snapshots: int = 0
    packs: int = 0
    chunks: int = 0
    read_data: bool = False
    damage: list[Problem] = field(default_factory=list)  # in the files of the repository
    affected: list[Problem] = field(default_factory=list)  # what in which snapshot suffers
    notes: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.damage and not self.affected


def check(repository: Repository, read_data: bool = False) -> CheckReport:
    """Without `read_data` the content of files is not read, only everything that leads to it."""
    with repository.lock():
        return _Check(repository, read_data).run()


class _Check:
    def __init__(self, repository: Repository, read_data: bool) -> None:
        self.repository = repository
        self.read_data = read_data
        self.report = CheckReport(read_data=read_data)
        self._bad: dict[tuple[str, int], str] = {}  # pack and offset of damaged chunks
        self._seen: dict[tuple[bytes, ...], list[tuple[str, str]]] = {}

    def run(self) -> CheckReport:
        repository, report = self.repository, self.report
        for name in repository.key_files():
            if hashlib.sha256(repository.disk.read(f"keys/{name}")).hexdigest() != name:
                report.damage.append(Problem(f"keys/{name}", "the key file was changed"))
        # Snapshots before the index: a backup that ends in between adds to both, index first.
        snapshots, problems = repository.snapshots()
        report.damage += problems
        repository.index, problems = repository.read_index()
        report.damage += problems

        sizes = repository.disk.list("packs")
        for name, info in repository.index.packs.items():
            self._pack(name, info, sizes.get(name))
        report.packs = len(repository.index.packs)
        report.chunks = len(repository.index.places)
        if unlisted := len(sizes.keys() - repository.index.packs.keys()):
            report.notes.append(
                f"{unlisted} pack(s) in no index, from an interrupted backup or a running one"
            )
        if leftovers := len(repository.disk.list("tmp")):
            report.notes.append(f"{leftovers} unfinished file(s) in tmp")

        for snapshot in snapshots:
            report.snapshots += 1
            report.affected += [
                Problem(f"{snapshot.short}:{path or '.'}", why)
                for path, why in self._folder(snapshot.root, 0)
            ]
        return report

    def _pack(self, name: str, info: PackInfo, size: int | None) -> None:
        where = f"packs/{name}"
        if size is None:
            self.report.damage.append(Problem(where, "the pack is missing"))
            self._bad |= {(name, blob.offset): "its pack is missing" for blob in info.blobs}
            return
        reader = self.repository.open_pack(name)
        if self.read_data:
            content = self.repository.disk.read(where)
            reader = PackReader(
                self.repository.keys, name, lambda at, length: content[at : at + length]
            )
        try:
            if size != info.size:
                raise Damaged(f"the pack has {size} bytes and not {info.size}")
            if not set(info.blobs) <= set(reader.directory(size).blobs):
                raise Damaged("the index and the pack disagree")
        except Damaged as error:
            self.report.damage.append(Problem(where, str(error)))
        if not self.read_data:
            return
        broken = 0
        for blob in info.blobs:
            try:
                reader.blob(blob)
            except Damaged as error:
                broken += 1
                self._bad[name, blob.offset] = str(error)
        if broken:
            why = f"{broken} of {len(info.blobs)} chunks are damaged"
            self.report.damage.append(Problem(where, why))

    def _folder(self, folder: Entry, depth: int) -> list[tuple[str, str]]:
        """Damage below a folder. Snapshots share most folders, so each is looked at once."""
        if folder.content in self._seen:
            return self._seen[folder.content]
        found: list[tuple[str, str]] = []
        try:
            if depth > MAX_DEPTH:
                raise Damaged("the folders are nested too deep")
            entries = self.repository.read_folder(folder)
        except Damaged as error:
            entries = []
            found.append(("", f"the listing of the folder cannot be read: {error}"))
        for entry in entries:
            if entry.kind == FOLDER:
                found += [
                    (f"{entry.name}/{path}", why) for path, why in self._folder(entry, depth + 1)
                ]
            elif entry.kind == FILE and (why := self._file(entry)):
                found.append((entry.name, why))
        self._seen[folder.content] = found
        return found

    def _file(self, entry: Entry) -> str | None:
        size = 0
        for blob_id in entry.content:
            place = self.repository.index.places.get((DATA, blob_id))
            if place is None:
                return "a chunk is missing from the index"
            pack, blob = place
            if why := self._bad.get((pack, blob.offset)):
                return why
            size += blob.raw
        return None if size == entry.size else "the chunks do not add up to its size"
