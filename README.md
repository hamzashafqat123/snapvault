# SnapVault

Encrypted backups that store only what is new. A Python library and command line tool with content-defined chunks, checked restores, and cleaning up that survives a crash at every step.

[![CI](https://github.com/hamzashafqat123/snapvault/actions/workflows/ci.yml/badge.svg)](https://github.com/hamzashafqat123/snapvault/actions/workflows/ci.yml) [![License: MIT](https://img.shields.io/badge/License-MIT-0e4f4a.svg)](LICENSE)

![Demo page after an insert, a copy, an edit and a flipped bit](docs/screenshot.png)

This is an educational implementation. **It has had no security audit and has not run in production. Do not make it your only backup.**

Author: Hamza Shafqat · https://hamza-shafqat.pages.dev

**The guarantee:** a backup stores only chunks that the repository does not have yet. A restore gives back exactly the bytes that were backed up, or says what it cannot. A crash at any moment never damages a snapshot that was there before.

**What it cannot promise:** if someone deletes a snapshot file, nothing shows that it ever existed. If a disk loses a chunk, it is gone unless the original files still have it. And on Windows a program can change a file [without leaving a trace](docs/adr/0004-when-a-file-counts-as-unchanged.md) that a fast backup would see.

## What it does

- Cuts files where their content says so. A byte inserted at the start of a large file costs one or two chunks, not the whole file again.
- Compresses, encrypts and authenticates everything, also file names and sizes. The password can be changed without touching the data.
- Restores to a new or an existing folder, reads back what it wrote, and never writes outside the target.
- Finds damage, says which files in which snapshots it hits, and can repair it from files that still exist.
- Forgets old snapshots by policy and frees their space, safely next to other backups.

```python
repository = Repository.create(LocalDisk("backup"), "a good password")
report = back_up(repository, "documents")
print(report.new_chunks, report.stored_bytes, report.problems)
restore(repository, repository.snapshot("latest"), "restored")
```

## Why it's interesting

- **No key and nonce can meet twice, without a counter.** Every file in the repository has a key of its own, and the nonce of a part is its offset in that file. [ADR 2](docs/adr/0002-one-key-per-file.md)
- **There are no stale locks.** The operating system gives a lock back when its process dies, so nobody has to guess whether an old lock still counts. [ADR 3](docs/adr/0003-operating-system-locks.md)
- **A rolling hash without a loop.** The hash is a sum over 32 bytes, and a sum can be built by doubling: five numpy steps instead of 32 per byte. It is 16 times faster than plain Python and [gives the same cuts](docs/adr/0001-chunking-in-python.md).
- **A disk made to fail.** All writing goes through [six small operations](snapvault/disk.py). The tests replace them with a disk in memory that stops after any one of them, tears a write in half, runs full, or forgets what was not synced.
- **Folder listings are chunked as well.** One new file in a folder of thousands stores one piece of the listing.

## Architecture

```mermaid
flowchart LR
    files[Folder] --> scan["scan.py<br/>changed since last time?"]
    scan --> chunker["chunker.py<br/>cut by content"]
    chunker --> known{"name of the chunk<br/>in the index?"}
    known -- yes --> listing
    known -- no --> packs["packs.py + crypto.py<br/>compress, seal, pack"]
    packs --> disk[("disk.py<br/>packs, then index,<br/>then snapshot")]
    listing["tree.py<br/>listing of the folder"] --> chunker
    disk --> restore["restore.py<br/>open, compare, write,<br/>read back"]
    disk --> check[check.py]
    disk <--> prune["prune.py<br/>alone, in four steps"]
```

[docs/DESIGN.md](docs/DESIGN.md) has the data model, a sequence diagram, every failure case and the limits. The decisions are in [docs/adr](docs/adr).

## How I know it works

| Guarantee | Test |
|---|---|
| Only new chunks are stored | `test_every_snapshot_comes_back_exactly`: 25 random histories of 6 backups each. The stored chunks are exactly those that a simple model with a one-byte-at-a-time chunker expects |
| A restore is exact | the same test compares names, bytes, times and modes of all 150 snapshots, and again after forget and prune |
| Wrong bytes never come back silently | `test_corruption.py`: one flipped bit at every byte, a cut at every length, and a swap at every position of a small repository, plus swapped chunks and files |
| A crash damages no snapshot | `test_crash.py`: backup, forget, prune, rebuild-index and password change, stopped before, during and after every write, sync, rename and delete, each followed by a killed process or a power cut |
| The same with real processes | `test_killed_at_every_step` kills a process before each write, rename and delete on a real disk |
| Backups and prune do not hurt each other | `test_processes.py` holds one process at a chosen step while another one tries to work |
| A restore stays inside its target | `test_restore.py`: hostile names, links, junctions, repeated names, names that differ only in case |

**Breaking it on purpose.** `scripts/break_it.py` changes one rule at a time in a copy of the code and runs the tests. All 26 changes were caught:

| Rule changed | Tests that failed |
|---|---|
| Files are cut at fixed places | 33, such as `test_same_cuts_as_the_simple_definition` |
| Chunks that exist are stored again | 18, such as `test_every_snapshot_comes_back_exactly` |
| A file is not synced before it gets its name | 8, such as `test_crash_during_backup` |
| Files are written under their final name | 7, such as `test_crash_during_backup` |
| The new name is not synced | 7, such as `test_crash_during_backup` |
| The snapshot is written before the index | 8, such as `test_crash_during_backup` |
| Prune deletes packs before the index that names them | 3, such as `test_crash_during_prune` |
| Prune deletes the old index before it writes the new one | 3, such as `test_crash_during_prune` |
| Prune only shares the lock | 9, such as `test_prune_does_not_start_during_a_backup` |
| A backup takes no lock | 8, such as `test_prune_does_not_start_during_a_backup` |
| Prune ignores snapshots it cannot read | 1, such as `test_prune_refuses_to_work_on_damaged_snapshots` |
| Prune does not notice that needed chunks are missing | 4, such as `test_prune_never_drops_a_chunk_it_could_not_copy` |
| Damaged bytes are decrypted without a check of their seal | 2, such as `test_every_flipped_bit_is_found` |
| A wrong chunk is returned | 1, such as `test_a_chunk_that_was_sealed_with_a_wrong_name_is_not_returned` |
| A chunk is not bound to its kind and name | 1, such as `test_the_seal_covers_kind_codec_size_and_name` |
| Every part of a file is sealed with the same nonce | 5, such as `test_forget_keeps_folders_apart` |
| A file that was just written counts as unchanged | 1, such as `test_a_fresh_file_is_read_again` |
| A replaced file counts as unchanged | 1, such as `test_a_replaced_file_with_the_same_size_and_time_is_noticed` |
| A file that changes while it is read is not reported | 2, such as `test_a_file_that_changes_once_is_read_again` |
| An unreadable file is passed over in silence | 1, such as `test_unreadable_files_are_reported_and_the_rest_is_stored` |
| Repeated names in a folder are accepted | 1, such as `test_a_repeated_name_cannot_lead_out_of_the_target` |
| Names such as ".." are accepted | 6, such as `test_impossible_names_are_refused` |
| A link in the target is followed | 2, such as `test_a_link_in_the_target_is_not_followed` |
| Existing files are replaced without being asked | 1, such as `test_files_that_exist_are_only_replaced_on_request` |
| Restored files are not read back | 1, such as `test_what_was_written_is_read_back` |
| Names that differ in case overwrite each other | 1, such as `test_names_that_differ_only_in_case` |

The number counts only the test file for that rule, where the script stops. I ran the script on Windows only.

**Reliability.** No test failed by chance. The tests with real processes passed 10 times in a row on a busy laptop, and once more with `SNAPVAULT_TEST_STALLS=1`, which adds threads that hog the processor (23 minutes). Tests wait for a process to say where it is, never for an amount of time. The whole suite has 419 tests. 416 pass on Windows, where 3 about links and pipes are skipped, and 413 on Ubuntu, where 6 about Windows names are skipped.

## How fast is it?

On an Intel i5-8250U laptop (4 cores / 8 threads, 8 GB RAM, Windows 11), Python 3.12, one thread, with other programs running. Median of 5 runs, slowest and fastest in brackets.

Two files with 64 MiB together, half random bytes and half JSON lines:

| | Time | Stored |
|---|---|---|
| First backup | 2.91 s (2.18 to 4.58), 22 MiB/s | 39.89 MiB |
| Again, nothing changed | 0.02 s | nothing new |
| Again with `--reread` | 1.66 s (1.55 to 2.08), 39 MiB/s | nothing new |
| 14 bytes inserted at the start of both | 1.81 s (1.52 to 2.12) | 0.79 MiB |
| `check --read-data` | 0.31 s (0.26 to 0.59) | |
| Restore, read back | 0.60 s (0.54 to 0.97), 106 MiB/s | |

One byte inserted at the start of 64 MiB of random bytes makes 0.75 MiB of chunks new. With blocks of a fixed size it is all 64 MiB. Where files only grow or change in place, fixed blocks are about as good. [ADR 1](docs/adr/0001-chunking-in-python.md) has the whole table, and the speed of the chunker alone.

2,000 files of up to 4 KB, one run: 11.2 s for the first backup, 0.55 s when nothing changed, 19.4 s for the restore. A plain copy with Python took 27.0 s, so most of this is Windows opening and creating files. These times varied a lot, an earlier run took 26.8 s for the first backup.

```powershell
python benchmarks\measure.py backup
python benchmarks\measure.py chunks
python benchmarks\measure.py chunker
python benchmarks\measure.py small
python benchmarks\measure.py index
```

## Tech stack

Python 3.12, numpy for the chunker, `cryptography` for AES-256-GCM and HKDF, `zstandard` for compression. scrypt and BLAKE2b come from the standard library. FastAPI only for the demo page. Tests with pytest, checks with Ruff and mypy (strict).

## Command line

| Command | Purpose |
|---|---|
| `init` | Create a repository in an empty folder |
| `backup FOLDER [--reread]` | Make a snapshot |
| `snapshots` | List them |
| `restore ID TARGET [--overwrite] [--no-verify]` | Write a snapshot to a folder. `latest` works as id |
| `check [--read-data]` | Check the structure, or every byte |
| `forget ID...` or `forget --keep-daily 7 --keep-weekly 4 ...` | Remove snapshots |
| `prune [--max-unused PERCENT] [--dry-run]` | Free their space |
| `rebuild-index [--read-data]` | Make the index again, without damaged chunks |
| `password list / add / change / remove` | Manage passwords |
| `demo` | Start the demo page |

Exit codes: 0 done, 1 failed, 2 wrong command line, 3 finished but with problems, for example a file that could not be read.

## API overview

This HTTP API belongs to the demo, with interactive documentation at `/docs`. Errors are `application/problem+json`. Every call answers with the new state.

| Method | Path | Purpose |
|---|---|---|
| GET | `/` | Demo page |
| GET | `/api/state` | The folder, all snapshots, what they share, the last result |
| POST | `/api/change/{what}` | `insert`, `edit`, `copy` or `note` |
| POST | `/api/backup` | Make a snapshot |
| POST | `/api/restore/{id}` | Restore, and compare with SHA-256 sums from backup time |
| POST | `/api/corrupt`, `/api/check`, `/api/repair` | Flip a bit, find it, repair it |
| POST | `/api/forget?keep=2` | Keep the newest snapshots and prune |
| POST | `/api/reset` | Start over |
| GET | `/api/health` | The demo server is up |

## Run locally

Needs Python 3.12. In PowerShell:

```powershell
py -3.12 -m venv .venv
.venv\Scripts\Activate.ps1
pip install -e ".[dev]"
snapvault demo
```

Open http://127.0.0.1:8110. The demo works on files that it generates in a temporary folder, and removes them when you stop it with Ctrl+C.

The command line, with this project's own documentation as something to back up:

```powershell
$env:SNAPVAULT_REPO = "$env:TEMP\snapvault-try"
$env:SNAPVAULT_PASSWORD = "only for trying"
snapvault init
snapvault backup docs
snapvault snapshots
snapvault check --read-data
snapvault restore latest "$env:TEMP\snapvault-out"
Remove-Item -Recurse "$env:TEMP\snapvault-try", "$env:TEMP\snapvault-out"
```

## Run tests

```powershell
pytest
ruff check .
mypy
python scripts\break_it.py
```

The tests take 3 to 11 minutes on the laptop described above, depending on what else runs. The last command takes about 15.

## Run with Docker

```
docker compose up --build
docker compose kill demo
docker compose up --detach --no-recreate
```

The first command starts the demo on http://127.0.0.1:8110. The others, in a second terminal, kill it and bring it back with the same snapshots, which are in a volume.

## Project structure

```
snapvault/
├── chunker.py       where to cut (numpy, no I/O)
├── crypto.py        keys, key files, sealing
├── packs.py         the format of stored files
├── tree.py          folder listings, and what is wrong with a hostile one
├── disk.py          the few file operations everything is built on, and the lock
├── repository.py    index, chunks, snapshots, passwords
├── scan.py          what changed since last time, reading files that move
├── backup.py        make a snapshot
├── restore.py       write it back
├── check.py         find damage
├── retention.py     which snapshots to keep
├── prune.py         forget, prune, rebuild the index
├── cli.py           the command
└── demo/            generated files, HTTP API and page
tests/               models, a disk that fails, corruption, real processes
benchmarks/          measure.py
scripts/             break_it.py
docs/                DESIGN.md, adr/
```

## Known limits

- No security audit. The building blocks are standard, how they are put together is my own.
- Someone who can write to the repository can delete snapshots or put back old ones. They cannot read or forge them.
- Someone who can watch it sees how many files are stored, how large and when.
- Changing the password does not lock out someone who has an old key file and the old password.
- Not stored: owners, access control lists, extended attributes, setuid bits, alternate data streams, holes in sparse files. Hard links become separate files. Pipes, sockets, devices and junctions are skipped and reported.
- One folder per snapshot, no exclude rules, no restore of single files. Folders more than 200 levels deep are reported and left out.
- Open files are read as they are. There are no volume shadow copies.
- The repository must be on a local disk or something that behaves like one. Network drives are not tested.
- While a restore runs, another program that swaps folders for links in the target could redirect it.
- Power cuts are simulated, not tried with real hardware. Windows cannot sync a folder, so there the order of renames relies on the journal of NTFS.
- The index lives in memory, about 420 bytes per chunk.
- macOS is type checked but not tested.

## What I'd add next

- Exclude rules, and restoring a part of a snapshot.
- Native code for the chunker, and several threads.
- The change time of Windows, which would close the blind spot.
- Storage on other machines.

## Prior art

I read these for ideas and problems, then designed my own format, structure and tests. No code was copied or translated.

- [restic](https://github.com/restic/restic): the README, the [design document](https://github.com/restic/restic/blob/master/doc/design.rst), the chapter on backups, and some issues. From it come the general shape (packs that describe themselves, an index that can be rebuilt, snapshots written last) and exit code 3 for incomplete backups. Issues that became tests or rules here: [a repeated name in a listing leads a restore outside its target](https://github.com/restic/restic/issues/22180), [names that differ only in case](https://github.com/restic/restic/issues/22319), [damage found in the middle of a prune](https://github.com/restic/restic/issues/1999) and [prune on a full disk](https://github.com/restic/restic/issues/1153). Different here: a key for each file instead of random nonces, a keyed hash for names instead of SHA-256, system locks instead of lock files, Gear with numpy instead of Rabin fingerprints, chunked folder listings, and existing files are not overwritten by default. restic is mature, much faster and works with many kinds of storage. Use it for real backups.
- Xia and others, [FastCDC: a Fast and Efficient Content-Defined Chunking Approach for Data Deduplication](https://www.usenix.org/conference/atc16/technical-sessions/presentation/xia) (2016), sections 2 to 4: the Gear hash, skipping the smallest size, and a harder and an easier condition for cuts. Different here: the hash is computed for whole blocks at once.
