"""Replay engine."""

from __future__ import annotations

import contextlib
import sys
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from agentreplay.errors import (
    AgentReplayError,
    RecorderError,
    ReplayedToolError,
    ReplayError,
    ReplayMismatchError,
)
from agentreplay.recorder import Recorder
from agentreplay.replayer import Replayer, _rebuild_exception

SECRET = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"


class CustomToolError(Exception):
    pass


def real_read(path: str) -> str:
    return f"real:{path}"


def record(tmp_path: Path, calls: list[tuple[str, str]], name: str = "s") -> None:
    """Record (kind, argument) calls against three simple tools."""
    with Recorder(name, directory=tmp_path) as rec:
        read = rec.tool("fs", operation="read")(real_read)

        @rec.tool("fs", operation="write")
        def write(path: str, data: str = "") -> int:
            return len(data)

        @rec.tool("sh", operation="run")
        def run(cmd: str) -> str:
            if cmd == "boom":
                raise KeyError("missing")
            if cmd == "custom":
                raise CustomToolError("nope")
            return f"out:{cmd}"

        table = {"read": read, "write": write, "run": run}
        for kind, arg in calls:
            with contextlib.suppress(Exception):
                table[kind](arg)


def never_called(*_a: object, **_k: object) -> None:
    pytest.fail("the real tool was invoked during replay")


def test_real_function_never_invoked(tmp_path: Path) -> None:
    record(tmp_path, [("read", "a.py")])

    def read_file(path: str) -> str:
        never_called(path)
        return ""

    with Replayer("s", directory=tmp_path) as rp:
        wrapped = rp.wrap(read_file, tool="fs", operation="read")
        assert wrapped("a.py") == "real:a.py"


def test_decorator_form_never_invokes_body(tmp_path: Path) -> None:
    record(tmp_path, [("read", "a.py")])
    with Replayer("s", directory=tmp_path) as rp:

        @rp.tool("fs", operation="read")
        def read(path: str) -> str:
            never_called(path)
            return ""

        assert read(path="a.py") == "real:a.py"


def test_auth_never_satisfies_config(tmp_path: Path) -> None:
    record(tmp_path, [("read", "auth.py")])
    with Replayer("s", directory=tmp_path) as rp:
        read = rp.wrap(real_read, tool="fs", operation="read")
        with pytest.raises(ReplayMismatchError) as info:
            read("config.py")
        assert read("auth.py") == "real:auth.py"
    assert info.value.kind == "unknown_call"
    assert "auth.py" in str(info.value)
    assert "config.py" in str(info.value)


def test_unordered_still_rejects_unknown(tmp_path: Path) -> None:
    record(tmp_path, [("read", "auth.py")])
    with Replayer("s", directory=tmp_path, strict=False) as rp:
        read = rp.wrap(real_read, tool="fs", operation="read")
        with pytest.raises(ReplayMismatchError):
            read("config.py")
        assert read("auth.py") == "real:auth.py"


def test_occurrence_counting(tmp_path: Path) -> None:
    counter = {"n": 0}

    with Recorder("s", directory=tmp_path) as rec:

        @rec.tool("c", operation="next")
        def nxt() -> int:
            counter["n"] += 1
            return counter["n"]

        nxt()
        nxt()
        nxt()
    with Replayer("s", directory=tmp_path) as rp:
        n = rp.wrap(nxt, tool="c", operation="next")
        assert [n(), n(), n()] == [1, 2, 3]
        assert counter["n"] == 3  # the real function was not run again
        with pytest.raises(ReplayMismatchError) as info:
            n()
    assert info.value.kind == "extra_call"


def test_order_divergence_strict_and_unordered(tmp_path: Path) -> None:
    record(tmp_path, [("read", "a"), ("read", "b")])
    with Replayer("s", directory=tmp_path) as rp:
        read = rp.wrap(real_read, tool="fs", operation="read")
        with pytest.raises(ReplayMismatchError) as info:
            read("b")
        # The failed call consumed nothing: the recorded order is still servable.
        assert read("a") == "real:a"
        assert read("b") == "real:b"
    err = info.value
    assert err.kind == "order_divergence"
    assert err.expected is not None
    assert '"a"' in err.expected
    assert err.actual is not None
    assert '"b"' in err.actual
    assert "expected" in str(err)
    assert "got" in str(err)

    with Replayer("s", directory=tmp_path, strict=False) as rp2:
        read2 = rp2.wrap(real_read, tool="fs", operation="read")
        assert read2("b") == "real:b"
        assert read2("a") == "real:a"


def test_extra_call_after_everything_consumed(tmp_path: Path) -> None:
    record(tmp_path, [("read", "a")])
    with Replayer("s", directory=tmp_path) as rp:
        read = rp.wrap(real_read, tool="fs", operation="read")
        read("a")
        with pytest.raises(ReplayMismatchError) as info:
            read("zzz")
    assert info.value.kind == "extra_call"
    assert info.value.expected is None


def test_finish_reports_unconsumed(tmp_path: Path) -> None:
    record(tmp_path, [("read", "a"), ("read", "b")])
    rp = Replayer("s", directory=tmp_path).start()
    rp.wrap(real_read, tool="fs", operation="read")("a")
    report = rp.finish()
    assert report.consumed == 1
    assert report.recorded_calls == 2
    assert [u.sequence for u in report.unconsumed] == [2]
    assert not report.ok
    assert report.session_complete


def test_strict_exit_raises_on_unconsumed_but_not_over_other_error(tmp_path: Path) -> None:
    record(tmp_path, [("read", "a")])
    with pytest.raises(ReplayMismatchError) as info, Replayer("s", directory=tmp_path):
        pass
    assert info.value.kind == "unconsumed_calls"
    with pytest.raises(ValueError, match="agent bug"), Replayer("s", directory=tmp_path):
        raise ValueError("agent bug")
    with Replayer("s", directory=tmp_path, strict=False):
        pass


def test_recorded_exceptions_reproduced(tmp_path: Path) -> None:
    record(tmp_path, [("run", "boom"), ("run", "custom"), ("run", "ok")])

    def run(cmd: str) -> str:
        never_called(cmd)
        return ""

    with Replayer("s", directory=tmp_path) as rp:
        run_w = rp.wrap(run, tool="sh", operation="run")
        with pytest.raises(KeyError):
            run_w("boom")
        with pytest.raises(CustomToolError, match="nope"):
            run_w("custom")
        assert run_w("ok") == "out:ok"


def test_unrebuildable_exception_type_becomes_replayed_tool_error(tmp_path: Path) -> None:
    class LocalError(Exception):
        pass

    with Recorder("s", directory=tmp_path) as rec:

        @rec.tool("t", operation="o")
        def fail() -> None:
            raise LocalError("inner")

        with pytest.raises(LocalError):
            fail()
    with Replayer("s", directory=tmp_path) as rp:
        w = rp.wrap(fail, tool="t", operation="o")
        with pytest.raises(ReplayedToolError) as info:
            w()
    assert "LocalError" in info.value.original_type
    assert info.value.original_message == "inner"
    assert isinstance(info.value, AgentReplayError)


def test_rebuild_never_imports_modules() -> None:
    name = "definitely_not_imported_mod"
    assert name not in sys.modules
    exc = _rebuild_exception(f"{name}.Err", "m")
    assert isinstance(exc, ReplayedToolError)
    assert name not in sys.modules
    # Non-exception targets are refused too.
    assert isinstance(_rebuild_exception("builtins.print", "m"), ReplayedToolError)
    assert isinstance(_rebuild_exception("builtins.ValueError", "m"), ValueError)


def test_default_arguments_share_identity(tmp_path: Path) -> None:
    with Recorder("s", directory=tmp_path) as rec:

        @rec.tool("fs", operation="write")
        def write(path: str, data: str = "") -> int:
            return len(data)

        write("f")
    with Replayer("s", directory=tmp_path) as rp:
        w = rp.wrap(write, tool="fs", operation="write")
        assert w("f", data="") == 0


def test_replay_applies_redaction_before_matching(tmp_path: Path) -> None:
    def call(token: str) -> str:
        never_called(token)
        return ""

    with Recorder("s", directory=tmp_path) as rec:
        rec.wrap(lambda token: "ok", tool="api", operation="call")(SECRET)
    assert SECRET.encode() not in (tmp_path / "s" / "events.jsonl").read_bytes()
    with Replayer("s", directory=tmp_path) as rp:
        w = rp.wrap(call, tool="api", operation="call")
        assert w(SECRET) == "ok"


def test_missing_session_and_misuse(tmp_path: Path) -> None:
    with pytest.raises(AgentReplayError):
        Replayer("nope", directory=tmp_path)
    record(tmp_path, [("read", "a")])
    rp = Replayer("s", directory=tmp_path)
    w = rp.wrap(real_read, tool="fs", operation="read")
    with pytest.raises(ReplayError, match="not started"):
        w("a")
    rp.start()
    with pytest.raises(ReplayError, match="already started"):
        rp.start()
    rp.finish()
    with pytest.raises(ReplayError, match="closed"):
        w("a")


def test_async_generator_rejected(tmp_path: Path) -> None:
    record(tmp_path, [("read", "a")])

    async def coro() -> AsyncIterator[int]:
        yield 1

    rp = Replayer("s", directory=tmp_path, strict=False)
    with pytest.raises(RecorderError):
        rp.wrap(coro, tool="t", operation="o")


def test_incomplete_recording_flagged(tmp_path: Path) -> None:
    record(tmp_path, [("read", "a")])
    path = tmp_path / "s" / "events.jsonl"
    lines = path.read_bytes().splitlines(keepends=True)
    path.write_bytes(b"".join(lines[:-1]))  # drop session_end
    assert not Replayer("s", directory=tmp_path).session_complete
