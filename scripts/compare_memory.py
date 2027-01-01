"""Peak memory of comparing two identical sessions of 10,000 tool calls.

Run it with the project's Python. It exits non-zero when peak RSS reaches the limit.
"""

from __future__ import annotations

import sys
import time

from agentreplay.compare import compare_events
from agentreplay.models import CallStatus, Event, EventKind

CALLS = 10_000
LIMIT_MB = 200


def main() -> None:
    if sys.platform == "win32":
        sys.exit("compare_memory.py needs resource.getrusage, which Windows does not have")
    import resource  # noqa: PLC0415 - the module does not exist on Windows

    events = [
        Event(
            session_id="memory",
            sequence=i,
            kind=EventKind.TOOL_CALL,
            tool="fs",
            operation="read",
            input={"path": f"file{i}.py"},
            output="data",
            status=CallStatus.OK,
            duration_ns=1,
        )
        for i in range(CALLS)
    ]
    started = time.perf_counter()
    diff = compare_events(events, list(events))
    seconds = time.perf_counter() - started
    if not diff.identical:
        sys.exit("identical sessions were reported as different")

    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    # ru_maxrss is in bytes on macOS and in KiB on Linux.
    peak_mb = peak / (1024 * 1024 if sys.platform == "darwin" else 1024)
    print(f"compared {CALLS} with {CALLS} calls in {seconds:.1f}s, peak RSS {peak_mb:.0f} MB")
    if peak_mb >= LIMIT_MB:
        sys.exit(f"peak RSS is at or above the {LIMIT_MB} MB limit")


if __name__ == "__main__":
    main()
