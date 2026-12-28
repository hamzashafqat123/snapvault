"""Write a snapshot back to a folder, and nowhere else."""

from __future__ import annotations

import os
import secrets
import stat
import sys
from collections.abc import Iterator
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path

from snapvault import scan
from snapvault.errors import Damaged, Problem, Refused
from snapvault.packs import DATA
from snapvault.repository import Repository, Snapshot
from snapvault.tree import FILE, FOLDER, MAX_DEPTH, Entry

IS_WINDOWS = sys.platform == "win32"
CLOCK = 100 if IS_WINDOWS else 1  # NTFS counts time in steps of 100 ns


@dataclass
class RestoreReport:
    files: int = 0
    folders: int = 0
    links: int = 0
    kept: int = 0  # were there already, exactly as in the snapshot
    size: int = 0
    problems: list[Problem] = field(default_factory=list)  # what is not as in the snapshot
    notes: list[Problem] = field(default_factory=list)


def restore(
    repository: Repository,
    snapshot: Snapshot,
    target: str | os.PathLike[str],
    *,
    overwrite: bool = False,
    verify: bool = True,
) -> RestoreReport:
    """Restore into `target`, which may exist. Files that are not in the snapshot stay.

    A file that exists and is different is only replaced with `overwrite`. Each file is written
    under a temporary name and gets its own name when it is complete, so a file with its real
    name always has the right content. What cannot be restored is reported and the rest goes on.
    """
    own = getattr(repository.disk, "root", None)
    if own and Path(target).resolve().is_relative_to(Path(own).resolve()):
        raise Refused("the target is inside the repository")
    with repository.lock():
        repository.load_index()
        job = _Restore(repository, overwrite, verify)
        path = scan.native(os.fspath(target))
        new = not os.path.lexists(path)
        try:
            os.makedirs(path, exist_ok=True)
            ours = new or not os.listdir(path)
        except OSError as error:
            raise Refused(f"cannot use the target folder: {error.strerror}") from None
        job.folder(snapshot.root, path, "", ours, 0)
    return job.report


class _Restore:
    def __init__(self, repository: Repository, overwrite: bool, verify: bool) -> None:
        self.repository = repository
        self.overwrite = overwrite
        self.verify = verify
        self.report = RestoreReport()

    def folder(self, entry: Entry, path: str, shown: str, ours: bool, depth: int) -> None:
        if depth > MAX_DEPTH:
            raise Damaged("the folders are nested too deep")
        made: set[tuple[int, int]] = set()  # what this snapshot has put into this folder
        for child in self.repository.read_folder(entry):
            where = f"{shown}{child.name}"
            try:
                self._entry(child, os.path.join(path, child.name), where, made, depth)
            except (OSError, Damaged) as error:
                why = error.strerror if isinstance(error, OSError) else None
                self._problem(where, why or str(error))
        self.report.folders += 1
        if ours or self.overwrite:
            self._dress(entry, path, shown or ".")
        elif os.stat(path).st_mtime_ns // CLOCK != entry.mtime_ns // CLOCK:
            self._note(shown or ".", "the folder existed, so its time and mode were left alone")

    def _entry(
        self, entry: Entry, path: str, where: str, made: set[tuple[int, int]], depth: int
    ) -> None:
        if IS_WINDOWS and (unfit := unfit_for_windows(entry.name)):
            raise Damaged(f"Windows does not allow this name: {unfit}")
        there = _look(path)
        if there and (there.st_dev, there.st_ino) in made:
            # Asking the file system is safer than guessing its rules about case and accents.
            raise Damaged(
                "this folder cannot hold it next to another name that differs only in "
                "case or accents"
            )
        try:
            if entry.kind == FOLDER:
                self._enter(entry, path, where, there, depth)
            elif entry.kind == FILE:
                self._file(entry, path, where, there)
            else:
                self._link(entry, path, there)
        finally:
            if now := _look(path):
                made.add((now.st_dev, now.st_ino))

    def _enter(
        self, entry: Entry, path: str, where: str, there: os.stat_result | None, depth: int
    ) -> None:
        if there and not _is_real_folder(there):
            # Never walk through a link: it may lead out of the target.
            self._make_way(there, path)
            there = None
        if not there:
            os.mkdir(path)
        self.folder(entry, path, f"{where}/", there is None, depth + 1)

    def _file(self, entry: Entry, path: str, where: str, there: os.stat_result | None) -> None:
        if there and self._is_same_file(entry, path, there):
            self.report.kept += 1
            return
        if there:
            self._make_way(there, path, remove=False)
        part = os.path.join(os.path.dirname(path), f".snapvault-{secrets.token_hex(8)}.part")
        try:
            size = 0
            with open(part, "xb") as file:
                for blob_id in entry.content:
                    data = self.repository.read_blob(DATA, blob_id)
                    file.write(data)
                    size += len(data)
            if size != entry.size:
                raise Damaged("the chunks do not add up to the size of the file")
            if self.verify and not self._has_content(entry, part):
                raise Damaged("the file reads back differently than it was written")
            self._dress(entry, part, where)
            if there and IS_WINDOWS:
                os.chmod(path, stat.S_IWRITE)  # Windows refuses to replace a read-only file
            os.replace(part, path)
        except BaseException:
            with suppress(OSError):
                os.chmod(part, stat.S_IWRITE)
                os.unlink(part)
            raise
        self.report.files += 1
        self.report.size += size
        if entry.changing:
            self._note(where, "it was changing during the backup, so it may be a mix")

    def _link(self, entry: Entry, path: str, there: os.stat_result | None) -> None:
        if there and scan.is_link(there) and os.readlink(path) == entry.target:
            self.report.kept += 1
            return
        if there:
            self._make_way(there, path)
        # A link is restored as it was, wherever it points. Nothing is ever written through it.
        os.symlink(entry.target, path, target_is_directory=entry.to_folder)
        if os.utime in os.supports_follow_symlinks:
            os.utime(path, ns=(entry.mtime_ns, entry.mtime_ns), follow_symlinks=False)
        self.report.links += 1

    def _make_way(self, there: os.stat_result, path: str, remove: bool = True) -> None:
        if stat.S_ISDIR(there.st_mode):
            raise Damaged("a folder is in the way")
        if not self.overwrite:
            raise Damaged("something else is there already. Overwriting has to be asked for")
        if remove:
            os.unlink(path)

    def _is_same_file(self, entry: Entry, path: str, there: os.stat_result) -> bool:
        writable = 0o200 if IS_WINDOWS else 0o777
        return (
            stat.S_ISREG(there.st_mode)
            and there.st_size == entry.size
            and there.st_mtime_ns // CLOCK == entry.mtime_ns // CLOCK
            and there.st_mode & writable == entry.mode & writable
            and self._has_content(entry, path)
        )

    def _has_content(self, entry: Entry, path: str) -> bool:
        with open(path, "rb") as file:
            for blob_id, size in self._parts(entry):
                if self.repository.keys.blob_id(DATA, file.read(size)) != blob_id:
                    return False
            return not file.read(1)

    def _parts(self, entry: Entry) -> Iterator[tuple[bytes, int]]:
        for blob_id in entry.content:
            place = self.repository.index.places.get((DATA, blob_id))
            if place is None:
                raise Damaged("a chunk is missing from the index")
            yield blob_id, place[1].raw

    def _dress(self, entry: Entry, path: str, where: str) -> None:
        """Set time and mode. Without them a file is still worth having."""
        try:
            os.utime(path, ns=(entry.mtime_ns, entry.mtime_ns))
            if not IS_WINDOWS or entry.kind == FILE:
                os.chmod(path, entry.mode)
        except OSError as error:
            self._problem(where, f"restored, but without its time or mode: {error.strerror}")

    def _problem(self, where: str, why: str) -> None:
        self.report.problems.append(Problem(where, why))

    def _note(self, where: str, why: str) -> None:
        self.report.notes.append(Problem(where, why))


def _look(path: str) -> os.stat_result | None:
    try:
        return os.lstat(path)
    except FileNotFoundError:
        return None


def _is_real_folder(info: os.stat_result) -> bool:
    return stat.S_ISDIR(info.st_mode) and scan.odd_kind(info) is None


_RESERVED = {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"} | {
    f"{port}{number}" for port in ("COM", "LPT") for number in "123456789\u00b9\u00b2\u00b3"
}


def unfit_for_windows(name: str) -> str | None:
    """Why Windows cannot hold this name, or would quietly give it another meaning."""
    if any(letter in '\\/:*?"<>|' or letter < " " for letter in name):
        return "it has a character with a special meaning"  # "a:b" is a stream of the file a
    if name.endswith((".", " ")):
        return "it ends with a dot or a space"
    if name.split(".")[0].rstrip(" ").upper() in _RESERVED:
        return "it is the name of a device"
    return None
