# Incremental Claude list scans

The list keeps process-local facts through the last complete JSONL line of each
large Claude transcript. After an ordinary append it replays the suffix and reads
the same 300 KiB preview window. The first message and the head session ID now come
from the forward facts pass. An unchanged file retains its existing zero-read path.

A cursor applies only to a growing file on the same device and inode, with
non-regressing times and matching 4 KiB samples at the beginning, middle and end
of the old complete prefix. Replacement, shrinkage, an observed same-size edit
and a sample mismatch trigger a full scan. Sampling cannot identify a same-inode
edit outside those windows combined with growth between scans. A forced scan
rebuilds all facts. A newly appended compaction marker also requests a full pass
because its logical parent may be any earlier UUID. An unfinished line is replayed
on growth, including when its earlier bytes already formed valid JSON.

The cursor stays out of the saved cache. On restart the saved cards still answer
unchanged reads. The first change to each large file warms its cursor. This avoids
serializing new derived data and keeps the existing cache usable across versions.

The [synthetic scan test](../../tests/test_claude_scan_append.py) exercises the
regular `scan_sessions()` entry point. It counts bytes returned by transcript
reads, including preview and validation. The comparison build was `cc5d836`.

| History size in bytes | Rows | Append in bytes | Before | After | Unchanged |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 8,470,016 | 512 | 157 | 8,810,459 | 331,933 | 0 |
| 84,700,160 | 5,120 | 157 | 85,040,603 | 331,933 | 0 |
