"""Transcript importer."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from agentreplay.cli import app
from agentreplay.compare import compare
from agentreplay.errors import SessionExistsError, TranscriptError
from agentreplay.importer import TRANSCRIPT_FORMAT, import_transcript
from agentreplay.replayer import Replayer
from agentreplay.store import read_session
from agentreplay.verifier import verify_session

runner = CliRunner()

CALLS: list[dict[str, Any]] = [
    {"tool": "fs", "operation": "read", "input": {"path": "a.py"}, "output": "print(1)"},
    {
        "tool": "shell",
        "operation": "run",
        "input": {"cmd": "pytest"},
        "error": {"type": "builtins.RuntimeError", "message": "boom"},
        "started_at": "2026-01-01T00:00:00Z",
        "duration_ms": 12.5,
    },
    {"tool": "fs", "operation": "read", "input": {"path": "a.py"}, "output": "print(2)"},
]


def write(tmp_path: Path, data: object, name: str = "t.json") -> Path:
    path = tmp_path / name
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def test_import_list_verifies_and_shape(tmp_path: Path) -> None:
    report = import_transcript(write(tmp_path, CALLS), tmp_path / "store", session_id="imp")
    assert (report.tool_calls, report.tool_errors) == (3, 1)
    assert verify_session(tmp_path / "store" / "imp").ok
    events = read_session(tmp_path / "store" / "imp").events
    assert [e.kind.value for e in events] == [
        "session_start",
        "tool_call",
        "tool_call",
        "tool_call",
        "session_end",
    ]
    assert all(e.metadata.get("imported") for e in events[1:4])
    assert events[2].duration_ns == 12_500_000
    assert events[2].started_at.isoformat() == "2026-01-01T00:00:00+00:00"
    assert events[2].error is not None


def test_object_form_with_session_id_and_labels(tmp_path: Path) -> None:
    doc = {"format": TRANSCRIPT_FORMAT, "session_id": "named", "labels": {"k": 1}, "calls": CALLS}
    report = import_transcript(write(tmp_path, doc), tmp_path / "store")
    assert report.session_id == "named"
    start = read_session(tmp_path / "store" / "named").events[0]
    labels = start.metadata["session"]["labels"]  # type: ignore[index,call-overload]
    assert labels["k"] == 1
    assert labels["imported_from"] == "t.json"


def test_imported_session_replays_without_calling_real_tool(tmp_path: Path) -> None:
    import_transcript(write(tmp_path, CALLS), tmp_path / "store", session_id="imp")

    def read_sentinel(path: str) -> str:
        pytest.fail(f"real tool called: {path}")

    def run_sentinel(cmd: str) -> str:
        pytest.fail(f"real tool called: {cmd}")

    with Replayer("imp", directory=tmp_path / "store") as rep:
        read = rep.wrap(read_sentinel, tool="fs", operation="read")
        run = rep.wrap(run_sentinel, tool="shell", operation="run")
        assert read(path="a.py") == "print(1)"
        with pytest.raises(Exception, match="boom"):
            run(cmd="pytest")
        assert read(path="a.py") == "print(2)"


def test_imported_sessions_compare(tmp_path: Path) -> None:
    import_transcript(write(tmp_path, CALLS, "a.json"), tmp_path / "s", session_id="a")
    import_transcript(write(tmp_path, CALLS, "b.json"), tmp_path / "s", session_id="b")
    assert compare(tmp_path / "s" / "a", tmp_path / "s" / "b").identical
    changed = [dict(c) for c in CALLS]
    changed[2] = {**changed[2], "output": "print(3)"}
    import_transcript(write(tmp_path, changed, "c.json"), tmp_path / "s", session_id="c")
    diff = compare(tmp_path / "s" / "a", tmp_path / "s" / "c")
    assert not diff.identical
    assert len(diff.differences) == 1


def test_secrets_are_redacted_on_import(tmp_path: Path) -> None:
    calls = [{"tool": "http", "operation": "get", "input": {"password": "hunter2"}, "output": 1}]
    import_transcript(write(tmp_path, calls), tmp_path / "s", session_id="r")
    text = (tmp_path / "s" / "r" / "events.jsonl").read_text(encoding="utf-8")
    assert "hunter2" not in text
    assert "[REDACTED:" in text


def test_existing_session_is_refused(tmp_path: Path) -> None:
    path = write(tmp_path, CALLS)
    import_transcript(path, tmp_path / "s", session_id="x")
    with pytest.raises(SessionExistsError):
        import_transcript(path, tmp_path / "s", session_id="x")


@pytest.mark.parametrize(
    ("doc", "match"),
    [
        ("nope", "list of calls"),
        ({"calls": []}, ""),  # valid: empty session
        ({"calls": "x"}, "'calls' must be a list"),
        ({"calls": [], "extra": 1}, "unknown top-level"),
        ({"format": "other/9", "calls": []}, "unsupported transcript format"),
        ([1], "call 1: must be a JSON object"),
        ([{"tool": "a"}], "call 1: 'operation'"),
        ([{"tool": "", "operation": "b"}], "call 1: 'tool'"),
        ([{"tool": "a", "operation": "b", "bogus": 1}], "unknown key"),
        (
            [{"tool": "a", "operation": "b", "output": 1, "error": {"type": "T", "message": "m"}}],
            "mutually",
        ),
        ([{"tool": "a", "operation": "b", "error": {"type": "T"}}], "'error' must be"),
        ([{"tool": "a", "operation": "b", "started_at": "2026-01-01T00:00:00"}], "UTC offset"),
        ([{"tool": "a", "operation": "b", "started_at": "yesterday"}], "ISO-8601"),
        ([{"tool": "a", "operation": "b", "duration_ms": -1}], "duration_ms"),
        ([{"tool": "a", "operation": "b", "duration_ms": True}], "duration_ms"),
        ([*CALLS, {"tool": "a"}], "call 4"),
    ],
)
def test_invalid_transcripts(tmp_path: Path, doc: object, match: str) -> None:
    path = write(tmp_path, doc)
    if not match:
        assert import_transcript(path, tmp_path / "s", session_id="empty").tool_calls == 0
        return
    with pytest.raises(TranscriptError, match=match):
        import_transcript(path, tmp_path / "s", session_id="bad")
    assert not (tmp_path / "s" / "bad").exists()  # nothing written


def test_not_json_and_missing_file(tmp_path: Path) -> None:
    bad = tmp_path / "bad.json"
    bad.write_text("{nope", encoding="utf-8")
    with pytest.raises(TranscriptError, match="not valid JSON"):
        import_transcript(bad, tmp_path / "s")
    with pytest.raises(TranscriptError, match="cannot read"):
        import_transcript(tmp_path / "missing.json", tmp_path / "s")
    nan = tmp_path / "nan.json"
    nan.write_text('[{"tool":"a","operation":"b","output":NaN}]', encoding="utf-8")
    with pytest.raises(TranscriptError, match="not valid JSON"):
        import_transcript(nan, tmp_path / "s")


def test_bad_session_id(tmp_path: Path) -> None:
    with pytest.raises(TranscriptError, match="invalid session id"):
        import_transcript(write(tmp_path, CALLS), tmp_path / "s", session_id="../evil")


def test_cli_import_verify_compare(tmp_path: Path) -> None:
    path = write(tmp_path, CALLS)
    store = str(tmp_path / "s")
    for sid in ("a", "b"):
        res = runner.invoke(app, ["import", str(path), "--dir", store, "--session", sid, "--json"])
        assert res.exit_code == 0, res.output
        assert json.loads(res.stdout)["tool_calls"] == 3
    assert runner.invoke(app, ["verify", "a", "--dir", store]).exit_code == 0
    assert runner.invoke(app, ["compare", "a", "b", "--dir", store]).exit_code == 0
    again = runner.invoke(app, ["import", str(path), "--dir", store, "--session", "a"])
    assert again.exit_code == 1
    assert "error:" in again.output
    broken = write(tmp_path, [{"tool": "x"}], "broken.json")
    res = runner.invoke(app, ["import", str(broken), "--dir", store])
    assert res.exit_code == 1
    assert "call 1" in res.output
