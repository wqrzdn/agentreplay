"""Exception hierarchy.

Every exception AgentReplay raises on purpose derives from :class:`AgentReplayError`, so
callers can catch one type. Messages say what happened and what the user can do about it.
"""

from __future__ import annotations

__all__ = [
    "AgentReplayError",
    "CanonicalizationError",
    "ConfigError",
    "EventValidationError",
    "IntegrityError",
    "RecorderError",
    "RedactionError",
    "ReplayError",
    "ReplayMismatchError",
    "ReplayedToolError",
    "SchemaVersionError",
    "SessionExistsError",
    "SessionLockedError",
    "SessionNotFoundError",
    "StoreError",
    "TranscriptError",
]


class AgentReplayError(Exception):
    """Base class for every error raised deliberately by AgentReplay."""


class CanonicalizationError(AgentReplayError, ValueError):
    """A value cannot be represented as canonical JSON.

    Raised by :func:`agentreplay.canonical.canonical_json` for data outside the JSON data
    model (for example NaN, a non-string key or an unencodable string) and by
    :func:`agentreplay.canonical.encode` for self-referencing structures.
    """


class SchemaVersionError(AgentReplayError):
    """An event was written with a schema version this reader does not understand."""


class EventValidationError(AgentReplayError, ValueError):
    """An event record is structurally invalid (missing field, wrong type, bad combination)."""


class StoreError(AgentReplayError):
    """A session log cannot be written or read (I/O failure, misuse of a writer)."""


class SessionExistsError(StoreError):
    """A writer was asked to create a session whose log already holds data."""


class SessionLockedError(StoreError):
    """Another writer currently holds the session's lock file."""


class SessionNotFoundError(StoreError):
    """No event log exists for the requested session."""


class IntegrityError(StoreError):
    """A committed line of a session log is corrupt, out of order or breaks the hash chain.

    Attributes:
        path: the log file.
        line_number: 1-based line number of the offending line.
        reason: what is wrong with it.
    """

    def __init__(self, path: str, line_number: int, reason: str) -> None:
        self.path = path
        self.line_number = line_number
        self.reason = reason
        super().__init__(
            f"{path}, line {line_number}: {reason}. The session log has been modified or "
            "damaged after it was written; do not trust replays of it."
        )


class RedactionError(AgentReplayError):
    """A redaction policy is invalid or one of its rules failed.

    Redaction fails closed: when a rule cannot be applied, nothing is written.
    """


class ConfigError(AgentReplayError):
    """AGENTREPLAY_* environment configuration is invalid or incomplete."""


class RecorderError(AgentReplayError):
    """The recorder was used incorrectly (not started, already closed, unsupported tool)."""


class ReplayError(AgentReplayError):
    """Replay was used incorrectly or cannot start (for example an unreadable session)."""


class ReplayMismatchError(ReplayError):
    """A live call does not match what the recording says should happen.

    Attributes:
        kind: ``"unknown_call"``, ``"extra_call"``, ``"order_divergence"``,
            ``"unconsumed_calls"``, ``"ambiguous_input"`` or ``"unreplayable_call"``.
        expected: description of the recorded call that was expected (or ``None``).
        actual: description of the live call that arrived (or ``None``).
    """

    def __init__(self, kind: str, message: str, *, expected: str | None, actual: str | None):
        self.kind = kind
        self.expected = expected
        self.actual = actual
        super().__init__(message)


class ReplayedToolError(AgentReplayError):
    """Stands in for a recorded tool exception whose original type could not be rebuilt.

    Attributes:
        original_type: qualified name of the exception type that was recorded.
        original_message: the recorded ``str(exc)``.
    """

    def __init__(self, original_type: str, original_message: str) -> None:
        self.original_type = original_type
        self.original_message = original_message
        super().__init__(f"{original_type}: {original_message}")


class TranscriptError(AgentReplayError):
    """A transcript file is not in the documented import format."""
