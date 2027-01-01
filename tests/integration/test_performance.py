"""A 100k-event session records, reads back and verifies.

``os.fsync`` is stubbed out for the bulk recording so the test is not dominated by the disk.
Timings are not asserted, because they depend on the machine and its load; measure them with
``scripts/measure_performance.py``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from agentreplay import Recorder
from agentreplay import store as store_module
from agentreplay.store import read_session
from agentreplay.verifier import VerifyStatus, verify_session

pytestmark = pytest.mark.slow

CALLS = 100_000 - 2  # plus session_start and session_end = 100k events


def work(i: int) -> dict[str, Any]:
    return {"i": i, "payload": "x" * 100}


def test_100k_events_record_read_verify(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(store_module.os, "fsync", lambda fd: None)

    with Recorder("perf", directory=tmp_path) as rec:
        tool = rec.wrap(work, tool="work")
        for i in range(CALLS):
            tool(i)

    log = read_session(tmp_path / "perf")
    assert len(log.events) == CALLS + 2

    report = verify_session(tmp_path / "perf")
    assert report.status is VerifyStatus.OK
