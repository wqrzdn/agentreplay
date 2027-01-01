"""Replay must hand the agent the same types the real tool returned."""

from __future__ import annotations

import asyncio
import dataclasses
import datetime as dt
import decimal
import enum
import json
import math
import pathlib
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any, NamedTuple

import pytest
from pydantic import BaseModel

from agentreplay import Recorder, Replayer
from agentreplay.importer import import_transcript
from agentreplay.redact import CustomRule, RedactionPolicy

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))


class Colour(enum.Enum):
    RED = "red"


class Model(BaseModel):
    name: str


@dataclasses.dataclass(frozen=True)
class Point:
    x: int


class Plain:
    def __repr__(self) -> str:
        return "Plain()"


class Result(NamedTuple):
    code: int
    out: bytes


def record_and_replay(directory: Path, value: object, **options: Any) -> Any:
    def produce() -> object:
        return value

    with Recorder("s", directory=directory, **options) as rec:
        rec.wrap(produce, tool="t")()
    with Replayer("s", directory=directory, **options) as rep:
        return rep.wrap(produce, tool="t")()


def assert_same(actual: object, expected: object) -> None:
    assert type(actual) is type(expected)
    if isinstance(expected, dict):
        assert isinstance(actual, dict)
        assert actual.keys() == expected.keys()
        for key, item in expected.items():
            assert_same(actual[key], item)
    elif isinstance(expected, list | tuple):
        assert isinstance(actual, list | tuple)
        assert len(actual) == len(expected)
        for got, want in zip(actual, expected, strict=True):
            assert_same(got, want)
    elif isinstance(expected, float) and math.isnan(expected):
        assert isinstance(actual, float)
        assert math.isnan(actual)
    else:
        assert actual == expected


@pytest.mark.parametrize(
    "value",
    [
        b"\x00\xffabc",
        bytearray(b"\x00\x01"),
        (1, "a", (2,)),
        {1, 2},
        frozenset({"a", "b"}),
        dt.datetime(2026, 3, 1, 12, 30, 5, 17, tzinfo=IST),
        dt.datetime(2026, 3, 1, 12, 30),
        decimal.Decimal("10.500"),
        uuid.UUID("12345678-1234-5678-1234-567812345678"),
        pathlib.Path("a/b.txt"),
        math.nan,
        {1: "one", 2: b"two"},
        {"outer": [(b"x", {3})]},
    ],
    ids=repr,
)
def test_replay_returns_the_recorded_type(tmp_path: Path, value: object) -> None:
    assert_same(record_and_replay(tmp_path, value), value)


def test_async_replay_returns_the_recorded_type(tmp_path: Path) -> None:
    async def fetch() -> tuple[bytes, set[int]]:
        return b"x", {1}

    async def run(session: Recorder | Replayer) -> object:
        return await session.wrap(fetch, tool="t")()

    with Recorder("s", directory=tmp_path) as rec:
        live = asyncio.run(run(rec))
    with Replayer("s", directory=tmp_path) as rep:
        assert_same(asyncio.run(run(rep)), live)


def test_namedtuple_keeps_field_names(tmp_path: Path) -> None:
    replayed = record_and_replay(tmp_path, Result(2, b"boom"))

    assert replayed == (2, b"boom")
    assert (replayed.code, replayed.out) == (2, b"boom")


def test_replayed_values_match_when_passed_to_the_next_call(tmp_path: Path) -> None:
    def load() -> tuple[object, ...]:
        return b"raw", Result(0, b"ok"), {1: decimal.Decimal("2")}

    def save(data: object) -> str:
        return "saved"

    def agent(session: Recorder | Replayer) -> str:
        data = session.wrap(load, tool="t")()
        return session.wrap(save, tool="t")(data)

    with Recorder("s", directory=tmp_path) as rec:
        agent(rec)
    with Replayer("s", directory=tmp_path) as rep:
        assert agent(rep) == "saved"


@pytest.mark.parametrize(
    ("value", "tag"),
    [
        (Colour.RED, "enum"),
        (Model(name="a"), "model"),
        (Point(1), "dataclass"),
        (Plain(), "object"),
    ],
    ids=["enum", "model", "dataclass", "object"],
)
def test_class_instances_come_back_as_tagged_dicts(tmp_path: Path, value: object, tag: str) -> None:
    replayed = record_and_replay(tmp_path, value)

    assert type(replayed) is dict
    assert replayed["__agentreplay__"] == tag
    assert replayed["class"].endswith(type(value).__qualname__)


@pytest.mark.parametrize(
    ("value", "tag"),
    [({Colour.RED}, "set"), (frozenset({Point(1)}), "frozenset"), ({Colour.RED: 1}, "dict")],
    ids=["set", "frozenset", "dict"],
)
def test_container_that_cannot_hold_tagged_dicts_stays_tagged(
    tmp_path: Path, value: object, tag: str
) -> None:
    assert record_and_replay(tmp_path, value)["__agentreplay__"] == tag


def test_redacted_values_stay_markers(tmp_path: Path) -> None:
    token = "ghp_" + "a" * 36
    value = {"password": b"hunter2", "log": f"used {token}".encode(), "pair": (token, 1)}

    replayed = record_and_replay(tmp_path, value)

    assert replayed == {
        "password": "[REDACTED:key:*password*]",
        "log": b"used [REDACTED:github-token]",
        "pair": ("[REDACTED:github-token]", 1),
    }


def test_redacted_set_members_are_not_merged(tmp_path: Path) -> None:
    value = {"ghp_" + "a" * 36, "ghp_" + "b" * 36}

    replayed = record_and_replay(tmp_path, value)

    assert replayed == {"__agentreplay__": "set", "value": ["[REDACTED:github-token]"] * 2}


@pytest.mark.parametrize(
    "value",
    [
        b"secret",
        decimal.Decimal("1.5"),
        uuid.UUID(int=1),
        dt.datetime(2026, 1, 1),
        math.inf,
        (1, 2),
    ],
    ids=repr,
)
def test_payload_replaced_by_a_custom_rule_replays_as_the_marker(
    tmp_path: Path, value: object
) -> None:
    policy = RedactionPolicy(
        custom_rules=(CustomRule("payload", lambda path, _: path[-1:] == ("value",)),)
    )

    assert record_and_replay(tmp_path, value, policy=policy) == "[REDACTED:payload]"


@pytest.mark.parametrize(
    ("value", "rule"),
    [
        (decimal.Decimal("123456"), lambda path, item: item == "123456"),
        (dt.timedelta(days=123456), lambda path, item: item == 123456),
    ],
    ids=["decimal", "timedelta"],
)
def test_undecodable_redacted_value_does_not_break_replay(
    tmp_path: Path, value: object, rule: Callable[..., bool]
) -> None:
    policy = RedactionPolicy(custom_rules=(CustomRule("number", rule),))

    assert "[REDACTED:number]" in json.dumps(record_and_replay(tmp_path, value, policy=policy))


def test_imported_output_that_looks_like_a_tag_is_replayed_as_data(tmp_path: Path) -> None:
    output = {"__agentreplay__": "bytes", "value": "aGk="}
    source = tmp_path / "calls.json"
    source.write_text(
        json.dumps([{"tool": "t", "operation": "produce", "input": {}, "output": output}]),
        encoding="utf-8",
    )
    report = import_transcript(source, tmp_path, session_id="s")

    def produce() -> object:
        raise AssertionError("replay must not call the tool")

    with Replayer(report.session_id, directory=tmp_path) as rep:
        assert rep.wrap(produce, tool="t")() == output
