"""Canonical JSON, the type-tagged fallback and call identity."""

from __future__ import annotations

import dataclasses
import datetime as dt
import decimal
import enum
import hashlib
import math
import pathlib
import uuid
from collections import OrderedDict
from typing import Any

import pytest
from pydantic import BaseModel, JsonValue

from agentreplay.canonical import (
    TAG_KEY,
    canonical_bytes,
    canonical_json,
    decode,
    encode,
    identity_hash,
)
from agentreplay.errors import AgentReplayError, CanonicalizationError

# --------------------------------------------------------------------------- canonical_json


def test_canonical_form_is_sorted_and_compact() -> None:
    assert canonical_json({"b": 1, "a": [1, 2, {"d": None, "c": True}]}) == (
        '{"a":[1,2,{"c":true,"d":null}],"b":1}'
    )


def test_key_order_independence() -> None:
    a = {"path": "auth.py", "mode": "r", "opts": {"z": 1, "a": 2}}
    b = {"opts": {"a": 2, "z": 1}, "mode": "r", "path": "auth.py"}
    assert canonical_json(a) == canonical_json(b)
    assert identity_hash("fs", "read", a) == identity_hash("fs", "read", b)


def test_keys_sort_by_code_point_not_locale() -> None:
    assert canonical_json({"b": 0, "B": 0, "é": 0, "a": 0}) == '{"B":0,"a":0,"b":0,"é":0}'


def test_unicode_is_raw_utf8_and_stable() -> None:
    data = {"text": "héllo 世界 \U0001f600", "ü": "ß"}
    text = canonical_json(data)
    assert "\\u" not in text
    raw = canonical_bytes(data)
    assert raw == text.encode("utf-8")
    expected = (
        b'{"text":"h\xc3\xa9llo \xe4\xb8\x96\xe7\x95\x8c \xf0\x9f\x98\x80","\xc3\xbc":"\xc3\x9f"}'
    )
    assert raw == expected
    assert canonical_bytes(data) == raw  # repeated calls are byte-identical


def test_unicode_is_not_normalised() -> None:
    nfc, nfd = "café", "café"
    assert canonical_json(nfc) != canonical_json(nfd)
    assert identity_hash("fs", "read", {"p": nfc}) != identity_hash("fs", "read", {"p": nfd})


def test_control_characters_are_escaped() -> None:
    assert canonical_json("a\nb\t\x00") == '"a\\nb\\t\\u0000"'


@pytest.mark.parametrize("bad", [math.nan, math.inf, -math.inf])
def test_canonical_json_rejects_non_finite_floats(bad: float) -> None:
    with pytest.raises(CanonicalizationError, match="encode"):
        canonical_json({"x": [bad]})


@pytest.mark.parametrize(
    "bad",
    [
        {1: "int key"},
        (1, 2),
        {"k": {1, 2}},
        b"bytes",
        OrderedDict(a=1),
        {"lone": "\ud800"},
        {"\udcff": 1},
    ],
)
def test_canonical_json_rejects_values_outside_json_model(bad: Any) -> None:
    with pytest.raises(CanonicalizationError):
        canonical_json(bad)


def test_canonical_json_rejects_cycles() -> None:
    cyc: list[Any] = []
    cyc.append(cyc)
    with pytest.raises(CanonicalizationError, match="itself"):
        canonical_json(cyc)


def test_shared_non_cyclic_reference_is_fine() -> None:
    shared = [1]
    assert canonical_json([shared, shared]) == "[[1],[1]]"


def test_canonicalization_error_is_in_hierarchy() -> None:
    assert issubclass(CanonicalizationError, AgentReplayError)


def test_floats_use_shortest_round_trip_repr() -> None:
    assert canonical_json([0.1, 1.0, -0.0, 1e300]) == "[0.1,1.0,-0.0,1e+300]"


def test_int_and_float_are_distinct_identities() -> None:
    assert identity_hash("t", "o", {"n": 1}) != identity_hash("t", "o", {"n": 1.0})


# --------------------------------------------------------------------------- identity


def test_identity_is_sha256_hex_and_separates_fields() -> None:
    h = identity_hash("fs", "read", {"path": "auth.py"})
    assert len(h) == 64
    assert int(h, 16) >= 0
    assert h != identity_hash("fs", "read", {"path": "config.py"})
    assert h != identity_hash("fs", "write", {"path": "auth.py"})
    assert h != identity_hash("shell", "read", {"path": "auth.py"})
    # tool/operation boundaries cannot be shifted to forge a collision
    assert identity_hash("ab", "c", None) != identity_hash("a", "bc", None)


def test_identity_is_pinned() -> None:
    """Changing the identity layout silently would orphan every recorded session."""
    expected_payload = '{"input":{"path":"auth.py"},"operation":"read","tool":"fs","v":1}'
    expected = hashlib.sha256(expected_payload.encode()).hexdigest()
    assert identity_hash("fs", "read", {"path": "auth.py"}) == expected


def test_identity_requires_encoded_input() -> None:
    with pytest.raises(CanonicalizationError):
        identity_hash("fs", "read", {"data": b"raw"})  # type: ignore[dict-item]


# --------------------------------------------------------------------------- encode


def test_plain_json_passes_through_without_flags() -> None:
    value = {"a": [1, 2.5, "x", None, True], "b": {"c": "d"}}
    enc = encode(value)
    assert enc.value == value
    assert enc.is_plain_json
    assert enc.fallbacks == frozenset()


def test_json_subclasses_become_plain_json() -> None:
    class S(str):
        pass

    enc = encode(OrderedDict([("z", S("v")), ("a", 1)]))
    assert enc.is_plain_json
    assert type(enc.value) is dict
    canonical_json(enc.value)  # exact JSON types now


@pytest.mark.parametrize(
    ("value", "tag", "payload"),
    [
        (math.nan, "float", "nan"),
        (math.inf, "float", "inf"),
        (-math.inf, "float", "-inf"),
        (b"\x00\xff", "bytes", "AP8="),
        (bytearray(b"ab"), "bytearray", "YWI="),
        (memoryview(b"ab"), "bytes", "YWI="),
        ((1, "a"), "tuple", [1, "a"]),
        ({3, 1, 2}, "set", [1, 2, 3]),
        (frozenset({"b", "a"}), "frozenset", ["a", "b"]),
        (dt.date(2026, 1, 2), "date", "2026-01-02"),
        (dt.time(3, 4, 5), "time", "03:04:05"),
        (
            dt.datetime(2026, 1, 2, 3, 4, 5, tzinfo=dt.UTC),
            "datetime",
            "2026-01-02T03:04:05+00:00",
        ),
        (dt.timedelta(days=1, seconds=2, microseconds=3), "timedelta", [1, 2, 3]),
        (decimal.Decimal("1.10"), "decimal", "1.10"),
        (
            uuid.UUID("12345678-1234-5678-1234-567812345678"),
            "uuid",
            "12345678-1234-5678-1234-567812345678",
        ),
        (pathlib.PurePosixPath("src/auth.py"), "path", "src/auth.py"),
        (pathlib.PureWindowsPath("src\\auth.py"), "path", "src/auth.py"),
        ("\ud800", "str", "7aCA"),
    ],
)
def test_documented_fallback_tags(value: object, tag: str, payload: JsonValue) -> None:
    enc = encode({"v": value})
    assert enc.value == {"v": {TAG_KEY: tag, "value": payload}}
    assert enc.fallbacks == frozenset({tag})
    canonical_json(enc.value)  # the fallback is always canonical-serialisable


@pytest.mark.parametrize(
    "value",
    [
        math.inf,
        -math.inf,
        b"\x00\xff",
        bytearray(b"ab"),
        (1, (2, 3)),
        {1, 2},
        frozenset({"a"}),
        {1: "a", "1": "b", (2, 3): None},
        dt.datetime(2026, 1, 2, 3, 4, 5, 6, tzinfo=dt.UTC),
        dt.date(2026, 1, 2),
        dt.time(1, 2),
        dt.timedelta(seconds=-1),
        decimal.Decimal("-0.00"),
        uuid.UUID(int=7),
        "lone \udcff surrogate",
        {"__agentreplay__": "user data that looks like a tag"},
        [{"nested": (b"x", {2.5})}],
    ],
)
def test_reversible_tags_round_trip(value: object) -> None:
    enc = encode(value)
    assert decode(enc.value) == value
    assert type(decode(enc.value)) is type(value)


def test_nan_round_trips_as_nan() -> None:
    out = decode(encode(math.nan).value)
    assert isinstance(out, float)
    assert math.isnan(out)


def test_path_decodes_to_path() -> None:
    assert decode(encode(pathlib.PurePosixPath("a/b")).value) == pathlib.Path("a/b")


def test_dict_with_non_string_keys_is_tagged_and_order_independent() -> None:
    a = encode({2: "b", 1: "a"})
    b = encode({1: "a", 2: "b"})
    assert a.value == {TAG_KEY: "dict", "value": [[1, "a"], [2, "b"]]}
    assert canonical_json(a.value) == canonical_json(b.value)


def test_int_and_str_keys_do_not_collide() -> None:
    assert canonical_json(encode({1: "x"}).value) != canonical_json(encode({"1": "x"}).value)


def test_user_dict_with_tag_key_is_escaped() -> None:
    enc = encode({TAG_KEY: "bytes", "value": "AP8="})
    assert enc.value == {
        TAG_KEY: "dict",
        "value": [[TAG_KEY, "bytes"], ["value", "AP8="]],
    }
    assert decode(enc.value) == {TAG_KEY: "bytes", "value": "AP8="}


def test_set_order_independence() -> None:
    assert canonical_json(encode({"b", "a", "c"}).value) == canonical_json(
        encode({"c", "a", "b"}).value
    )


class Color(enum.Enum):
    RED = "red"


class Level(enum.IntEnum):
    HIGH = 3


class Point(BaseModel):
    x: int
    tags: tuple[str, ...] = ()


@dataclasses.dataclass
class Box:
    size: int
    content: bytes


class Opaque:
    pass


def test_irreversible_tags_record_class_and_stay_tagged() -> None:
    enc = encode([Color.RED, Level.HIGH, Point(x=1, tags=("a",)), Box(2, b"z")])
    assert enc.value == [
        {TAG_KEY: "enum", "value": "red", "class": f"{__name__}.Color"},
        {TAG_KEY: "enum", "value": 3, "class": f"{__name__}.Level"},
        {
            TAG_KEY: "model",
            "value": {"x": 1, "tags": {TAG_KEY: "tuple", "value": ["a"]}},
            "class": f"{__name__}.Point",
        },
        {
            TAG_KEY: "dataclass",
            "value": {"size": 2, "content": {TAG_KEY: "bytes", "value": "eg=="}},
            "class": f"{__name__}.Box",
        },
    ]
    assert enc.fallbacks == {"enum", "model", "dataclass", "tuple", "bytes"}
    decoded = decode(enc.value)
    assert isinstance(decoded, list)
    assert decoded[0] == enc.value[0]  # type: ignore[index]


def test_arbitrary_object_uses_repr_without_memory_address() -> None:
    a, b = encode(Opaque()), encode(Opaque())
    assert a.value == b.value  # two instances, two addresses, one identity
    assert isinstance(a.value, dict)
    assert a.value[TAG_KEY] == "object"
    assert a.value["class"] == f"{__name__}.Opaque"
    assert "0x?" in str(a.value["value"])
    assert a.fallbacks == {"object"}


def test_encode_rejects_reference_cycles() -> None:
    cyc: dict[str, Any] = {}
    cyc["self"] = cyc
    with pytest.raises(CanonicalizationError, match="cycle"):
        encode(cyc)


def test_encode_rejects_absurd_nesting() -> None:
    deep: list[Any] = []
    for _ in range(100_000):
        deep = [deep]
    with pytest.raises(CanonicalizationError, match="deeply"):
        encode(deep)


@pytest.mark.parametrize(
    "bad",
    [
        {TAG_KEY: "no-such-tag", "value": 1},
        {TAG_KEY: "bytes", "value": "not base64!"},
        {TAG_KEY: "bytes"},
        {TAG_KEY: "float", "value": "nope"},
        {TAG_KEY: "tuple", "value": "not a list"},
        {TAG_KEY: "dict", "value": [[1]]},
    ],
)
def test_decode_rejects_malformed_tags(bad: JsonValue) -> None:
    with pytest.raises(CanonicalizationError):
        decode(bad)
