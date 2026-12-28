"""Forget snapshots, and free the space that no snapshot needs any more.

`prune` works under the exclusive lock, in an order in which every step leaves a complete
repository behind:

    1. write the chunks worth keeping from wasteful packs into new packs
    2. write one new index of everything that stays
    3. delete the old index files
    4. delete the old packs, which no index mentions now
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field

from snapvault.errors import Damaged, Problem, Refused
from snapvault.packs import DATA, TREE, Blob, BlobKey, PackInfo
from snapvault.repository import BlobWriter, Repository, Snapshot
from snapvault.retention import Policy, to_keep
from snapvault.tree import FILE, FOLDER, MAX_DEPTH, Entry


def forget(
    repository: Repository, policy: Policy, *, dry_run: bool = False
) -> tuple[list[Snapshot], list[Snapshot]]:
    """Apply the policy to each source folder on its own. Returns kept and removed snapshots."""
    if policy.keeps_nothing:
        raise Refused("this policy would remove every snapshot")
    with repository.lock():
        groups: dict[tuple[str, str], list[Snapshot]] = {}
        for snapshot in repository.snapshots()[0]:
            groups.setdefault((snapshot.host, snapshot.source), []).append(snapshot)
        kept: list[Snapshot] = []
        removed: list[Snapshot] = []
        for group in groups.values():
            stay = to_keep([snapshot.started for snapshot in group], policy)
            for index, snapshot in enumerate(group):
                (kept if index in stay else removed).append(snapshot)
        if not dry_run:
            repository.delete_snapshots(snapshot.id for snapshot in removed)
    return kept, removed


def forget_these(repository: Repository, wanted: Iterable[str]) -> list[str]:
    """Remove snapshots by the beginning of their id, also those that are damaged."""
    with repository.lock():
        names = repository.disk.list("snapshots")
        chosen = []
        for start in wanted:
            matches = [name for name in names if start and name.startswith(start)]
            if len(matches) != 1:
                raise Refused(f"{len(matches)} snapshots start with {start!r}")
            chosen.append(matches[0])
        repository.delete_snapshots(dict.fromkeys(chosen))
    return chosen


@dataclass
class Plan:
    keep: list[str] = field(default_factory=list)
    repack: dict[str, list[Blob]] = field(default_factory=dict)  # pack -> chunks to copy
    drop: list[str] = field(default_factory=list)


def make_plan(packs: Mapping[str, PackInfo], used: set[BlobKey], max_unused: float) -> Plan:
    """Decide what happens to each pack. Pure.

    `max_unused` is the share of the remaining bytes that may be waste. Leaving a little is much
    cheaper than rewriting a pack for each chunk that is gone.
    """
    plan = Plan()
    open_keys = set(used)
    needed: dict[str, list[Blob]] = {}

    def share(name: str) -> float:
        blobs = packs[name].blobs
        return sum(b.stored for b in blobs if b.key in used) / max(1, sum(b.stored for b in blobs))

    # Two backups at once may both have stored a chunk. One copy is enough: the one in the pack
    # that has to stay most.
    for name in sorted(packs, key=lambda name: (-share(name), name)):
        needed[name] = []
        for blob in packs[name].blobs:
            if blob.key in open_keys:
                open_keys.remove(blob.key)
                needed[name].append(blob)

    waste = {}
    total = 0
    for name, blobs in needed.items():
        if not blobs:
            plan.drop.append(name)
            continue
        plan.keep.append(name)
        total += packs[name].size
        waste[name] = sum(b.stored for b in packs[name].blobs) - sum(b.stored for b in blobs)
    unused = sum(waste.values())
    for name in sorted(waste, key=lambda name: (-waste[name] / packs[name].size, name)):
        if not waste[name] or unused <= max_unused * total:
            break
        plan.keep.remove(name)
        plan.repack[name] = needed[name]
        unused -= waste[name]
        total -= waste[name]
    return plan


@dataclass
class PruneReport:
    snapshots: int
    chunks: int  # in use
    kept: int  # packs
    repacked: int
    dropped: int
    before: int  # bytes in packs
    after: int


def prune(
    repository: Repository,
    *,
    max_unused: float = 0.05,
    dry_run: bool = False,
) -> PruneReport:
    with repository.lock(exclusive=True):
        snapshots, problems = repository.snapshots()
        if problems:
            # Its chunks would look unused. Repair it or forget it by name, but do not guess.
            raise Damaged(f"{problems[0].where} cannot be read, so nothing was removed")
        repository.load_index()
        sizes = repository.disk.list("packs")
        whole = {
            name: info
            for name, info in repository.index.packs.items()
            if sizes.get(name) == info.size
        }
        used = find_used(repository, snapshots)
        if used - {blob.key for info in whole.values() for blob in info.blobs}:
            raise Damaged(
                "chunks that snapshots need are missing, so nothing was removed. Run check"
            )
        plan = make_plan(whole, used, max_unused)

        writer = BlobWriter(repository)
        if not dry_run:
            for name, blobs in plan.repack.items():
                reader = repository.open_pack(name)
                for blob in blobs:
                    writer.append(blob.kind, blob.id, reader.blob(blob))
            writer.flush_pack()
        staying = [*plan.keep, *sorted(writer.written)]
        obsolete = sorted(sizes.keys() - set(staying))
        if dry_run:
            obsolete = []
        elif obsolete or len(repository.disk.list("index")) > 1:
            index = repository.save_index((name, repository.index.packs[name]) for name in staying)
            repository.delete_all("index", sorted(repository.disk.list("index").keys() - {index}))
            repository.delete_all("packs", obsolete)
        if not dry_run:
            repository.delete_all("tmp", sorted(repository.disk.list("tmp")))

        before = sum(sizes.values())
        if dry_run:
            saved = sum(sizes[name] for name in sizes.keys() - set(plan.keep))
            after = before - saved + sum(b.stored for bs in plan.repack.values() for b in bs)
        else:
            after = sum(repository.disk.list("packs").values())
        return PruneReport(
            snapshots=len(snapshots),
            chunks=len(used),
            kept=len(plan.keep),
            repacked=len(plan.repack),
            dropped=len(sizes) - len(plan.keep) - len(plan.repack),
            before=before,
            after=after,
        )


def find_used(repository: Repository, snapshots: Iterable[Snapshot]) -> set[BlobKey]:
    """Every chunk that a snapshot needs. Raises if a listing cannot be read."""
    used: set[BlobKey] = set()

    def visit(folder: Entry, depth: int) -> None:
        listing = [(TREE, part) for part in folder.content]
        if depth > MAX_DEPTH:
            raise Damaged("the folders are nested too deep")
        if listing and used.issuperset(listing) and folder.content in visited:
            return
        visited.add(folder.content)
        used.update(listing)
        for entry in repository.read_folder(folder):
            if entry.kind == FOLDER:
                visit(entry, depth + 1)
            elif entry.kind == FILE:
                used.update((DATA, part) for part in entry.content)

    visited: set[tuple[bytes, ...]] = set()
    for snapshot in snapshots:
        visit(snapshot.root, 0)
    return used


@dataclass
class RebuildReport:
    packs: int = 0
    chunks: int = 0
    problems: list[Problem] = field(default_factory=list)


def rebuild_index(repository: Repository, read_data: bool = False) -> RebuildReport:
    """Make a new index from the packs themselves.

    With `read_data` damaged chunks are left out of it. The next backup then stores them again if
    the files still have that content, which also repairs older snapshots.
    """
    report = RebuildReport()
    with repository.lock(exclusive=True):
        packs = []
        for name, size in sorted(repository.disk.list("packs").items()):
            try:
                reader = repository.open_pack(name)
                info = reader.directory(size)
            except (Damaged, ValueError, OSError) as error:
                report.problems.append(Problem(f"packs/{name}", str(error)))
                continue
            if read_data:
                good = []
                for blob in info.blobs:
                    try:
                        reader.blob(blob)
                        good.append(blob)
                    except Damaged as error:
                        report.problems.append(Problem(f"packs/{name}", str(error)))
                info = PackInfo(size, tuple(good))
            packs.append((name, info))
            report.packs += 1
            report.chunks += len(info.blobs)
        index = repository.save_index(packs)
        repository.delete_all("index", sorted(repository.disk.list("index").keys() - {index}))
    return report
