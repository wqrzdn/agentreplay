"""Event and session models: the on-disk record format, validated with pydantic.

One event is one line of ``events.jsonl``. Every event carries ``schema_version``
(``"<major>.<minor>"``). This reader understands major version :data:`SCHEMA_MAJOR` up to
minor :data:`SCHEMA_MINOR`; anything else is rejected with
:class:`SchemaVersionError` before field validation, so the user sees a version message
rather than a confusing field error.

Events also carry hash-chain fields. ``hash`` is the SHA-256 of the canonical JSON of the
event *without* its ``hash`` key (so it covers ``prev_hash``), and ``prev_hash`` is the
previous event's ``hash`` (:data:`GENESIS_HASH` for the first event). An event that has not
been appended to a log yet has neither; :meth:`Event.chained` fills both in.
"""

from __future__ import annotations

import datetime as dt
import json
import math
import platform as _platform
import re
import sys
import uuid
from collections.abc import Mapping
from enum import StrEnum
from typing import Annotated, Any, Final, Self

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    ValidationError,
    field_validator,
    model_validator,
)

from agentreplay import __version__
from agentreplay.canonical import canonical_json, identity_hash, sha256_hex
from agentreplay.errors import CanonicalizationError, EventValidationError, SchemaVersionError

__all__ = [
    "GENESIS_HASH",
    "SCHEMA_MAJOR",
    "SCHEMA_MINOR",
    "SCHEMA_VERSION",
    "CallStatus",
    "ErrorInfo",
    "Event",
    "EventKind",
    "SessionMetadata",
    "check_schema_version",
    "event_hash",
    "strict_json_loads",
    "utc_now",
    "validate_session_id",
]

SCHEMA_MAJOR: Final = 1
SCHEMA_MINOR: Final = 0
SCHEMA_VERSION: Final = f"{SCHEMA_MAJOR}.{SCHEMA_MINOR}"

_SCHEMA_RE: Final = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)$")
_SESSION_ID_RE: Final = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_EVENT_ID_RE: Final = re.compile(r"^[0-9a-f]{32}$")
_HASH_RE: Final = re.compile(r"^[0-9a-f]{64}$")

GENESIS_HASH: Final = "0" * 64
"""``prev_hash`` of the first event in every session."""
_WINDOWS_RESERVED: Final = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)


def utc_now() -> dt.datetime:
    """Current wall-clock time as an aware UTC datetime."""
    return dt.datetime.now(dt.UTC)


def validate_session_id(value: str) -> str:
    """Return *value* if it is a safe, portable session id, else raise ``ValueError``.

    A session id becomes a directory name, so it must be 1-128 characters of
    ``[A-Za-z0-9._-]``, start with a letter or digit, not end with ``.`` (Windows strips it)
    and not be a reserved Windows device name such as ``CON`` or ``nul.txt``.
    """
    if not _SESSION_ID_RE.match(value):
        raise ValueError(
            f"invalid session id {value!r}: use 1-128 characters from A-Z a-z 0-9 . _ - "
            "starting with a letter or digit"
        )
    if value.endswith("."):
        raise ValueError(f"invalid session id {value!r}: it must not end with '.'")
    if value.split(".", 1)[0].upper() in _WINDOWS_RESERVED:
        raise ValueError(f"invalid session id {value!r}: it is a reserved name on Windows")
    return value


SessionId = Annotated[str, AfterValidator(validate_session_id)]


class EventKind(StrEnum):
    """What an event records."""

    SESSION_START = "session_start"
    TOOL_CALL = "tool_call"
    SESSION_END = "session_end"


class CallStatus(StrEnum):
    """Outcome of a tool call (or of the whole session, on ``session_end``)."""

    OK = "ok"
    ERROR = "error"


class _Record(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=False)


class ErrorInfo(_Record):
    """An exception raised by a tool: fully qualified type name and message."""

    type: str = Field(min_length=1, description="Qualified name, e.g. 'builtins.KeyError'.")
    message: str

    @classmethod
    def from_exception(cls, exc: BaseException) -> Self:
        """Describe *exc* as ``module.QualName`` plus ``str(exc)``.

        Lone surrogates (from undecodable file names, for instance) cannot be written as
        UTF-8, so they are stored as ``\\udcff``-style escapes.
        """
        exc_type = type(exc)
        try:
            text = str(exc)
        except Exception as failure:  # a broken __str__ must not remove the call from the log
            text = f"<str() of the exception raised {type(failure).__name__}>"
        message = text.encode("utf-8", "backslashreplace").decode("utf-8")
        return cls(type=f"{exc_type.__module__}.{exc_type.__qualname__}", message=message)


class SessionMetadata(_Record):
    """Facts about a recording session, stored in the ``session_start`` event's metadata."""

    session_id: SessionId
    agentreplay_version: str = __version__
    python_version: str = Field(default_factory=_platform.python_version)
    platform: str = Field(default_factory=lambda: sys.platform)
    labels: dict[str, JsonValue] = Field(default_factory=dict)

    def to_metadata(self) -> dict[str, JsonValue]:
        """Form stored under ``Event.metadata["session"]``."""
        return {"session": self.model_dump(mode="json")}


def _new_event_id() -> str:
    return uuid.uuid4().hex


class Event(_Record):
    """One record in a session log.

    Invariants enforced on construction:

    * ``tool_call`` events have ``tool``, ``operation``, ``status`` and ``duration_ns``;
      ``status == "error"`` requires ``error`` and a null ``output``; ``status == "ok"``
      forbids ``error``.
    * ``session_start`` / ``session_end`` events have no tool, operation, input, output,
      error or duration; ``session_start`` also has no status.
    * ``started_at`` is timezone-aware and normalised to UTC.
    * ``input``, ``output`` and ``metadata`` serialise to canonical JSON (no NaN, ...).
    """

    schema_version: str = SCHEMA_VERSION
    session_id: SessionId
    event_id: str = Field(default_factory=_new_event_id, pattern=_EVENT_ID_RE.pattern)
    sequence: int = Field(ge=0)
    kind: EventKind
    tool: str | None = Field(default=None, min_length=1)
    operation: str | None = Field(default=None, min_length=1)
    input: JsonValue = None
    output: JsonValue = None
    error: ErrorInfo | None = None
    status: CallStatus | None = None
    started_at: dt.datetime = Field(default_factory=utc_now)
    duration_ns: int | None = Field(default=None, ge=0)
    metadata: dict[str, JsonValue] = Field(default_factory=dict)
    prev_hash: str | None = Field(default=None, pattern=_HASH_RE.pattern)
    hash: str | None = Field(default=None, pattern=_HASH_RE.pattern)

    @field_validator("schema_version")
    @classmethod
    def _known_schema(cls, value: str) -> str:
        check_schema_version(value)
        return value

    @field_validator("started_at")
    @classmethod
    def _utc(cls, value: dt.datetime) -> dt.datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("started_at must be timezone-aware (UTC); got a naive datetime")
        try:
            return value.astimezone(dt.UTC)
        except OverflowError as exc:
            raise ValueError(f"started_at is out of range in UTC: {value.isoformat()}") from exc

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        if (self.prev_hash is None) != (self.hash is None):
            raise ValueError("prev_hash and hash must be both set or both null")
        if self.kind is EventKind.TOOL_CALL:
            missing = [
                name
                for name in ("tool", "operation", "status", "duration_ns")
                if getattr(self, name) is None
            ]
            if missing:
                raise ValueError(f"tool_call event requires {', '.join(missing)}")
            if self.status is CallStatus.ERROR:
                if self.error is None:
                    raise ValueError("tool_call with status 'error' requires 'error'")
                if self.output is not None:
                    raise ValueError("tool_call with status 'error' must have a null output")
            elif self.error is not None:
                raise ValueError("tool_call with status 'ok' must not carry 'error'")
        else:
            present = [
                name
                for name in ("tool", "operation", "input", "output", "error", "duration_ns")
                if getattr(self, name) is not None
            ]
            if self.kind is EventKind.SESSION_START and self.status is not None:
                present.append("status")
            if present:
                raise ValueError(f"{self.kind} event must not have {', '.join(present)}")
        for name in ("input", "output", "metadata"):
            try:
                canonical_json(getattr(self, name))
            except CanonicalizationError as exc:
                raise ValueError(f"{name}: {exc}") from exc
        return self

    # ------------------------------------------------------------------ helpers

    def identity(self) -> str:
        """Call identity hash ``(tool, operation, sha256(canonical input))``."""
        if self.kind is not EventKind.TOOL_CALL or self.tool is None or self.operation is None:
            raise EventValidationError(f"only tool_call events have an identity, not {self.kind}")
        return identity_hash(self.tool, self.operation, self.input)

    @property
    def is_chained(self) -> bool:
        """True when the event carries ``prev_hash`` and ``hash``."""
        return self.hash is not None

    def compute_hash(self) -> str:
        """Hash of this event's content and ``prev_hash`` (the ``hash`` field excluded)."""
        return event_hash(self.to_dict())

    def chained(self, prev_hash: str) -> Self:
        """Return a copy linked after an event whose hash is *prev_hash*."""
        if not _HASH_RE.match(prev_hash):
            raise EventValidationError(f"prev_hash must be 64 lower-case hex digits: {prev_hash!r}")
        linked = self.model_copy(update={"prev_hash": prev_hash, "hash": None})
        return linked.model_copy(update={"hash": linked.compute_hash()})

    def to_dict(self) -> dict[str, JsonValue]:
        """JSON-model dict of every field (nulls included, so the line shape is fixed)."""
        return self.model_dump(mode="json")

    def to_json(self) -> str:
        """The stored line for this event (no trailing newline)."""
        return _stored_json(self.to_dict())

    @classmethod
    def from_dict(cls, data: object) -> Self:
        """Validate a decoded JSON object as an event.

        Raises:
            SchemaVersionError: missing or unsupported ``schema_version``.
            EventValidationError: any other structural problem.
        """
        if not isinstance(data, dict):
            raise EventValidationError(f"an event must be a JSON object, got {type(data).__name__}")
        if "schema_version" not in data:
            raise SchemaVersionError(
                "event has no schema_version; it was not written by "
                "AgentReplay or the line is damaged"
            )
        check_schema_version(data["schema_version"])
        try:
            return cls.model_validate(data)
        except ValidationError as exc:
            raise EventValidationError(f"invalid event: {_summarise(exc)}") from exc

    @classmethod
    def from_json(cls, text: str | bytes) -> Self:
        """Parse one JSON line. Rejects NaN/Infinity literals and duplicate keys."""
        return cls.from_dict(strict_json_loads(text))


def strict_json_loads(text: str | bytes) -> Any:
    """Parse JSON, rejecting NaN/Infinity literals, overflowing numbers and duplicate keys.

    Raises:
        EventValidationError: the text is not strict JSON.
    """
    try:
        return json.loads(
            text,
            object_pairs_hook=_reject_duplicate_keys,
            parse_constant=_reject_constant,
            parse_float=_parse_finite_float,
        )
    except (ValueError, UnicodeDecodeError, RecursionError) as exc:
        raise EventValidationError(f"event is not valid JSON: {exc}") from exc


def _stored_json(record: Mapping[str, JsonValue]) -> str:
    """Canonical JSON, except that the output keeps its key order, as replay returns it."""
    parts = (
        f"{canonical_json(key)}:{canonical_json(record[key], sort_keys=key != 'output')}"
        for key in sorted(record)
    )
    return "{" + ",".join(parts) + "}"


def event_hash(record: Mapping[str, JsonValue]) -> str:
    """Chain hash of a JSON-model event record: SHA-256 of its stored line minus ``hash``.

    Works on a raw decoded line as well as on :meth:`Event.to_dict`, so a reader can check
    the chain independently of model validation.
    """
    body: dict[str, JsonValue] = {key: value for key, value in record.items() if key != "hash"}
    return sha256_hex(_stored_json(body).encode("utf-8"))


def check_schema_version(value: object) -> None:
    """Raise :class:`SchemaVersionError` unless *value* is a schema version this reader reads."""
    supported = f"this AgentReplay ({__version__}) reads schema {SCHEMA_VERSION}"
    if not isinstance(value, str) or not (match := _SCHEMA_RE.match(value)):
        raise SchemaVersionError(f"malformed schema_version {value!r}; {supported}")
    major, minor = int(match.group(1)), int(match.group(2))
    if major != SCHEMA_MAJOR:
        raise SchemaVersionError(
            f"unsupported schema major version {major} (event says {value!r}); {supported}. "
            "Use an AgentReplay release that supports this major version."
        )
    if minor > SCHEMA_MINOR:
        raise SchemaVersionError(
            f"schema version {value!r} is newer than this reader; {supported}. "
            "Upgrade AgentReplay to read this session."
        )


def _summarise(exc: ValidationError) -> str:
    parts = []
    for err in exc.errors(include_url=False):
        loc = ".".join(str(p) for p in err["loc"]) or "<event>"
        parts.append(f"{loc}: {err['msg']}")
    return "; ".join(parts)


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise ValueError(f"duplicate key {key!r}")
        out[key] = value
    return out


def _reject_constant(name: str) -> float:
    raise ValueError(f"{name} is not allowed in AgentReplay JSON")


def _parse_finite_float(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise ValueError(f"number {text} overflows to {value}")
    return value
