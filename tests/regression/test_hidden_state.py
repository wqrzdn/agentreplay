"""Replay must notice state outside the arguments, caught mismatches and lost calls."""

from __future__ import annotations

import asyncio
import contextlib
import functools
import threading
from collections.abc import Callable
from pathlib import Path

import pytest

from agentreplay.errors import RecorderError, ReplayError, ReplayMismatchError
from agentreplay.recorder import Recorder
from agentreplay.redact import RedactionPolicy
from agentreplay.replayer import Replayer
from agentreplay.verifier import VerifyStatus, verify_session


def read(root: str, name: str = "x") -> str:
    return f"{root}/{name}"


class Store:
    def __init__(self, env: str) -> None:
        self.env = env

    def __repr__(self) -> str:
        return f"Store({self.env!r})"

    def read(self, name: str) -> str:
        return f"{self.env}/{name}"

    def __call__(self, name: str) -> str:
        return f"{self.env}/{name}"


MAKERS: dict[str, Callable[[str], Callable[..., str]]] = {
    "partial": lambda env: functools.partial(read, env),
    "partial-keyword": lambda env: functools.partial(read, name=env),
    "bound-method": lambda env: Store(env).read,
    "callable-object": Store,
    "builtin-method": lambda env: {"x": env}.get,
}


@pytest.mark.parametrize("make", MAKERS.values(), ids=MAKERS.keys())
def test_state_bound_into_a_tool_is_part_of_its_identity(
    tmp_path: Path, make: Callable[[str], Callable[..., str]]
) -> None:
    with Recorder("s", directory=tmp_path) as rec:
        recorded = rec.wrap(make("prod"), tool="t", operation="read")("x")
    with Replayer("s", directory=tmp_path) as same:
        assert same.wrap(make("prod"), tool="t", operation="read")("x") == recorded
    with pytest.raises(ReplayMismatchError), Replayer("s", directory=tmp_path) as other:
        other.wrap(make("staging"), tool="t", operation="read")("x")


@pytest.mark.parametrize(
    "url",
    ["http://read.internal:8000?user=a@x.com", "http://[::1]:8000#a@x.com"],
)
def test_host_and_port_are_not_taken_for_credentials(url: str) -> None:
    assert RedactionPolicy().prepare(url).value == url


@pytest.mark.parametrize("password", ["pa?ss#word", "1234"])
def test_url_passwords_are_still_redacted(password: str) -> None:
    value = RedactionPolicy().prepare(f"redis://user:{password}@cache:6379/0").value
    assert value == "redis://[REDACTED:url-credentials]@cache:6379/0"


@pytest.mark.parametrize("strict", [True, False])
def test_a_caught_mismatch_is_reported(
    tmp_path: Path, strict: bool, caplog: pytest.LogCaptureFixture
) -> None:
    with Recorder("s", directory=tmp_path) as rec:
        rec.wrap(read, tool="t", operation="read")("a")

    def run(replayer: Replayer) -> None:
        with replayer:
            call = replayer.wrap(read, tool="t", operation="read")
            call("a")
            with contextlib.suppress(Exception):
                call("DELETE")

    replayer = Replayer("s", directory=tmp_path, strict=strict)
    run(replayer)
    assert not replayer.report().ok
    assert replayer.report().mismatched
    assert "not faithful" in caplog.text
    assert "DELETE" in caplog.text


def test_a_cancelled_call_is_not_answered_with_the_retrys_result(tmp_path: Path) -> None:
    async def run(wrap: Recorder | Replayer) -> str:
        attempts: list[int] = []

        async def fetch(key: str) -> str:
            attempts.append(1)
            if len(attempts) == 1:
                await asyncio.Event().wait()
            return "second"

        call = wrap.wrap(fetch, tool="t", operation="fetch")
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(call("k"), timeout=0.01)
        return str(await call("k"))

    with Recorder("s", directory=tmp_path) as rec:
        assert asyncio.run(run(rec)) == "second"
    assert verify_session(rec.path).ok
    with pytest.raises(ReplayError, match="interrupted"):
        asyncio.run(run(Replayer("s", directory=tmp_path).start()))


def test_a_call_still_running_at_exit_leaves_the_session_incomplete(tmp_path: Path) -> None:
    entered, release = threading.Event(), threading.Event()
    errors: list[BaseException] = []

    def slow(key: str) -> str:
        entered.set()
        release.wait(5)
        return key

    with Recorder("s", directory=tmp_path) as rec:
        call = rec.wrap(slow, tool="t", operation="slow")

        def work() -> None:
            try:
                call("k")
            except RecorderError as exc:
                errors.append(exc)

        thread = threading.Thread(target=work)
        thread.start()
        assert entered.wait(5)
    release.set()
    thread.join(5)
    assert errors
    assert verify_session(rec.path).status is VerifyStatus.INCOMPLETE


def test_a_session_closed_while_an_input_is_prepared_is_incomplete(tmp_path: Path) -> None:
    rec = Recorder("s", directory=tmp_path).start()

    class ClosesRecorder:
        def __repr__(self) -> str:
            rec.finish()  # what another thread could do at this point
            return "ClosesRecorder()"

    call = rec.wrap(str, tool="t", operation="show")
    with pytest.raises(RecorderError, match="closed while"):
        call(ClosesRecorder())
    assert verify_session(rec.path).status is VerifyStatus.INCOMPLETE


class Plain:
    def read(self, name: str) -> str:
        return name


def test_a_plain_object_with_attributes_is_still_refused(tmp_path: Path) -> None:
    holder = Plain()
    holder.env = "prod"  # type: ignore[attr-defined]
    with Recorder("s", directory=tmp_path) as rec:
        rec.wrap(holder.read, tool="t", operation="read")("x")
    with (
        pytest.raises(ReplayMismatchError, match="told apart"),
        Replayer("s", directory=tmp_path) as replayer,
    ):
        replayer.wrap(holder.read, tool="t", operation="read")("x")


@pytest.mark.parametrize(
    "url",
    [
        "postgres://admin:12345?Xy@db/x",
        "postgres://admin:2024#Secret@db/x",
        "redis://:1#abc@h:6379",
        "mysql://u[1]:hunter2@h/x",
    ],
)
def test_url_passwords_that_look_like_ports_are_redacted(url: str) -> None:
    assert "[REDACTED:url-credentials]@" in str(RedactionPolicy().prepare(url).value)


class Rooted:
    def __init__(self, root: str) -> None:
        functools.update_wrapper(self, read)
        self.root = root

    def __call__(self, name: str) -> str:
        return f"{self.root}/{name}"


def test_wrapper_instance_state_is_not_dropped(tmp_path: Path) -> None:
    with Recorder("s", directory=tmp_path) as rec:
        rec.wrap(Rooted("prod"), tool="t", operation="read")("x")
    with pytest.raises(ReplayMismatchError), Replayer("s", directory=tmp_path) as replayer:
        replayer.wrap(Rooted("staging"), tool="t", operation="read")("x")


def test_refusing_a_cancelled_call_marks_the_report(tmp_path: Path) -> None:
    def interrupted(key: str) -> str:
        raise KeyboardInterrupt

    with Recorder("s", directory=tmp_path) as rec, contextlib.suppress(KeyboardInterrupt):
        rec.wrap(interrupted, tool="t", operation="run")("k")
    with Replayer("s", directory=tmp_path) as replayer, contextlib.suppress(ReplayError):
        replayer.wrap(interrupted, tool="t", operation="run")("k")
    assert not replayer.report().ok


class Passthrough:
    def __init__(self, fn: Callable[..., str]) -> None:
        functools.update_wrapper(self, fn)
        self.fn = fn

    def __call__(self, *args: str) -> str:
        return self.fn(*args)


class Counting(Passthrough):
    """A decorator with its own state and a repr that does not name what it wraps."""

    def __init__(self, fn: Callable[..., str], label: str = "same") -> None:
        super().__init__(fn)
        self.label = label

    def __repr__(self) -> str:
        return f"Counting({self.label!r})"


def test_a_pass_through_decorator_object_stays_replayable(tmp_path: Path) -> None:
    with Recorder("s", directory=tmp_path) as rec:
        rec.wrap(Passthrough(read), tool="t", operation="read")("x")
    with Replayer("s", directory=tmp_path) as replayer:
        assert replayer.wrap(Passthrough(read), tool="t", operation="read")("x") == "x/x"


@pytest.mark.parametrize("decorator", [Passthrough, Counting])
def test_a_decorator_object_keeps_the_method_owner(
    tmp_path: Path, decorator: type[Passthrough]
) -> None:
    with Recorder("s", directory=tmp_path) as rec:
        rec.wrap(decorator(Store("prod").read), tool="t", operation="read")("x")
    with Replayer("s", directory=tmp_path) as same:
        call = same.wrap(decorator(Store("prod").read), tool="t", operation="read")
        assert call("x") == "prod/x"
    with pytest.raises(ReplayMismatchError), Replayer("s", directory=tmp_path) as other:
        other.wrap(decorator(Store("staging").read), tool="t", operation="read")("x")


def marked(name: str) -> str:
    return name


marked.is_tool = True  # type: ignore[attr-defined]


class Forwarding(Passthrough):
    def __init__(self, fn: Callable[..., str]) -> None:
        functools.update_wrapper(self, fn)
        self.func = fn

    def __call__(self, *args: str) -> str:
        return self.func(*args)


@pytest.mark.parametrize(
    "make",
    [
        lambda: Passthrough(marked),
        lambda: Passthrough(functools.lru_cache(marked)),
        lambda: Forwarding(Passthrough(marked)),
        lambda: functools.lru_cache(marked),
    ],
    ids=["function-attribute", "over-lru-cache", "stacked", "lru-cache"],
)
def test_attributes_copied_from_the_wrapped_callable_are_not_state(
    tmp_path: Path, make: Callable[[], Callable[[str], str]]
) -> None:
    with Recorder("s", directory=tmp_path) as rec:
        rec.wrap(make(), tool="t", operation="read")("x")
    with Replayer("s", directory=tmp_path) as replayer:
        assert replayer.wrap(make(), tool="t", operation="read")("x") == "x"


class CachedCall(Passthrough):
    def __init__(self, root: str) -> None:
        functools.update_wrapper(self, read)
        self.root = root

    @functools.lru_cache  # noqa: B019 - the shape under test
    def __call__(self, *args: str) -> str:
        return f"{self.root}/{args[0]}"


def test_state_behind_a_cached_call_method_is_not_dropped(tmp_path: Path) -> None:
    with Recorder("s", directory=tmp_path) as rec:
        rec.wrap(CachedCall("prod"), tool="t", operation="read")("x")
    with pytest.raises(ReplayMismatchError), Replayer("s", directory=tmp_path) as replayer:
        replayer.wrap(CachedCall("staging"), tool="t", operation="read")("x")
