"""Failure analysis of a recorded session (``agentreplay analyze``).

Reports, from ``tool_call`` events only:

* the first failing event;
* loop suspicion: identical calls (same identity key) repeated at least ``loop_threshold`` times;
* retries after failure: an erroring call followed later by a call with the same identity;
* incomplete termination: no ``session_end`` event, or an incomplete final line;
* error counts per tool.
"""

from __future__ import annotations

import dataclasses
from collections import Counter
from pathlib import Path

from agentreplay.canonical import identity_hash
from agentreplay.errors import AgentReplayError
from agentreplay.models import CallStatus, Event, EventKind
from agentreplay.store import SessionLog, read_session

__all__ = [
    "DEFAULT_LOOP_THRESHOLD",
    "AnalysisReport",
    "FailureRef",
    "LoopSuspicion",
    "Retry",
    "analyze",
    "analyze_log",
]

DEFAULT_LOOP_THRESHOLD = 3


@dataclasses.dataclass(frozen=True, slots=True)
class FailureRef:
    sequence: int
    call: str
    error_type: str | None
    error_message: str | None


@dataclasses.dataclass(frozen=True, slots=True)
class LoopSuspicion:
    call: str
    count: int
    sequences: tuple[int, ...]


@dataclasses.dataclass(frozen=True, slots=True)
class Retry:
    call: str
    failed_sequence: int
    retry_sequence: int
    retry_status: str


@dataclasses.dataclass(frozen=True, slots=True)
class AnalysisReport:
    path: str
    tool_calls: int
    loop_threshold: int
    first_failure: FailureRef | None
    loop_suspicions: tuple[LoopSuspicion, ...]
    retries: tuple[Retry, ...]
    incomplete: bool
    incomplete_reason: str | None
    errors_per_tool: dict[str, int]

    @property
    def total_errors(self) -> int:
        return sum(self.errors_per_tool.values())

    def to_dict(self) -> dict[str, object]:
        return {
            "path": self.path,
            "tool_calls": self.tool_calls,
            "loop_threshold": self.loop_threshold,
            "total_errors": self.total_errors,
            "first_failure": dataclasses.asdict(self.first_failure) if self.first_failure else None,
            "loop_suspicions": [dataclasses.asdict(s) for s in self.loop_suspicions],
            "retries": [dataclasses.asdict(r) for r in self.retries],
            "incomplete": self.incomplete,
            "incomplete_reason": self.incomplete_reason,
            "errors_per_tool": dict(sorted(self.errors_per_tool.items())),
        }


def _call_name(e: Event) -> str:
    return f"{e.tool}.{e.operation}"


def _key(e: Event) -> str:
    assert e.tool is not None
    assert e.operation is not None
    return identity_hash(e.tool, e.operation, e.input)


def analyze_log(log: SessionLog, *, loop_threshold: int = DEFAULT_LOOP_THRESHOLD) -> AnalysisReport:
    """Analyse an already-read log."""
    if loop_threshold < 2:
        raise AgentReplayError(f"loop threshold must be at least 2, got {loop_threshold}")
    calls = [e for e in log.events if e.kind is EventKind.TOOL_CALL]
    keys = [_key(e) for e in calls]

    first_failure: FailureRef | None = None
    errors: Counter[str] = Counter()
    for e in calls:
        if e.status is CallStatus.ERROR:
            errors[str(e.tool)] += 1
            if first_failure is None:
                err = e.error
                first_failure = FailureRef(
                    e.sequence,
                    _call_name(e),
                    err.type if err else None,
                    err.message if err else None,
                )

    by_key: dict[str, list[int]] = {}
    for i, k in enumerate(keys):
        by_key.setdefault(k, []).append(i)
    loops = tuple(
        LoopSuspicion(_call_name(calls[idx[0]]), len(idx), tuple(calls[i].sequence for i in idx))
        for idx in by_key.values()
        if len(idx) >= loop_threshold
    )

    retries: list[Retry] = []
    for i, e in enumerate(calls):
        if e.status is not CallStatus.ERROR:
            continue
        later = next((j for j in by_key[keys[i]] if j > i), None)
        if later is not None:
            r = calls[later]
            retries.append(
                Retry(_call_name(e), e.sequence, r.sequence, r.status.value if r.status else "-")
            )

    has_end = any(e.kind is EventKind.SESSION_END for e in log.events)
    reason: str | None = None
    if log.incomplete_tail is not None:
        reason = f"incomplete final line {log.incomplete_tail.line_number}"
    elif not has_end:
        reason = "no session_end event (process may have died)"
    return AnalysisReport(
        path=str(log.path),
        tool_calls=len(calls),
        loop_threshold=loop_threshold,
        first_failure=first_failure,
        loop_suspicions=loops,
        retries=tuple(retries),
        incomplete=reason is not None,
        incomplete_reason=reason,
        errors_per_tool=dict(errors),
    )


def analyze(path: str | Path, *, loop_threshold: int = DEFAULT_LOOP_THRESHOLD) -> AnalysisReport:
    """Read the session at *path* (strict reader) and analyse it."""
    return analyze_log(read_session(path), loop_threshold=loop_threshold)
