# 3. Locks from the operating system, so none can be stale

**Context.** Backups may run at the same time, since they only add files. Prune deletes packs, and a backup may be relying on one of them at that moment: it saw a chunk in the index and will not store it again. Something has to keep the two apart, also after a crash.

**Decision.** One file named `lock`, held with a lock of the operating system: `flock` on Linux and macOS, a byte range lock on Windows. Backup, restore, check and forget share it. Prune, rebuild-index and changes to passwords need it alone. A command that does not get the lock fails at once with a clear message, or waits up to `--wait` seconds.

The system releases the lock when the process ends, however it ends. So there is no stale lock, no age after which one is ignored, and no `unlock` command that someone could use at the wrong moment.

Two more things do not rely on the lock. Prune looks at everything anew after it got the lock and starts from nothing it knew before. And a backup checks, before it writes its snapshot, that every pack it needs is still there.

**Alternatives.**
- *Lock files with a time and a process number,* as restic has them. They also work on storage that is only an object store. But someone has to decide when a lock is dead: a laptop that slept for an hour wakes up in the middle of its backup, and its lock may have been removed.
- *Prune without any lock,* by hiding packs first and deleting them after a waiting period. Good for storage that many machines share, but it needs a promise about how long a backup may take.

**Consequences.** The repository must be on a file system with working locks: a local disk is fine. Network drives often are, but nobody can be sure, and I did not test one. A backup has to wait for a long prune. On Windows, Python offers only exclusive locks, so sharing means holding one of 1024 bytes, and that is the limit of processes at the same time.
