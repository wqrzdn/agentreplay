# Performance

Measured numbers for recording, reading and verifying large sessions. They are one
machine's results, not guarantees; rerun them before relying on them.

## Machine

- 12th Gen Intel Core i7-12700H, 20 logical CPUs, Linux 6.6.87.2 under WSL2 (Windows host),
  ext4 inside the WSL VM
- CPython 3.14.4, source at commit 5d71dbd (before the version became 0.2.0; not measured
  again since)
- Tool: a trivial function returning `{"i": i, "payload": "x" * 100}`; the 100,000-event log
  is 56.9 MB

## Results

Measured with `.venv/bin/python scripts/measure_performance.py`, run twice.

| Scenario | Events | Wall time | Per event |
| --- | --- | --- | --- |
| Record, durable (`fsync` on every event, the shipped behaviour) | 2,000 | 15.0 to 20.1 s | 7522 to 10046 us |
| Record, `os.fsync` stubbed out | 100,000 | 20.2 to 20.8 s | 202 to 208 us |
| Read the whole log (`read_session`, parse, schema and chain checks) | 100,000 | 4.6 s | 46 us |
| `verify_session` (full hash-chain verification) | 100,000 | 4.7 to 4.8 s | 47 to 48 us |

Notes:

- The durable path is dominated by `fsync`, which is what gives crash safety. Its cost depends
  heavily on the disk and filesystem, so expect very different numbers elsewhere. A durable
  recording of 100,000 events was not measured.
- The large recording stubs `os.fsync` so that the number shows CPU cost (canonical JSON,
  redaction, hashing, serialisation). Reading and verifying do not call `fsync`.
- `tests/integration/test_performance.py` (marked `slow`) records, reads and verifies a log of
  this size, but does not assert timings because they depend on the machine and its load.
