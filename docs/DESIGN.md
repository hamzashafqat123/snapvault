# Design

## The problem

A backup tool makes three promises that pull in different directions. It should store little, so it shares data between snapshots. Shared data must never be lost by cleaning up, by a crash or by a second process. And what comes back must be exactly what went in, although years and bad disks lie in between.

## The approach

1. Files are cut into chunks by their content ([chunker.py](../snapvault/chunker.py), [ADR 1](adr/0001-chunking-in-python.md)). A chunk is named by a keyed hash of its content. If the name is known, it is not stored again.
2. Chunks are compressed and sealed, then collected into packs ([packs.py](../snapvault/packs.py), [ADR 2](adr/0002-one-key-per-file.md)).
3. The listing of a folder is a stream of bytes too. It goes through the same chunker and becomes chunks of its own kind. A snapshot is one small file with the name of the top listing.
4. Files in the repository are never changed. They are written in an order in which nothing ever refers to something that is not there yet, and deleted in the opposite order.

## Data model

```mermaid
flowchart LR
    key["keys/<br/>master key, sealed<br/>with a password"]
    snapshot["snapshots/<br/>time, host, source,<br/>top folder"] --> listing
    subgraph packs["packs/"]
        listing["listing chunk<br/>name, size, time, mode"] --> data["data chunks"]
        listing --> listing2["listing chunks<br/>of subfolders"]
        directory["directory at the end<br/>of every pack"]
    end
    index["index/<br/>chunk → pack, offset"] -. can be rebuilt from .-> directory
```

| Rule that always holds | What enforces it |
|---|---|
| A snapshot only needs chunks that an index lists | the snapshot is written last |
| An index only lists packs that exist | packs are written before it, and deleted after it |
| A file under its final name is complete | written to `tmp/`, synced, renamed, folder synced |
| A pack that something needs is not deleted | prune is alone (lock), and reads all snapshots first or gives up |

## A backup, and a prune that has to wait

```mermaid
sequenceDiagram
    participant B as backup
    participant R as repository
    participant P as prune
    B->>R: shared lock, read the last snapshot and the index
    B->>R: packs with new chunks
    P->>R: exclusive lock?
    R-->>P: no, in use
    B->>R: index of the new packs
    B->>R: are all packs I rely on still there?
    B->>R: snapshot
    B->>R: release
    P->>R: exclusive lock, read all snapshots and listings
    P->>R: 1. new packs with what is worth keeping
    P->>R: 2. one new index
    P->>R: 3. delete the old index files
    P->>R: 4. delete the old packs
```

## What happens if

| Event | Result |
|---|---|
| Backup is killed | No snapshot. Its packs are used by the next backup if their index was written (every 16 packs, 256 MiB), else they are waste until the next prune |
| Prune is killed at step 1 | New packs that no index lists. The next prune deletes them |
| at step 2 or 3 | Some chunks are listed twice, both copies exist |
| at step 4 | Old packs that no index lists. The next prune deletes them |
| Power cut | As above. A file is synced before it gets its name, and names are synced before anything relies on them |
| Disk full | The command fails, no snapshot is written, the partial file is removed. Prune needs space for step 1. With `--max-unused 100` it only deletes whole packs and needs almost none |
| Bits change in a pack | Every read notices. Restore reports the files concerned and restores the others. `check --read-data` names all snapshots and files that are affected |
| Damage was found | `rebuild-index --read-data` drops the damaged chunks from the index. The next backup stores them again if the files still have that content, and this repairs old snapshots too |
| An index is lost or damaged | `rebuild-index` makes it from the packs |
| A snapshot file is damaged | Prune refuses to run until it is forgotten by name |
| A file changes while it is read | Read again, up to three times. Then the last version is stored, marked, and reported with exit code 3 |
| A file grows without end | It is only read up to the size it had when it was opened |
| Two backups at once | Both are complete. New chunks that both found are stored twice until the next prune |

## Restoring without surprises

A repository can be damaged or, if someone has the password, hostile. So names from a listing are not trusted. A listing with a repeated name, `..`, or a slash in a name is refused as a whole. On Windows a name that would mean something else there, such as `NUL`, `a:b` or `..\x`, is reported and skipped. A link is restored as a link, last word included, but nothing is written through one, whether it came from the snapshot or was in the target before. Two names that the target treats as one are found by asking the file system for the identity of the file, not by guessing its rules. A file gets its name only when it is complete and has been read back. Existing files that differ are left alone and reported unless `--overwrite` is given, and nothing is ever deleted.

## Trade-offs

- **Python.** About 40 MiB/s for cutting. Enough for a laptop's documents, too slow for a full server.
- **One lock.** Prune stops backups while it runs. Simple to reason about, and easy to test at every step.
- **The index is in memory.** A few hundred bytes per chunk: a million chunks, about 600 GB of large files or a million small ones, need about 420 MB.
- **Deduplication before encryption** shows someone who can watch the repository how much is new each time. The chunker uses a secret table, so the sizes of chunks do not directly identify a known file, but that is a hurdle and no proof.

## At 100x the size

1. The chunker and the hashing move to native code and to several threads.
2. The index stays on disk, sorted by chunk name, with a small filter in memory for "certainly not there".
3. Prune no longer stops backups: packs are first marked, and deleted after a waiting period.
4. Storage other than a local folder, which means locks of another kind ([ADR 3](adr/0003-operating-system-locks.md)).
5. Extra parity data, so that small damage can be repaired without the original files.
