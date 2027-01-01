"""Recorder SDK: wrap tool callables so every call lands in a session log.

``with Recorder(session="s1", directory=root) as rec:`` writes a ``session_start`` event,
and on exit a ``session_end`` event. A process that dies in between leaves a log with no
``session_end``, which readers and ``verify`` report as incomplete.

Tool calls are written when they *finish*. Sequence numbers are assigned under the same
lock that appends the event, so ``sequence`` is the completion order and the hash chain is
never interleaved; ``started_at`` may therefore be out of order for overlapping calls on
several threads. Inputs are the call's arguments mapped to parameter names (defaults
applied, so ``f(1)`` and ``f(1, flag=False)`` share one identity). Inputs and outputs go
through the redaction policy before hashing or writing. The input is captured before the tool
runs, so a tool that changes its arguments is still recorded with what was passed in.

If a call cannot be recorded (for example a value containing a reference cycle) the
recording error is raised: a silent gap would make later replays wrong. For an input this
happens before the tool runs; for an output, instead of returning the result. Every
exception a tool raises is recorded; one that is not an ``Exception``, such as
``KeyboardInterrupt``, is marked ``interrupted`` and replay refuses that call.
"""

from __future__ import annotations

import contextlib
import dataclasses
import datetime as dt
import functools
import inspect
import os
import threading
import time
import types
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, Self, TypeVar, cast

from pydantic import JsonValue, TypeAdapter, ValidationError

from agentreplay.canonical import canonical_bytes, instance_attributes
from agentreplay.errors import (
    CanonicalizationError,
    EventValidationError,
    RecorderError,
    StoreError,
)
from agentreplay.models import (
    CallStatus,
    ErrorInfo,
    Event,
    EventKind,
    SessionMetadata,
    utc_now,
    validate_session_id,
)
from agentreplay.redact import Redacted, RedactionPolicy
from agentreplay.store import SessionWriter

__all__ = [
    "Recorder",
    "bind_arguments",
    "check_wrappable",
    "is_async_callable",
    "new_session_id",
]

F = TypeVar("F", bound=Callable[..., Any])

ARGS_KEY = "__args__"
KWARGS_KEY = "__kwargs__"
SELF_KEY = "__self__"

_JSON: TypeAdapter[JsonValue] = TypeAdapter(JsonValue)  # validates like a field of Event
_PLACEHOLDER: Any = getattr(functools, "Placeholder", object())  # Python 3.14

# Exact types, not inspect.isroutine: that accepts any object whose class defines __get__,
# which includes functools.partial from Python 3.14.
_BOUND_BUILTIN_TYPES = (types.BuiltinFunctionType, types.MethodWrapperType)
_FUNCTION_TYPES = (
    type,
    type(functools.lru_cache(len)),  # its own attributes are only bookkeeping
    types.FunctionType,
    types.WrapperDescriptorType,
    types.MethodDescriptorType,
    types.ClassMethodDescriptorType,
)
_WRAPPER_METADATA = frozenset(
    {*functools.WRAPPER_ASSIGNMENTS, "__annotations__", "__signature__", "__wrapped__"}
)


def new_session_id() -> str:
    """A fresh, filesystem-safe session id."""
    return f"session-{utc_now():%Y%m%dT%H%M%SZ}-{uuid.uuid4().hex[:8]}"


def bind_arguments(fn: Callable[..., Any], args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
    """Map a call's arguments to parameter names, with defaults applied.

    ``*args`` appear as a list under the parameter's name and ``**kwargs`` as a dict. If the
    arguments do not fit the signature (or it cannot be inspected) the raw
    ``{"__args__": [...], "__kwargs__": {...}}`` form is returned instead; the tool itself
    will normally raise ``TypeError`` for such a call, which is then recorded.
    Arguments fixed by ``functools.partial`` are bound like passed ones, and the object a
    method or callable instance belongs to appears as ``__self__``: both change what the tool
    returns, so both belong to the identity. State in closures or globals cannot be seen.
    Replay uses this same function, so both sides derive identical inputs.
    """
    while isinstance(fn, functools.partial):
        args, kwargs, fn = _fill(fn.args, args), {**fn.keywords, **kwargs}, fn.func
    try:
        bound = inspect.signature(fn).bind(*args, **kwargs)
    except (TypeError, ValueError):
        values: dict[str, Any] = {ARGS_KEY: list(args), KWARGS_KEY: dict(kwargs)}
    else:
        bound.apply_defaults()
        values = dict(bound.arguments)
    owners = [_describe_owner(owner) for owner in _owners(fn)]
    if owners:
        values[SELF_KEY] = owners[0] if len(owners) == 1 else owners
    return values


def _fill(fixed: tuple[Any, ...], args: tuple[Any, ...]) -> tuple[Any, ...]:
    """A partial's positional arguments with the call's own, as ``partial`` combines them."""
    rest = iter(args)
    return (*(next(rest, a) if a is _PLACEHOLDER else a for a in fixed), *rest)


def _owners(fn: object) -> list[object]:
    """Every object along the wrapper chain whose state a call to *fn* can read."""
    owners: list[object] = []
    while True:
        if inspect.ismethod(fn):
            owners.append(fn.__self__)
            fn = fn.__func__
            continue
        if isinstance(fn, functools.partial):
            if fn.args or fn.keywords:
                owners.append(_fixed_arguments(fn))
            fn = fn.func
            continue
        if isinstance(fn, _BOUND_BUILTIN_TYPES):
            if fn.__self__ is not None and not inspect.ismodule(fn.__self__):
                owners.append(fn.__self__)
        elif not isinstance(fn, _FUNCTION_TYPES) and _has_own_state(fn):
            owners.append(fn)
        if not hasattr(fn, "__wrapped__"):
            return owners
        fn = fn.__wrapped__


def _fixed_arguments(fn: functools.partial[Any]) -> dict[str, Any]:
    """The arguments a partial holds, by name where possible so that redaction sees the names."""
    try:
        return dict(inspect.signature(fn.func).bind_partial(*fn.args, **fn.keywords).arguments)
    except (TypeError, ValueError):
        return {ARGS_KEY: list(fn.args), KWARGS_KEY: dict(fn.keywords)}


def _has_own_state(fn: object) -> bool:
    """Whether a callable instance is more than a pass-through around another callable."""
    if not hasattr(fn, "__wrapped__"):
        return True
    wrapped = fn.__wrapped__
    # update_wrapper copies the wrapped callable's attributes onto the wrapper.
    copied = getattr(wrapped, "__dict__", {})
    missing = object()
    return any(
        name not in _WRAPPER_METADATA
        and value is not wrapped
        and copied.get(name, missing) is not value
        for name, value in instance_attributes(fn).items()
    )


def _check_storable(value: JsonValue) -> None:
    canonical_bytes(value)
    try:
        _JSON.validate_python(value)
    except ValidationError as exc:  # canonical JSON is valid here, except for its depth
        raise CanonicalizationError(f"value nests too deeply to record: {exc}") from exc


def _describe_owner(owner: object) -> object:
    """*owner*, or its class name when it is a plain object that holds no state at all.

    The default repr of such an object is only an address, which replay would refuse, yet
    two instances cannot behave differently. Anything that may hide state is left as it is.
    """
    cls = type(owner)
    stateless = (
        cls.__bases__ == (object,)
        and cls.__repr__ is object.__repr__
        and getattr(owner, "__dict__", None) == {}
        and not cls.__dict__.get("__slots__")
    )
    return f"{cls.__module__}.{cls.__qualname__}" if stateless else owner


def _code_of(fn: Callable[..., Any]) -> Callable[..., Any]:
    """What actually runs when *fn* is called: a callable object runs its ``__call__``."""
    while isinstance(fn, functools.partial) or inspect.ismethod(fn):
        fn = fn.func if isinstance(fn, functools.partial) else fn.__func__
    if isinstance(fn, _BOUND_BUILTIN_TYPES + _FUNCTION_TYPES):
        return fn
    return type(fn).__call__


def is_async_callable(fn: Callable[..., Any]) -> bool:
    """True if calling *fn* returns a coroutine that has to be awaited for the result."""
    # fn itself is checked too: inspect.markcoroutinefunction marks the object, not __call__
    return inspect.iscoroutinefunction(fn) or inspect.iscoroutinefunction(_code_of(fn))


def check_wrappable(fn: Callable[..., Any]) -> None:
    """Reject callables this release cannot record faithfully."""
    if not callable(fn):
        raise RecorderError(f"cannot wrap {fn!r}: it is not callable")
    code = _code_of(fn)
    if inspect.isasyncgenfunction(code) or inspect.isgeneratorfunction(code):
        raise RecorderError(
            f"cannot wrap generator function {getattr(fn, '__name__', fn)!r}: a generator's "
            "results arrive over time and cannot be recorded as one output. Wrap a function "
            "(or an 'async def' coroutine function) that returns the finished result instead."
        )


@dataclasses.dataclass(frozen=True, slots=True)
class _Call:
    tool: str
    operation: str
    input: Redacted
    started_at: dt.datetime
    duration_ns: int


class Recorder:
    """Record wrapped tool calls into one session. Use as a context manager."""

    def __init__(
        self,
        session: str | None = None,
        *,
        directory: str | os.PathLike[str] = ".agentreplay",
        policy: RedactionPolicy | None = None,
        labels: dict[str, JsonValue] | None = None,
    ) -> None:
        try:
            self.session_id = (
                validate_session_id(session) if session is not None else new_session_id()
            )
        except ValueError as exc:
            raise EventValidationError(str(exc)) from exc
        self.directory = Path(directory)
        self.policy = policy if policy is not None else RedactionPolicy()
        self._labels = dict(labels or {})
        self._writer = SessionWriter(self.directory, self.session_id)
        self._lock = threading.Lock()
        self._state = "new"  # new -> open -> closed
        self._calls = 0
        self._errors = 0
        self._running = 0
        self._lost_call = False

    @property
    def path(self) -> Path:
        """The session's ``events.jsonl``."""
        return self._writer.path

    # ------------------------------------------------------------------ lifecycle

    def start(self) -> Self:
        """Open the log and write ``session_start``. Called by ``with``."""
        with self._lock:
            if self._state != "new":
                raise RecorderError(f"recorder for session {self.session_id!r} was already started")
            self._writer.open()
            try:
                try:
                    meta = SessionMetadata(session_id=self.session_id, labels=self._labels)
                    start = Event(
                        session_id=self.session_id,
                        sequence=0,
                        kind=EventKind.SESSION_START,
                        metadata=meta.to_metadata(),
                    )
                except ValueError as exc:
                    raise RecorderError(f"labels must be plain JSON data: {exc}") from exc
                self._append_locked(start)
            except BaseException:
                self._writer.close()
                self._state = "closed"
                raise
            self._state = "open"
        return self

    def finish(self, *, failed: bool = False) -> None:
        """Write ``session_end`` and release the log. Idempotent."""
        with self._lock:
            if self._state != "open":
                return
            self._state = "closed"
            if self._running or self._lost_call or (failed and self._writer.is_broken):
                # A call is missing from the log. Without session_end it reads as
                # incomplete, and a propagating exception is not replaced by a second one.
                self._writer.close()
                return
            try:
                self._append_locked(
                    Event(
                        session_id=self.session_id,
                        sequence=self._writer.next_sequence,
                        kind=EventKind.SESSION_END,
                        status=CallStatus.ERROR if failed else CallStatus.OK,
                        metadata={"tool_calls": self._calls, "tool_errors": self._errors},
                    )
                )
            finally:
                self._writer.close()

    def __enter__(self) -> Self:
        return self.start()

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: types.TracebackType | None,
    ) -> None:
        self.finish(failed=exc_type is not None)

    # ------------------------------------------------------------------ wrapping

    def tool(self, tool: str, *, operation: str | None = None) -> Callable[[F], F]:
        """Decorator: ``@rec.tool("fs", operation="read")``. Operation defaults to the name."""

        def decorate(fn: F) -> F:
            return self.wrap(fn, tool=tool, operation=operation)

        return decorate

    def wrap(self, fn: F, *, tool: str, operation: str | None = None) -> F:
        """Return *fn* wrapped so each call is recorded; behaviour is otherwise unchanged."""
        check_wrappable(fn)
        op = operation or getattr(fn, "__name__", None) or type(fn).__name__
        if not tool or not op:
            raise RecorderError("tool and operation names must be non-empty")

        if is_async_callable(fn):

            @functools.wraps(fn)
            async def recorded_async(*args: Any, **kwargs: Any) -> Any:
                return await self._call_async(fn, tool, op, args, kwargs)

            return cast("F", recorded_async)

        @functools.wraps(fn)
        def recorded(*args: Any, **kwargs: Any) -> Any:
            return self._call(fn, tool, op, args, kwargs)

        return cast("F", recorded)

    # ------------------------------------------------------------------ internals

    def _check_open(self, tool: str, operation: str) -> None:
        if self._state != "open":
            raise RecorderError(
                f"cannot record {tool}.{operation}: recorder for session {self.session_id!r} "
                f"is {'not started' if self._state == 'new' else 'closed'}. Call it inside "
                "'with Recorder(...)'."
            )

    def _prepare_input(
        self, fn: Callable[..., Any], args: tuple[Any, ...], kwargs: dict[str, Any]
    ) -> Redacted:
        prepared = self.policy.prepare(bind_arguments(fn, args, kwargs))
        _check_storable(prepared.value)  # before the tool runs
        return prepared

    @contextlib.contextmanager
    def _in_flight(self, tool: str, operation: str) -> Iterator[None]:
        # Checked and counted together: a call is either refused or known to finish().
        with self._lock:
            self._check_open(tool, operation)
            self._running += 1
        try:
            yield
        finally:
            with self._lock:
                self._running -= 1

    async def _call_async(
        self,
        fn: Callable[..., Any],
        tool: str,
        operation: str,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> Any:
        with self._in_flight(tool, operation):
            # prepared now, not after the call: the tool may change its arguments
            prepared_in = self._prepare_input(fn, args, kwargs)
            started_at = utc_now()
            begin = time.perf_counter_ns()
            try:
                result = await fn(*args, **kwargs)
            except BaseException as exc:
                duration = time.perf_counter_ns() - begin
                self._record(_Call(tool, operation, prepared_in, started_at, duration), error=exc)
                raise
            duration = time.perf_counter_ns() - begin
            self._record(_Call(tool, operation, prepared_in, started_at, duration), output=result)
        return result

    def _call(
        self,
        fn: Callable[..., Any],
        tool: str,
        operation: str,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> Any:
        with self._in_flight(tool, operation):
            # prepared now, not after the call: the tool may change its arguments
            prepared_in = self._prepare_input(fn, args, kwargs)
            started_at = utc_now()
            begin = time.perf_counter_ns()
            try:
                result = fn(*args, **kwargs)
            except BaseException as exc:
                duration = time.perf_counter_ns() - begin
                self._record(_Call(tool, operation, prepared_in, started_at, duration), error=exc)
                raise
            duration = time.perf_counter_ns() - begin
            self._record(_Call(tool, operation, prepared_in, started_at, duration), output=result)
        return result

    def _record(
        self,
        call: _Call,
        *,
        output: object = None,
        error: BaseException | None = None,
    ) -> None:
        tool, operation, prepared_in = call.tool, call.operation, call.input
        started_at, duration_ns = call.started_at, call.duration_ns
        fallbacks: dict[str, JsonValue] = {}
        rules = set(prepared_in.rule_ids)
        if prepared_in.fallbacks:
            fallbacks["input"] = [*sorted(prepared_in.fallbacks)]
        out_value: JsonValue = None
        unstorable: Exception | None = None
        metadata: dict[str, JsonValue] = {}
        if error is not None and not isinstance(error, Exception):
            # Cancelled or interrupted: what the caller saw cannot be reproduced.
            metadata["interrupted"] = True
        if error is None:
            try:
                prepared_out = self.policy.prepare(output)
                _check_storable(prepared_out.value)
            except Exception as exc:
                # The tool has run, so the call must stay in the log: a gap would make
                # replay hand a later result to this call.
                unstorable = exc
                metadata["unrecorded_output"] = type(exc).__name__
            else:
                out_value = prepared_out.value
                rules |= prepared_out.rule_ids
                if prepared_out.fallbacks:
                    fallbacks["output"] = [*sorted(prepared_out.fallbacks)]
        if fallbacks:
            metadata["encoding_fallbacks"] = fallbacks
        if rules:
            metadata["redacted_rules"] = [*sorted(rules)]
        with self._lock:
            if self._state != "open":
                raise RecorderError(
                    f"recorder for session {self.session_id!r} closed while "
                    f"{tool}.{operation} was running; its result was not recorded"
                )
            try:
                event = Event(
                    session_id=self.session_id,
                    sequence=self._writer.next_sequence,
                    kind=EventKind.TOOL_CALL,
                    tool=tool,
                    operation=operation,
                    input=prepared_in.value,
                    output=out_value,
                    error=ErrorInfo.from_exception(error) if error is not None else None,
                    status=CallStatus.ERROR if error is not None else CallStatus.OK,
                    started_at=started_at,
                    duration_ns=duration_ns,
                    metadata=metadata,
                )
                self._append_locked(event)
            except BaseException as exc:
                # After a StoreError the writer itself knows if the log can be completed.
                self._lost_call |= not isinstance(exc, StoreError)
                raise
            self._calls += 1
            if error is not None:
                self._errors += 1
        if unstorable is not None:
            raise unstorable

    def _append_locked(self, event: Event) -> None:
        self._writer.append(self.policy.redact_event(event))
