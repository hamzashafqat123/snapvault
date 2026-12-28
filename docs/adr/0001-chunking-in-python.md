# 1. Cut by content, with numpy

**Context.** Cutting files into blocks of a fixed size fails when something is inserted: every block after it moves and looks new. Content-defined chunking cuts where a rolling hash of the last few bytes has a certain form, so the cuts move along with the content. But a rolling hash touches every byte, and a loop over bytes is what Python does worst.

**Decision.** The Gear hash, with the two conditions of FastCDC: before the normal size a cut needs 21 zero bits, after it 17 (normal size 512 KiB, smallest 128 KiB, largest 2 MiB). The hash of a position is a sum over the last 32 bytes, each shifted by its distance. Such a sum over 32 values can be made from two sums over 16, and so on. Five shifts and additions of whole arrays give the hash at every position of a 64 KiB block.

The table behind the hash is derived from the master key, so every repository cuts in other places.

**Measured** with `python benchmarks/measure.py chunker` and `chunks` on an Intel i5-8250U (4 cores / 8 threads), Python 3.12, one thread, other programs running:

| | Speed |
|---|---|
| The same algorithm as a plain loop | 2.6 MiB/s |
| With numpy | 41 MiB/s |

| Change to 64 MiB of random bytes | New by content | New with fixed blocks of the same average size (580 KiB) |
|---|---|---|
| 1 byte inserted at the start | 0.75 MiB | 64.00 MiB |
| 1 byte inserted in the middle | 0.27 MiB | 32.28 MiB |
| 1 KiB removed in the middle | 0.27 MiB | 32.28 MiB |
| 1 byte replaced in the middle | 0.27 MiB | 0.57 MiB |
| 1 MiB appended | 1.71 MiB | 1.00 MiB |

**Alternatives.**
- *Plain Python.* Simple, and the tests use it as the model to compare with. A gigabyte would take more than 6 minutes.
- *A 64-bit hash.* A window of 64 bytes instead of 32, for one more step and twice the memory. 32 bytes are plenty to find a place again.
- *C, Rust or a ready-made package.* The right choice for a real product: compiled code is much faster. Here the point is an algorithm that can be read, and an install without a compiler.
- *Fixed blocks.* As fast as reading, slightly better when files only grow or change in place, as some databases do, and hopeless when they shift.

**Consequences.** Chunking takes most of the time of a backup that has to read. A file that is overwritten in place gains nothing from it. The cuts are part of the format: a test pins them, because other cuts would make old and new backups share nothing.
