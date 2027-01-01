"""Append-only, hash-chained JSONL session store.

Layout: one directory per session, ``<root>/<session_id>/``, holding

* ``events.jsonl`` - one canonical JSON event per line, each terminated by ``\\n``;
* ``writer.lock`` - the single-writer lock (see :class:`SessionWriter`).

Durability rule: a line is *committed* once its terminating newline is on disk. The writer
emits each event as a complete line, flushes and ``os.fsync``\\ s before returning, so a
crash can only ever leave a final line without its newline. The reader reports such a line
as an :class:`IncompleteTail` and does not yield it. Any problem in a committed line - bad
JSON, a broken hash chain, a sequence gap, a foreign session id - is an
:class:`~agentreplay.errors.IntegrityError` naming the 1-based line number.

What the chain does and does not detect is recorded in ``docs/DESIGN_DECISIONS.md`` (D7):
edits, insertions, deletions and reordering of committed lines are detected; removing
whole lines from the *end* of the log is not (that is what the ``session_end`` event is
for, checked by ``verify``).
"""

from __future__ import annotations

import dataclasses
import os
import socket
import sys
import threading
from collections.abc import Iterator
from pathlib import Path
from types import TracebackType
from typing import IO, Any, Final, Self

from agentreplay.errors import (
    EventValidationError,
    IntegrityError,
    SchemaVersionError,
    SessionExistsError,
    SessionLockedError,
    SessionNotFoundError,
    StoreError,
)
from agentreplay.models import (
    GENESIS_HASH,
    Event,
    check_schema_version,
    event_hash,
    strict_json_loads,
    validate_session_id,
)

__all__ = [
    "EVENTS_FILE",
    "LOCK_FILE",
    "IncompleteTail",
    "SessionLog",
    "SessionReader",
    "SessionWriter",
    "events_path",
    "read_session",
    "session_dir",
]

EVENTS_FILE: Final = "events.jsonl"
LOCK_FILE: Final = "writer.lock"


def session_dir(root: str | os.PathLike[str], session_id: str) -> Path:
    """Directory of *session_id* under *root* (the id is validated first)."""
    try:
        validate_session_id(session_id)
    except ValueError as exc:
        raise StoreError(str(exc)) from exc
    return Path(root) / session_id


def events_path(root: str | os.PathLike[str], session_id: str) -> Path:
    """Path of the event log of *session_id* under *root*."""
    return session_dir(root, session_id) / EVENTS_FILE


# --------------------------------------------------------------------------- locking


class _WriterLock:
    """Exclusive, non-blocking OS lock on ``writer.lock``.

    Uses ``fcntl.flock`` on POSIX and ``msvcrt.locking`` on Windows. Both are released by
    the operating system when the holding process exits, so a crashed recorder never leaves
    a stale lock behind. Both also conflict between two handles in the same process, so a
    second writer in the same program is rejected too. The file itself is left in place
    (deleting a lock file while another process may be opening it is racy).
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self._handle: IO[bytes] | None = None

    def acquire(self) -> None:
        handle = self.path.open("a+b")
        try:
            _lock_handle(handle)
        except OSError as exc:
            handle.close()
            holder = self._describe_holder()
            raise SessionLockedError(
                f"session log {self.path.parent} is already being written by another writer"
                f"{holder}. Only one recorder may write a session at a time; wait for it to "
                "finish or record under a different session id."
            ) from exc
        self._handle = handle
        try:
            handle.seek(0)
            handle.truncate()
            handle.write(f"pid={os.getpid()} host={socket.gethostname()}\n".encode())
            handle.flush()
        except OSError:  # informational only; the lock itself is held
            pass

    def release(self) -> None:
        handle, self._handle = self._handle, None
        if handle is None:
            return
        try:
            _unlock_handle(handle)
        finally:
            handle.close()

    def _describe_holder(self) -> str:
        try:
            info = self.path.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:  # Windows: the locked byte cannot be read by others
            return ""
        return f" ({info})" if info else ""


if sys.platform == "win32":
    import msvcrt

    def _lock_handle(handle: IO[bytes]) -> None:
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)

    def _unlock_handle(handle: IO[bytes]) -> None:
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)

    def _fsync_directory(path: Path) -> None:
        """Windows cannot open directories for fsync; NTFS journals the metadata."""

else:
    import fcntl

    def _lock_handle(handle: IO[bytes]) -> None:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

    def _unlock_handle(handle: IO[bytes]) -> None:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    def _fsync_directory(path: Path) -> None:
        """Make a newly created directory entry durable."""
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


# --------------------------------------------------------------------------- writer


class SessionWriter:
    """The only way events get into a session log.

    ``with SessionWriter(root, session_id) as writer: writer.append(event)``.

    * Opening takes the session's writer lock (:class:`SessionLockedError` if held) and
      refuses a log that already contains data (:class:`SessionExistsError`): sessions are
      written once, start to finish.
    * :meth:`append` requires events of this session with consecutive sequence numbers
      starting at 0, links each to the previous one (``prev_hash``/``hash``), writes it as
      one canonical line, flushes and fsyncs, and returns the chained event.
    * It is safe to call :meth:`append` from several threads; the caller is responsible for
      handing out sequence numbers in the order it appends them.
    * If a write fails the writer is marked broken and refuses further appends, because the
      file may now end in a partial line.
    """

    def __init__(self, root: str | os.PathLike[str], session_id: str) -> None:
        self.session_id = session_id
        self.directory = session_dir(root, session_id)
        self.path = self.directory / EVENTS_FILE
        self._lock = _WriterLock(self.directory / LOCK_FILE)
        self._mutex = threading.Lock()
        self._file: IO[bytes] | None = None
        self._broken: str | None = None
        self._pid = os.getpid()
        self._next_sequence = 0
        self._last_hash = GENESIS_HASH

    # ------------------------------------------------------------------ state

    @property
    def next_sequence(self) -> int:
        """Sequence number the next appended event must carry."""
        return self._next_sequence

    @property
    def last_hash(self) -> str:
        """Hash of the last committed event (:data:`GENESIS_HASH` before the first)."""
        return self._last_hash

    @property
    def is_open(self) -> bool:
        return self._file is not None

    @property
    def is_broken(self) -> bool:
        """True once a write was interrupted or failed."""
        return self._broken is not None

    # ------------------------------------------------------------------ lifecycle

    def open(self) -> Self:
        """Create the session directory, take the lock and open the log for appending."""
        if self._file is not None:
            raise StoreError(f"writer for session {self.session_id!r} is already open")
        try:
            created = not self.directory.exists()
            self.directory.mkdir(parents=True, exist_ok=True)
            if created:
                _fsync_directory(self.directory.parent)
            self._lock.acquire()
        except OSError as exc:
            raise StoreError(f"cannot create session directory {self.directory}: {exc}") from exc
        try:
            handle = self.path.open("ab")
            if handle.tell() > 0:
                handle.close()
                raise SessionExistsError(
                    f"session {self.session_id!r} already has a log at {self.path}. Session "
                    "logs are append-once; choose a new session id or remove the old session."
                )
            self._file = handle
            self._pid = os.getpid()
            _fsync_directory(self.directory)
        except OSError as exc:
            self._lock.release()
            raise StoreError(f"cannot open session log {self.path}: {exc}") from exc
        except BaseException:
            self._lock.release()
            raise
        return self

    def close(self) -> None:
        """Close the log and release the lock. Idempotent."""
        with self._mutex:
            handle, self._file = self._file, None
            try:
                if handle is not None:
                    handle.close()
            finally:
                # A forked child shares the parent's lock: unlocking here would free it.
                if os.getpid() == self._pid:
                    self._lock.release()

    def __enter__(self) -> Self:
        return self.open()

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    # ------------------------------------------------------------------ append

    def append(self, event: Event) -> Event:
        """Chain *event* onto the log, write it durably and return the chained event."""
        with self._mutex:
            handle = self._file
            if self._broken is not None:
                raise StoreError(
                    f"writer for {self.path} is unusable after an earlier write failure "
                    f"({self._broken}); the log may end in an incomplete line"
                )
            if handle is None:
                raise StoreError(f"writer for session {self.session_id!r} is not open")
            if os.getpid() != self._pid:
                raise StoreError(
                    f"session {self.session_id!r} was opened by another process. A forked child "
                    "cannot write to it; record the child in its own session."
                )
            if event.session_id != self.session_id:
                raise StoreError(
                    f"event belongs to session {event.session_id!r}, not {self.session_id!r}"
                )
            if event.sequence != self._next_sequence:
                raise StoreError(
                    f"expected event sequence {self._next_sequence}, got {event.sequence}; "
                    "events must be appended in sequence order without gaps"
                )
            if event.is_chained:
                raise StoreError("event already carries prev_hash/hash; append unchained events")
            chained = event.chained(self._last_hash)
            line = chained.to_json().encode("utf-8") + b"\n"
            try:
                handle.write(line)
                handle.flush()
                os.fsync(handle.fileno())
            except BaseException as exc:
                # Also Ctrl-C: the line may be on disk while the chain state is not advanced,
                # so another append would look like tampering.
                self._broken = repr(exc)
                if isinstance(exc, OSError):
                    raise StoreError(f"failed to write event to {self.path}: {exc}") from exc
                raise
            assert chained.hash is not None  # set by Event.chained
            self._last_hash = chained.hash
            self._next_sequence += 1
            return chained


# --------------------------------------------------------------------------- reader


@dataclasses.dataclass(frozen=True, slots=True)
class IncompleteTail:
    """A final line with no terminating newline: the trace of an interrupted write.

    Attributes:
        line_number: 1-based line number of the incomplete line.
        offset: byte offset at which it starts.
        length: number of bytes in it.
    """

    line_number: int
    offset: int
    length: int


@dataclasses.dataclass(frozen=True, slots=True)
class SessionLog:
    """Every committed event of a log, plus the incomplete tail if there was one."""

    path: Path
    events: tuple[Event, ...]
    incomplete_tail: IncompleteTail | None


class SessionReader:
    """Stream the committed events of an ``events.jsonl`` file, checking the chain.

    Iterating yields :class:`Event` objects one line at a time. After iteration has
    finished, :attr:`incomplete_tail` tells whether the file ended in an unterminated line.
    Problems in committed lines raise :class:`IntegrityError` (or
    :class:`SchemaVersionError` for an unsupported schema) at the line where they occur.
    """

    def __init__(self, path: str | os.PathLike[str]) -> None:
        self.path = Path(path)
        self.incomplete_tail: IncompleteTail | None = None
        self.complete = False

    def __iter__(self) -> Iterator[Event]:
        self.incomplete_tail = None
        self.complete = False
        try:
            handle = self.path.open("rb")
        except FileNotFoundError as exc:
            raise SessionNotFoundError(f"no session log at {self.path}") from exc
        except OSError as exc:
            raise StoreError(f"cannot read session log {self.path}: {exc}") from exc
        with handle:
            yield from self._scan(handle)
        self.complete = True

    def _scan(self, handle: IO[bytes]) -> Iterator[Event]:
        prev_hash = GENESIS_HASH
        session_id: str | None = None
        offset = 0
        for index, raw in enumerate(handle):
            line_number = index + 1
            if not raw.endswith(b"\n"):
                self.incomplete_tail = IncompleteTail(line_number, offset, len(raw))
                return
            offset += len(raw)
            event = self._parse_line(raw[:-1], line_number, index, prev_hash, session_id)
            assert event.hash is not None  # checked by _parse_line
            prev_hash = event.hash
            session_id = event.session_id
            yield event

    def _parse_line(
        self,
        body: bytes,
        line_number: int,
        expected_sequence: int,
        prev_hash: str,
        session_id: str | None,
    ) -> Event:
        def fail(reason: str) -> IntegrityError:
            return IntegrityError(str(self.path), line_number, reason)

        try:
            record: Any = strict_json_loads(body)
        except EventValidationError as exc:
            raise fail(str(exc)) from exc
        if not isinstance(record, dict):
            raise fail(f"line is a JSON {type(record).__name__}, not an event object")
        try:
            check_schema_version(record.get("schema_version"))
        except SchemaVersionError as exc:
            raise SchemaVersionError(f"{self.path}, line {line_number}: {exc}") from exc
        stored_hash = record.get("hash")
        if not isinstance(stored_hash, str):
            raise fail("event has no hash; it was not written by a SessionWriter")
        try:
            actual_hash = event_hash(record)
        except ValueError as exc:
            raise fail(f"event is not canonical JSON data: {exc}") from exc
        if actual_hash != stored_hash:
            raise fail(
                f"content does not match its hash (stored {stored_hash[:12]}..., "
                f"computed {actual_hash[:12]}...): the line was edited"
            )
        if record.get("prev_hash") != prev_hash:
            raise fail(
                f"prev_hash does not link to the previous line (expected {prev_hash[:12]}..., "
                f"found {str(record.get('prev_hash'))[:12]}...): a line was inserted, removed "
                "or moved"
            )
        try:
            event = Event.from_dict(record)
        except EventValidationError as exc:
            raise fail(str(exc)) from exc
        if session_id is not None and event.session_id != session_id:
            raise fail(f"event belongs to session {event.session_id!r}, not {session_id!r}")
        if event.sequence != expected_sequence:
            raise fail(f"expected sequence {expected_sequence}, found {event.sequence}")
        return event


def read_session(path: str | os.PathLike[str]) -> SessionLog:
    """Read a whole log. *path* may be an ``events.jsonl`` file or a session directory."""
    target = Path(path)
    if target.is_dir():
        target = target / EVENTS_FILE
    reader = SessionReader(target)
    events = tuple(reader)
    return SessionLog(path=target, events=events, incomplete_tail=reader.incomplete_tail)
