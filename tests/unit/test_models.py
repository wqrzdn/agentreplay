"""Event and session-metadata models."""

from __future__ import annotations

import datetime as dt
import json
from typing import Any

import pytest

from agentreplay import __version__
from agentreplay.canonical import encode, identity_hash
from agentreplay.errors import AgentReplayError, EventValidationError, SchemaVersionError
from agentreplay.models import (
    SCHEMA_VERSION,
    CallStatus,
    ErrorInfo,
    Event,
    EventKind,
    SessionMetadata,
    validate_session_id,
)

T0 = dt.datetime(2026, 11, 30, 12, 0, 0, 123456, tzinfo=dt.UTC)


def tool_call(**overrides: Any) -> Event:
    fields: dict[str, Any] = {
        "session_id": "s1",
        "sequence": 1,
        "kind": EventKind.TOOL_CALL,
        "tool": "fs",
        "operation": "read",
        "input": {"path": "auth.py"},
        "output": "print('hi')\n",
        "status": CallStatus.OK,
        "started_at": T0,
        "duration_ns": 1500,
        "metadata": {"note": "x"},
    }
    fields.update(overrides)
    return Event(**fields)


def all_kinds() -> list[Event]:
    meta = SessionMetadata(session_id="s1", labels={"agent": "v1"})
    return [
        Event(
            session_id="s1",
            sequence=0,
            kind=EventKind.SESSION_START,
            started_at=T0,
            metadata=meta.to_metadata(),
        ),
        tool_call(),
        tool_call(
            sequence=2,
            output=None,
            status=CallStatus.ERROR,
            error=ErrorInfo(type="builtins.FileNotFoundError", message="no such file: x"),
        ),
        tool_call(sequence=3, input=encode({"data": b"\x00", "n": float("nan")}).value),
        Event(
            session_id="s1",
            sequence=4,
            kind=EventKind.SESSION_END,
            status=CallStatus.OK,
            started_at=T0 + dt.timedelta(seconds=1),
        ),
    ]


# --------------------------------------------------------------------------- round trip


@pytest.mark.parametrize("event", all_kinds(), ids=lambda e: f"{e.sequence}-{e.kind}")
def test_event_json_event_round_trip(event: Event) -> None:
    line = event.to_json()
    back = Event.from_json(line)
    assert back == event
    assert back.to_json() == line
    assert Event.from_json(line.encode("utf-8")) == event


def test_json_line_is_canonical_and_single_line() -> None:
    event = tool_call(output="line1\nline2 é")
    line = event.to_json()
    assert "\n" not in line
    parsed = json.loads(line)
    assert line == json.dumps(parsed, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    assert parsed["schema_version"] == SCHEMA_VERSION
    assert parsed["started_at"] == "2026-11-30T12:00:00.123456Z"


def test_every_field_is_serialised_even_when_null() -> None:
    keys = set(json.loads(all_kinds()[0].to_json()))
    assert keys == {
        "schema_version",
        "session_id",
        "event_id",
        "sequence",
        "kind",
        "tool",
        "operation",
        "input",
        "output",
        "error",
        "status",
        "started_at",
        "duration_ns",
        "prev_hash",
        "hash",
        "metadata",
    }


def test_started_at_is_normalised_to_utc() -> None:
    plus2 = dt.timezone(dt.timedelta(hours=2))
    event = tool_call(started_at=dt.datetime(2026, 11, 30, 14, 0, tzinfo=plus2))
    assert event.started_at == dt.datetime(2026, 11, 30, 12, 0, tzinfo=dt.UTC)
    assert event.started_at.utcoffset() == dt.timedelta(0)


def test_naive_started_at_is_rejected() -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        tool_call(started_at=dt.datetime(2026, 11, 30, 12, 0))


def test_event_ids_are_unique_uuid4_hex() -> None:
    a, b = tool_call(), tool_call()
    assert a.event_id != b.event_id
    assert len(a.event_id) == 32


def test_events_are_immutable() -> None:
    event = tool_call()
    with pytest.raises(ValueError, match="frozen"):
        event.sequence = 9  # type: ignore[misc]


def test_identity_matches_identity_hash() -> None:
    event = tool_call()
    assert event.identity() == identity_hash("fs", "read", {"path": "auth.py"})
    with pytest.raises(EventValidationError):
        all_kinds()[0].identity()


# --------------------------------------------------------------------------- invariants


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"tool": None}, "requires tool"),
        ({"status": None, "duration_ns": None}, "requires status, duration_ns"),
        ({"status": CallStatus.ERROR, "output": None}, "requires 'error'"),
        (
            {"status": CallStatus.ERROR, "error": ErrorInfo(type="x.E", message="m")},
            "null output",
        ),
        ({"error": ErrorInfo(type="x.E", message="m")}, "must not carry"),
        ({"sequence": -1}, "greater than or equal"),
        ({"duration_ns": -5}, "greater than or equal"),
        ({"tool": ""}, "at least 1"),
        ({"output": float("nan")}, "output"),
        ({"metadata": {"bad": float("inf")}}, "metadata"),
        ({"input": {"k": "\ud800"}}, "input"),
        ({"session_id": "../escape"}, "invalid session id"),
        ({"event_id": "not-hex"}, "pattern"),
        ({"surprise": 1}, "Extra inputs"),
    ],
)
def test_invalid_tool_calls_are_rejected(overrides: dict[str, Any], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        tool_call(**overrides)


def test_session_events_reject_tool_fields() -> None:
    with pytest.raises(ValueError, match="must not have tool, input"):
        Event(session_id="s1", sequence=0, kind=EventKind.SESSION_START, tool="fs", input={})
    with pytest.raises(ValueError, match="must not have status"):
        Event(session_id="s1", sequence=0, kind=EventKind.SESSION_START, status=CallStatus.OK)
    end = Event(session_id="s1", sequence=5, kind=EventKind.SESSION_END, status=CallStatus.ERROR)
    assert end.status is CallStatus.ERROR


# --------------------------------------------------------------------------- parsing


def _line(**changes: Any) -> str:
    data = json.loads(tool_call().to_json())
    data.update(changes)
    return json.dumps(data)


@pytest.mark.parametrize("version", ["2.0", "3.0", "0.9", "10.0"])
def test_unknown_major_version_is_rejected_clearly(version: str) -> None:
    with pytest.raises(SchemaVersionError, match="unsupported schema major version"):
        Event.from_json(_line(schema_version=version))


def test_newer_minor_version_asks_for_upgrade() -> None:
    with pytest.raises(SchemaVersionError, match="Upgrade AgentReplay"):
        Event.from_json(_line(schema_version="1.7"))


@pytest.mark.parametrize("version", [1, "1", "v1.0", "01.0", None])
def test_malformed_schema_version_is_rejected(version: object) -> None:
    with pytest.raises(SchemaVersionError, match="malformed"):
        Event.from_json(_line(schema_version=version))


def test_missing_schema_version_is_rejected() -> None:
    data = json.loads(tool_call().to_json())
    del data["schema_version"]
    with pytest.raises(SchemaVersionError, match="no schema_version"):
        Event.from_dict(data)


def test_schema_errors_are_agentreplay_errors() -> None:
    assert issubclass(SchemaVersionError, AgentReplayError)
    assert issubclass(EventValidationError, AgentReplayError)


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ('{"a":NaN}', "NaN is not allowed"),
        ('{"a":Infinity}', "Infinity is not allowed"),
        ('{"a":1e999}', "overflows"),
        ('{"a":1,"a":2}', "duplicate key"),
        ("{not json", "not valid JSON"),
        (b"\xff\xfe", "not valid JSON"),
        ("[1,2]", "must be a JSON object"),
    ],
)
def test_from_json_rejects_bad_lines(text: str | bytes, message: str) -> None:
    with pytest.raises(EventValidationError, match=message):
        Event.from_json(text)


def test_field_errors_are_wrapped_with_location() -> None:
    with pytest.raises(EventValidationError, match=r"sequence: .*integer"):
        Event.from_json(_line(sequence="first"))


# --------------------------------------------------------------------------- session metadata


def test_session_metadata_round_trips_through_start_event() -> None:
    start = all_kinds()[0]
    stored = Event.from_json(start.to_json()).metadata["session"]
    meta = SessionMetadata.model_validate(stored)
    assert meta.session_id == "s1"
    assert meta.agentreplay_version == __version__
    assert meta.labels == {"agent": "v1"}
    assert meta.python_version.count(".") == 2


def test_error_info_from_exception() -> None:
    info = ErrorInfo.from_exception(FileNotFoundError("missing: auth.py"))
    assert info == ErrorInfo(type="builtins.FileNotFoundError", message="missing: auth.py")


@pytest.mark.parametrize("good", ["s1", "run-2026.11.30_a", "A" * 128, "conx"])
def test_valid_session_ids(good: str) -> None:
    assert validate_session_id(good) == good


@pytest.mark.parametrize(
    "bad", ["", ".hidden", "a/b", "a\\b", "..", "x" * 129, "trailing.", "CON", "nul.txt", "a b"]
)
def test_invalid_session_ids(bad: str) -> None:
    with pytest.raises(ValueError, match="invalid session id"):
        validate_session_id(bad)
