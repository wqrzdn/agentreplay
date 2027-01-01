"""Snapshot tests for `compare --format md|html`.

Set AGENTREPLAY_UPDATE_SNAPSHOTS=1 to rewrite the snapshot files after an intended change.
"""

from __future__ import annotations

import os
from pathlib import Path

from typer.testing import CliRunner

from agentreplay.cli import app
from agentreplay.compare import ChangeKind, Difference, SessionDiff
from agentreplay.recorder import Recorder
from agentreplay.report import render_html, render_markdown

SNAP = Path(__file__).parent.parent / "fixtures" / "snapshots"
runner = CliRunner()

DIFF = SessionDiff(
    3,
    3,
    (
        Difference(ChangeKind.CHANGED_INPUT, 2, 2, "fs.read", "input differs: A='a' B='b'"),
        Difference(ChangeKind.REMOVED, 3, None, "shell.run", "only in A"),
        Difference(ChangeKind.ADDED, None, 3, "ev|il<b>", "pipe | and <script>x</script> & more"),
    ),
)
SAME = SessionDiff(2, 2, ())


def check(name: str, actual: str) -> None:
    path = SNAP / name
    if os.environ.get("AGENTREPLAY_UPDATE_SNAPSHOTS"):
        SNAP.mkdir(parents=True, exist_ok=True)
        path.write_text(actual, encoding="utf-8", newline="\n")
    assert actual == path.read_text(encoding="utf-8"), f"snapshot {name} differs"


def test_markdown_snapshots() -> None:
    check("compare_diff.md", render_markdown(DIFF, "runs/v1", "runs/v2"))
    check("compare_same.md", render_markdown(SAME, "v1", "v1b"))


def test_html_snapshots() -> None:
    check("compare_diff.html", render_html(DIFF, "runs/v1", "runs/v2"))
    check("compare_same.html", render_html(SAME, "v1", "v1b"))


def test_html_escapes_and_is_self_contained() -> None:
    out = render_html(DIFF)
    assert "<script" not in out
    assert "http://" not in out
    assert "https://" not in out
    assert "&lt;script&gt;" in out


def test_markdown_pipe_escaped() -> None:
    assert "ev\\|il" in render_markdown(DIFF)


def _record(root: Path, sid: str, arg: str) -> None:
    with Recorder(sid, directory=root) as rec:

        @rec.tool("fs", operation="read")
        def read(path: str) -> str:
            return "x"

        read(arg)


def test_cli_formats(tmp_path: Path) -> None:
    _record(tmp_path, "one", "a")
    _record(tmp_path, "two", "b")
    for fmt, marker in (("md", "# AgentReplay comparison"), ("html", "<!DOCTYPE html>")):
        res = runner.invoke(app, ["compare", "one", "two", "--dir", str(tmp_path), "--format", fmt])
        assert res.exit_code == 1, res.output
        assert marker in res.output
        assert "changed_input" in res.output
    same = runner.invoke(app, ["compare", "one", "one", "--dir", str(tmp_path), "--format", "md"])
    assert same.exit_code == 0
    assert "IDENTICAL" in same.output


def test_cli_rejects_bad_format(tmp_path: Path) -> None:
    for args in (["--format", "pdf"], ["--format", "md", "--json"]):
        res = runner.invoke(app, ["compare", "a", "b", "--dir", str(tmp_path), *args])
        assert res.exit_code == 2
