"""Import a generic JSON transcript of tool calls as a normal, verifiable session.

Format ``agentreplay-transcript/1`` (documented in ``docs/TRANSCRIPT_FORMAT.md``): either a
JSON list of call objects, or an object ``{"format": ..., "session_id"?, "labels"?,
"calls": [...]}``. Each call has ``tool`` and ``operation`` (non-empty strings) and optional
``input`` (any JSON, default null), ``output`` (any JSON, default null), ``error``
(``{"type", "message"}``; excludes ``output``), ``started_at`` (ISO-8601 with a UTC offset)
and ``duration_ms`` (number >= 0). Unknown keys are rejected rather than ignored.

Imported inputs and outputs are encoded like recorded ones (so data holding the key
``__agentreplay__`` is never read as a type tag) and go through the same redaction policy. The
session is written by :class:`~agentreplay.store.SessionWriter`, so it is hash-chained, has
``session_start``/``session_end`` events and is replayable. Every imported call carries
``metadata["imported"] = true`` and the session labels record ``imported_from``.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
from collections.abc import Callable
from pathlib import Path
from typing import Final

from pydantic import JsonValue

from agentreplay.canonical import canonical_bytes, encode
from agentreplay.errors import TranscriptError
from agentreplay.models import (
    CallStatus,
    ErrorInfo,
    Event,
    EventKind,
    SessionMetadata,
    strict_json_loads,
    utc_now,
    validate_session_id,
)
from agentreplay.recorder import new_session_id
from agentreplay.redact import RedactionPolicy
from agentreplay.store import SessionWriter

__all__ = ["TRANSCRIPT_FORMAT", "ImportReport", "import_transcript"]

TRANSCRIPT_FORMAT: Final = "agentreplay-transcript/1"
_MAX_DURATION_MS: Final = 10**12  # about 30 years
_TOP_KEYS: Final = frozenset({"format", "session_id", "labels", "calls"})
_CALL_KEYS: Final = frozenset(
    {"tool", "operation", "input", "output", "error", "started_at", "duration_ms"}
)


@dataclasses.dataclass(frozen=True, slots=True)
class ImportReport:
    session_id: str
    path: str
    tool_calls: int
    tool_errors: int

    def to_dict(self) -> dict[str, object]:
        return dataclasses.asdict(self)


def import_transcript(
    source: str | Path,
    out_root: str | Path,
    *,
    session_id: str | None = None,
    policy: RedactionPolicy | None = None,
) -> ImportReport:
    """Write the transcript at *source* as a session under *out_root*.

    Raises:
        TranscriptError: unreadable file or not in the documented format (the message names
            the offending call number and field). Nothing is written in that case.
        StoreError: the session already exists or cannot be written.
    """
    path = Path(source)
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise TranscriptError(f"cannot read transcript {path}: {exc}") from exc
    try:
        data = strict_json_loads(text)
    except Exception as exc:
        raise TranscriptError(f"{path} is not valid JSON: {exc}") from exc

    calls, file_sid, labels = _parse_top(data)
    try:
        sid = validate_session_id(session_id or file_sid or new_session_id())
    except ValueError as exc:
        raise TranscriptError(str(exc)) from exc
    pol = policy if policy is not None else RedactionPolicy()
    events = [_build_call(i, raw, sid) for i, raw in enumerate(calls, start=1)]
    labels = {**labels, "imported_from": path.name, "transcript_format": TRANSCRIPT_FORMAT}

    errors = sum(1 for e in events if e.status is CallStatus.ERROR)
    try:
        meta = SessionMetadata(session_id=sid, labels=labels)
        start = Event(
            session_id=sid, sequence=0, kind=EventKind.SESSION_START, metadata=meta.to_metadata()
        )
        end = Event(
            session_id=sid,
            sequence=0,
            kind=EventKind.SESSION_END,
            status=CallStatus.OK,
            metadata={"tool_calls": len(events), "tool_errors": errors, "imported": True},
        )
        ready = [
            pol.redact_event(event.model_copy(update={"sequence": seq}))
            for seq, event in enumerate([start, *events, end])
        ]
        # Serialise everything before the log is opened, so a refusal leaves no partial file.
        for event in ready:
            canonical_bytes(event.to_dict())
    except ValueError as exc:
        raise TranscriptError(f"{path} cannot be stored: {exc}") from exc

    with SessionWriter(out_root, sid) as writer:
        for event in ready:
            writer.append(event)
        final_path = writer.path
    return ImportReport(sid, str(final_path), len(events), errors)


def _parse_top(data: object) -> tuple[list[object], str | None, dict[str, JsonValue]]:
    if isinstance(data, list):
        return data, None, {}
    if not isinstance(data, dict):
        raise TranscriptError(
            "a transcript must be a JSON list of calls or an object with a 'calls' list"
        )
    unknown = sorted(set(data) - _TOP_KEYS)
    if unknown:
        raise TranscriptError(f"unknown top-level key(s) {unknown}; allowed: {sorted(_TOP_KEYS)}")
    fmt = data.get("format", TRANSCRIPT_FORMAT)
    if fmt != TRANSCRIPT_FORMAT:
        raise TranscriptError(
            f"unsupported transcript format {fmt!r}; expected {TRANSCRIPT_FORMAT!r}"
        )
    calls = data.get("calls")
    if not isinstance(calls, list):
        raise TranscriptError("'calls' must be a list")
    sid = data.get("session_id")
    if sid is not None and not isinstance(sid, str):
        raise TranscriptError("'session_id' must be a string")
    labels = data.get("labels", {})
    if not isinstance(labels, dict):
        raise TranscriptError("'labels' must be an object")
    return calls, sid, labels


def _build_call(number: int, raw: object, sid: str) -> Event:
    def bad(msg: str) -> TranscriptError:
        return TranscriptError(f"call {number}: {msg}")

    if not isinstance(raw, dict):
        raise bad("must be a JSON object")
    unknown = sorted(set(raw) - _CALL_KEYS)
    if unknown:
        raise bad(f"unknown key(s) {unknown}; allowed: {sorted(_CALL_KEYS)}")
    for name in ("tool", "operation"):
        value = raw.get(name)
        if not isinstance(value, str) or not value:
            raise bad(f"'{name}' is required and must be a non-empty string")
    if "error" in raw and "output" in raw:
        raise bad("'error' and 'output' are mutually exclusive")
    error = _parse_error(raw["error"], bad) if "error" in raw else None
    started = _parse_started(raw["started_at"], bad) if "started_at" in raw else utc_now()
    duration_ns = _parse_duration(raw["duration_ms"], bad) if "duration_ms" in raw else 0
    try:
        return Event(
            session_id=sid,
            sequence=0,  # reassigned when written
            kind=EventKind.TOOL_CALL,
            tool=raw["tool"],
            operation=raw["operation"],
            input=encode(raw.get("input")).value,
            output=None if error else encode(raw.get("output")).value,
            error=error,
            status=CallStatus.ERROR if error else CallStatus.OK,
            started_at=started,
            duration_ns=duration_ns,
            metadata={"imported": True},
        )
    except ValueError as exc:
        raise bad(str(exc)) from exc


def _parse_error(err: object, bad: Callable[[str], TranscriptError]) -> ErrorInfo:
    if (
        not isinstance(err, dict)
        or set(err) != {"type", "message"}
        or not all(isinstance(v, str) for v in err.values())
        or not err["type"]
    ):
        raise bad("'error' must be an object with string 'type' and 'message'")
    return ErrorInfo(type=err["type"], message=err["message"])


def _parse_started(value: object, bad: Callable[[str], TranscriptError]) -> dt.datetime:
    try:
        if not isinstance(value, str):
            raise ValueError("not a string")
        started = dt.datetime.fromisoformat(value)
    except ValueError as exc:
        raise bad(f"'started_at' must be an ISO-8601 string ({exc})") from exc
    if started.tzinfo is None:
        raise bad("'started_at' needs a UTC offset (for example 2026-01-01T00:00:00Z)")
    return started


def _parse_duration(ms: object, bad: Callable[[str], TranscriptError]) -> int:
    # The bounds are compared, not converted, so huge ints and NaN are refused too.
    if isinstance(ms, bool) or not isinstance(ms, int | float) or not 0 <= ms <= _MAX_DURATION_MS:
        raise bad(f"'duration_ms' must be a number from 0 to {_MAX_DURATION_MS}")
    return round(ms * 1_000_000)
