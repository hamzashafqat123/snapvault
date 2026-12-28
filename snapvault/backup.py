"""Make a snapshot of a folder."""

from __future__ import annotations

import os
import platform
import stat
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from io import BytesIO

from snapvault import scan
from snapvault.errors import Damaged, Problem, Refused
from snapvault.packs import DATA, TREE
from snapvault.repository import BlobWriter, Repository, Snapshot
from snapvault.tree import FILE, FOLDER, LINK, MAX_DEPTH, Entry, encode_folder


@dataclass
class BackupReport:
    snapshot: str = ""
    files: int = 0
    folders: int = 0
    links: int = 0
    size: int = 0
    unchanged: int = 0  # files that were not read again
    new_chunks: int = 0
    new_bytes: int = 0  # of those chunks, before compression
    stored_bytes: int = 0  # after compression and encryption
    problems: list[Problem] = field(default_factory=list)
    skipped: list[Problem] = field(default_factory=list)  # never meant to be backed up


def back_up(
    repository: Repository,
    source: str | os.PathLike[str],
    *,
    reread: bool = False,
    host: str | None = None,
    clock: Callable[[], int] = time.time_ns,
) -> BackupReport:
    """Store the folder and return what happened.

    Files that cannot be read are reported and left out, the rest is stored. If the repository
    cannot be written, an exception is raised and there is no snapshot.
    """
    path = scan.native(os.fspath(source))
    host = host or platform.node() or "unknown"
    with repository.lock():
        started = clock()
        name = os.path.abspath(os.fspath(source))
        earlier = [
            snapshot
            for snapshot in repository.snapshots()[0]
            if (snapshot.host, snapshot.source) == (host, name)
        ]
        repository.load_index()
        backup = _Backup(repository, earlier[-1] if earlier and not reread else None)
        root = backup.root(path)
        backup.writer.flush_index()
        backup.check_packs()

        report, writer = backup.report, backup.writer
        report.new_chunks = writer.new_blobs
        report.new_bytes = writer.new_bytes
        report.stored_bytes = writer.stored_bytes
        report.snapshot = repository.save_snapshot(
            {
                "snapvault": 1,
                "started": started,
                "finished": clock(),
                "host": host,
                "source": name,
                "root": root.encode(),
                "files": report.files,
                "size": report.size,
                "problems": report.problems,
            }
        )
    return report


class _Backup:
    def __init__(self, repository: Repository, parent: Snapshot | None) -> None:
        self.repository = repository
        self.parent = parent
        self.writer = BlobWriter(repository)
        self.report = BackupReport()
        self._used: set[str] = set()  # older packs that this snapshot relies on
        own = getattr(repository.disk, "root", None)
        self._own = os.stat(own) if own else None

    def root(self, path: str) -> Entry:
        try:
            info = os.stat(path)
            if not stat.S_ISDIR(info.st_mode):
                raise Refused(f"{path} is not a folder")
            os.scandir(path).close()
        except OSError as error:
            raise Refused(f"cannot read the folder: {error.strerror}") from None
        return self._folder(path, "", ".", info, self.parent.root if self.parent else None, 0)

    def _folder(
        self,
        path: str,
        shown: str,
        name: str,
        info: os.stat_result,
        before: Entry | None,
        depth: int,
    ) -> Entry:
        known = self._listing(before)
        entries = []
        for child in sorted(os.listdir(path)):
            where = f"{shown}{child}"
            try:
                entry = self._entry(os.path.join(path, child), where, child, known, depth)
            except OSError as error:
                self.report.problems.append(Problem(where, error.strerror or str(error)))
                continue
            if entry:
                entries.append(entry)
        content, _ = self.writer.store(TREE, BytesIO(encode_folder(entries)).read)
        self._rely_on(TREE, content)
        self.report.folders += 1
        return Entry(name, FOLDER, info.st_mode & 0o777, info.st_mtime_ns, content=content)

    def _entry(
        self, path: str, where: str, name: str, known: dict[str, Entry], depth: int
    ) -> Entry | None:
        info = os.lstat(path)
        odd = scan.odd_kind(info)
        if odd is None and self._own and os.path.samestat(info, self._own):
            odd = "the repository itself"
        if odd:
            self.report.skipped.append(Problem(where, odd))
            return None
        before = known.get(name)
        if scan.is_link(info):
            self.report.links += 1
            target = os.readlink(path)
            to_folder = sys.platform == "win32" and os.path.isdir(path)
            return Entry(name, LINK, 0o777, info.st_mtime_ns, target=target, to_folder=to_folder)
        if stat.S_ISDIR(info.st_mode):
            if depth >= MAX_DEPTH:
                raise OSError(f"more than {MAX_DEPTH} folders deep")
            old = before if before and before.kind == FOLDER else None
            return self._folder(path, f"{where}/", name, info, old, depth + 1)
        return self._file(path, where, name, info, before)

    def _file(
        self, path: str, where: str, name: str, info: os.stat_result, before: Entry | None
    ) -> Entry:
        places = self.repository.index.places
        if (
            before
            and before.kind == FILE
            and self.parent
            and scan.looks_unchanged(before, info, self.parent.started)
            # A chunk that was lost since then has to be stored again.
            and all((DATA, part) in places for part in before.content)
        ):
            self.report.unchanged += 1
            content, size, steady = before.content, before.size, True
        else:
            (content, size), info, steady = scan.read_steadily(
                path, lambda read: self.writer.store(DATA, read)
            )
        if not steady:
            why = "it changed while it was read, so the stored version may be a mix"
            self.report.problems.append(Problem(where, why))
        self._rely_on(DATA, content)
        self.report.files += 1
        self.report.size += size
        return Entry(
            name,
            FILE,
            info.st_mode & 0o777,
            info.st_mtime_ns,
            size=size,
            content=content,
            identity=scan.identity(info),
            changing=not steady,
        )

    def _listing(self, before: Entry | None) -> dict[str, Entry]:
        if before is None:
            return {}
        try:
            return {entry.name: entry for entry in self.repository.read_folder(before)}
        except (Damaged, OSError):
            return {}  # then everything below is read again

    def _rely_on(self, kind: int, content: tuple[bytes, ...]) -> None:
        for part in content:
            place = self.repository.index.places.get((kind, part))
            if place:
                self._used.add(place[0])

    def check_packs(self) -> None:
        """The last look before the snapshot promises that everything is there.

        The lock keeps prune away. It cannot stop a person or another program.
        """
        needed = self._used | self.writer.written
        missing = needed - self.repository.disk.list("packs").keys()
        if missing:
            raise Damaged(
                f"pack {min(missing)[:12]} disappeared during the backup, so no snapshot was "
                "made. Run rebuild-index and try again"
            )
