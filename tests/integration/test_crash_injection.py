"""Crash injection: kill a recording process at varying points; the log must stay classifiable.

Two complementary layers, both seeded so the gate is reproducible:

* real SIGKILL/TerminateProcess of a recording subprocess after K acknowledged calls;
* truncation of a finished log at every byte offset class (simulates a torn write).
"""

from __future__ import annotations

import random
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from agentreplay import Recorder
from agentreplay.store import read_session
from agentreplay.verifier import VerifyStatus, verify_session

pytestmark = pytest.mark.slow

CHILD = textwrap.dedent(
    """
    import sys
    from agentreplay import Recorder

    def work(n):
        return {"n": n, "payload": "x" * (n % 50)}

    with Recorder("crash", directory=sys.argv[1]) as rec:
        tool = rec.wrap(work, tool="work")
        n = 0
        while True:
            tool(n)
            n += 1
            print(n, flush=True)
    """
)

RUNS = 12


def _run_and_kill(directory: Path, acknowledged: int) -> None:
    proc = subprocess.Popen(
        [sys.executable, "-c", CHILD, str(directory)],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert proc.stdout is not None
        for _ in range(acknowledged):
            assert proc.stdout.readline().strip() != ""
        proc.kill()
    finally:
        if proc.stdout is not None:
            proc.stdout.close()
        proc.wait(timeout=30)


def test_killed_recorder_is_incomplete_not_corrupt(tmp_path: Path) -> None:
    rng = random.Random(20260101)
    for run in range(RUNS):
        directory = tmp_path / f"run{run}"
        acknowledged = rng.randint(1, 200)
        _run_and_kill(directory, acknowledged)
        log = directory / "crash"
        report = verify_session(log)
        # A hard kill never writes session_end, and never corrupts committed lines.
        assert report.status is VerifyStatus.INCOMPLETE, report.problems
        assert report.has_start
        assert not report.has_end
        assert report.failed_line is None
        # Every call acknowledged to the parent was fsynced before the print.
        assert report.tool_calls >= acknowledged
        # The reader must not raise on a killed session.
        read_session(log)


def test_truncation_at_every_offset_class_is_classified(tmp_path: Path) -> None:
    with Recorder("whole", directory=tmp_path) as rec:
        tool = rec.wrap(lambda n: {"n": n}, tool="t")
        for i in range(6):
            tool(i)
    data = (tmp_path / "whole" / "events.jsonl").read_bytes()
    assert verify_session(tmp_path / "whole").status is VerifyStatus.OK

    offsets = sorted(
        {0, 1, len(data) - 1, len(data), *random.Random(7).sample(range(len(data)), 60)}
    )
    line_ends = {i + 1 for i, b in enumerate(data) if b == ord("\n")}
    for cut in offsets:
        target = tmp_path / f"cut{cut}"
        target.mkdir()
        (target / "events.jsonl").write_bytes(data[:cut])
        report = verify_session(target)
        if cut == len(data):
            assert report.status is VerifyStatus.OK
            continue
        # A torn or short log is never reported as ok and never as an integrity failure:
        # the damage is only ever a missing suffix.
        assert report.status is VerifyStatus.INCOMPLETE, (cut, report.problems)
        assert report.failed_line is None
        if cut in line_ends or cut == 0:
            assert report.incomplete_tail_line is None
        else:
            assert report.incomplete_tail_line is not None
