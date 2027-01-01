"""Interrupts, forks, unstorable values and bad input must fail cleanly and truthfully."""

from __future__ import annotations

import datetime as dt
import os
import re
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from agentreplay.cli import app
from agentreplay.compare import compare
from agentreplay.errors import AgentReplayError, ReplayError, StoreError, TranscriptError
from agentreplay.importer import import_transcript
from agentreplay.models import Event, EventKind
from agentreplay.recorder import Recorder
from agentreplay.replayer import Replayer
from agentreplay.report import render_markdown
from agentreplay.store import EVENTS_FILE, SessionWriter, read_session
from agentreplay.verifier import VerifyStatus, verify_session

runner = CliRunner()


def echo(value: str) -> str:
    return value


def record(root: Path, sid: str, *values: str) -> Path:
    with Recorder(sid, directory=root) as rec:
        call = rec.wrap(echo, tool="t", operation="echo")
        for value in values:
            call(value)
    return rec.path


def test_interrupt_during_fsync_leaves_an_incomplete_not_tampered_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def interrupt(fd: int) -> None:
        raise KeyboardInterrupt

    def run(rec: Recorder) -> None:
        with rec:
            call = rec.wrap(echo, tool="t", operation="echo")
            monkeypatch.setattr(os, "fsync", interrupt)
            call("a")

    rec = Recorder("s", directory=tmp_path)
    with pytest.raises(KeyboardInterrupt):
        run(rec)
    assert verify_session(rec.path).status is VerifyStatus.INCOMPLETE


def test_forked_child_cannot_write_to_the_parents_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parent = os.getpid()
    with Recorder("s", directory=tmp_path) as rec:
        call = rec.wrap(echo, tool="t", operation="echo")
        monkeypatch.setattr(os, "getpid", lambda: parent + 1)
        with pytest.raises(StoreError, match="forked"):
            call("from child")
        monkeypatch.setattr(os, "getpid", lambda: parent)
        call("from parent")
    assert verify_session(rec.path).ok


@pytest.mark.parametrize("result", [10**5000, "cycle"], ids=["huge-int", "cycle"])
def test_unstorable_result_is_recorded_and_never_replayed(tmp_path: Path, result: object) -> None:
    if result == "cycle":
        loop: list[Any] = []
        loop.append(loop)
        result = loop
    results = [result, "second"]

    def next_result(key: str) -> object:
        return results.pop(0)

    with Recorder("s", directory=tmp_path) as rec:
        call = rec.wrap(next_result, tool="t", operation="next")
        with pytest.raises(AgentReplayError):
            call("k")
        assert call("k") == "second"
    assert verify_session(rec.path).ok
    with Replayer("s", directory=tmp_path) as replayer:
        replayed = replayer.wrap(next_result, tool="t", operation="next")
        with pytest.raises(ReplayError, match="could not be stored"):
            replayed("k")
        assert replayed("k") == "second"


def test_unstorable_input_is_refused_before_the_tool_runs(tmp_path: Path) -> None:
    ran: list[int] = []

    def tool(value: int) -> None:
        ran.append(value)

    with Recorder("s", directory=tmp_path) as rec, pytest.raises(AgentReplayError):
        rec.wrap(tool, tool="t", operation="run")(10**5000)
    assert not ran


def test_inspect_of_an_empty_log(tmp_path: Path) -> None:
    (tmp_path / EVENTS_FILE).write_bytes(b"")
    result = runner.invoke(app, ["inspect", str(tmp_path)])
    assert result.exit_code == 0, result.exception


def test_deeply_nested_line_is_an_integrity_failure(tmp_path: Path) -> None:
    (tmp_path / EVENTS_FILE).write_bytes(b"[" * 100_000 + b"]" * 100_000 + b"\n")
    assert verify_session(tmp_path).status is VerifyStatus.INTEGRITY_FAILURE


def call_entry(**extra: object) -> dict[str, object]:
    return {"tool": "t", "operation": "o", **extra}


def test_parseable_but_very_deep_line_is_an_integrity_failure(tmp_path: Path) -> None:
    line = b'{"schema_version":"1.0","hash":"x","a":' + b"[" * 5000 + b"]" * 5000 + b"}\n"
    (tmp_path / EVENTS_FILE).write_bytes(line)
    assert verify_session(tmp_path).status is VerifyStatus.INTEGRITY_FAILURE


def one_call(extra: str) -> str:
    return '[{"tool":"t","operation":"o",' + extra + "}]"


@pytest.mark.parametrize(
    "text",
    [
        one_call('"duration_ms":1e308'),
        one_call('"duration_ms":1' + "0" * 400),
        one_call('"started_at":"0001-01-01T00:00:00+01:00"'),
        '{"calls":[],"labels":{"a":"\\ud800"}}',
        one_call('"input":1' + "0" * 5000),
    ],
    ids=["huge-float", "huge-int-duration", "timestamp", "surrogate-label", "huge-input"],
)
def test_bad_transcript_is_refused_and_writes_nothing(tmp_path: Path, text: str) -> None:
    source = tmp_path / "in.json"
    source.write_text(text, encoding="utf-8")
    with pytest.raises(TranscriptError):
        import_transcript(source, tmp_path / "out", session_id="s")
    assert not (tmp_path / "out" / "s" / EVENTS_FILE).exists()


@pytest.mark.parametrize("sid", ["a b", ""])
def test_invalid_session_id_is_a_library_error(tmp_path: Path, sid: str) -> None:
    with pytest.raises(AgentReplayError):
        Recorder(sid, directory=tmp_path).start()


def test_unstorable_label_is_a_library_error(tmp_path: Path) -> None:
    labels: Any = {"day": dt.date(2026, 1, 1)}
    with pytest.raises(AgentReplayError):
        Recorder("s", directory=tmp_path, labels=labels).start()


@pytest.mark.parametrize("unfinished", ["cut", "empty"])
def test_compare_never_calls_an_unfinished_session_identical(
    tmp_path: Path, unfinished: str
) -> None:
    a = record(tmp_path, "a", "x")
    b = record(tmp_path, "b", "x")
    lines = b.read_bytes().splitlines(keepends=True)
    b.write_bytes(b"".join(lines[:-1]) if unfinished == "cut" else b"")
    diff = compare(a, b)
    assert not diff.identical
    assert diff.incomplete == ("B",)
    assert "did not finish" in render_markdown(diff)
    result = runner.invoke(app, ["compare", str(a), str(b)])
    assert result.exit_code == 1
    assert "IDENTICAL" not in result.output
    assert "B did not finish" in result.output


def test_markdown_report_does_not_render_links(tmp_path: Path) -> None:
    a = record(tmp_path, "a", "x")
    b = record(tmp_path, "b", "[click](http://example.invalid)")
    report = render_markdown(compare(a, b))
    assert re.search(r"(?<!\\)\[click\]\(", report) is None
    assert "\\[click]" in report


def chained(root: Path, *kinds: EventKind) -> Path:
    """A correctly hash-chained log with whatever framing *kinds* describes."""
    with SessionWriter(root, "s") as writer:
        for kind in kinds:
            writer.append(Event(session_id="s", sequence=writer.next_sequence, kind=kind))
    return writer.path


@pytest.mark.parametrize(
    ("kinds", "line", "problem"),
    [
        ([EventKind.SESSION_END], 1, "first event is not session_start"),
        ([EventKind.SESSION_START, EventKind.SESSION_START], 2, "more than one session_start"),
        (
            [EventKind.SESSION_START, EventKind.SESSION_END, EventKind.SESSION_END],
            3,
            "events follow session_end",
        ),
    ],
)
def test_verify_rejects_wrong_framing(
    tmp_path: Path, kinds: list[EventKind], line: int, problem: str
) -> None:
    path = chained(tmp_path, *kinds)
    assert len(read_session(path).events) == len(kinds)  # the chain itself is intact
    report = verify_session(path)
    assert report.status is VerifyStatus.INTEGRITY_FAILURE
    assert report.failed_line == line
    assert problem in report.problems[0]
