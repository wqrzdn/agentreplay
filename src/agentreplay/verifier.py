"""Session verification: hash chain, sequence, schema version, start/end framing.

:func:`verify_session` never raises for a damaged log; it returns a :class:`VerifyReport`
whose :attr:`~VerifyReport.status` is one of

* ``ok`` - chain intact, sequence contiguous, ``session_start`` first, ``session_end`` last;
* ``integrity_failure`` - a committed line was edited, inserted, removed, moved, has an
  unsupported schema version or is not a valid event (the first such line is reported);
* ``incomplete`` - every committed line is intact but the session was not closed cleanly:
  no ``session_end`` and/or an unterminated final line (the process died mid-session).

Integrity failure takes precedence over incomplete. Files that cannot be found or read
raise :class:`~agentreplay.errors.StoreError` subclasses; that is a usage problem, not a
verdict about the log.

Limit (D7): whole lines removed from the end of a log are indistinguishable from a crash;
they surface as ``incomplete`` because ``session_end`` is gone.
"""

from __future__ import annotations

import dataclasses
import os
from enum import StrEnum
from pathlib import Path

from agentreplay.errors import IntegrityError, SchemaVersionError
from agentreplay.models import Event, EventKind
from agentreplay.store import EVENTS_FILE, SessionReader

__all__ = ["VerifyReport", "VerifyStatus", "verify_session"]


class VerifyStatus(StrEnum):
    OK = "ok"
    INTEGRITY_FAILURE = "integrity_failure"
    INCOMPLETE = "incomplete"


_EXIT_CODES = {
    VerifyStatus.OK: 0,
    VerifyStatus.INTEGRITY_FAILURE: 1,
    VerifyStatus.INCOMPLETE: 2,
}


@dataclasses.dataclass(frozen=True, slots=True)
class VerifyReport:
    """Structured result of :func:`verify_session`.

    Attributes:
        path: the log file that was checked.
        status: overall verdict.
        session_id: session id of the first intact event, if any.
        events: number of intact committed events read before any failure.
        tool_calls: how many of them are tool calls.
        has_start: first event is ``session_start``.
        has_end: last intact event is ``session_end``.
        failed_line: 1-based line of the first integrity problem, if any.
        problems: human-readable findings (empty when ``ok``).
        incomplete_tail_line: 1-based line of an unterminated final line, if any.
    """

    path: str
    status: VerifyStatus
    session_id: str | None
    events: int
    tool_calls: int
    has_start: bool
    has_end: bool
    failed_line: int | None
    problems: tuple[str, ...]
    incomplete_tail_line: int | None

    @property
    def ok(self) -> bool:
        return self.status is VerifyStatus.OK

    @property
    def exit_code(self) -> int:
        """0 ok, 1 integrity failure, 2 incomplete."""
        return _EXIT_CODES[self.status]

    def to_dict(self) -> dict[str, object]:
        return {
            "path": self.path,
            "status": self.status.value,
            "ok": self.ok,
            "exit_code": self.exit_code,
            "session_id": self.session_id,
            "events": self.events,
            "tool_calls": self.tool_calls,
            "has_start": self.has_start,
            "has_end": self.has_end,
            "failed_line": self.failed_line,
            "incomplete_tail_line": self.incomplete_tail_line,
            "problems": list(self.problems),
        }


def _framing_problem(events: list[Event]) -> tuple[int, str] | None:
    """First start/end framing violation as (1-based line, message), or None."""
    if not events:
        return None
    if events[0].kind is not EventKind.SESSION_START:
        return 1, "first event is not session_start"
    starts = [i for i, e in enumerate(events) if e.kind is EventKind.SESSION_START]
    if len(starts) > 1:
        return starts[1] + 1, "more than one session_start event"
    ends = [i for i, e in enumerate(events) if e.kind is EventKind.SESSION_END]
    if ends and ends[0] != len(events) - 1:
        return ends[0] + 2, "events follow session_end"
    return None


def verify_session(path: str | os.PathLike[str]) -> VerifyReport:
    """Verify the log at *path* (an ``events.jsonl`` file or a session directory)."""
    target = Path(path)
    if target.is_dir():
        target = target / EVENTS_FILE
    reader = SessionReader(target)
    events: list[Event] = []
    problems: list[str] = []
    failed_line: int | None = None
    try:
        for event in reader:
            events.append(event)
    except IntegrityError as exc:
        failed_line = exc.line_number
        problems.append(f"line {exc.line_number}: {exc.reason}")
    except SchemaVersionError as exc:
        failed_line = len(events) + 1
        problems.append(f"line {failed_line}: {exc}")

    has_start = bool(events) and events[0].kind is EventKind.SESSION_START
    has_end = bool(events) and events[-1].kind is EventKind.SESSION_END
    tail = reader.incomplete_tail

    if failed_line is None:
        framing = _framing_problem(events)
        if framing is not None:
            failed_line = framing[0]
            problems.append(f"line {framing[0]}: {framing[1]}")

    if failed_line is not None:
        status = VerifyStatus.INTEGRITY_FAILURE
    else:
        if not events and tail is None:
            problems.append("log is empty: no session_start event")
        if events and not has_end:
            problems.append("no session_end event: the recording process did not finish cleanly")
        if tail is not None:
            problems.append(
                f"line {tail.line_number} is an incomplete final line ({tail.length} bytes, "
                "no newline): an interrupted write"
            )
        status = VerifyStatus.INCOMPLETE if problems else VerifyStatus.OK

    return VerifyReport(
        path=str(target),
        status=status,
        session_id=events[0].session_id if events else None,
        events=len(events),
        tool_calls=sum(1 for e in events if e.kind is EventKind.TOOL_CALL),
        has_start=has_start,
        has_end=has_end,
        failed_line=failed_line,
        problems=tuple(problems),
        incomplete_tail_line=tail.line_number if tail else None,
    )
