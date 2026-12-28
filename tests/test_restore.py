"""Restores stay inside the target and never replace something without being asked."""

from __future__ import annotations

import os
import sys
from io import BytesIO
from pathlib import Path

import pytest

from snapvault.backup import back_up
from snapvault.disk import LocalDisk
from snapvault.errors import Damaged, Refused, SnapVaultError
from snapvault.packs import DATA, TREE
from snapvault.repository import BlobWriter, Repository, Snapshot
from snapvault.restore import restore, unfit_for_windows
from snapvault.tree import FILE, FOLDER, LINK, Entry, encode_folder
from tests.support import FakeDisk, look_at, new_repository, write

TIME = 1_500_000_000 * 10**9


@pytest.fixture
def repository() -> Repository:
    return new_repository(FakeDisk())


class Forger:
    """Writes snapshots that `back_up` never would. It has the password, but bad intentions."""

    def __init__(self, repository: Repository) -> None:
        self.repository = repository
        self.writer = BlobWriter(repository)

    def file(self, name: str, content: bytes = b"evil", size: int | None = None) -> Entry:
        parts, real = self.writer.store(DATA, BytesIO(content).read)
        return Entry(name, FILE, 0o644, TIME, size=real if size is None else size, content=parts)

    def folder(self, name: str, *entries: Entry) -> Entry:
        parts, _ = self.writer.store(TREE, BytesIO(encode_folder(entries)).read)
        return Entry(name, FOLDER, 0o755, TIME, content=parts)

    def snapshot(self, *entries: Entry) -> Snapshot:
        root = self.folder(".", *entries).encode()
        self.writer.flush_index()
        name = self.repository.save_snapshot(
            {"snapvault": 1, "started": TIME, "finished": TIME, "host": "h", "source": "s",
             "root": root, "files": 0, "size": 0, "problems": []}
        )  # fmt: skip
        return self.repository.snapshot(name)


def can_link(folder: Path) -> bool:
    try:
        os.symlink("x", folder / "probe")
    except OSError:
        return False
    (folder / "probe").unlink()
    return True


def folds_case(folder: Path) -> bool:
    (folder / "probe").write_bytes(b"")
    folded = (folder / "PROBE").exists()
    (folder / "probe").unlink()
    return folded


@pytest.mark.parametrize("name", ["..", ".", "", "../evil", "a/b", "/evil", "a\0b"])
def test_impossible_names_are_refused(repository: Repository, tmp_path: Path, name: str) -> None:
    forger = Forger(repository)
    snapshot = forger.snapshot(forger.folder("sub", forger.file(name)), forger.file("z"))
    report = restore(repository, snapshot, tmp_path / "in" / "out")
    assert [problem.where for problem in report.problems] == ["sub"]
    assert "name" in report.problems[0].why
    assert look_at(tmp_path).keys() == {"in", "in/out", "in/out/sub", "in/out/z"}


@pytest.mark.skipif(sys.platform != "win32", reason="these names are harmless elsewhere")
@pytest.mark.parametrize("name", ["..\\evil", "C:\\evil", "a:stream", "NUL", "com1.txt", "dot."])
def test_names_with_a_meaning_on_windows(repository: Repository, tmp_path: Path, name: str) -> None:
    forger = Forger(repository)
    entries = sorted([forger.file(name), forger.file("z")], key=lambda entry: entry.name)
    report = restore(repository, forger.snapshot(*entries), tmp_path / "in" / "out")
    assert [problem.where for problem in report.problems] == [name]
    assert look_at(tmp_path).keys() == {"in", "in/out", "in/out/z"}


def test_what_windows_cannot_hold() -> None:
    bad = ["con", "Nul.txt", "LPT9", "COM\u00b9.log", "aux .c", "a ", "a.", "a?", "a\\b", "\x07"]
    good = ["console", "com", "com10", "lpt0", ".hidden", "a.b", "nul-1", "ü", " a"]
    assert all(unfit_for_windows(name) for name in bad)
    assert not any(unfit_for_windows(name) for name in good)


def test_a_repeated_name_cannot_lead_out_of_the_target(
    repository: Repository, tmp_path: Path
) -> None:
    """First a link that leads outside, then a folder with the same name to write into."""
    outside = tmp_path / "outside"
    outside.mkdir()
    forger = Forger(repository)
    link = Entry("a", LINK, 0o777, TIME, target=str(outside), to_folder=True)
    snapshot = forger.snapshot(link, forger.folder("a", forger.file("evil")))
    with pytest.raises(Damaged, match="repeated"):
        restore(repository, snapshot, tmp_path / "out")
    assert not list(outside.iterdir())


def test_names_that_differ_only_in_case(repository: Repository, tmp_path: Path) -> None:
    forger = Forger(repository)
    snapshot = forger.snapshot(
        forger.file("NAME", b"first"), forger.file("name", b"second"), forger.file("other")
    )
    out = tmp_path / "out"
    report = restore(repository, snapshot, out, overwrite=True)
    if folds_case(out):
        assert [problem.where for problem in report.problems] == ["name"]
        assert "case" in report.problems[0].why
        assert {name: value[1] for name, value in look_at(out).items()} == {
            "NAME": b"first",
            "other": b"evil",
        }
    else:
        assert not report.problems
        assert look_at(out)["name"][1] == b"second"


def test_a_link_and_a_folder_that_differ_only_in_case(
    repository: Repository, tmp_path: Path
) -> None:
    outside, out = tmp_path / "outside", tmp_path / "out"
    outside.mkdir()
    out.mkdir()
    if not can_link(out):
        pytest.skip("this Windows account may not create links")
    forger = Forger(repository)
    link = Entry("A", LINK, 0o777, TIME, target=str(outside), to_folder=True)
    snapshot = forger.snapshot(link, forger.folder("a", forger.file("evil")))
    report = restore(repository, snapshot, out, overwrite=True)
    assert bool(report.problems) == folds_case(tmp_path)
    assert not list(outside.iterdir())


def make_link_to_folder(link: Path, target: Path) -> None:
    """A link if possible, else a junction, which any Windows account can create."""
    try:
        os.symlink(target, link, target_is_directory=True)
    except OSError:
        if sys.platform == "win32":
            import _winapi

            _winapi.CreateJunction(str(target), str(link))


@pytest.mark.parametrize("overwrite", [False, True])
def test_a_link_in_the_target_is_not_followed(
    repository: Repository, tmp_path: Path, overwrite: bool
) -> None:
    outside, out = tmp_path / "outside", tmp_path / "out"
    write(tmp_path / "files", {"sub/file": b"content"})
    back_up(repository, tmp_path / "files")
    outside.mkdir()
    out.mkdir()
    make_link_to_folder(out / "sub", outside)
    report = restore(repository, repository.snapshot("latest"), out, overwrite=overwrite)
    assert not list(outside.iterdir())
    if (out / "sub").is_symlink() or (out / "sub").is_junction():
        assert [problem.where for problem in report.problems] == ["sub"]
    else:
        assert overwrite and (out / "sub" / "file").read_bytes() == b"content"


def test_files_that_exist_are_only_replaced_on_request(
    repository: Repository, tmp_path: Path
) -> None:
    files = write(tmp_path / "files", {"same": b"same", "changed": b"right", "sub/new": b"new"})
    (files / "changed").chmod(0o444)
    back_up(repository, files)
    model = look_at(files)
    snapshot = repository.snapshot("latest")
    out = tmp_path / "out"
    assert restore(repository, snapshot, out).files == 3
    (out / "changed").chmod(0o666)
    write(out, {"changed": b"mine!", "extra": b"extra"})
    (out / "changed").chmod(0o444)
    (out / "sub/new").unlink()

    report = restore(repository, snapshot, out)
    assert (report.files, report.kept) == (1, 1)
    assert [problem.where for problem in report.problems] == ["changed"]
    assert (out / "changed").read_bytes() == b"mine!"
    report = restore(repository, snapshot, out, overwrite=True)
    assert (report.files, report.kept, report.problems) == (1, 2, [])
    now = look_at(out)
    assert now.pop("extra")[1] == b"extra"  # never deletes
    assert now == model
    for path in (files / "changed", out / "changed"):
        path.chmod(0o666)  # so that the temporary folder can be removed


def test_a_folder_is_never_replaced_by_a_file(repository: Repository, tmp_path: Path) -> None:
    back_up(repository, write(tmp_path / "files", {"name": b"file"}))
    out = write(tmp_path / "out", {"name/precious": b"data"})
    report = restore(repository, repository.snapshot("latest"), out, overwrite=True)
    assert [tuple(problem) for problem in report.problems] == [("name", "a folder is in the way")]
    assert (out / "name/precious").read_bytes() == b"data"


def test_a_damaged_file_does_not_stop_the_others(repository: Repository, tmp_path: Path) -> None:
    files = write(tmp_path / "files", {"a": b"a" * 60, "b": b"b" * 3000, "c": b"c"})
    back_up(repository, files)
    place = repository.index.places[DATA, repository.keys.blob_id(DATA, b"a" * 60)]
    disk = repository.disk
    assert isinstance(disk, FakeDisk)
    content = bytearray(disk.files[f"packs/{place[0]}"].content)
    content[place[1].offset] ^= 1
    disk.files[f"packs/{place[0]}"].content = bytes(content)
    report = restore(repository, repository.snapshot("latest"), tmp_path / "out")
    assert [problem.where for problem in report.problems] == ["a"]
    model = look_at(files)
    del model["a"]
    assert look_at(tmp_path / "out") == model  # and no half-written file either


def test_a_wrong_size_is_noticed(repository: Repository, tmp_path: Path) -> None:
    forger = Forger(repository)
    snapshot = forger.snapshot(forger.file("short", b"abc", size=4))
    report = restore(repository, snapshot, tmp_path / "out")
    assert "add up" in report.problems[0].why
    assert not look_at(tmp_path / "out")


def test_what_was_written_is_read_back(
    repository: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    back_up(repository, write(tmp_path / "files", {"a": b"right"}))

    class BadDisk:
        """Reports success and stores something else."""

        def __init__(self, path: str, mode: str) -> None:
            self.file = open(path, mode)  # noqa: SIM115

        def __enter__(self) -> BadDisk:
            return self

        def __exit__(self, *_: object) -> None:
            self.file.close()

        def write(self, data: bytes) -> None:
            self.file.write(b"\0" * len(data))

        def read(self, size: int) -> bytes:
            return bytes(self.file.read(size))

    monkeypatch.setattr(sys.modules[restore.__module__], "open", BadDisk, raising=False)
    report = restore(repository, repository.snapshot("latest"), tmp_path / "out")
    assert "reads back" in report.problems[0].why
    assert not look_at(tmp_path / "out")


def test_endless_nesting_is_refused(repository: Repository, tmp_path: Path) -> None:
    forger = Forger(repository)
    entry = forger.folder("d")
    for _ in range(300):
        entry = forger.folder("d", entry)
    snapshot = forger.snapshot(entry)
    report = restore(repository, snapshot, tmp_path / "out")
    assert "too deep" in report.problems[0].why or "too long" in report.problems[0].why.lower()


def test_links_that_cannot_be_created_are_reported(repository: Repository, tmp_path: Path) -> None:
    forger = Forger(repository)
    snapshot = forger.snapshot(Entry("link", LINK, 0o777, TIME, target="nowhere"))
    report = restore(repository, snapshot, tmp_path / "out")
    assert report.links + len(report.problems) == 1
    assert os.path.lexists(tmp_path / "out" / "link") == bool(report.links)


def test_the_repository_is_no_target(tmp_path: Path) -> None:
    disk = LocalDisk(tmp_path / "repo")
    repository = new_repository(disk)
    back_up(repository, write(tmp_path / "files", {"a": b"a"}))
    for target in ("repo", "repo/packs", "files/../repo/new"):
        with pytest.raises(Refused):
            restore(repository, repository.snapshot("latest"), tmp_path / target)


def test_the_target_must_be_a_folder(repository: Repository, tmp_path: Path) -> None:
    back_up(repository, write(tmp_path / "files", {"a": b"a"}))
    with pytest.raises(SnapVaultError):
        restore(repository, repository.snapshot("latest"), tmp_path / "files" / "a")
