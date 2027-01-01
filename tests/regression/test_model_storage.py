"""What Pydantic models, iterators and zoned times leave in the log, and what replay accepts."""

from __future__ import annotations

import collections
import configparser
import dataclasses
import datetime as dt
import enum
import functools
from collections.abc import Callable, Iterable, Iterator, Mapping
from pathlib import Path
from typing import Annotated, Any, Generic, TypeVar
from zoneinfo import ZoneInfo

import pydantic.dataclasses
import pytest
from pydantic import (
    AliasChoices,
    AliasPath,
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    RootModel,
    model_serializer,
)
from typing_extensions import TypedDict

from agentreplay.canonical import decode, encode
from agentreplay.errors import CanonicalizationError, ReplayMismatchError
from agentreplay.recorder import Recorder
from agentreplay.redact import RedactionPolicy
from agentreplay.replayer import Replayer

T = TypeVar("T")


class Headers(BaseModel):
    model_config = ConfigDict(serialize_by_alias=True, populate_by_name=True)
    auth: str = Field(alias="Authorization")


class Extra(BaseModel):
    model_config = ConfigDict(extra="allow")
    auth: str = Field(serialization_alias="Authorization")


class Choices(BaseModel):
    auth: str = Field(validation_alias=AliasChoices("a", "Authorization"))


@pydantic.dataclasses.dataclass
class Aliased:
    auth: str = Field(alias="Authorization")


@pydantic.dataclasses.dataclass
class Excluding:
    pin: str = Field(exclude=True)


@pydantic.dataclasses.dataclass
class Masking:
    pin: str

    @pydantic.field_serializer("pin")
    def mask(self, value: str) -> str:
        return "***"


class Dated(BaseModel):
    pin: str = Field(exclude=True)


class ExcludingChild(Excluding):
    """Not decorated, so Pydantic does not treat it as a dataclass of its own."""


class Nested(BaseModel):
    pw: str = Field(validation_alias=AliasPath("login", "password"))


class Header(str, enum.Enum):  # noqa: UP042 - str() of a member differs from StrEnum
    AUTH = "Authorization"
    TYPE = "Content-Type"


class Shortened(BaseModel):
    items: list[Aliased]

    @pydantic.field_serializer("items", mode="wrap")
    def shorten(self, value: list[Aliased], handler: Callable[[Any], Any]) -> Any:
        return handler(value[:1])


class ForcedAlias(BaseModel):
    password: str = Field(alias="pw")

    def model_dump(self, **kwargs: Any) -> dict[str, Any]:
        return super().model_dump(**{**kwargs, "by_alias": True})


SECRETS: dict[str, Callable[[], object]] = {
    "alias": lambda: Headers(auth="hunter2"),
    "alias-nested": lambda: [{"a": Headers(auth="hunter2")}],
    "alias-with-tagged-keys": lambda: Extra.model_validate(
        {"auth": "hunter2", "__agentreplay__": 1}
    ),
    "alias-choices": lambda: Choices.model_validate({"a": "hunter2"}),
    "alias-on-dataclass": lambda: Aliased(Authorization="hunter2"),  # type: ignore[call-arg]
    "excluded-on-dataclass": lambda: Excluding(pin="hunter2"),
    "excluded-on-undecorated-subclass": lambda: ExcludingChild(pin="hunter2"),
    "alias-path": lambda: Nested.model_validate({"login": {"password": "hunter2"}}),
    "forced-alias": lambda: ForcedAlias(pw="hunter2"),
    "text-enum-key": lambda: {Header.AUTH: "hunter2"},
    "alias-in-shortened-list": lambda: Shortened(
        items=[Aliased(Authorization="hunter2")] * 2  # type: ignore[call-arg]
    ),
    "masked-on-dataclass": lambda: Masking(pin="hunter2"),
    "excluded-in-deque": lambda: collections.deque([Dated(pin="hunter2")]),
}


@pytest.mark.parametrize("make", SECRETS.values(), ids=SECRETS.keys())
def test_withheld_values_never_reach_disk(tmp_path: Path, make: Callable[[], object]) -> None:
    with Recorder("s", directory=tmp_path) as rec:
        rec.wrap(lambda value: value, tool="t", operation="o")(make())
    assert b"hunter2" not in rec.path.read_bytes()


@pytest.mark.skipif(not hasattr(functools, "Placeholder"), reason="needs Python 3.14")
def test_partial_placeholder_binds_arguments_to_the_right_names(tmp_path: Path) -> None:
    def login(password: str, host: str) -> str:
        return host

    gap = functools.Placeholder  # type: ignore[attr-defined]
    with Recorder("s", directory=tmp_path) as rec:
        call = rec.wrap(functools.partial(login, gap, "h"), tool="t", operation="o")
        assert call("hunter2") == "h"
    assert b"hunter2" not in rec.path.read_bytes()


class Lookup(BaseModel):
    ids: Iterable[int]


class Shape(BaseModel):
    name: str = "s"


class Circle(Shape):
    r: int


class Shapes(BaseModel):
    queue: collections.deque[Shape]


class DbRef(BaseModel):
    host: str
    name: str = "db"

    @model_serializer
    def to_name(self) -> str:
        return self.name


@pydantic.dataclasses.dataclass
class DbClient:
    host: str
    name: str = "db"

    @model_serializer
    def to_name(self) -> str:
        return self.name


class Session(BaseModel):
    client: DbClient


class Anything(BaseModel):
    value: Any


class MultiItems(dict[str, str]):
    """Shaped like httpx and Starlette: ``items()`` gives one value for each key."""

    def __init__(self, *pairs: tuple[str, str]) -> None:
        super().__init__(pairs)
        self.pairs = list(pairs)

    def multi_items(self) -> list[tuple[str, str]]:
        return self.pairs


class GetList(MultiItems):
    """Shaped like Werkzeug and Django."""

    multi_items = None  # type: ignore[assignment]

    def getlist(self, key: str) -> list[str]:
        return [v for k, v in self.pairs if k == key]


class Repeating(Mapping[str, str]):
    """Shaped like multidict: iteration repeats a key."""

    def __init__(self, *pairs: tuple[str, str]) -> None:
        self.pairs = pairs

    def __getitem__(self, key: str) -> str:
        return next(v for k, v in self.pairs if k == key)

    def __iter__(self) -> Iterator[str]:
        return (k for k, _ in self.pairs)

    def __len__(self) -> int:
        return len(self.pairs)

    def items(self) -> Any:
        return list(self.pairs)


class RepeatingGetList(Repeating):
    """Shaped like Starlette's ``Headers``."""

    def getlist(self, key: str) -> list[str]:
        return [v for k, v in self.pairs if k == key]


MULTI: list[type[Any]] = [MultiItems, GetList, Repeating, RepeatingGetList]


def test_each_repeated_pair_is_stored_once() -> None:
    encoded = encode(RepeatingGetList(("a", "1"), ("a", "2"))).value
    assert encoded == {"__agentreplay__": "multidict", "value": [["a", "1"], ["a", "2"]]}


@pytest.mark.parametrize("cls", MULTI)
@pytest.mark.parametrize("wrap", [lambda m: m, lambda m: Anything(value=m)], ids=["bare", "model"])
def test_repeated_keys_are_part_of_the_identity(
    tmp_path: Path, cls: type[Any], wrap: Callable[[Any], Any]
) -> None:
    with Recorder("s", directory=tmp_path) as rec:
        call = rec.wrap(lambda value: "first", tool="t", operation="o")
        call(wrap(cls(("label", "bug"), ("label", "urgent"), ("label", "last"))))
    for other in (("wontfix", "bug"), ("urgent", "bug")):
        value = wrap(cls(*(("label", v) for v in other), ("label", "last")))
        with pytest.raises(ReplayMismatchError), Replayer("s", directory=tmp_path) as replayer:
            replayer.wrap(lambda value: "first", tool="t", operation="o")(value)


@pytest.mark.parametrize("cls", MULTI)
def test_repeated_keys_are_stored_redacted_and_replayed(cls: type[Any]) -> None:
    prepared = RedactionPolicy().prepare(
        cls(("Link", "p2"), ("password", "hunter2"), ("password", "hunter3"), ("Link", "p1"))
    )
    assert "hunter" not in str(prepared.value)
    assert str(prepared.value).index("p2") < str(prepared.value).index("p1")
    assert decode(prepared.value) == prepared.value
    assert decode(encode(cls(("a", "1"), ("b", "2"))).value) == {"a": "1", "b": "2"}


def test_input_nested_too_deeply_is_refused_before_the_tool_runs(tmp_path: Path) -> None:
    value: list[Any] = []
    for _ in range(300):
        value = [value]
    ran: list[int] = []
    with Recorder("s", directory=tmp_path) as rec, pytest.raises(CanonicalizationError):
        rec.wrap(lambda value: ran.append(1), tool="t", operation="o")(value)
    assert ran == []


class Hosts(RootModel[list[str]]):
    @model_serializer
    def to_count(self) -> str:
        return f"{len(self.root)} hosts"


class Issue(BaseModel):
    """``author`` is a field, and also part of where another field is read from."""

    model_config = ConfigDict(extra="allow")
    author: str = Field(validation_alias=AliasPath("author", "login"))
    author_token: str = Field(validation_alias=AliasPath("author", "token"))
    repo_token: str = Field(default="", validation_alias=AliasPath("repo", "token"))


class Swapped(BaseModel):
    id: str = Field(alias="requestId")
    token_id: str = Field(alias="id")


def issue(login: str, repo: str = "r") -> Issue:
    return Issue.model_validate({"author": {"login": login, "token": "x"}, "repo": repo})


class AttrDict(dict[str, Any]):
    __getattr__ = dict.__getitem__


def config(hosts: str) -> configparser.ConfigParser:
    parser = configparser.ConfigParser(converters={"list": lambda text: text.split(",")})
    parser.read_dict({"db": {"hosts": hosts}})
    return parser


class Typed(BaseModel):
    kind: type

    @pydantic.field_serializer("kind")
    def show(self, value: type) -> dict[str, str]:
        return {"kind": value.__name__}


class Tenant(TypedDict):
    name: str
    tenant: Annotated[str, Field(exclude=True)]


class Scoped(BaseModel):
    scope: Tenant


class PrivateRoot(RootModel[int]):
    _owner: str = PrivateAttr("")


class Unequal:
    """Has no truth value when compared, like an array."""

    def __eq__(self, other: object) -> bool:
        raise ValueError("ambiguous")

    __hash__ = None  # type: ignore[assignment]


class Odd(BaseModel):
    _data: Any = PrivateAttr(default=Unequal())


class Label(str):
    __slots__ = ()

    def __str__(self) -> str:
        return "label"


def private_root(owner: str) -> PrivateRoot:
    model = PrivateRoot(1)
    model._owner = owner
    return model


PAIRS: dict[str, tuple[object, object]] = {
    "iterable-field": (Lookup(ids=[1]), Lookup(ids=[2])),
    "time-zone": (
        dt.time(9, tzinfo=ZoneInfo("Europe/Berlin")),
        dt.time(9, tzinfo=ZoneInfo("America/New_York")),
    ),
    "time-zone-and-naive": (dt.time(9, tzinfo=ZoneInfo("Europe/Berlin")), dt.time(9)),
    "deque-in-model": (Shapes(queue=[Circle(r=1)]), Shapes(queue=[Circle(r=2)])),  # type: ignore[arg-type]
    "serializer-returning-text": (DbRef(host="prod"), DbRef(host="staging")),
    "dataclass-serializer": (DbClient("prod"), DbClient("staging")),
    "nested-dataclass-serializer": (
        Session(client=DbClient("prod")),
        Session(client=DbClient("staging")),
    ),
    "root-model-serializer": (Hosts(["prod"]), Hosts(["staging"])),
    "alias-names-a-sibling": (issue("alice"), issue("bob")),
    "alias-names-an-extra": (issue("alice", "a"), issue("alice", "b")),
    "swapped-aliases": (
        Swapped(requestId="1", id="t"),  # type: ignore[call-arg]
        Swapped(requestId="2", id="t"),  # type: ignore[call-arg]
    ),
    "converter-section": (config("a,b")["db"], config("a, b")["db"]),
    "text-subclass": (Label("a"), Label("b")),
    "excluded-typed-dict-key": (
        Scoped(scope={"name": "n", "tenant": "a"}),
        Scoped(scope={"name": "n", "tenant": "b"}),
    ),
    "private-on-root-model": (private_root("a"), private_root("b")),
    "private-without-equality": (Odd(), Odd()),
}


@pytest.mark.parametrize("pair", PAIRS.values(), ids=PAIRS.keys())
def test_different_inputs_never_share_an_answer(
    tmp_path: Path, pair: tuple[object, object]
) -> None:
    with Recorder("s", directory=tmp_path) as rec:
        rec.wrap(lambda value: "first", tool="t", operation="o")(pair[0])
    with pytest.raises(ReplayMismatchError), Replayer("s", directory=tmp_path) as replayer:
        replayer.wrap(lambda value: "first", tool="t", operation="o")(pair[1])


class Caching(BaseModel):
    _cache: dict[str, int] = PrivateAttr(default_factory=dict)


@dataclasses.dataclass
class Box(Generic[T]):
    item: T


@dataclasses.dataclass
class Unset:
    name: str
    late: int = dataclasses.field(init=False)


@pytest.mark.parametrize(
    "make",
    [
        Caching,
        lambda: Box[int](1),
        lambda: Unset("a"),
        lambda: Headers(auth="x"),
        lambda: collections.deque([1, 2], maxlen=3),
        lambda: Headers,
        lambda: Anything(value=Box),
        lambda: Typed(kind=Box),
        lambda: AttrDict(a=1),
        lambda: config("a"),
        lambda: {"postgres://app:hunter2@db/x": "up"},
        lambda: dt.time(9, tzinfo=ZoneInfo("Europe/Berlin")),
    ],
    ids=[
        "private-factory",
        "generic-dataclass",
        "unset-field",
        "alias",
        "deque",
        "model-class",
        "dataclass-class-in-model",
        "serialized-dataclass-class",
        "attribute-dict",
        "config-parser",
        "secret-in-key",
        "zoned-time",
    ],
)
def test_ordinary_inputs_still_replay(tmp_path: Path, make: Callable[[], object]) -> None:
    for cls in (Recorder, Replayer):
        with cls("s", directory=tmp_path) as session:
            call = session.wrap(lambda value: "ok", tool="t", operation="o")
            assert call(make()) == "ok"


def test_deque_is_restored() -> None:
    value = collections.deque([1, (2, 3)], maxlen=5)
    restored = decode(encode(value).value)
    assert restored == value
    assert isinstance(restored, collections.deque)
    assert restored.maxlen == 5


def test_a_model_pydantic_cannot_dump_gives_a_clear_error() -> None:
    class Point(BaseModel, frozen=True):
        x: int

    class Points(BaseModel):
        points: set[Point]

    with pytest.raises(CanonicalizationError, match="Points"):
        encode(Points(points={Point(x=1)}))


def test_an_attribute_that_replaces_a_copied_one_is_state(tmp_path: Path) -> None:
    def base(name: str) -> str:
        return name

    base.root = "base"  # type: ignore[attr-defined]

    class Override:
        def __init__(self, root: str) -> None:
            functools.update_wrapper(self, base)
            self.root = root

        def __call__(self, name: str) -> str:
            return f"{self.root}/{name}"

    with Recorder("s", directory=tmp_path) as rec:
        rec.wrap(Override("prod"), tool="t", operation="o")("x")
    with pytest.raises(ReplayMismatchError), Replayer("s", directory=tmp_path) as replayer:
        replayer.wrap(Override("staging"), tool="t", operation="o")("x")


def test_text_enum_keys_are_replayed_as_their_values() -> None:
    restored = decode(encode({Header.TYPE: "json"}).value)
    assert restored == {"Content-Type": "json"}


def test_recording_does_not_call_a_users_default_factory(tmp_path: Path) -> None:
    calls: list[int] = []

    class Connected(BaseModel):
        _connection: Any = PrivateAttr(default_factory=lambda: calls.append(1))

    with Recorder("s", directory=tmp_path) as rec:
        rec.wrap(lambda value: None, tool="t", operation="o")(Connected())
    assert len(calls) == 1
