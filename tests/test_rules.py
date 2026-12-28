"""The parts without I/O: retention, prune plans, keys, formats."""

from __future__ import annotations

import hashlib
import itertools
import json
import random
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from snapvault import crypto
from snapvault.backup import back_up
from snapvault.chunker import ChunkSizes
from snapvault.crypto import FileCipher, Keys, ScryptCost, make_key_file, new_vault, open_key_file
from snapvault.errors import Damaged, Refused, WrongPassword
from snapvault.packs import DATA, Blob, BlobKey, PackInfo
from snapvault.prune import forget, make_plan, prune
from snapvault.repository import Repository
from snapvault.retention import Policy, to_keep
from tests.support import CHEAP, PASSWORD, FakeDisk, new_repository, reopen, stored, write

NS = 10**9


def simple_keep(times: list[int], policy: Policy) -> set[int]:
    """The definition: for each rule, the newest of each of the last N periods that have one."""
    formats = {"hourly": "%Y%m%d%H", "daily": "%Y%m%d", "weekly": "%G%V", "monthly": "%Y%m",
               "yearly": "%Y"}  # fmt: skip
    order = sorted(range(len(times)), key=lambda i: (times[i], i))
    kept = set(order[len(order) - policy.last :]) if policy.last else set()
    for rule, style in formats.items():
        newest = {datetime.fromtimestamp(times[i] / NS, UTC).strftime(style): i for i in order}
        periods = sorted(newest)
        count = getattr(policy, rule)
        kept |= {newest[period] for period in periods[len(periods) - count :]} if count else set()
        if count > len(periods):
            kept |= set(newest.values())
    return kept


@pytest.mark.parametrize("seed", range(100))
def test_retention_matches_its_definition(seed: int) -> None:
    rng = random.Random(seed)
    start = datetime(2024, 12, 20, tzinfo=UTC)
    spread = rng.choice([60, 3000, 60_000, 2_000_000])
    times = [
        int((start + timedelta(minutes=rng.randrange(spread))).timestamp()) * NS
        for _ in range(rng.randrange(60))
    ]
    policy = Policy(*(rng.choice([0, 0, 1, 2, 5, 100]) for _ in range(6)))
    if policy.last > len(times):
        policy = Policy(
            len(times),
            *(getattr(policy, r) for r in ("hourly", "daily", "weekly", "monthly", "yearly")),
        )
    assert to_keep(times, policy) == simple_keep(times, policy)


def test_forget_keeps_folders_apart(tmp_path: Path) -> None:
    repository = new_repository(FakeDisk())
    for name in ("one", "two"):
        for hour in range(3):
            write(tmp_path / name, {"file": f"{name}{hour}".encode()})
            back_up(repository, tmp_path / name, clock=itertools.repeat(hour * 3600 * NS).__next__)
    with pytest.raises(Refused):
        forget(repository, Policy())
    kept, removed = forget(repository, Policy(last=1), dry_run=True)
    assert (len(kept), len(removed), len(repository.snapshots()[0])) == (2, 4, 6)
    forget(repository, Policy(last=1))
    left = repository.snapshots()[0]
    assert {Path(snapshot.source).name for snapshot in left} == {"one", "two"}
    assert all(snapshot.started == 2 * 3600 * NS for snapshot in left)


@pytest.mark.parametrize("seed", range(100))
def test_a_prune_plan_keeps_each_used_chunk_once(seed: int) -> None:
    rng = random.Random(seed)
    packs = {}
    for number in range(rng.randrange(12)):
        blobs, offset = [], 40
        for name in rng.sample(range(30), rng.randint(1, 10)):
            size = 20 + name * 7
            blobs.append(Blob(DATA, 0, bytes([name]) * 32, offset, size, size))
            offset += size
        packs[f"{number:064x}"] = PackInfo(offset + 50, tuple(blobs))
    there = sorted({blob.key for info in packs.values() for blob in info.blobs})
    used: set[BlobKey] = set(rng.sample(there, rng.randint(0, len(there))))
    limit = rng.choice([0, 0.05, 0.3, 1])
    plan = make_plan(packs, used, limit)

    assert sorted([*plan.keep, *plan.repack, *plan.drop]) == sorted(packs)
    copied = [blob.key for blobs in plan.repack.values() for blob in blobs]
    kept = {blob.key for name in plan.keep for blob in packs[name].blobs}
    assert used <= kept | set(copied)
    assert len(copied) == len(set(copied)) and set(copied) <= used
    size = sum(packs[name].size for name in plan.keep)
    size += sum(blob.stored for blobs in plan.repack.values() for blob in blobs)
    # Waste is what is stored beyond one copy of each used chunk.
    needed = sum(20 + key[1][0] * 7 for key in used)
    overhead = 90 * len(plan.keep) + 90 * len(plan.repack)
    waste = size - needed
    assert waste - overhead <= limit * (size + overhead)


def test_prune_reports_what_it_would_do(tmp_path: Path) -> None:
    disk = FakeDisk()
    repository = new_repository(disk)
    for content in (b"a" * 9000, random.Random(1).randbytes(9000)):
        back_up(repository, write(tmp_path / "files", {"file": content}))
    forget(repository, Policy(last=1))
    files = dict(disk.files)
    plan = prune(reopen(disk), max_unused=0, dry_run=True)
    assert disk.files == files
    done = prune(reopen(disk), max_unused=0)
    assert (plan.kept, plan.repacked, plan.dropped) == (done.kept, done.repacked, done.dropped)
    assert done.after < done.before
    everything = {name for name in disk.files if not name.startswith("keys/")}
    prune(reopen(disk), max_unused=0)  # nothing left to do, so nothing is touched
    assert everything == {name for name in disk.files if not name.startswith("keys/")}


def test_passwords(tmp_path: Path) -> None:
    disk = FakeDisk()
    repository = new_repository(disk)
    folder = write(tmp_path / "files", {"a": b"a" * 500})
    snapshot = back_up(repository, folder).snapshot
    packs = {name: file.content for name, file in disk.files.items() if name[:4] != "keys"}

    with pytest.raises(WrongPassword):
        Repository.open(disk, "wrong")
    repository.change_password("second", CHEAP)
    with pytest.raises(WrongPassword):
        reopen(disk)
    again = Repository.open(disk, "second")
    assert stored(again, again.snapshot(snapshot))["a"][1] == b"a" * 500
    # Nothing but the key file was written.
    assert packs == {n: file.content for n, file in disk.files.items() if n[:4] != "keys"}

    third = again.add_password("third", CHEAP)
    assert Repository.open(disk, "third").id == Repository.open(disk, "second").id
    with pytest.raises(Refused):
        again.remove_password(again.key_file)
    again.remove_password(third)
    with pytest.raises(WrongPassword):
        Repository.open(disk, "third")
    with pytest.raises(Refused):
        again.add_password("", CHEAP)


def test_two_people_cannot_remove_each_other(tmp_path: Path) -> None:
    disk = FakeDisk()
    one = new_repository(disk)
    two = Repository.open(disk, "two") if one.add_password("two", CHEAP) else one
    two.remove_password(one.key_file)
    with pytest.raises(Refused):
        one.remove_password(two.key_file)
    assert Repository.open(disk, "two").id == one.id


def test_a_snapshot_that_is_forgotten_while_we_list_is_no_damage(tmp_path: Path) -> None:
    class Late(FakeDisk):
        def list(self, path: str) -> dict[str, int]:
            return super().list(path) | ({"0" * 64: 100} if path == "snapshots" else {})

    disk = FakeDisk()
    back_up(new_repository(disk), write(tmp_path / "files", {"a": b"a"}))
    late = Late()
    late.files = disk.files
    found, problems = reopen(late).snapshots()
    assert len(found) == 1 and not problems


def test_the_same_password_typed_on_another_system() -> None:
    disk = FakeDisk()
    Repository.create(disk, "caf\u00e9", cost=CHEAP)
    Repository.open(disk, "cafe\u0301")


def test_a_damaged_key_file_is_not_called_a_wrong_password() -> None:
    disk = FakeDisk()
    new_repository(disk)
    (name,) = disk.list("keys")
    disk.files[f"keys/{name}"].content = disk.files[f"keys/{name}"].content.replace(b"8", b"9")
    with pytest.raises(Damaged):
        reopen(disk)


def test_a_key_file_cannot_ask_for_endless_work() -> None:
    name, content = make_key_file(new_vault(ChunkSizes()), PASSWORD, CHEAP)
    header = json.loads(content)
    for change in ({"n": 2**30}, {"p": 10**6}, {"r": 0}, {"salt": 5}, {"n": 3}, {"sealed": None}):
        forged = json.dumps(header | change).encode()
        with pytest.raises(Damaged):
            open_key_file(hashlib.sha256(forged).hexdigest(), forged, PASSWORD)
    # A changed header with a matching checksum is caught by the seal.
    forged = json.dumps(header | {"n": 4}).encode()
    with pytest.raises(WrongPassword):
        open_key_file(hashlib.sha256(forged).hexdigest(), forged, PASSWORD)
    assert open_key_file(name, content, PASSWORD).sizes == ChunkSizes()


def test_the_default_cost_is_not_cheap() -> None:
    cost = ScryptCost()
    assert 128 * cost.n * cost.r == 128 << 20


def test_no_key_is_ever_used_twice_with_the_same_nonce(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    used: list[tuple[bytes, int]] = []

    class Recorder(FileCipher):
        def __init__(self, key: bytes) -> None:
            super().__init__(key)
            self.key = key

        def seal(self, offset: int, data: bytes, binding: bytes) -> bytes:
            used.append((self.key, offset))
            return super().seal(offset, data, binding)

    monkeypatch.setattr(crypto, "FileCipher", Recorder)
    disk = FakeDisk()
    repository = new_repository(disk)
    repository.pack_size = 2000
    rng = random.Random(1)
    for _ in range(5):
        write(tmp_path / "files", {"a": rng.randbytes(9000), "b": b"b" * rng.randint(1, 5000)})
        back_up(repository, tmp_path / "files")
    forget(repository, Policy(last=2))
    prune(reopen(disk), max_unused=0)
    reopen(disk).change_password("other", CHEAP)
    assert len(used) > 150
    assert len(set(used)) == len(used)


def test_names_and_cuts_are_different_in_every_repository() -> None:
    one, two = Keys(b"1" * 32), Keys(b"2" * 32)
    assert one.blob_id(1, b"x") != two.blob_id(1, b"x")
    assert one.blob_id(1, b"x") != one.blob_id(2, b"x")
    assert one.gear != two.gear


def test_nothing_readable_is_on_the_disk(tmp_path: Path) -> None:
    disk = FakeDisk()
    folder = write(tmp_path / "files", {"secret-name": b"secret-content " * 10})
    back_up(new_repository(disk), folder, host="secret-host")
    assert not any(b"secret" in file.content for file in disk.files.values())
