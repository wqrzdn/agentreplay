"""A recorded call must say what was really passed in, raised and returned."""

from __future__ import annotations

import asyncio
import functools
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from agentreplay.errors import RecorderError
from agentreplay.models import CallStatus, Event, EventKind
from agentreplay.recorder import Recorder
from agentreplay.replayer import Replayer
from agentreplay.store import read_session, session_dir
from agentreplay.verifier import verify_session


def tool_calls(directory: Path, session: str) -> list[Event]:
    log = read_session(session_dir(directory, session))
    return [e for e in log.events if e.kind is EventKind.TOOL_CALL]


def take_first(queue: list[str]) -> str:
    return queue.pop(0)


def test_mutated_argument_is_recorded_as_passed_and_replays(tmp_path: Path) -> None:
    with Recorder("s", directory=tmp_path) as rec:
        assert rec.wrap(take_first, tool="q")(["a", "b"]) == "a"

    assert tool_calls(tmp_path, "s")[0].input == {"queue": ["a", "b"]}
    with Replayer("s", directory=tmp_path) as rep:
        assert rep.wrap(take_first, tool="q")(["a", "b"]) == "a"


def test_argument_mutated_by_a_failing_async_tool_is_recorded_as_passed(tmp_path: Path) -> None:
    async def drain(box: dict[str, int]) -> None:
        box.clear()
        raise ValueError("drained")

    async def run(rec: Recorder) -> None:
        with pytest.raises(ValueError, match="drained"):
            await rec.wrap(drain, tool="q")({"n": 1})

    with Recorder("s", directory=tmp_path) as rec:
        asyncio.run(run(rec))

    assert tool_calls(tmp_path, "s")[0].input == {"box": {"n": 1}}


def test_tool_does_not_run_when_its_input_cannot_be_recorded(tmp_path: Path) -> None:
    ran: list[bool] = []

    def touch(value: list[Any]) -> None:
        ran.append(True)

    cyclic: list[Any] = []
    cyclic.append(cyclic)

    with Recorder("s", directory=tmp_path) as rec, pytest.raises(Exception, match="cycle"):
        rec.wrap(touch, tool="t")(cyclic)

    assert ran == []


def test_error_with_lone_surrogate_is_recorded_and_reraised(tmp_path: Path) -> None:
    original = FileNotFoundError("no such file: bad-\udcff-name")

    def read(path: str) -> str:
        raise original

    with Recorder("s", directory=tmp_path) as rec:
        with pytest.raises(FileNotFoundError) as caught:
            rec.wrap(read, tool="fs")("x")
        assert caught.value is original

    (event,) = tool_calls(tmp_path, "s")
    assert event.status is CallStatus.ERROR
    assert event.error is not None
    assert event.error.message == "no such file: bad-\\udcff-name"
    assert verify_session(session_dir(tmp_path, "s")).ok
    with Replayer("s", directory=tmp_path) as rep, pytest.raises(FileNotFoundError):
        rep.wrap(read, tool="fs")("x")


class Fetcher:
    async def __call__(self, url: str) -> str:
        return f"body of {url}"


class Ticker:
    def __call__(self) -> Iterator[int]:
        yield 1


@pytest.mark.parametrize(
    "make", [Fetcher, lambda: functools.partial(Fetcher())], ids=["object", "partial"]
)
def test_async_call_object_records_the_awaited_result(
    tmp_path: Path, make: Callable[[], Callable[[str], Any]]
) -> None:
    async def run(wrapped: Callable[[str], Any]) -> Any:
        return await wrapped("u")

    with Recorder("s", directory=tmp_path) as rec:
        wrapped = rec.wrap(make(), tool="http", operation="get")
        assert asyncio.run(run(wrapped)) == "body of u"

    assert tool_calls(tmp_path, "s")[0].output == "body of u"
    with Replayer("s", directory=tmp_path) as rep:
        replayed = rep.wrap(make(), tool="http", operation="get")
        assert asyncio.run(run(replayed)) == "body of u"


def test_object_with_generator_call_is_rejected(tmp_path: Path) -> None:
    with Recorder("s", directory=tmp_path) as rec, pytest.raises(RecorderError, match="generator"):
        rec.wrap(Ticker(), tool="t", operation="tick")
