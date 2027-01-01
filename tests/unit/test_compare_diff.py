"""compare --show-diff: unified diffs for text, JSON and binary outputs."""

from __future__ import annotations

import contextlib
import json
from pathlib import Path

from typer.testing import CliRunner

from agentreplay.cli import app
from agentreplay.compare import compare
from agentreplay.recorder import Recorder

runner = CliRunner()


def record(root: Path, sid: str, value: object) -> Path:
    with Recorder(sid, directory=root) as rec:

        @rec.tool("fs", operation="read")
        def read(path: str) -> object:
            return value

        read("f")
    return rec.path


def only_diff(tmp_path: Path, a_value: object, b_value: object) -> str | None:
    a = record(tmp_path, "a", a_value)
    b = record(tmp_path, "b", b_value)
    result = compare(a, b, show_diff=True)
    assert len(result.differences) == 1
    return result.differences[0].diff


def test_text_output_unified_diff(tmp_path: Path) -> None:
    diff = only_diff(tmp_path, "one\ntwo\nthree", "one\n2\nthree")
    assert diff is not None
    assert "--- A#1" in diff
    assert "+++ B#1" in diff
    assert "-two" in diff.splitlines()
    assert "+2" in diff.splitlines()
    assert " one" in diff.splitlines()


def test_json_output_diff_is_key_sorted_and_line_based(tmp_path: Path) -> None:
    diff = only_diff(tmp_path, {"b": 1, "a": [1, 2]}, {"a": [1, 3], "b": 1})
    assert diff is not None
    lines = diff.splitlines()
    assert "-    2" in lines
    assert "+    3" in lines
    assert not any(line.startswith(('-  "b"', '+  "b"')) for line in lines)


def test_binary_output_not_diffed(tmp_path: Path) -> None:
    diff = only_diff(tmp_path, b"\x00\x01\x02", b"\x00\x01\xff\xfe")
    assert diff is not None
    assert diff.startswith("binary output differs (not diffed)")
    assert "bytes" in diff
    assert "---" not in diff


def test_binary_vs_text(tmp_path: Path) -> None:
    diff = only_diff(tmp_path, b"\x00", "text")
    assert diff is not None
    assert "A is bytes" in diff
    assert "B is str" in diff


def test_error_vs_ok_status_change_has_diff(tmp_path: Path) -> None:
    with Recorder("e", directory=tmp_path) as rec:

        @rec.tool("fs", operation="read")
        def read(path: str) -> str:
            raise KeyError("missing")

        with contextlib.suppress(KeyError):
            read("f")
    a = record(tmp_path, "ok", "fine")
    result = compare(a, rec.path, show_diff=True)
    d = result.differences[0]
    assert d.kind.value == "changed_status"
    assert d.diff is not None
    assert "builtins.KeyError" in d.diff


def test_off_by_default_and_json_key_absent(tmp_path: Path) -> None:
    a = record(tmp_path, "a", "x")
    b = record(tmp_path, "b", "y")
    plain = compare(a, b)
    assert plain.differences[0].diff is None
    assert "diff" not in plain.differences[0].to_dict()


def test_cli_show_diff_text_and_json(tmp_path: Path) -> None:
    record(tmp_path, "a", "one\ntwo")
    record(tmp_path, "b", "one\nTWO")
    root = str(tmp_path)

    without = runner.invoke(app, ["compare", "a", "b", "--dir", root])
    assert without.exit_code == 1
    assert "-two" not in without.output

    shown = runner.invoke(app, ["compare", "a", "b", "--dir", root, "--show-diff"])
    assert shown.exit_code == 1
    assert "-two" in shown.output
    assert "+TWO" in shown.output

    as_json = json.loads(
        runner.invoke(app, ["compare", "a", "b", "--dir", root, "--json", "--show-diff"]).output
    )
    assert "+TWO" in as_json["differences"][0]["diff"]
