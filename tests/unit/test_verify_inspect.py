"""verify_session, `agentreplay verify` and `agentreplay inspect`."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from agentreplay.cli import app
from agentreplay.recorder import Recorder
from agentreplay.verifier import VerifyStatus, verify_session

runner = CliRunner()


def make_session(root: Path, sid: str = "good") -> Path:
    with Recorder(sid, directory=root) as rec:

        @rec.tool("fs", operation="read")
        def read_file(path: str) -> str:
            return f"contents of {path}"

        @rec.tool("shell", operation="run")
        def run(cmd: str) -> str:
            raise RuntimeError("boom")

        read_file("a.py")
        read_file("b.py")
        with pytest.raises(RuntimeError):
            run("false")
    return rec.path


def lines_of(path: Path) -> list[bytes]:
    return path.read_bytes().splitlines(keepends=True)


def write_lines(path: Path, lines: list[bytes]) -> None:
    path.write_bytes(b"".join(lines))


def test_intact_session_is_ok(tmp_path: Path) -> None:
    path = make_session(tmp_path)
    report = verify_session(path)
    assert report.status is VerifyStatus.OK
    assert report.exit_code == 0
    assert (report.events, report.tool_calls) == (5, 3)
    assert report.has_start
    assert report.has_end
    assert report.problems == ()
    assert report.session_id == "good"
    # A session directory is accepted too.
    assert verify_session(path.parent).ok


def test_edited_output_is_integrity_failure(tmp_path: Path) -> None:
    path = make_session(tmp_path)
    lines = lines_of(path)
    assert b"contents of a.py" in lines[1]
    lines[1] = lines[1].replace(b"contents of a.py", b"contents of EVIL")
    write_lines(path, lines)
    report = verify_session(path)
    assert report.status is VerifyStatus.INTEGRITY_FAILURE
    assert report.exit_code == 1
    assert report.failed_line == 2
    assert "edited" in report.problems[0]


def test_deleted_line_is_integrity_failure(tmp_path: Path) -> None:
    path = make_session(tmp_path)
    lines = lines_of(path)
    del lines[2]
    write_lines(path, lines)
    report = verify_session(path)
    assert report.status is VerifyStatus.INTEGRITY_FAILURE
    assert report.failed_line == 3


def test_swapped_lines_are_integrity_failure(tmp_path: Path) -> None:
    path = make_session(tmp_path)
    lines = lines_of(path)
    lines[1], lines[2] = lines[2], lines[1]
    write_lines(path, lines)
    report = verify_session(path)
    assert report.status is VerifyStatus.INTEGRITY_FAILURE
    assert report.failed_line == 2


def test_truncated_tail_is_incomplete(tmp_path: Path) -> None:
    path = make_session(tmp_path)
    data = path.read_bytes()
    path.write_bytes(data[:-10])  # cut inside the session_end line
    report = verify_session(path)
    assert report.status is VerifyStatus.INCOMPLETE
    assert report.exit_code == 2
    assert report.incomplete_tail_line == 5
    assert not report.has_end
    assert report.events == 4


def test_missing_session_end_is_incomplete(tmp_path: Path) -> None:
    path = make_session(tmp_path)
    write_lines(path, lines_of(path)[:-1])
    report = verify_session(path)
    assert report.status is VerifyStatus.INCOMPLETE
    assert report.incomplete_tail_line is None
    assert any("session_end" in p for p in report.problems)


def test_integrity_failure_beats_incomplete(tmp_path: Path) -> None:
    path = make_session(tmp_path)
    lines = lines_of(path)[:-1]
    lines[1] = lines[1].replace(b"contents of a.py", b"contents of EVIL")
    write_lines(path, lines)
    assert verify_session(path).status is VerifyStatus.INTEGRITY_FAILURE


def test_unknown_schema_major_is_integrity_failure(tmp_path: Path) -> None:
    path = make_session(tmp_path)
    lines = lines_of(path)
    lines[1] = lines[1].replace(b'"schema_version":"1.', b'"schema_version":"99.', 1)
    assert lines[1] != lines_of(path)[1]
    write_lines(path, lines)
    report = verify_session(path)
    assert report.status is VerifyStatus.INTEGRITY_FAILURE
    assert report.failed_line == 2


def test_empty_log_is_incomplete(tmp_path: Path) -> None:
    path = tmp_path / "events.jsonl"
    path.write_bytes(b"")
    report = verify_session(path)
    assert report.status is VerifyStatus.INCOMPLETE
    assert report.events == 0


# --------------------------------------------------------------------------- CLI


def test_cli_verify_exit_codes_and_json(tmp_path: Path) -> None:
    path = make_session(tmp_path)
    ok = runner.invoke(app, ["verify", "good", "--dir", str(tmp_path)])
    assert ok.exit_code == 0
    assert "OK" in ok.output

    as_json = runner.invoke(app, ["verify", str(path.parent), "--json"])
    assert as_json.exit_code == 0
    assert json.loads(as_json.output)["status"] == "ok"

    lines = lines_of(path)
    write_lines(path, lines[:-1])
    incomplete = runner.invoke(app, ["verify", "good", "--dir", str(tmp_path), "--json"])
    assert incomplete.exit_code == 2
    assert json.loads(incomplete.output)["status"] == "incomplete"

    lines[1] = lines[1].replace(b"contents of a.py", b"contents of EVIL")
    write_lines(path, lines)
    bad = runner.invoke(app, ["verify", "good", "--dir", str(tmp_path)])
    assert bad.exit_code == 1
    assert "INTEGRITY_FAILURE" in bad.output


def test_cli_verify_missing_session(tmp_path: Path) -> None:
    result = runner.invoke(app, ["verify", "nope", "--dir", str(tmp_path)])
    assert result.exit_code == 3
    assert "no session log" in result.output


def test_cli_inspect_timeline_and_json(tmp_path: Path) -> None:
    make_session(tmp_path)
    text = runner.invoke(app, ["inspect", "good", "--dir", str(tmp_path)])
    assert text.exit_code == 0
    out = text.output.splitlines()
    assert out[0].split() == ["SEQ", "TOOL.OPERATION", "STATUS", "MS", "INPUT"]
    assert out[1].split()[:2] == ["0", "session_start"]
    assert "fs.read" in out[2]
    assert '{"path":"a.py"}' in out[2]
    assert "shell.run" in out[4]
    assert "error" in out[4]
    assert out[5].split()[1] == "session_end"

    js = runner.invoke(app, ["inspect", "good", "--dir", str(tmp_path), "--json"])
    payload = json.loads(js.output)
    assert [e["name"] for e in payload["events"]] == [
        "session_start",
        "fs.read",
        "fs.read",
        "shell.run",
        "session_end",
    ]
    assert payload["events"][1]["input_summary"] == '{"path":"a.py"}'
    assert payload["incomplete_tail_line"] is None


def test_cli_inspect_notes_incomplete_tail_and_refuses_tampered(tmp_path: Path) -> None:
    path = make_session(tmp_path)
    data = path.read_bytes()
    path.write_bytes(data[:-10])
    result = runner.invoke(app, ["inspect", "good", "--dir", str(tmp_path)])
    assert result.exit_code == 0
    assert "incomplete final line 5" in result.output

    lines = lines_of(path)[:-1]
    lines[1] = lines[1].replace(b"contents of a.py", b"contents of EVIL")
    write_lines(path, lines)
    bad = runner.invoke(app, ["inspect", "good", "--dir", str(tmp_path)])
    assert bad.exit_code == 1
    assert "line 2" in bad.output


def test_long_input_is_truncated(tmp_path: Path) -> None:
    with Recorder("long", directory=tmp_path) as rec:
        rec.wrap(lambda blob: "ok", tool="t", operation="o")("x" * 500)
    result = runner.invoke(app, ["inspect", "long", "--dir", str(tmp_path)])
    assert "..." in result.output
    assert "x" * 100 not in result.output
