"""Hash chain and append-only JSONL store."""

from __future__ import annotations

import datetime as dt
import json
import os
import stat
import sys
from pathlib import Path
from typing import Any

import pytest

from agentreplay.canonical import canonical_bytes
from agentreplay.errors import (
    AgentReplayError,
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
    CallStatus,
    ErrorInfo,
    Event,
    EventKind,
    event_hash,
)
from agentreplay.store import (
    EVENTS_FILE,
    LOCK_FILE,
    IncompleteTail,
    SessionReader,
    SessionWriter,
    events_path,
    read_session,
    session_dir,
)

SID = "sess-1"
T0 = dt.datetime(2026, 11, 30, 12, 0, 0, tzinfo=dt.UTC)


def make_events(n_calls: int = 3, session_id: str = SID) -> list[Event]:
    events = [Event(session_id=session_id, sequence=0, kind=EventKind.SESSION_START, started_at=T0)]
    for i in range(1, n_calls + 1):
        failed = i % 3 == 0
        events.append(
            Event(
                session_id=session_id,
                sequence=i,
                kind=EventKind.TOOL_CALL,
                tool="fs",
                operation="read",
                input={"path": f"file{i}.py", "note": "é ✓"},
                output=None if failed else f"contents {i}\n",
                error=ErrorInfo(type="builtins.OSError", message="boom") if failed else None,
                status=CallStatus.ERROR if failed else CallStatus.OK,
                started_at=T0 + dt.timedelta(seconds=i),
                duration_ns=1000 * i,
            )
        )
    events.append(
        Event(
            session_id=session_id,
            sequence=n_calls + 1,
            kind=EventKind.SESSION_END,
            status=CallStatus.OK,
            started_at=T0 + dt.timedelta(seconds=n_calls + 1),
        )
    )
    return events


def write_session(root: Path, events: list[Event] | None = None) -> tuple[Path, list[Event]]:
    written: list[Event] = []
    with SessionWriter(root, SID) as writer:
        for event in events if events is not None else make_events():
            written.append(writer.append(event))
    return events_path(root, SID), written


def lines_of(path: Path) -> list[bytes]:
    return path.read_bytes().splitlines(keepends=True)


def rewrite(path: Path, lines: list[bytes]) -> None:
    path.write_bytes(b"".join(lines))


def rehash(record: dict[str, Any]) -> bytes:
    record = dict(record)
    record["hash"] = event_hash(record)
    return canonical_bytes(record) + b"\n"


# --------------------------------------------------------------------------- chain on Event


def test_chained_links_and_hash_covers_prev_hash() -> None:
    event = make_events()[1]
    assert not event.is_chained
    a = event.chained(GENESIS_HASH)
    b = event.chained("f" * 64)
    assert a.is_chained
    assert a.prev_hash == GENESIS_HASH
    assert a.hash == a.compute_hash() == event_hash(a.to_dict())
    assert a.hash != b.hash, "hash must cover prev_hash"
    assert a.model_copy(update={"hash": None, "prev_hash": None}) == event


def test_chained_rejects_malformed_prev_hash() -> None:
    with pytest.raises(EventValidationError, match="64 lower-case hex"):
        make_events()[0].chained("ABC")


def test_prev_hash_and_hash_must_come_together() -> None:
    data = make_events()[0].to_dict()
    data["hash"] = "a" * 64
    with pytest.raises(EventValidationError, match="both set or both null"):
        Event.from_dict(data)


def test_event_hash_ignores_only_the_hash_key() -> None:
    record = make_events()[0].chained(GENESIS_HASH).to_dict()
    assert event_hash(record) == event_hash({**record, "hash": "anything"})
    assert event_hash(record) != event_hash({**record, "prev_hash": "1" * 64})


# --------------------------------------------------------------------------- writer


def test_layout_and_one_canonical_line_per_event(tmp_path: Path) -> None:
    path, written = write_session(tmp_path)
    assert path == tmp_path / SID / EVENTS_FILE
    assert (tmp_path / SID / LOCK_FILE).exists()
    raw = path.read_bytes()
    assert raw.endswith(b"\n")
    lines = raw.split(b"\n")[:-1]
    assert len(lines) == len(written)
    for line, event in zip(lines, written, strict=True):
        assert line == canonical_bytes(event.to_dict())
        assert b"\r" not in line
    assert "é ✓".encode() in raw, "non-ASCII is stored as raw UTF-8"


def test_events_are_hash_chained(tmp_path: Path) -> None:
    _, written = write_session(tmp_path)
    prev = GENESIS_HASH
    for event in written:
        assert event.prev_hash == prev
        assert event.hash == event.compute_hash()
        prev = event.hash
    assert len({e.hash for e in written}) == len(written)


def test_each_append_is_flushed_then_fsynced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = events_path(tmp_path, SID)
    sizes_at_fsync: list[int] = []
    real_fsync = os.fsync

    def spy(fd: int) -> None:
        if path.exists():
            sizes_at_fsync.append(path.stat().st_size)
        real_fsync(fd)

    events = make_events()
    with SessionWriter(tmp_path, SID) as writer:
        monkeypatch.setattr(os, "fsync", spy)
        expected_sizes = []
        for event in events:
            writer.append(event)
            expected_sizes.append(path.stat().st_size)
    assert sizes_at_fsync == expected_sizes, "every line is fully on disk when fsync runs"


@pytest.mark.skipif(sys.platform == "win32", reason="Windows cannot fsync a directory")
def test_new_session_directory_entries_are_fsynced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    synced: list[int] = []
    real_fsync = os.fsync

    def spy(fd: int) -> None:
        info = os.fstat(fd)
        if stat.S_ISDIR(info.st_mode):
            synced.append(info.st_ino)
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", spy)
    with SessionWriter(tmp_path, SID):
        pass
    # The root holds the new session directory, which in turn holds the new log file.
    assert synced == [tmp_path.stat().st_ino, session_dir(tmp_path, SID).stat().st_ino]


def test_writer_state_and_return_value(tmp_path: Path) -> None:
    events = make_events(1)
    with SessionWriter(tmp_path, SID) as writer:
        assert writer.is_open
        assert writer.next_sequence == 0
        assert writer.last_hash == GENESIS_HASH
        chained = writer.append(events[0])
        assert writer.next_sequence == 1
        assert writer.last_hash == chained.hash
    assert not writer.is_open


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (lambda e: e.model_copy(update={"sequence": 5}), "expected event sequence 0, got 5"),
        (lambda e: e.model_copy(update={"session_id": "other"}), "belongs to session 'other'"),
        (lambda e: e.chained(GENESIS_HASH), "already carries prev_hash/hash"),
    ],
    ids=["sequence-gap", "foreign-session", "already-chained"],
)
def test_append_rejects_bad_events(tmp_path: Path, mutate: Any, message: str) -> None:
    with SessionWriter(tmp_path, SID) as writer:
        with pytest.raises(StoreError, match=message):
            writer.append(mutate(make_events()[0]))
        assert writer.next_sequence == 0
    assert events_path(tmp_path, SID).read_bytes() == b""


def test_append_requires_open_writer(tmp_path: Path) -> None:
    writer = SessionWriter(tmp_path, SID)
    with pytest.raises(StoreError, match="not open"):
        writer.append(make_events()[0])
    with writer, pytest.raises(StoreError, match="already open"):
        writer.open()
    with pytest.raises(StoreError, match="not open"):
        writer.append(make_events()[0])
    writer.close()  # idempotent


def test_write_failure_poisons_the_writer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    events = make_events()
    with SessionWriter(tmp_path, SID) as writer:
        writer.append(events[0])

        def failing_fsync(fd: int) -> None:
            raise OSError(28, "No space left on device")

        monkeypatch.setattr(os, "fsync", failing_fsync)
        with pytest.raises(StoreError, match="No space left"):
            writer.append(events[1])
        monkeypatch.undo()
        with pytest.raises(StoreError, match="unusable after an earlier write failure"):
            writer.append(events[1])


def test_existing_log_is_never_appended_to(tmp_path: Path) -> None:
    path, _ = write_session(tmp_path)
    before = path.read_bytes()
    with pytest.raises(SessionExistsError, match="already has a log"):
        SessionWriter(tmp_path, SID).open()
    assert path.read_bytes() == before
    # The failed open released the lock again.
    with pytest.raises(SessionExistsError):
        SessionWriter(tmp_path, SID).open()


def test_empty_log_left_by_an_aborted_writer_can_be_reused(tmp_path: Path) -> None:
    with SessionWriter(tmp_path, SID):
        pass
    _, written = write_session(tmp_path)
    assert len(read_session(tmp_path / SID).events) == len(written)


def test_invalid_session_id_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(StoreError, match="invalid session id"):
        SessionWriter(tmp_path, "../escape")
    with pytest.raises(StoreError, match="reserved name"):
        session_dir(tmp_path, "CON")


# --------------------------------------------------------------------------- single writer


def test_second_writer_on_same_session_is_rejected(tmp_path: Path) -> None:
    events = make_events()
    with SessionWriter(tmp_path, SID) as first:
        first.append(events[0])
        second = SessionWriter(tmp_path, SID)
        with pytest.raises(SessionLockedError, match="already being written") as info:
            second.open()
        assert isinstance(info.value, AgentReplayError)
        assert not second.is_open
        first.append(events[1])  # the first writer is unaffected
    assert len(read_session(tmp_path / SID).events) == 2


def test_lock_is_released_on_close(tmp_path: Path) -> None:
    SessionWriter(tmp_path, SID).open().close()
    with SessionWriter(tmp_path, SID) as writer:
        writer.append(make_events()[0])


def test_writers_of_different_sessions_do_not_conflict(tmp_path: Path) -> None:
    with SessionWriter(tmp_path, "a") as a, SessionWriter(tmp_path, "b") as b:
        a.append(make_events(session_id="a")[0])
        b.append(make_events(session_id="b")[0])


# --------------------------------------------------------------------------- reader


def test_reader_round_trips_events(tmp_path: Path) -> None:
    path, written = write_session(tmp_path)
    log = read_session(path)
    assert list(log.events) == written
    assert log.incomplete_tail is None
    assert read_session(tmp_path / SID) == log


def test_reader_streams_lazily(tmp_path: Path) -> None:
    path, written = write_session(tmp_path)
    lines = lines_of(path)
    lines[3] = b"garbage\n"
    rewrite(path, lines)
    reader = SessionReader(path)
    stream = iter(reader)
    assert [next(stream) for _ in range(3)] == written[:3]
    assert not reader.complete
    with pytest.raises(IntegrityError):
        next(stream)


def test_reader_can_read_while_writer_is_open(tmp_path: Path) -> None:
    events = make_events()
    with SessionWriter(tmp_path, SID) as writer:
        writer.append(events[0])
        writer.append(events[1])
        assert len(read_session(tmp_path / SID).events) == 2


def test_empty_log_has_no_events_and_no_tail(tmp_path: Path) -> None:
    with SessionWriter(tmp_path, SID):
        pass
    reader = SessionReader(events_path(tmp_path, SID))
    assert list(reader) == []
    assert reader.complete
    assert reader.incomplete_tail is None


def test_missing_log_raises_not_found(tmp_path: Path) -> None:
    with pytest.raises(SessionNotFoundError, match="no session log"):
        read_session(tmp_path / "nope" / EVENTS_FILE)


@pytest.mark.parametrize(
    "cut", [1, 2, 40, -1], ids=["newline-only", "2-bytes", "40-bytes", "all-but-1"]
)
def test_truncated_last_line_is_an_incomplete_tail(tmp_path: Path, cut: int) -> None:
    path, written = write_session(tmp_path)
    lines = lines_of(path)
    last = lines[-1]
    keep = 1 if cut == -1 else len(last) - cut
    lines[-1] = last[:keep]
    rewrite(path, lines)
    reader = SessionReader(path)
    events = list(reader)
    assert events == written[:-1]
    assert reader.complete
    assert reader.incomplete_tail == IncompleteTail(
        line_number=len(written), offset=sum(len(x) for x in lines[:-1]), length=keep
    )


def test_unterminated_garbage_tail_is_incomplete_not_corrupt(tmp_path: Path) -> None:
    path, written = write_session(tmp_path)
    with path.open("ab") as handle:
        handle.write(b'{"schema_version":"1.0","sess\x00\x00')
    log = read_session(path)
    assert list(log.events) == written
    assert log.incomplete_tail is not None
    assert log.incomplete_tail.line_number == len(written) + 1


def test_only_an_incomplete_line(tmp_path: Path) -> None:
    path = tmp_path / EVENTS_FILE
    path.write_bytes(b'{"partial":')
    log = read_session(path)
    assert log.events == ()
    assert log.incomplete_tail == IncompleteTail(line_number=1, offset=0, length=11)


# --------------------------------------------------------------------------- corruption


def _edit_output(lines: list[bytes]) -> None:
    lines[2] = lines[2].replace(b"contents 2", b"contents X")


def _edit_output_and_rehash(lines: list[bytes]) -> None:
    record = json.loads(lines[2])
    record["output"] = "forged\n"
    lines[2] = rehash(record)


def _delete(lines: list[bytes]) -> None:
    del lines[2]


def _swap(lines: list[bytes]) -> None:
    lines[2], lines[3] = lines[3], lines[2]


def _duplicate(lines: list[bytes]) -> None:
    lines.insert(3, lines[2])


def _garbage(lines: list[bytes]) -> None:
    lines[2] = b"{not json\n"


def _blank(lines: list[bytes]) -> None:
    lines.insert(2, b"\n")


def _bad_utf8(lines: list[bytes]) -> None:
    lines[2] = lines[2].replace(b"contents", b"cont\xffnts")


def _array(lines: list[bytes]) -> None:
    lines[2] = b"[1,2,3]\n"


def _drop_hash(lines: list[bytes]) -> None:
    record = json.loads(lines[2])
    del record["hash"]
    lines[2] = canonical_bytes(record) + b"\n"


def _resequence(lines: list[bytes]) -> None:
    record = json.loads(lines[2])
    record["sequence"] = 7
    lines[2] = rehash(record)
    for i in range(3, len(lines)):  # forge a consistent chain after it
        following = json.loads(lines[i])
        following["prev_hash"] = json.loads(lines[i - 1])["hash"]
        lines[i] = rehash(following)


def _foreign_session(lines: list[bytes]) -> None:
    record = json.loads(lines[2])
    record["session_id"] = "intruder"
    record["prev_hash"] = json.loads(lines[1])["hash"]
    lines[2] = rehash(record)


def _invalid_event(lines: list[bytes]) -> None:
    record = json.loads(lines[2])
    record["status"] = "maybe"
    lines[2] = rehash(record)


@pytest.mark.parametrize(
    ("tamper", "line", "reason"),
    [
        (_edit_output, 3, "does not match its hash"),
        (_edit_output_and_rehash, 4, "prev_hash does not link"),
        (_delete, 3, "prev_hash does not link"),
        (_swap, 3, "prev_hash does not link"),
        (_duplicate, 4, "prev_hash does not link"),
        (_garbage, 3, "not valid JSON"),
        (_blank, 3, "not valid JSON"),
        (_bad_utf8, 3, "not valid JSON"),
        (_array, 3, "JSON list, not an event object"),
        (_drop_hash, 3, "has no hash"),
        (_resequence, 3, "expected sequence 2, found 7"),
        (_foreign_session, 3, "belongs to session 'intruder'"),
        (_invalid_event, 3, "invalid event"),
    ],
    ids=lambda v: getattr(v, "__name__", None) if callable(v) else None,
)
def test_corrupted_committed_line_is_an_integrity_error(
    tmp_path: Path, tamper: Any, line: int, reason: str
) -> None:
    path, _ = write_session(tmp_path)
    lines = lines_of(path)
    tamper(lines)
    rewrite(path, lines)
    with pytest.raises(IntegrityError, match=reason) as info:
        read_session(path)
    assert info.value.line_number == line
    assert f"line {line}:" in str(info.value)
    assert info.value.path == str(path)


def test_corrupted_last_terminated_line_is_not_a_tail(tmp_path: Path) -> None:
    path, written = write_session(tmp_path)
    lines = lines_of(path)
    lines[-1] = b"garbage\n"
    rewrite(path, lines)
    with pytest.raises(IntegrityError) as info:
        read_session(path)
    assert info.value.line_number == len(written)


def test_first_line_must_link_to_genesis(tmp_path: Path) -> None:
    path, _ = write_session(tmp_path)
    rewrite(path, lines_of(path)[1:])
    with pytest.raises(IntegrityError, match="prev_hash does not link") as info:
        read_session(path)
    assert info.value.line_number == 1


def test_unknown_schema_major_in_log_names_the_line(tmp_path: Path) -> None:
    path, _ = write_session(tmp_path)
    lines = lines_of(path)
    record = json.loads(lines[1])
    record["schema_version"] = "3.0"
    lines[1] = rehash(record)
    rewrite(path, lines)
    with pytest.raises(SchemaVersionError, match=r"line 2: unsupported schema major version 3"):
        read_session(path)
