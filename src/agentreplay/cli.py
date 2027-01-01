"""Command-line interface for AgentReplay.

Commands: ``version``, ``verify``, ``inspect``, ``compare`` (exit 1 when sessions differ),
``analyze`` (exit 0 whenever the analysis ran, findings or not).
Exit codes: 0 ok; 1 integrity failure (verify)
or any other AgentReplay error; 2 incomplete session (verify) - command-line usage errors
also exit 2 (Click's convention); 3 session not found.
"""

from __future__ import annotations

import json
import os
import textwrap
from pathlib import Path
from typing import Annotated

import typer

from agentreplay import __version__
from agentreplay.analyze import DEFAULT_LOOP_THRESHOLD, analyze
from agentreplay.compare import compare
from agentreplay.errors import AgentReplayError, SessionNotFoundError
from agentreplay.importer import import_transcript
from agentreplay.report import render_html, render_markdown, verdict
from agentreplay.session import ENV_DIR
from agentreplay.store import EVENTS_FILE, read_session, session_dir
from agentreplay.timeline import format_timeline, timeline_rows
from agentreplay.verifier import verify_session

app = typer.Typer(
    name="agentreplay",
    help="Record, replay and compare AI agent tool executions.",
    no_args_is_help=True,
    add_completion=False,
)


def _version_callback(value: bool) -> None:
    if value:
        typer.echo(f"agentreplay {__version__}")
        raise typer.Exit(0)


@app.callback()
def _root(
    version: Annotated[
        bool,
        typer.Option(
            "--version",
            help="Show the AgentReplay version and exit.",
            callback=_version_callback,
            is_eager=True,
        ),
    ] = False,
) -> None:
    """Record, replay and compare AI agent tool executions."""


@app.command("version")
def version_command(
    as_json: Annotated[bool, typer.Option("--json", help="Emit machine-readable JSON.")] = False,
) -> None:
    """Print the AgentReplay version."""
    if as_json:
        typer.echo(json.dumps({"version": __version__}))
    else:
        typer.echo(f"agentreplay {__version__}")


_TARGET_HELP = (
    "Session id (looked up under --dir, $AGENTREPLAY_DIR or .agentreplay), or a path to a "
    "session directory or events.jsonl."
)
_DIR_HELP = "Session store directory (default: $AGENTREPLAY_DIR or .agentreplay)."


def _resolve(target: str, directory: Path | None) -> Path:
    """Map a CLI target to a log path: an existing path wins unless --dir is given."""
    candidate = Path(target)
    if directory is None and (candidate.is_dir() or candidate.is_file()):
        return candidate
    root = directory if directory is not None else os.environ.get(ENV_DIR) or ".agentreplay"
    return session_dir(root, target) / EVENTS_FILE


def _fail(exc: AgentReplayError) -> typer.Exit:
    typer.echo(f"error: {exc}", err=True)
    return typer.Exit(3 if isinstance(exc, SessionNotFoundError) else 1)


@app.command("verify")
def verify_command(
    target: Annotated[str, typer.Argument(help=_TARGET_HELP)],
    directory: Annotated[Path | None, typer.Option("--dir", help=_DIR_HELP)] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Emit machine-readable JSON.")] = False,
) -> None:
    """Check a session's hash chain, sequence, schema version and start/end events.

    Exit codes: 0 ok, 1 integrity failure, 2 incomplete, 3 session not found.
    """
    try:
        path = _resolve(target, directory)
        if not path.exists():
            raise SessionNotFoundError(f"no session log at {path}")
        report = verify_session(path)
    except AgentReplayError as exc:
        raise _fail(exc) from exc
    if as_json:
        typer.echo(json.dumps(report.to_dict(), sort_keys=True))
    else:
        typer.echo(f"{report.status.value.upper()}: {report.path}")
        typer.echo(f"  events: {report.events} ({report.tool_calls} tool calls)")
        for problem in report.problems:
            typer.echo(f"  - {problem}")
    raise typer.Exit(report.exit_code)


@app.command("inspect")
def inspect_command(
    target: Annotated[str, typer.Argument(help=_TARGET_HELP)],
    directory: Annotated[Path | None, typer.Option("--dir", help=_DIR_HELP)] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Emit machine-readable JSON.")] = False,
) -> None:
    """Print a timeline: seq, tool.operation, status, duration, input summary.

    Refuses a log that fails integrity checks (run ``verify`` for details).
    """
    try:
        log = read_session(_resolve(target, directory))
    except AgentReplayError as exc:
        raise _fail(exc) from exc
    rows = timeline_rows(log.events)
    tail = log.incomplete_tail.line_number if log.incomplete_tail else None
    if as_json:
        payload = {
            "path": str(log.path),
            "incomplete_tail_line": tail,
            "events": [row.to_dict() for row in rows],
        }
        typer.echo(json.dumps(payload, sort_keys=True))
        return
    typer.echo(format_timeline(rows))
    if tail is not None:
        typer.echo(f"(incomplete final line {tail} ignored)")


@app.command("compare")
def compare_command(  # noqa: PLR0913, PLR0917 - Typer maps each CLI option to one parameter
    a: Annotated[str, typer.Argument(help="Session A (baseline): " + _TARGET_HELP)],
    b: Annotated[str, typer.Argument(help="Session B (candidate): " + _TARGET_HELP)],
    directory: Annotated[Path | None, typer.Option("--dir", help=_DIR_HELP)] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Emit machine-readable JSON.")] = False,
    fmt: Annotated[
        str, typer.Option("--format", help="Report format: text (default), md or html.")
    ] = "text",
    show_diff: Annotated[
        bool, typer.Option("--show-diff", help="Include unified diffs of changed outputs.")
    ] = False,
) -> None:
    """Compare two sessions' tool calls and report the first divergence.

    Exit codes: 0 identical, 1 differences, an unfinished session or an AgentReplay error,
    3 session not found, 2 invalid --format or --format combined with --json.
    """
    if fmt not in ("text", "md", "html") or (as_json and fmt != "text"):
        typer.echo("error: --format must be text, md or html and cannot be combined with --json")
        raise typer.Exit(2)
    try:
        paths: list[Path] = []
        for target in (a, b):
            path = _resolve(target, directory)
            if not path.exists():
                raise SessionNotFoundError(f"no session log at {path}")
            paths.append(path)
        diff = compare(paths[0], paths[1], show_diff=show_diff)
    except AgentReplayError as exc:
        raise _fail(exc) from exc
    if as_json:
        typer.echo(json.dumps(diff.to_dict(), sort_keys=True))
    elif fmt == "md":
        typer.echo(render_markdown(diff, a, b), nl=False)
    elif fmt == "html":
        typer.echo(render_html(diff, a, b), nl=False)
    else:
        typer.echo(verdict(diff))
        first = diff.first_divergence
        if first is not None:
            typer.echo(f"first divergence: {first.kind.value} {first.call} - {first.detail}")
        for d in diff.differences:
            a_seq = "-" if d.a_sequence is None else d.a_sequence
            b_seq = "-" if d.b_sequence is None else d.b_sequence
            typer.echo(f"  {d.kind.value:<15} A#{a_seq} B#{b_seq} {d.call}: {d.detail}")
            if d.diff:
                typer.echo(textwrap.indent(d.diff, "      "))
    raise typer.Exit(0 if diff.identical else 1)


@app.command("analyze")
def analyze_command(
    target: Annotated[str, typer.Argument(help=_TARGET_HELP)],
    directory: Annotated[Path | None, typer.Option("--dir", help=_DIR_HELP)] = None,
    loop_threshold: Annotated[
        int,
        typer.Option("--loop-threshold", help="Flag identical calls repeated this many times."),
    ] = DEFAULT_LOOP_THRESHOLD,
    as_json: Annotated[bool, typer.Option("--json", help="Emit machine-readable JSON.")] = False,
) -> None:
    """Report the first failure, loop suspicion, retries, incomplete end and errors per tool.

    Exit codes: 0 analysis ran (findings do not change it), 1 error or integrity failure,
    3 session not found.
    """
    try:
        path = _resolve(target, directory)
        if not path.exists():
            raise SessionNotFoundError(f"no session log at {path}")
        report = analyze(path, loop_threshold=loop_threshold)
    except AgentReplayError as exc:
        raise _fail(exc) from exc
    if as_json:
        typer.echo(json.dumps(report.to_dict(), sort_keys=True))
        return
    typer.echo(f"{report.path}: {report.tool_calls} tool calls, {report.total_errors} errors")
    ff = report.first_failure
    if ff:
        typer.echo(f"first failure: #{ff.sequence} {ff.call} - {ff.error_type}: {ff.error_message}")
    else:
        typer.echo("first failure: none")
    for s in report.loop_suspicions:
        typer.echo(f"loop suspicion: {s.call} x{s.count} (events {list(s.sequences)})")
    for r in report.retries:
        typer.echo(
            f"retry after failure: {r.call} failed #{r.failed_sequence}, "
            f"retried #{r.retry_sequence} -> {r.retry_status}"
        )
    if report.incomplete:
        typer.echo(f"incomplete: {report.incomplete_reason}")
    for tool, n in sorted(report.errors_per_tool.items()):
        typer.echo(f"errors in {tool}: {n}")


@app.command("import")
def import_command(
    transcript: Annotated[Path, typer.Argument(help="Transcript JSON file.")],
    directory: Annotated[Path | None, typer.Option("--dir", help=_DIR_HELP)] = None,
    session: Annotated[str | None, typer.Option("--session", help="Session id to create.")] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Emit machine-readable JSON.")] = False,
) -> None:
    """Build a verifiable session from a generic JSON transcript of tool calls.

    Format: docs/TRANSCRIPT_FORMAT.md. Exit codes: 0 imported, 1 invalid transcript or
    store error.
    """
    root = directory if directory is not None else os.environ.get(ENV_DIR) or ".agentreplay"
    try:
        report = import_transcript(transcript, root, session_id=session)
    except AgentReplayError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(1) from exc
    if as_json:
        typer.echo(json.dumps(report.to_dict(), sort_keys=True))
    else:
        typer.echo(
            f"IMPORTED: session {report.session_id}, {report.tool_calls} calls "
            f"({report.tool_errors} errors): {report.path}"
        )


def main() -> None:
    """Console-script entry point."""
    app()


if __name__ == "__main__":  # pragma: no cover
    main()
