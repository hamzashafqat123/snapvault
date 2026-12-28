"""A repository on disk: keys, packs, index, snapshots and the lock.

    keys/        the master key, wrapped with a password. A repository exists once this has a file
    packs/       chunks
    index/       which chunk is where. Can be rebuilt from the packs
    snapshots/   one small file per backup
    tmp/         files being written
    lock         held with an operating system lock, its content does not matter

Files are never changed. Each appears complete under its final name or not at all, and in this
order: packs, then the index that lists them, then the snapshot that needs them.
"""

from __future__ import annotations

import json
import secrets
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field

from snapvault.chunker import Chunker, ChunkSizes
from snapvault.crypto import (
    Keys,
    ScryptCost,
    Vault,
    make_key_file,
    new_vault,
    open_key_file,
)
from snapvault.disk import Disk
from snapvault.errors import (
    Busy,
    Damaged,
    NotARepository,
    Problem,
    Refused,
    StorageFailed,
    WrongPassword,
)
from snapvault.packs import (
    TREE,
    Blob,
    BlobKey,
    PackBuilder,
    PackInfo,
    PackReader,
    decode_index,
    encode_index,
    open_file,
    seal_file,
)
from snapvault.tree import FOLDER, Entry, decode_folder

AREAS = ("packs", "index", "snapshots", "tmp", "keys")


@dataclass(frozen=True)
class Snapshot:
    id: str
    started: int  # ns since 1970
    finished: int
    host: str
    source: str
    root: Entry
    files: int
    size: int
    problems: tuple[Problem, ...] = ()

    @property
    def short(self) -> str:
        return self.id[:12]


@dataclass
class Index:
    packs: dict[str, PackInfo] = field(default_factory=dict)
    places: dict[BlobKey, tuple[str, Blob]] = field(default_factory=dict)

    def add(self, pack: str, info: PackInfo) -> None:
        self.packs[pack] = info
        for blob in info.blobs:
            self.places.setdefault(blob.key, (pack, blob))


class Repository:
    def __init__(self, disk: Disk, vault: Vault, key_file: str) -> None:
        self.disk = disk
        self.id = vault.repository
        self.sizes = vault.sizes
        self.keys = Keys(vault.master)
        self.chunker = Chunker(vault.sizes, self.keys.gear)
        self.index = Index()
        self.key_file = key_file  # the one that our password opened
        self.wait = 0.0  # seconds to wait for the lock
        self.pack_size = 16 << 20
        self.packs_per_index = 16
        self._vault = vault

    # Opening and passwords

    @classmethod
    def create(
        cls,
        disk: Disk,
        password: str,
        sizes: ChunkSizes | None = None,
        cost: ScryptCost | None = None,
    ) -> Repository:
        if any(disk.list(area) for area in ("keys", "packs", "index", "snapshots")):
            raise Refused("there already is a repository, or the remains of one")
        for area in AREAS:
            disk.make_folder(area)
        vault = new_vault(sizes or ChunkSizes())
        name, content = make_key_file(vault, password, cost or ScryptCost())
        _put(disk, "keys", name, content)
        return cls(disk, vault, name)

    @classmethod
    def open(cls, disk: Disk, password: str) -> Repository:
        names = disk.list("keys")
        if not names:
            raise NotARepository("there is no SnapVault repository here")
        failures: list[Exception] = []
        for name in sorted(names):
            try:
                return cls(disk, open_key_file(name, disk.read(f"keys/{name}"), password), name)
            except (Damaged, WrongPassword) as error:
                failures.append(error)
        damaged = [error for error in failures if isinstance(error, Damaged)]
        if len(damaged) == len(failures):
            raise damaged[0]
        also = f" ({damaged[0]})" if damaged else ""
        raise WrongPassword(f"wrong password{also}")

    def key_files(self) -> list[str]:
        return sorted(self.disk.list("keys"))

    def add_password(self, password: str, cost: ScryptCost | None = None) -> str:
        name, content = make_key_file(self._vault, password, cost or ScryptCost())
        with self.lock():
            _put(self.disk, "keys", name, content)
        return name

    def remove_password(self, key_file: str) -> None:
        with self.lock(exclusive=True):
            names = self.disk.list("keys")
            if key_file not in names:
                raise Refused("there is no such key file")
            # Two people who remove each other's key file at once would lose everything.
            if key_file == self.key_file or self.key_file not in names:
                raise Refused("the key file in use has to stay. Open with another password first")
            self._delete("keys", key_file)

    def change_password(self, password: str, cost: ScryptCost | None = None) -> None:
        """Write the new key file, then delete the old. After a crash in between both work."""
        name, content = make_key_file(self._vault, password, cost or ScryptCost())
        with self.lock(exclusive=True):
            _put(self.disk, "keys", name, content)
            old, self.key_file = self.key_file, name
            self._delete("keys", old)

    # Lock

    @contextmanager
    def lock(self, exclusive: bool = False) -> Iterator[None]:
        """Shared for everything that only adds or reads, exclusive for what removes packs."""
        deadline = time.monotonic() + self.wait
        while (release := self.disk.try_lock("lock", exclusive)) is None:
            if time.monotonic() >= deadline:
                raise Busy("another process is using the repository")
            time.sleep(0.05)
        try:
            yield
        finally:
            release()

    # Index and chunks

    def load_index(self) -> None:
        """Always under the lock: what is read without it may describe deleted packs."""
        index, problems = self.read_index()
        if problems:
            raise Damaged(f"{problems[0].where} is damaged. Run rebuild-index")
        self.index = index

    def read_index(self) -> tuple[Index, list[Problem]]:
        index, problems = Index(), []
        for name in sorted(self.disk.list("index")):
            try:
                packs = decode_index(self._read_file("index", name))
            except (Damaged, OSError) as error:
                problems.append(Problem(f"index/{name}", str(error)))
                continue
            for pack, info in packs.items():
                index.add(pack, info)
        return index, problems

    def read_blob(self, kind: int, blob_id: bytes) -> bytes:
        """The chunk with this name, proven to be exactly what was stored, or `Damaged`."""
        place = self.index.places.get((kind, blob_id))
        if place is None:
            raise Damaged("a chunk is missing from the index")
        pack, blob = place
        try:
            return self.open_pack(pack).blob(blob)
        except FileNotFoundError:
            raise Damaged(f"pack {pack[:12]} is missing") from None
        except Damaged as error:
            raise Damaged(f"{error} (pack {pack[:12]})") from None

    def open_pack(self, name: str) -> PackReader:
        path = f"packs/{name}"
        return PackReader(self.keys, name, lambda at, length: self.disk.read(path, at, length))

    def read_folder(self, folder: Entry) -> list[Entry]:
        return decode_folder(b"".join(self.read_blob(TREE, part) for part in folder.content))

    # Snapshots

    def snapshots(self) -> tuple[list[Snapshot], list[Problem]]:
        """All snapshots, oldest first, and those that cannot be read."""
        found, problems = [], []
        for name in self.disk.list("snapshots"):
            try:
                found.append(self._decode_snapshot(name, self._read_file("snapshots", name)))
            except FileNotFoundError:
                continue  # forgotten by someone else since we looked
            except (Damaged, OSError) as error:
                problems.append(Problem(f"snapshots/{name}", str(error)))
        return sorted(found, key=lambda s: (s.started, s.id)), problems

    def snapshot(self, wanted: str) -> Snapshot:
        """Find one by its id, the beginning of its id, or "latest"."""
        found, problems = self.snapshots()
        if wanted == "latest":
            if problems:
                raise Damaged(f"{problems[0].where} is damaged. Name the snapshot you want")
            if not found:
                raise Refused("there are no snapshots")
            return found[-1]
        matches = [snapshot for snapshot in found if wanted and snapshot.id.startswith(wanted)]
        if len(matches) != 1:
            raise Refused(
                f"{'several snapshots start' if matches else 'no snapshot starts'} with {wanted!r}"
            )
        return matches[0]

    def save_snapshot(self, content: dict[str, object]) -> str:
        return self._save("snapshots", json.dumps(content).encode())

    def delete_snapshots(self, ids: Iterable[str]) -> None:
        for snapshot_id in ids:
            self._delete("snapshots", snapshot_id)

    @staticmethod
    def _decode_snapshot(name: str, content: bytes) -> Snapshot:
        try:
            row = json.loads(content)
            if row["snapvault"] != 1:
                raise Damaged("the snapshot has a format this version does not know")
            root = Entry.decode(row["root"])
            if root.kind != FOLDER:
                raise Damaged("the snapshot is not of a folder")
            return Snapshot(
                id=name,
                started=row["started"],
                finished=row["finished"],
                host=row["host"],
                source=row["source"],
                root=root,
                files=row["files"],
                size=row["size"],
                problems=tuple(Problem(*problem) for problem in row["problems"]),
            )
        except (ValueError, KeyError, TypeError):
            raise Damaged("the snapshot cannot be parsed") from None

    # Files

    def save_pack(self, builder: PackBuilder) -> PackInfo:
        content = builder.finish()
        _put(self.disk, "packs", builder.name, content)
        return PackInfo(len(content), tuple(builder.blobs))

    def save_index(self, packs: Iterable[tuple[str, PackInfo]]) -> str:
        return self._save("index", encode_index(packs))

    def _save(self, area: str, content: bytes) -> str:
        name, sealed = seal_file(self.keys, area, content)
        _put(self.disk, area, name, sealed)
        return name

    def _read_file(self, area: str, name: str) -> bytes:
        try:
            return open_file(self.keys, area, name, self.disk.read(f"{area}/{name}"))
        except ValueError:  # the name is not hex
            raise Damaged("this is not a file of the repository") from None

    def _delete(self, area: str, name: str) -> None:
        self.disk.delete(f"{area}/{name}")
        self.disk.sync_folder(area)

    def delete_all(self, area: str, names: Iterable[str]) -> None:
        """Delete files and make sure that this has happened before anything that follows."""
        for name in names:
            self.disk.delete(f"{area}/{name}")
        self.disk.sync_folder(area)


class BlobWriter:
    """Stores chunks that the repository does not have yet, many to a pack."""

    def __init__(self, repository: Repository) -> None:
        self._repository = repository
        self._builder: PackBuilder | None = None
        self._waiting: set[BlobKey] = set()  # in the builder, not on disk yet
        self._unlisted: list[tuple[str, PackInfo]] = []  # on disk, not in an index file yet
        self.written: set[str] = set()
        self.new_blobs = 0
        self.new_bytes = 0
        self.stored_bytes = 0

    def add(self, kind: int, data: bytes) -> bytes:
        blob_id = self._repository.keys.blob_id(kind, data)
        key = (kind, blob_id)
        if key not in self._repository.index.places and key not in self._waiting:
            self.append(kind, blob_id, data)
        return blob_id

    def append(self, kind: int, blob_id: bytes, data: bytes) -> None:
        """Store without asking whether it is there already."""
        if self._builder is None:
            self._builder = PackBuilder(self._repository.keys)
        blob = self._builder.add(kind, blob_id, data)
        self._waiting.add(blob.key)
        self.new_blobs += 1
        self.new_bytes += blob.raw
        self.stored_bytes += blob.stored
        if self._builder.size >= self._repository.pack_size:
            self.flush_pack()
            if len(self._unlisted) >= self._repository.packs_per_index:
                self.flush_index()

    def store(self, kind: int, read: Callable[[int], bytes]) -> tuple[tuple[bytes, ...], int]:
        """Cut a stream into chunks and store them. Returns their names and the total size."""
        names, size = [], 0
        for chunk in self._repository.chunker.split(read):
            names.append(self.add(kind, chunk))
            size += len(chunk)
        return tuple(names), size

    def flush_pack(self) -> None:
        if self._builder is None:
            return
        info = self._repository.save_pack(self._builder)
        self._repository.index.add(self._builder.name, info)
        self._unlisted.append((self._builder.name, info))
        self.written.add(self._builder.name)
        self._builder = None
        self._waiting.clear()

    def flush_index(self) -> None:
        """After this, a later backup can use the packs even if this one is interrupted."""
        self.flush_pack()
        if self._unlisted:
            self._repository.save_index(self._unlisted)
            self._unlisted = []


def _put(disk: Disk, area: str, name: str, content: bytes) -> None:
    """Write a file so that its final name only ever leads to the complete content."""
    temporary = f"tmp/{secrets.token_hex(16)}"
    try:
        disk.write(temporary, content)
        disk.sync(temporary)
        disk.rename(temporary, f"{area}/{name}")
        disk.sync_folder(area)
    except OSError as error:
        with suppress(OSError):  # prune clears tmp as well
            disk.delete(temporary)
        # Not an OSError any more: a backup survives those, as they mean an unreadable file.
        why = error.strerror or str(error)
        raise StorageFailed(f"cannot write to the repository: {why}") from error
