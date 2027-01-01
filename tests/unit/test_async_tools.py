"""Async (``async def``) tools under record and replay."""

from __future__ import annotations

import asyncio
import inspect
from pathlib import Path

import pytest

from agentreplay.errors import ReplayMismatchError
from agentreplay.models import CallStatus
from agentreplay.recorder import Recorder
from agentreplay.replayer import Replayer
from agentreplay.store import read_session, session_dir


async def _fetch(key: str) -> dict[str, str]:
    await asyncio.sleep(0)
    return {"key": key, "value": key.upper()}


async def _boom(key: str) -> str:
    await asyncio.sleep(0)
    raise ValueError(f"bad {key}")


def _sync_len(text: str) -> int:
    return len(text)


def _tool_events(tmp_path: Path) -> list:  # type: ignore[type-arg]
    return [e for e in read_session(session_dir(tmp_path, "s")).events if e.tool]


def test_wrapper_is_coroutine_function(tmp_path: Path) -> None:
    rec = Recorder("s", directory=tmp_path)
    assert inspect.iscoroutinefunction(rec.wrap(_fetch, tool="net"))
    assert not inspect.iscoroutinefunction(rec.wrap(_sync_len, tool="str"))


def test_async_success_recorded_and_replayed(tmp_path: Path) -> None:
    async def run_record() -> dict[str, str]:
        with Recorder("s", directory=tmp_path) as rec:
            fetch = rec.wrap(_fetch, tool="net")
            return await fetch("a")

    live = asyncio.run(run_record())
    events = _tool_events(tmp_path)
    assert len(events) == 1
    assert events[0].status is CallStatus.OK
    assert events[0].output == live
    assert events[0].input == {"key": "a"}

    calls: list[str] = []

    async def sentinel(key: str) -> dict[str, str]:
        calls.append(key)
        raise AssertionError("real async tool must not run in replay")

    async def run_replay() -> dict[str, str]:
        with Replayer("s", directory=tmp_path) as rp:
            fetch = rp.wrap(sentinel, tool="net", operation="_fetch")
            assert inspect.iscoroutinefunction(fetch)
            return await fetch("a")

    assert asyncio.run(run_replay()) == live
    assert calls == []


def test_async_exception_recorded_and_replayed(tmp_path: Path) -> None:
    async def run_record() -> None:
        with Recorder("s", directory=tmp_path) as rec:
            boom = rec.wrap(_boom, tool="net")
            with pytest.raises(ValueError, match="bad x"):
                await boom("x")

    asyncio.run(run_record())
    events = _tool_events(tmp_path)
    assert events[0].status is CallStatus.ERROR
    assert events[0].error is not None
    assert events[0].error.message == "bad x"

    async def run_replay() -> None:
        with Replayer("s", directory=tmp_path) as rp:
            boom = rp.wrap(_boom, tool="net")
            with pytest.raises(ValueError, match="bad x"):
                await boom("x")

    asyncio.run(run_replay())


def test_mixed_sync_and_async_session(tmp_path: Path) -> None:
    async def agent(owner: Recorder | Replayer) -> tuple[int, dict[str, str], int]:
        n = owner.wrap(_sync_len, tool="str")
        fetch = owner.wrap(_fetch, tool="net")
        first = n("hello")
        got = await fetch("k")
        second = n("hi")
        return first, got, second

    async def record() -> tuple[int, dict[str, str], int]:
        with Recorder("s", directory=tmp_path) as rec:
            return await agent(rec)

    async def replay() -> tuple[int, dict[str, str], int]:
        with Replayer("s", directory=tmp_path) as rp:
            return await agent(rp)

    recorded = asyncio.run(record())
    assert asyncio.run(replay()) == recorded
    assert [e.tool for e in _tool_events(tmp_path)] == ["str", "net", "str"]


def test_async_replay_unknown_input_raises(tmp_path: Path) -> None:
    async def record() -> None:
        with Recorder("s", directory=tmp_path) as rec:
            await rec.wrap(_fetch, tool="net")("a")

    asyncio.run(record())

    async def replay() -> None:
        with Replayer("s", directory=tmp_path, strict=False) as rp:
            fetch = rp.wrap(_fetch, tool="net")
            with pytest.raises(ReplayMismatchError):
                await fetch("b")
            await fetch("a")

    asyncio.run(replay())


def test_concurrent_gather_unordered_replay(tmp_path: Path) -> None:
    async def run(owner: Recorder | Replayer) -> list[dict[str, str]]:
        fetch = owner.wrap(_fetch, tool="net")
        return list(await asyncio.gather(fetch("a"), fetch("b"), fetch("c")))

    async def record() -> list[dict[str, str]]:
        with Recorder("s", directory=tmp_path) as rec:
            return await run(rec)

    async def replay() -> list[dict[str, str]]:
        with Replayer("s", directory=tmp_path, strict=False) as rp:
            return await run(rp)

    recorded = asyncio.run(record())
    assert asyncio.run(replay()) == recorded
    assert [r["key"] for r in recorded] == ["a", "b", "c"]
