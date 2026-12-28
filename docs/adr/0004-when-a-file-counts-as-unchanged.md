# 4. When a file counts as unchanged

**Context.** Most files do not change between two backups. Reading them all makes every backup as slow as the first. Not reading them means trusting what the file system says.

**Decision.** A file is not read again if the last snapshot of the same folder has the same path with

1. the same size,
2. the same modification time,
3. the same identity: the file number, and on Linux and macOS the ctime, on Windows the creation time,
4. times that were at least 2 seconds old when that snapshot began,
5. chunks that are all still in the index, and
6. no note that it was changing while it was read.

Rule 4 is for edits that follow each other within one tick of the clock. File systems store times in steps, 2 seconds on FAT. A file that was written, backed up and written again in the same step looks the same afterwards. So a file that fresh is read once more the next time. Rule 5 is what lets a backup repair lost chunks.

**When it is wrong.** The content changed and all of this stayed the same:

- On Windows, a program that rewrites a file in place and then sets the old time again. Windows has a change time like ctime, but Python does not show it. There is a test for this blind spot.
- On Linux the same only works if the clock of the system is set back, because ctime cannot be set.
- Writes through a memory map may show up in the time late, or not until the file is closed.
- On a network drive the times come from another computer. If its clock is more than 2 seconds behind, rule 4 does not protect.

`snapvault backup --reread` trusts nothing and reads every file. Run it now and then.

**Alternatives.** *Always read everything:* safe and simple, about 80 times slower on the test data here. *Ask the system for a journal of changes:* fast and precise, but different on each system, and it can lose events.
