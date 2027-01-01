"""Time record, read and verify on this machine; docs/PERFORMANCE.md quotes the output.

Run it from the project root with the project's Python. Sessions are written under the current
directory and removed afterwards, because a temporary directory in RAM would make fsync free.
"""

from __future__ import annotations

import os
import platform
import tempfile
import time
from pathlib import Path
from typing import Any

from agentreplay import Recorder
from agentreplay.store import events_path, read_session
from agentreplay.verifier import VerifyStatus, verify_session

# Each session also has a session_start and a session_end event.
DURABLE_EVENTS = 2_000
BULK_EVENTS = 100_000


def work(i: int) -> dict[str, Any]:
    return {"i": i, "payload": "x" * 100}


def record(root: Path, session_id: str, events: int) -> float:
    started = time.perf_counter()
    with Recorder(session_id, directory=root) as rec:
        tool = rec.wrap(work, tool="work")
        for i in range(events - 2):
            tool(i)
    return time.perf_counter() - started


def report(label: str, events: int, seconds: float) -> None:
    print(f"{label}: {events} events in {seconds:.1f}s ({seconds / events * 1e6:.0f} us per event)")


def main() -> None:
    print(
        f"{platform.platform()}, {os.cpu_count()} logical CPUs, Python {platform.python_version()}"
    )
    with tempfile.TemporaryDirectory(prefix=".perf-", dir=Path.cwd()) as tmp:
        root = Path(tmp)
        report("record with fsync", DURABLE_EVENTS, record(root, "durable", DURABLE_EVENTS))

        # The large run measures CPU cost; with fsync on it would mostly measure the disk.
        real_fsync = os.fsync
        os.fsync = lambda fd: None
        try:
            report("record without fsync", BULK_EVENTS, record(root, "bulk", BULK_EVENTS))
        finally:
            os.fsync = real_fsync

        started = time.perf_counter()
        log = read_session(root / "bulk")
        report("read", len(log.events), time.perf_counter() - started)

        started = time.perf_counter()
        result = verify_session(root / "bulk")
        report("verify", len(log.events), time.perf_counter() - started)
        if result.status is not VerifyStatus.OK:
            raise SystemExit(f"verify reported {result.status}: {result.problems}")

        print(f"log size: {events_path(root, 'bulk').stat().st_size / 1e6:.1f} MB")


if __name__ == "__main__":
    main()
