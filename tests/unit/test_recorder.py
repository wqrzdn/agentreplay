"""Recorder SDK."""

from __future__ import annotations

import subprocess
import sys
import threading
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from agentreplay.errors import CanonicalizationError, RecorderError, SessionExistsError
from agentreplay.models import CallStatus, EventKind
from agentreplay.recorder import Recorder, bind_arguments
from agentreplay.redact import RedactionPolicy
from agentreplay.store import read_session

FAKE_SECRET = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"


def events_of(rec: Recorder):  # type: ignore[no-untyped-def]
    log = read_session(rec.path)
    assert log.incomplete_tail is None
    return log.events


def test_session_framing_and_decorator(tmp_path: Path) -> None:
    with Recorder("s1", directory=tmp_path, labels={"agent": "v1"}) as rec:

        @rec.tool("fs", operation="read")
        def read_file(path: str, encoding: str = "utf-8") -> str:
            return f"contents of {path}"

        assert read_file("a.py") == "contents of a.py"
    events = events_of(rec)
    assert [e.kind for e in events] == [
        EventKind.SESSION_START,
        EventKind.TOOL_CALL,
        EventKind.SESSION_END,
    ]
    call = events[1]
    assert (call.tool, call.operation, call.status) == ("fs", "read", CallStatus.OK)
    assert call.input == {"path": "a.py", "encoding": "utf-8"}  # defaults applied
    assert call.output == "contents of a.py"
    assert call.duration_ns is not None
    assert call.duration_ns >= 0
    assert events[0].metadata["session"]["labels"] == {"agent": "v1"}  # type: ignore[index]
    assert events[2].status is CallStatus.OK
    assert events[2].metadata == {"tool_calls": 1, "tool_errors": 0}
    assert read_file.__name__ == "read_file"


def test_wrap_defaults_operation_to_function_name(tmp_path: Path) -> None:
    def shout(text: str) -> str:
        return text.upper()

    with Recorder("s", directory=tmp_path) as rec:
        wrapped = rec.wrap(shout, tool="str")
        wrapped(text="hi")
    call = events_of(rec)[1]
    assert (call.tool, call.operation, call.input) == ("str", "shout", {"text": "hi"})


def test_args_and_kwargs_map_to_same_input() -> None:
    def f(a: int, b: int = 2, *rest: int, **extra: int) -> None: ...

    assert bind_arguments(f, (1,), {}) == {"a": 1, "b": 2, "rest": (), "extra": {}}
    assert bind_arguments(f, (1, 2), {}) == bind_arguments(f, (), {"b": 2, "a": 1})
    assert bind_arguments(f, (1, 2, 3), {"z": 4})["rest"] == (3,)


def test_bad_arguments_fall_back_and_tool_error_is_recorded(tmp_path: Path) -> None:
    with Recorder("s", directory=tmp_path) as rec:

        @rec.tool("t")
        def one(x: int) -> int:
            return x

        with pytest.raises(TypeError):
            one(1, 2)  # type: ignore[call-arg]
    call = events_of(rec)[1]
    assert call.status is CallStatus.ERROR
    assert call.input == {"__args__": [1, 2], "__kwargs__": {}}


def test_exception_recorded_then_reraised_unchanged(tmp_path: Path) -> None:
    boom = KeyError("missing")

    with Recorder("s", directory=tmp_path) as rec:

        @rec.tool("t", operation="fail")
        def fail() -> None:
            raise boom

        with pytest.raises(KeyError) as info:
            fail()
        assert info.value is boom
    events = events_of(rec)
    call = events[1]
    assert call.status is CallStatus.ERROR
    assert call.output is None
    assert call.error is not None
    assert call.error.type == "builtins.KeyError"
    assert events[2].metadata == {"tool_calls": 1, "tool_errors": 1}


def test_exception_escaping_the_session_marks_it_failed(tmp_path: Path) -> None:
    with pytest.raises(RuntimeError), Recorder("s", directory=tmp_path) as rec:
        raise RuntimeError("agent crashed")
    assert events_of(rec)[-1].status is CallStatus.ERROR


def test_durations_come_from_a_monotonic_clock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ticks = iter([1_000, 4_500])
    monkeypatch.setattr("agentreplay.recorder.time.perf_counter_ns", lambda: next(ticks))
    with Recorder("s", directory=tmp_path) as rec:
        rec.wrap(lambda: 1, tool="t", operation="o")()
    assert events_of(rec)[1].duration_ns == 3_500


def test_threads_get_unique_consecutive_sequences(tmp_path: Path) -> None:
    n_threads, per_thread = 8, 25
    with Recorder("s", directory=tmp_path) as rec:
        echo = rec.wrap(lambda n: n, tool="t", operation="echo")
        barrier = threading.Barrier(n_threads)

        def work(base: int) -> None:
            barrier.wait()
            for i in range(per_thread):
                echo(base * 1000 + i)

        threads = [threading.Thread(target=work, args=(k,)) for k in range(n_threads)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    events = events_of(rec)  # read_session also verifies chain and sequence continuity
    assert [e.sequence for e in events] == list(range(n_threads * per_thread + 2))
    assert len({e.input["n"] for e in events[1:-1]}) == n_threads * per_thread  # type: ignore[index]


def test_secrets_never_reach_disk(tmp_path: Path) -> None:
    with Recorder("s", directory=tmp_path) as rec:
        tool = rec.wrap(lambda url, api_key: f"got {FAKE_SECRET}", tool="http", operation="get")
        tool("https://x.test", api_key=FAKE_SECRET)

        def leaky() -> None:
            raise ValueError(f"bad token {FAKE_SECRET}")

        with pytest.raises(ValueError, match="bad token"):
            rec.wrap(leaky, tool="http", operation="leak")()
    raw = rec.path.read_bytes()
    assert FAKE_SECRET.encode() not in raw
    call = events_of(rec)[1]
    assert call.input == {"url": "https://x.test", "api_key": "[REDACTED:key:*api_key*]"}
    assert call.output == "got [REDACTED:github-token]" or "[REDACTED:" in str(call.output)
    assert "key:*api_key*" in call.metadata["redacted_rules"]  # type: ignore[operator]


def test_identity_matches_policy_identity(tmp_path: Path) -> None:
    policy = RedactionPolicy()
    with Recorder("s", directory=tmp_path, policy=policy) as rec:
        rec.wrap(lambda path: path, tool="fs", operation="read")("a.py")
    call = events_of(rec)[1]
    assert call.identity() == policy.identity("fs", "read", {"path": "a.py"})


def test_non_json_values_are_flagged(tmp_path: Path) -> None:
    with Recorder("s", directory=tmp_path) as rec:
        rec.wrap(lambda: b"\x00\x01", tool="t", operation="blob")()
    meta = events_of(rec)[1].metadata
    assert meta["encoding_fallbacks"]["output"]  # type: ignore[index]


def test_unrecordable_output_raises_instead_of_dropping(tmp_path: Path) -> None:
    cyc: list[object] = []
    cyc.append(cyc)
    with Recorder("s", directory=tmp_path) as rec:
        with pytest.raises(CanonicalizationError):
            rec.wrap(lambda: cyc, tool="t", operation="cycle")()
        assert rec.wrap(lambda: 1, tool="t", operation="ok")() == 1  # still usable


def test_misuse_is_reported(tmp_path: Path) -> None:
    rec = Recorder("s", directory=tmp_path)
    wrapped = rec.wrap(lambda: 1, tool="t", operation="o")
    with pytest.raises(RecorderError, match="not started"):
        wrapped()
    with rec:
        pass
    with pytest.raises(RecorderError, match="closed"):
        wrapped()
    with pytest.raises(RecorderError, match="already started"):
        rec.start()

    async def agen() -> AsyncIterator[int]:
        yield 1

    with pytest.raises(RecorderError, match="generator"):
        Recorder("x", directory=tmp_path).wrap(agen, tool="t")
    with pytest.raises(ValueError, match="invalid session id"):
        Recorder("../evil", directory=tmp_path)


def test_existing_session_is_refused(tmp_path: Path) -> None:
    with Recorder("s", directory=tmp_path):
        pass
    with pytest.raises(SessionExistsError), Recorder("s", directory=tmp_path):
        pass


def test_auto_session_id(tmp_path: Path) -> None:
    with Recorder(directory=tmp_path) as rec:
        pass
    assert rec.session_id.startswith("session-")
    assert rec.path.exists()


DYING_CHILD = """
import os, sys
from agentreplay.recorder import Recorder

rec = Recorder("dead", directory=sys.argv[1]).start()
rec.wrap(lambda x: x, tool="t", operation="echo")(1)
os._exit(0)  # no session_end, no cleanup
"""


def test_dead_process_leaves_detectably_incomplete_session(tmp_path: Path) -> None:
    subprocess.run([sys.executable, "-c", DYING_CHILD, str(tmp_path)], check=True)
    log = read_session(tmp_path / "dead" / "events.jsonl")
    kinds = [e.kind for e in log.events]
    assert kinds == [EventKind.SESSION_START, EventKind.TOOL_CALL]
    assert EventKind.SESSION_END not in kinds


def test_new_sessions_are_schema_1_0(tmp_path: Path) -> None:
    # The literal is deliberate: README names 1.0, so a bump must be a conscious change.
    with Recorder("new", directory=tmp_path):
        pass
    assert {e.schema_version for e in read_session(tmp_path / "new").events} == {"1.0"}
