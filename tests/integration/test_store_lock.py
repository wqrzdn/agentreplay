"""Single-writer lock across processes.

A child process opens a writer and reports readiness on stdout; the parent then tries to
open the same session. Synchronisation is via the pipe, never by sleeping.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from agentreplay.errors import SessionLockedError
from agentreplay.store import SessionWriter

SID = "locked"

CHILD = """
import sys
from agentreplay.store import SessionWriter

writer = SessionWriter(sys.argv[1], sys.argv[2]).open()
print("ready", flush=True)
sys.stdin.read()  # hold the lock until the parent closes our stdin (or kills us)
writer.close()
print("closed", flush=True)
"""


def start_holder(root: Path) -> subprocess.Popen[str]:
    proc = subprocess.Popen(
        [sys.executable, "-c", CHILD, str(root), SID],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    assert proc.stdout is not None
    line = proc.stdout.readline().strip()
    if line != "ready":
        proc.kill()
        _, err = proc.communicate()
        pytest.fail(f"lock-holder child did not start: {line!r} {err}")
    return proc


def test_writer_in_another_process_is_rejected_until_it_closes(tmp_path: Path) -> None:
    proc = start_holder(tmp_path)
    try:
        with pytest.raises(SessionLockedError, match="already being written"):
            SessionWriter(tmp_path, SID).open()
    finally:
        out, err = proc.communicate(input="", timeout=60)
    assert proc.returncode == 0, err
    assert out.strip() == "closed"
    SessionWriter(tmp_path, SID).open().close()


def test_lock_of_a_killed_process_is_released_by_the_os(tmp_path: Path) -> None:
    proc = start_holder(tmp_path)
    with pytest.raises(SessionLockedError):
        SessionWriter(tmp_path, SID).open()
    proc.kill()
    proc.communicate(timeout=60)
    SessionWriter(tmp_path, SID).open().close()
