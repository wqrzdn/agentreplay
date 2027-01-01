"""Replay engine: serve recorded tool results instead of calling the real tools.

``Replayer`` mirrors the ``Recorder`` API (``tool`` decorator, ``wrap``). A wrapped function
is *never* invoked: it is only inspected for its signature so the live arguments map to the
same parameter names the recorder used. The live input is then redacted with the replayer's
policy and hashed, giving the call identity ``(tool, operation, sha256(canonical input))``
(see ``RedactionPolicy.identity``). A live call is only ever answered by a recorded call
with the same identity: ``read_file("auth.py")`` can never satisfy ``read_file("config.py")``.
Input that cannot be told apart by identity (see ``canonical.is_ambiguous``) is refused.

Matching is by identity plus occurrence: the n-th live call with an identity gets the n-th
recorded call with that identity.

* ``strict=True`` (default, *ordered*): live calls must arrive in the recorded order.
  Anything else raises ``ReplayMismatchError`` showing expected vs actual:
  ``unknown_call`` (no recorded call has this identity), ``extra_call`` (the identity was
  recorded but every occurrence is used up, or nothing is left to replay) and
  ``order_divergence`` (the identity is still pending but a different call was due next).
  Leaving recorded calls unused when the ``with`` block exits normally raises
  ``unconsumed_calls``.
* ``strict=False`` (*unordered*): order divergence is tolerated, so independent calls may
  be made in any order (for example from threads); each is still served by identity and
  occurrence. Unknown and extra calls still raise: there is no recorded answer to give.
  Unused recorded calls are reported by ``finish()`` but do not raise.

A recorded result is the form that reached disk (after redaction), passed through
:func:`~agentreplay.canonical.decode`: bytes, tuples, sets, datetimes and the other reversible
tags come back as those types, class instances stay tagged dicts. Recorded exceptions are
re-raised as the original type only if its module is *already imported* (a log must never make
us import arbitrary modules) and ``type(message)`` constructs; otherwise as
``ReplayedToolError``.
"""

from __future__ import annotations

import dataclasses
import functools
import logging
import os
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from types import TracebackType
from typing import Any, Self, TypeVar, cast

from pydantic import JsonValue

from agentreplay.canonical import canonical_json, decode, identity_hash, is_ambiguous
from agentreplay.errors import ReplayedToolError, ReplayError, ReplayMismatchError
from agentreplay.models import CallStatus, Event, EventKind
from agentreplay.recorder import bind_arguments, check_wrappable, is_async_callable
from agentreplay.redact import RedactionPolicy
from agentreplay.store import read_session, session_dir

__all__ = ["ReplayReport", "Replayer", "UnconsumedCall"]

F = TypeVar("F", bound=Callable[..., Any])

_SUMMARY_LIMIT = 120


_log = logging.getLogger(__name__)


@dataclasses.dataclass(frozen=True, slots=True)
class UnconsumedCall:
    """A recorded call no live call asked for."""

    sequence: int
    tool: str
    operation: str
    summary: str


@dataclasses.dataclass(frozen=True, slots=True)
class ReplayReport:
    """Outcome of a replay: how many recorded calls were served and which were left."""

    session_id: str
    recorded_calls: int
    consumed: int
    unconsumed: tuple[UnconsumedCall, ...]
    session_complete: bool
    mismatched: bool = False  # a request was refused, even if the agent caught the error

    @property
    def ok(self) -> bool:
        """True when every recorded call was replayed and no request was refused."""
        return not self.unconsumed and not self.mismatched


def _summary(tool: str, operation: str, input_value: JsonValue) -> str:
    try:
        text = canonical_json(input_value)
    except Exception:
        text = repr(input_value)
    if len(text) > _SUMMARY_LIMIT:
        text = text[: _SUMMARY_LIMIT - 3] + "..."
    return f"{tool}.{operation}({text})"


def _rebuild_exception(type_name: str, message: str) -> BaseException:
    module_name, _, qualname = type_name.rpartition(".")
    obj: object = sys.modules.get(module_name)
    if obj is not None:
        for part in qualname.split("."):
            obj = getattr(obj, part, None)
    if isinstance(obj, type) and issubclass(obj, Exception):
        try:
            return obj(message)
        except Exception:
            pass
    return ReplayedToolError(type_name, message)


class Replayer:
    """Replay one recorded session. Use as a context manager."""

    def __init__(
        self,
        session: str,
        *,
        directory: str | os.PathLike[str] = ".agentreplay",
        policy: RedactionPolicy | None = None,
        strict: bool = True,
    ) -> None:
        self.session_id = session
        self.directory = Path(directory)
        self.policy = policy if policy is not None else RedactionPolicy()
        self.strict = strict
        log = read_session(session_dir(self.directory, session))
        self._events: list[Event] = [e for e in log.events if e.kind is EventKind.TOOL_CALL]
        self._identities = [e.identity() for e in self._events]
        self._complete = (
            log.incomplete_tail is None
            and bool(log.events)
            and log.events[-1].kind is EventKind.SESSION_END
        )
        self._used = [False] * len(self._events)
        self._lock = threading.Lock()
        self._state = "new"  # new -> open -> closed
        self._mismatch: ReplayMismatchError | None = None

    @property
    def session_complete(self) -> bool:
        """False if the recording has no ``session_end`` or ends in an incomplete line."""
        return self._complete

    # ------------------------------------------------------------------ lifecycle

    def start(self) -> Self:
        """Begin replaying. Called by ``with``."""
        if self._state != "new":
            raise ReplayError(f"replayer for session {self.session_id!r} was already started")
        self._state = "open"
        return self

    def report(self) -> ReplayReport:
        """Snapshot of progress; does not close the replayer or raise."""
        with self._lock:
            left = tuple(
                UnconsumedCall(
                    e.sequence,
                    e.tool or "",
                    e.operation or "",
                    _summary(e.tool or "", e.operation or "", e.input),
                )
                for i, e in enumerate(self._events)
                if not self._used[i]
            )
            return ReplayReport(
                session_id=self.session_id,
                recorded_calls=len(self._events),
                consumed=sum(self._used),
                unconsumed=left,
                session_complete=self._complete,
                mismatched=self._mismatch is not None,
            )

    def finish(self, *, raise_on_unconsumed: bool = False) -> ReplayReport:
        """Close the replayer and report unconsumed recorded calls. Idempotent."""
        self._state = "closed"
        report = self.report()
        if raise_on_unconsumed and report.unconsumed:
            first = report.unconsumed[0]
            raise ReplayMismatchError(
                "unconsumed_calls",
                f"replay of session {self.session_id!r} ended with "
                f"{len(report.unconsumed)} recorded call(s) never requested; first: "
                f"seq {first.sequence} {first.summary}. The agent made fewer calls than the "
                "recording; re-record, or use strict=False if this is expected.",
                expected=first.summary,
                actual=None,
            )
        return report

    def __enter__(self) -> Self:
        return self.start()

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        if exc_type is None and self._mismatch is not None:
            # The agent caught it. Raising here would break callers that expect and handle a
            # mismatch inside the block, so say it out loud and mark the report instead.
            _log.warning(
                "replay of session %r was not faithful: %s", self.session_id, self._mismatch
            )
        self.finish(raise_on_unconsumed=self.strict and exc_type is None)

    # ------------------------------------------------------------------ wrapping

    def tool(self, tool: str, *, operation: str | None = None) -> Callable[[F], F]:
        """Decorator with the same signature as ``Recorder.tool``."""

        def decorate(fn: F) -> F:
            return self.wrap(fn, tool=tool, operation=operation)

        return decorate

    def wrap(self, fn: F, *, tool: str, operation: str | None = None) -> F:
        """Return a stand-in for *fn* that answers from the recording; *fn* never runs."""
        check_wrappable(fn)
        op = operation or getattr(fn, "__name__", None) or type(fn).__name__
        if not tool or not op:
            raise ReplayError("tool and operation names must be non-empty")

        if is_async_callable(fn):

            @functools.wraps(fn)
            async def replayed_async(*args: Any, **kwargs: Any) -> Any:
                return self._serve(fn, tool, op, args, kwargs)

            return cast("F", replayed_async)

        @functools.wraps(fn)
        def replayed(*args: Any, **kwargs: Any) -> Any:
            return self._serve(fn, tool, op, args, kwargs)

        return cast("F", replayed)

    # ------------------------------------------------------------------ matching

    def _serve(
        self,
        fn: Callable[..., Any],
        tool: str,
        operation: str,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> Any:
        if self._state != "open":
            raise ReplayError(
                f"cannot replay {tool}.{operation}: replayer for session "
                f"{self.session_id!r} is {'not started' if self._state == 'new' else 'closed'}. "
                "Call it inside 'with Replayer(...)'."
            )
        input_value = bind_arguments(fn, args, kwargs)
        prepared = self.policy.prepare(input_value)
        identity = identity_hash(tool, operation, prepared.value)
        actual = _summary(tool, operation, prepared.value)
        if is_ambiguous(prepared.value):
            ambiguous = ReplayMismatchError(
                "ambiguous_input",
                f"cannot replay {actual}: the input holds an object that cannot be told "
                "apart from another one (its repr is only a memory address, or it is a "
                "model or dataclass with values that are not stored, such as excluded or "
                "private ones), so nothing was substituted. Pass plain data, "
                "or give the class a __repr__ that shows what identifies it.",
                expected=None,
                actual=actual,
            )
            self._mismatch = self._mismatch or ambiguous
            raise ambiguous
        with self._lock:
            try:
                index = self._match(identity, actual)
            except ReplayMismatchError as exc:
                self._mismatch = self._mismatch or exc
                raise
            self._used[index] = True
            event = self._events[index]
        unreplayable = None
        if "interrupted" in event.metadata:
            unreplayable = (
                "the recorded call was cancelled or interrupted, so it has no result to substitute."
            )
        elif "unrecorded_output" in event.metadata:
            unreplayable = (
                "its output could not be stored while recording "
                f"({event.metadata['unrecorded_output']}), so there is nothing to substitute."
            )
        if unreplayable is not None:
            refusal = ReplayMismatchError(
                "unreplayable_call",
                f"cannot replay {actual}: {unreplayable}",
                expected=None,
                actual=actual,
            )
            self._mismatch = self._mismatch or refusal
            raise refusal
        if event.status is CallStatus.ERROR and event.error is not None:
            raise _rebuild_exception(event.error.type, event.error.message)
        return decode(event.output)

    def _describe(self, index: int) -> str:
        e = self._events[index]
        return f"seq {e.sequence} " + _summary(e.tool or "", e.operation or "", e.input)

    def _match(self, identity: str, actual: str) -> int:
        pending = [i for i, used in enumerate(self._used) if not used]
        same = [i for i in pending if self._identities[i] == identity]
        next_due = pending[0] if pending else None
        if same and (next_due == same[0] or not self.strict):
            return same[0]
        sid = self.session_id
        expected = self._describe(next_due) if next_due is not None else None
        exp_line = f"expected {expected}" if expected else "expected no further calls"
        if same:
            raise ReplayMismatchError(
                "order_divergence",
                f"replay of session {sid!r} diverged from the recorded order: {exp_line}; "
                f"got {actual}, which was recorded later (seq {self._events[same[0]].sequence}). "
                "The agent calls tools in a different order than the recording; re-record, or "
                "use strict=False to allow reordering.",
                expected=expected,
                actual=actual,
            )
        if identity in self._identities or next_due is None:
            raise ReplayMismatchError(
                "extra_call",
                f"replay of session {sid!r} has no recorded call left for this request: "
                f"{exp_line}; got {actual}. The agent made more calls than the recording "
                "(every recorded occurrence of this call is already used).",
                expected=expected,
                actual=actual,
            )
        raise ReplayMismatchError(
            "unknown_call",
            f"replay of session {sid!r} has no recorded call matching this request: "
            f"{exp_line}; got {actual}. No recorded call has this tool, operation and input, "
            "so nothing was substituted. Re-record the session with the changed agent.",
            expected=expected,
            actual=actual,
        )
