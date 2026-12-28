"""The `snapvault` command."""

from __future__ import annotations

import argparse
import getpass
import os
import sys
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path

from snapvault.backup import back_up
from snapvault.check import check
from snapvault.disk import LocalDisk
from snapvault.errors import Problem, Refused, SnapVaultError
from snapvault.prune import forget, forget_these, prune, rebuild_index
from snapvault.repository import AREAS, Repository
from snapvault.restore import restore
from snapvault.retention import Policy

DONE, FAILED, INCOMPLETE = 0, 1, 3  # argparse uses 2 for a wrong command line
EXIT_CODES = "exit codes: 0 done, 1 failed, 2 wrong command line, 3 finished but with problems"


def main(arguments: Sequence[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):  # file names may not fit the console's character set
            stream.reconfigure(errors="backslashreplace")
    options = _parser().parse_args(arguments)
    try:
        if options.command == "demo":
            return _demo(options)
        result: int = options.run(options)
        return result
    except SnapVaultError as error:
        print(f"snapvault: {error}", file=sys.stderr)
    except OSError as error:
        print(f"snapvault: {error.strerror or error}", file=sys.stderr)
    except KeyboardInterrupt:
        print("snapvault: interrupted", file=sys.stderr)
    return FAILED


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="snapvault", description="Encrypted, deduplicating backups.", epilog=EXIT_CODES
    )
    parser.add_argument(
        "--repo", default=os.environ.get("SNAPVAULT_REPO"), help="folder (or SNAPVAULT_REPO)"
    )
    parser.add_argument(
        "--password-file", help="read the password from here (or SNAPVAULT_PASSWORD, or a prompt)"
    )
    parser.add_argument(
        "--wait", type=float, default=0, metavar="SECONDS", help="if the repository is in use"
    )
    commands = parser.add_subparsers(dest="command", required=True)

    def command(name: str, run: object, text: str) -> argparse.ArgumentParser:
        made = commands.add_parser(name, help=text, description=text, epilog=EXIT_CODES)
        made.set_defaults(run=run)
        return made

    command("init", _init, "create a repository")
    one = command("backup", _backup, "make a snapshot of a folder")
    one.add_argument("folder")
    one.add_argument("--reread", action="store_true", help="read all files, also unchanged ones")
    command("snapshots", _snapshots, "list the snapshots")
    one = command("restore", _restore, "write a snapshot to a folder")
    one.add_argument("snapshot", help='id, the beginning of one, or "latest"')
    one.add_argument("target")
    one.add_argument("--overwrite", action="store_true", help="replace files that are different")
    one.add_argument("--no-verify", action="store_true", help="do not read written files back")
    one = command("check", _check, "look for damage")
    one.add_argument("--read-data", action="store_true", help="also decrypt every chunk")
    one = command("forget", _forget, "remove snapshots by id or by policy (prune frees the space)")
    one.add_argument("ids", nargs="*", metavar="id")
    for rule in ("last", "hourly", "daily", "weekly", "monthly", "yearly"):
        one.add_argument(f"--keep-{rule}", type=int, default=0, metavar="N")
    one.add_argument("--dry-run", action="store_true")
    one = command("prune", _prune, "free the space that no snapshot needs")
    one.add_argument(
        "--max-unused", type=float, default=5, metavar="PERCENT", help="waste to accept (5)"
    )
    one.add_argument("--dry-run", action="store_true")
    one = command("rebuild-index", _rebuild, "make the index again from the packs")
    one.add_argument("--read-data", action="store_true", help="leave out damaged chunks")
    one = command("password", _password, "list, add, change or remove passwords")
    one.add_argument("action", choices=["list", "add", "change", "remove"])
    one.add_argument("key", nargs="?", help="for remove: beginning of the key file name")
    one.add_argument("--new-password-file")

    one = commands.add_parser("demo", help="start the demo page")
    one.add_argument("--host", default=os.environ.get("SNAPVAULT_DEMO_HOST", "127.0.0.1"))
    one.add_argument("--port", type=int, default=8110)
    return parser


def _init(options: argparse.Namespace) -> int:
    disk = _disk(options)
    if disk.root.exists() and {item.name for item in disk.root.iterdir()} - {*AREAS, "lock"}:
        raise Refused("the folder for a new repository must be empty or not exist")
    disk.make_folder(".")
    repository = Repository.create(disk, _ask(options.password_file, "New password", twice=True))
    print(f"Created repository {repository.id}.")
    print(
        "Without the password and the file in keys/ nothing can be restored. Keep a copy of both."
    )
    return DONE


def _backup(options: argparse.Namespace) -> int:
    report = back_up(_open(options), options.folder, reread=options.reread)
    print(f"Snapshot {report.snapshot[:12]}")
    print(
        f"  {report.files} files ({report.unchanged} unchanged), {report.folders} folders, "
        f"{report.links} links, {_size(report.size)}"
    )
    print(
        f"  new: {report.new_chunks} chunks with {_size(report.new_bytes)}, "
        f"stored in {_size(report.stored_bytes)}"
    )
    _show("skipped", report.skipped)
    return _finish(report.problems)


def _snapshots(options: argparse.Namespace) -> int:
    found, problems = _open(options).snapshots()
    for snapshot in found:
        when = datetime.fromtimestamp(snapshot.started / 1e9).strftime("%Y-%m-%d %H:%M:%S")
        also = f"  ({len(snapshot.problems)} problems)" if snapshot.problems else ""
        print(
            f"{snapshot.short}  {when}  {snapshot.files:>7} files  {_size(snapshot.size):>10}  "
            f"{snapshot.host}:{snapshot.source}{also}"
        )
    print(f"{len(found)} snapshots")
    return _finish(problems)


def _restore(options: argparse.Namespace) -> int:
    repository = _open(options)
    snapshot = repository.snapshot(options.snapshot)
    report = restore(
        repository,
        snapshot,
        options.target,
        overwrite=options.overwrite,
        verify=not options.no_verify,
    )
    print(
        f"Restored {report.files} files, {report.folders} folders, {report.links} links, "
        f"{_size(report.size)} from {snapshot.short}. {report.kept} were there already."
    )
    _show("note", report.notes)
    return _finish(report.problems)


def _check(options: argparse.Namespace) -> int:
    report = check(_open(options), options.read_data)
    what = "every chunk" if report.read_data else "structure only"
    print(
        f"Checked {report.snapshots} snapshots, {report.packs} packs, {report.chunks} chunks "
        f"({what})."
    )
    for note in report.notes:
        print(f"note: {note}")
    _show("affected", report.affected)
    code = _finish(report.damage)
    print("No damage found." if report.ok else "The repository is damaged.")
    return code if report.ok else INCOMPLETE


def _forget(options: argparse.Namespace) -> int:
    rules = ("last", "hourly", "daily", "weekly", "monthly", "yearly")
    try:
        policy = Policy(**{rule: getattr(options, f"keep_{rule}") for rule in rules})
    except ValueError as error:
        raise Refused(str(error)) from None
    if bool(options.ids) == (not policy.keeps_nothing):
        raise Refused("give either ids or a policy such as --keep-daily 7")
    repository = _open(options)
    if options.ids:
        if options.dry_run:
            raise Refused("--dry-run is for policies")
        gone = forget_these(repository, options.ids)
        print(f"Removed {len(gone)} snapshots. Run prune to free the space.")
        return DONE
    kept, removed = forget(repository, policy, dry_run=options.dry_run)
    for snapshot in removed:
        print(f"{'would remove' if options.dry_run else 'removed'} {snapshot.short}")
    print(f"{len(kept)} kept, {len(removed)} {'to remove' if options.dry_run else 'removed'}.")
    return DONE


def _prune(options: argparse.Namespace) -> int:
    report = prune(_open(options), max_unused=options.max_unused / 100, dry_run=options.dry_run)
    print(
        f"{'Would drop' if options.dry_run else 'Dropped'} {report.dropped} packs, "
        f"rewrite {report.repacked}, keep {report.kept}: "
        f"{_size(report.before)} before, {_size(report.after)} after."
    )
    return DONE


def _rebuild(options: argparse.Namespace) -> int:
    report = rebuild_index(_open(options), options.read_data)
    print(f"New index with {report.packs} packs and {report.chunks} chunks.")
    return _finish(report.problems)


def _password(options: argparse.Namespace) -> int:
    repository = _open(options)
    if options.action == "list":
        for name in repository.key_files():
            print(f"{name[:12]}{'  (in use now)' if name == repository.key_file else ''}")
    elif options.action == "remove":
        matches = [name for name in repository.key_files() if name.startswith(options.key or "-")]
        if len(matches) != 1:
            raise Refused(f"{len(matches)} key files match")
        repository.remove_password(matches[0])
        print(f"Removed {matches[0][:12]}.")
    else:
        password = _ask(options.new_password_file, "New password", twice=True, environment=False)
        if options.action == "add":
            print(f"Added {repository.add_password(password)[:12]}.")
        else:
            repository.change_password(password)
            print("Changed. A copy of the old key file still opens with the old password.")
    return DONE


def _demo(options: argparse.Namespace) -> int:
    try:
        import uvicorn

        from snapvault.demo.app import create_app
    except ImportError:
        raise Refused('the demo needs more packages: pip install "snapvault[demo]"') from None
    uvicorn.run(create_app(), host=options.host, port=options.port, log_level="warning")
    return DONE


def _disk(options: argparse.Namespace) -> LocalDisk:
    if not options.repo:
        raise Refused("say where the repository is, with --repo or SNAPVAULT_REPO")
    return LocalDisk(options.repo)


def _open(options: argparse.Namespace) -> Repository:
    disk = _disk(options)
    if not disk.list("keys"):  # before asking for a password
        raise Refused("there is no SnapVault repository here")
    repository = Repository.open(disk, _ask(options.password_file, "Password"))
    repository.wait = options.wait
    return repository


def _ask(file: str | None, prompt: str, twice: bool = False, environment: bool = True) -> str:
    if file:
        return Path(file).read_text(encoding="utf-8").rstrip("\r\n")
    if environment and (password := os.environ.get("SNAPVAULT_PASSWORD")):
        return password
    if not sys.stdin.isatty():
        raise Refused("no password: use a password file, SNAPVAULT_PASSWORD or a terminal")
    password = getpass.getpass(f"{prompt}: ")
    if twice and getpass.getpass("Again: ") != password:
        raise Refused("the passwords are different")
    return password


def _show(label: str, problems: Sequence[Problem], limit: int = 50) -> None:
    for problem in problems[:limit]:
        print(f"{label}: {problem.where}: {problem.why}")
    if len(problems) > limit:
        print(f"{label}: and {len(problems) - limit} more")


def _finish(problems: Sequence[Problem]) -> int:
    for problem in problems:
        print(f"problem: {problem.where}: {problem.why}", file=sys.stderr)
    return INCOMPLETE if problems else DONE


def _size(count: int) -> str:
    if count < 1024:
        return f"{count} B"
    number = float(count)
    for unit in ("KiB", "MiB", "GiB", "TiB"):
        number /= 1024
        if number < 1024 or unit == "TiB":
            break
    return f"{number:.1f} {unit}"
