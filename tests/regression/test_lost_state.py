"""State that an encoded input leaves out must make replay refuse, never answer."""

from __future__ import annotations

import asyncio
import dataclasses
import functools
import types
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel, Field, PrivateAttr, RootModel

from agentreplay.errors import RedactionError, ReplayMismatchError
from agentreplay.recorder import Recorder
from agentreplay.redact import CustomRule, RedactionPolicy
from agentreplay.replayer import Replayer
from agentreplay.verifier import VerifyStatus, verify_session


def read(root: str, name: str = "x") -> str:
    return f"{root}/{name}"


def plain(name: str) -> str:
    return name


def passthrough(fn: Callable[..., Any]) -> Callable[..., Any]:
    @functools.wraps(fn)
    def inner(*args: Any, **kwargs: Any) -> Any:
        return fn(*args, **kwargs)

    return inner


class Tool:
    """Defines ``__get__`` so that it also works as a method decorator."""

    def __init__(self, root: str) -> None:
        self.root = root

    def __call__(self, name: str) -> str:
        return f"{self.root}/{name}"

    def __get__(self, obj: object, owner: type | None = None) -> object:
        return self if obj is None else types.MethodType(self, obj)


class ShownTool(Tool):
    def __repr__(self) -> str:
        return f"ShownTool({self.root!r})"


class WrappingTool(Tool):
    def __init__(self, root: str) -> None:
        super().__init__(root)
        functools.update_wrapper(self, plain)


class SlotTool:
    __slots__ = ("__dict__", "root")

    def __init__(self, root: str) -> None:
        self.root = root
        functools.update_wrapper(self, plain)

    def __call__(self, name: str) -> str:
        return f"{self.root}/{name}"


class WrappedSlotTool:
    __slots__ = ("__wrapped__", "root")

    def __init__(self, root: str) -> None:
        self.root = root
        self.__wrapped__ = plain

    def __call__(self, name: str) -> str:
        return f"{self.root}/{name}"


class DunderTool:
    def __init__(self, root: str) -> None:
        functools.update_wrapper(self, plain)
        self.__root__ = root

    def __call__(self, name: str) -> str:
        return f"{self.__root__}/{name}"


class MethodTool(ShownTool):
    def __call__(self, host: object, name: str) -> str:  # type: ignore[override]
        return f"{self.root}/{name}"


def decorated_method(root: str) -> Callable[..., str]:
    class Host:
        def __repr__(self) -> str:
            return "Host()"

    return types.MethodType(MethodTool(root), Host())


TOOLS: dict[str, Callable[[str], Callable[..., str]]] = {
    "get": Tool,
    "get-with-repr": ShownTool,
    "get-wrapping": WrappingTool,
    "partial-of-get": lambda root: functools.partial(Tool(root)),
    "slots": SlotTool,
    "wrapped-in-slots": WrappedSlotTool,
    "dunder-attribute": DunderTool,
    "wraps-over-partial": lambda root: passthrough(functools.partial(read, root)),
    "lru-cache-over-partial": lambda root: functools.lru_cache(functools.partial(read, root)),
    "method-of-decorator-object": decorated_method,
}


@pytest.mark.parametrize("make", TOOLS.values(), ids=TOOLS.keys())
def test_tool_state_is_never_ignored(tmp_path: Path, make: Callable[[str], Any]) -> None:
    with Recorder("s", directory=tmp_path) as rec:
        assert rec.wrap(make("prod"), tool="t", operation="o")("x") == "prod/x"
    with pytest.raises(ReplayMismatchError), Replayer("s", directory=tmp_path) as replayer:
        replayer.wrap(make("staging"), tool="t", operation="o")("x")


@pytest.mark.parametrize(
    "name",
    [
        "get-with-repr",
        "wraps-over-partial",
        "lru-cache-over-partial",
        "method-of-decorator-object",
    ],
)
def test_identifiable_tool_state_still_replays(tmp_path: Path, name: str) -> None:
    for cls in (Recorder, Replayer):
        with cls("s", directory=tmp_path) as session:
            assert session.wrap(TOOLS[name]("prod"), tool="t", operation="o")("x") == "prod/x"


def test_wrapped_partial_arguments_are_redacted_by_name(tmp_path: Path) -> None:
    def login(password: str, name: str) -> str:
        return name

    with Recorder("s", directory=tmp_path) as rec:
        call = passthrough(functools.partial(login, "hunter2"))
        rec.wrap(call, tool="t", operation="o")("x")
    assert b"hunter2" not in rec.path.read_bytes()


class AsyncTool(ShownTool):
    async def __call__(self, name: str) -> str:  # type: ignore[override]
        return f"{self.root}/{name}"


class AsyncMethodTool(ShownTool):
    async def __call__(self, host: object, name: str) -> str:  # type: ignore[override]
        return f"{self.root}/{name}"


@pytest.mark.parametrize(
    "make",
    [lambda: AsyncTool("prod"), lambda: types.MethodType(AsyncMethodTool("prod"), "host")],
    ids=["object", "bound-to-instance"],
)
def test_async_callable_with_get_records_the_awaited_result(
    tmp_path: Path, make: Callable[[], Any]
) -> None:
    for cls in (Recorder, Replayer):
        with cls("s", directory=tmp_path) as session:
            call = session.wrap(make(), tool="t", operation="o")
            assert asyncio.run(call("x")) == "prod/x"


class Shape(BaseModel):
    name: str = "s"


class Circle(Shape):
    r: int


class Square(Shape):
    r: int


class Request(BaseModel):
    shape: Shape


class Requests(BaseModel):
    shapes: list[Shape]
    by_name: dict[str, Shape] = {}


class Either(BaseModel):
    shape: Circle | Square


class Anything(BaseModel):
    shape: Any


class Private(BaseModel):
    _root: str = PrivateAttr("")


class Hidden(BaseModel):
    text: str = Field(exclude=True)


@dataclasses.dataclass
class Holder:
    inner: Hidden


class Outer(BaseModel):
    holder: Holder


class Roots(RootModel[list[Shape]]):
    pass


@dataclasses.dataclass
class Client:
    name: str
    root: dataclasses.InitVar[str]

    def __post_init__(self, root: str) -> None:
        self.hidden = root


def private(root: str) -> Private:
    model = Private()
    model._root = root
    return model


PAIRS: dict[str, tuple[object, object]] = {
    "subclass-field": (Request(shape=Circle(r=1)), Request(shape=Circle(r=2))),
    "subclass": (Request(shape=Circle(r=1)), Request(shape=Shape())),
    "list": (Requests(shapes=[Circle(r=1)]), Requests(shapes=[Circle(r=2)])),
    "dict": (
        Requests(shapes=[], by_name={"a": Circle(r=1)}),
        Requests(shapes=[], by_name={"a": Circle(r=2)}),
    ),
    "root-model": (Roots([Circle(r=1)]), Roots([Circle(r=2)])),
    "union-member": (Either(shape=Circle(r=1)), Either(shape=Square(r=1))),
    "any-member": (Anything(shape=Circle(r=1)), Anything(shape=Square(r=1))),
    "private-attribute": (private("a"), private("b")),
    "private-attribute-and-default": (private("a"), private("")),
    "excluded-inside-dataclass": (
        Outer(holder=Holder(Hidden(text="a"))),
        Outer(holder=Holder(Hidden(text="b"))),
    ),
    "dataclass-extra-attribute": (Client("c", "a"), Client("c", "b")),
}


@pytest.mark.parametrize("pair", PAIRS.values(), ids=PAIRS.keys())
def test_different_inputs_never_share_an_answer(
    tmp_path: Path, pair: tuple[object, object]
) -> None:
    with Recorder("s", directory=tmp_path) as rec:
        rec.wrap(lambda value: "first", tool="t", operation="o")(pair[0])
    with pytest.raises(ReplayMismatchError), Replayer("s", directory=tmp_path) as replayer:
        replayer.wrap(lambda value: "first", tool="t", operation="o")(pair[1])


@dataclasses.dataclass
class Cached:
    size: int

    @functools.cached_property
    def double(self) -> int:
        return self.size * 2


class Named(BaseModel):
    inner: Circle
    items: list[Circle]
    _cache: dict[str, int] = PrivateAttr(default={})


def cached() -> Cached:
    value = Cached(2)
    assert value.double == 4
    return value


@pytest.mark.parametrize(
    "make",
    [lambda: Named(inner=Circle(r=1), items=[Circle(r=2)]), lambda: Request(shape=Shape()), cached],
    ids=["nested-models", "declared-type", "cached-property"],
)
def test_complete_inputs_still_replay(tmp_path: Path, make: Callable[[], object]) -> None:
    for cls in (Recorder, Replayer):
        with cls("s", directory=tmp_path) as session:
            call = session.wrap(lambda value: "ok", tool="t", operation="o")
            assert call(make()) == "ok"


def test_values_the_dump_leaves_out_are_not_written(tmp_path: Path) -> None:
    with Recorder("s", directory=tmp_path) as rec:
        call = rec.wrap(lambda value: "ok", tool="t", operation="o")
        call(private("hidden-one"))
        call(Outer(holder=Holder(Hidden(text="hidden-two"))))
        call(Client("c", "hidden-three"))
    assert b"hidden-" not in rec.path.read_bytes()


class UnprintableError(Exception):
    def __str__(self) -> str:
        raise ValueError("no text")


def test_an_error_without_text_stays_in_the_log(tmp_path: Path) -> None:
    def flaky(fail: bool) -> str:
        raise UnprintableError

    with Recorder("s", directory=tmp_path) as rec, pytest.raises(UnprintableError):
        rec.wrap(flaky, tool="t", operation="o")(True)
    report = verify_session(rec.path)
    assert (report.status, report.tool_calls) == (VerifyStatus.OK, 1)


def test_a_call_that_cannot_be_logged_leaves_the_session_incomplete(tmp_path: Path) -> None:
    def broken(path: tuple[str | int, ...], value: object) -> bool:
        if value == "boom":
            raise KeyError("rule bug")
        return False

    def fail() -> None:
        raise RuntimeError("boom")

    policy = RedactionPolicy(custom_rules=[CustomRule("broken", broken)])
    with Recorder("s", directory=tmp_path, policy=policy) as rec, pytest.raises(RedactionError):
        rec.wrap(fail, tool="t", operation="o")()
    assert verify_session(rec.path).status is VerifyStatus.INCOMPLETE
