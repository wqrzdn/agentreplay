"""Session comparator and `agentreplay compare`."""

from __future__ import annotations

import contextlib
import json
from collections.abc import Callable
from pathlib import Path

from typer.testing import CliRunner

from agentreplay.cli import app
from agentreplay.compare import ChangeKind, compare
from agentreplay.recorder import Recorder

runner = CliRunner()

Step = tuple[str, str]  # (operation, argument); "fail:" prefix on the argument makes it raise


def record(root: Path, sid: str, steps: list[Step], outputs: dict[str, str] | None = None) -> Path:
    """Record *steps*; read -> returns outputs.get(arg, 'data:'+arg), run -> raises if 'fail:'."""
    outputs = outputs or {}
    with Recorder(sid, directory=root) as rec:

        @rec.tool("fs", operation="read")
        def read(path: str) -> str:
            return outputs.get(path, f"data:{path}")

        @rec.tool("shell", operation="run")
        def run(cmd: str) -> str:
            if cmd.startswith("fail:"):
                raise RuntimeError(cmd)
            return outputs.get(cmd, f"ran:{cmd}")

        fns: dict[str, Callable[[str], str]] = {"read": read, "run": run}
        for op, arg in steps:
            with contextlib.suppress(RuntimeError):
                fns[op](arg)
    return rec.path


def kinds(a: Path, b: Path) -> list[str]:
    return [d.kind.value for d in compare(a, b).differences]


def test_identical_sessions_have_empty_diff(tmp_path: Path) -> None:
    steps = [("read", "a"), ("run", "ls"), ("read", "a")]
    a = record(tmp_path, "a", steps)
    b = record(tmp_path, "b", steps)
    diff = compare(a, b)
    assert diff.identical
    assert diff.differences == ()
    assert diff.first_divergence is None
    assert (diff.a_calls, diff.b_calls) == (3, 3)


def test_added(tmp_path: Path) -> None:
    a = record(tmp_path, "a", [("read", "a")])
    b = record(tmp_path, "b", [("read", "a"), ("run", "ls")])
    diff = compare(a, b)
    assert kinds(a, b) == ["added"]
    assert diff.differences[0].a_sequence is None
    assert diff.differences[0].call == "shell.run"


def test_removed(tmp_path: Path) -> None:
    a = record(tmp_path, "a", [("read", "a"), ("run", "ls")])
    b = record(tmp_path, "b", [("read", "a")])
    assert kinds(a, b) == ["removed"]


def test_changed_input(tmp_path: Path) -> None:
    a = record(tmp_path, "a", [("read", "a"), ("read", "auth.py"), ("run", "ls")])
    b = record(tmp_path, "b", [("read", "a"), ("read", "config.py"), ("run", "ls")])
    diff = compare(a, b)
    assert [d.kind for d in diff.differences] == [ChangeKind.CHANGED_INPUT]
    assert "auth.py" in diff.differences[0].detail
    assert "config.py" in diff.differences[0].detail


def test_changed_output(tmp_path: Path) -> None:
    a = record(tmp_path, "a", [("read", "a")], {"a": "one"})
    b = record(tmp_path, "b", [("read", "a")], {"a": "two"})
    assert kinds(a, b) == ["changed_output"]


def test_status_change_between_ok_and_error(tmp_path: Path) -> None:
    # Same input identity, one run succeeds and the other raises.
    with Recorder("ok", directory=tmp_path) as rec:
        rec.wrap(lambda cmd: "fine", tool="shell", operation="run")("x")
    ok = rec.path

    def boom(cmd: str) -> str:
        raise ValueError("bad")

    with Recorder("bad", directory=tmp_path) as rec2:
        wrapped = rec2.wrap(boom, tool="shell", operation="run")
        with contextlib.suppress(ValueError):
            wrapped("x")
    diff = compare(ok, rec2.path)
    assert [d.kind for d in diff.differences] == [ChangeKind.CHANGED_STATUS]
    assert diff.differences[0].detail == "status ok -> error"


def test_reordered(tmp_path: Path) -> None:
    a = record(tmp_path, "a", [("read", "a"), ("read", "b"), ("read", "c")])
    b = record(tmp_path, "b", [("read", "b"), ("read", "c"), ("read", "a")])
    diff = compare(a, b)
    assert [d.kind for d in diff.differences] == [ChangeKind.REORDERED]
    assert diff.differences[0].a_sequence is not None
    assert diff.differences[0].b_sequence is not None


def test_first_divergence_and_occurrence_counts(tmp_path: Path) -> None:
    a = record(tmp_path, "a", [("read", "a"), ("read", "a"), ("run", "ls")])
    b = record(tmp_path, "b", [("read", "a"), ("run", "ls")])
    diff = compare(a, b)
    assert [d.kind for d in diff.differences] == [ChangeKind.REMOVED]
    assert diff.first_divergence == diff.differences[0]


def test_session_directory_accepted(tmp_path: Path) -> None:
    a = record(tmp_path, "a", [("read", "a")])
    b = record(tmp_path, "b", [("read", "a")])
    assert compare(a.parent, b.parent).identical


def test_cli_text_json_and_exit_codes(tmp_path: Path) -> None:
    record(tmp_path, "a", [("read", "a")])
    record(tmp_path, "same", [("read", "a")])
    record(tmp_path, "diff", [("read", "z")])
    root = str(tmp_path)

    same = runner.invoke(app, ["compare", "a", "same", "--dir", root])
    assert same.exit_code == 0
    assert "IDENTICAL" in same.output

    diff = runner.invoke(app, ["compare", "a", "diff", "--dir", root])
    assert diff.exit_code == 1
    assert "first divergence: changed_input" in diff.output

    as_json = runner.invoke(app, ["compare", "a", "diff", "--dir", root, "--json"])
    payload = json.loads(as_json.output)
    assert payload["identical"] is False
    assert payload["first_divergence"]["kind"] == "changed_input"

    empty = json.loads(runner.invoke(app, ["compare", "a", "same", "--dir", root, "--json"]).output)
    assert empty["differences"] == []

    missing = runner.invoke(app, ["compare", "a", "nope", "--dir", root])
    assert missing.exit_code == 3
