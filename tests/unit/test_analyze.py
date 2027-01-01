"""Failure analysis and `agentreplay analyze`."""

from __future__ import annotations

import contextlib
import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from agentreplay.analyze import analyze
from agentreplay.cli import app
from agentreplay.errors import AgentReplayError
from agentreplay.recorder import Recorder

runner = CliRunner()


def record(root: Path, sid: str, steps: list[tuple[str, str]], *, finish: bool = True) -> Path:
    """steps: (op, arg); op 'read' succeeds, 'run' raises when arg starts with 'fail'."""
    with Recorder(sid, directory=root) as rec:

        @rec.tool("fs", operation="read")
        def read(path: str) -> str:
            return path

        @rec.tool("shell", operation="run")
        def run(cmd: str) -> str:
            if cmd.startswith("fail"):
                raise RuntimeError(f"boom {cmd}")
            return cmd

        for op, arg in steps:
            with contextlib.suppress(RuntimeError):
                (read if op == "read" else run)(arg)
    if not finish:  # drop the final session_end line: a still-valid chain that ends abruptly
        lines = rec.path.read_bytes().splitlines(keepends=True)
        rec.path.write_bytes(b"".join(lines[:-1]))
    return rec.path


def test_clean_session(tmp_path: Path) -> None:
    r = analyze(record(tmp_path, "s", [("read", "a"), ("run", "ls")]))
    assert r.first_failure is None
    assert r.loop_suspicions == ()
    assert r.retries == ()
    assert not r.incomplete
    assert r.errors_per_tool == {}
    assert r.tool_calls == 2


def test_first_failure_and_error_counts(tmp_path: Path) -> None:
    r = analyze(record(tmp_path, "s", [("read", "a"), ("run", "fail1"), ("run", "fail2")]))
    assert r.first_failure is not None
    assert (r.first_failure.sequence, r.first_failure.call) == (2, "shell.run")
    assert r.first_failure.error_type == "builtins.RuntimeError"
    assert r.first_failure.error_message == "boom fail1"
    assert r.errors_per_tool == {"shell": 2}
    assert r.total_errors == 2


def test_loop_suspicion_threshold(tmp_path: Path) -> None:
    p = record(tmp_path, "s", [("read", "a")] * 3 + [("read", "b")] * 2)
    r = analyze(p)
    assert [(s.call, s.count) for s in r.loop_suspicions] == [("fs.read", 3)]
    assert r.loop_suspicions[0].sequences == (1, 2, 3)
    assert analyze(p, loop_threshold=2).loop_suspicions[1].count == 2
    assert analyze(p, loop_threshold=4).loop_suspicions == ()


def test_invalid_threshold(tmp_path: Path) -> None:
    p = record(tmp_path, "s", [("read", "a")])
    with pytest.raises(AgentReplayError, match="at least 2"):
        analyze(p, loop_threshold=1)


def test_retry_after_failure(tmp_path: Path) -> None:
    r = analyze(record(tmp_path, "s", [("run", "fail"), ("read", "x"), ("run", "fail")]))
    assert len(r.retries) == 1
    retry = r.retries[0]
    assert (retry.failed_sequence, retry.retry_sequence, retry.retry_status) == (1, 3, "error")


def test_repeat_of_success_is_not_a_retry(tmp_path: Path) -> None:
    assert analyze(record(tmp_path, "s", [("read", "a"), ("read", "a")])).retries == ()


def test_incomplete_no_end(tmp_path: Path) -> None:
    r = analyze(record(tmp_path, "s", [("read", "a")], finish=False))
    assert r.incomplete
    assert r.incomplete_reason is not None
    assert "session_end" in r.incomplete_reason


def test_incomplete_tail(tmp_path: Path) -> None:
    p = record(tmp_path, "s", [("read", "a")])
    with p.open("ab") as fh:
        fh.write(b'{"partial')
    r = analyze(p)
    assert r.incomplete
    assert r.incomplete_reason is not None
    assert "final line" in r.incomplete_reason


def test_cli_json_and_text(tmp_path: Path) -> None:
    record(tmp_path, "s", [("run", "fail"), ("run", "fail"), ("run", "fail")])
    out = runner.invoke(app, ["analyze", "s", "--dir", str(tmp_path), "--json"])
    assert out.exit_code == 0
    data = json.loads(out.output)
    assert data["total_errors"] == 3
    assert data["first_failure"]["sequence"] == 1
    assert data["loop_suspicions"][0]["count"] == 3
    assert len(data["retries"]) == 2
    text = runner.invoke(app, ["analyze", "s", "--dir", str(tmp_path), "--loop-threshold", "2"])
    assert text.exit_code == 0
    assert "first failure: #1 shell.run - builtins.RuntimeError: boom fail" in text.output
    assert "loop suspicion: shell.run x3" in text.output
    assert "errors in shell: 3" in text.output


def test_cli_missing_and_bad_threshold(tmp_path: Path) -> None:
    assert runner.invoke(app, ["analyze", "nope", "--dir", str(tmp_path)]).exit_code == 3
    record(tmp_path, "s", [("read", "a")])
    res = runner.invoke(app, ["analyze", "s", "--dir", str(tmp_path), "--loop-threshold", "1"])
    assert res.exit_code == 1
