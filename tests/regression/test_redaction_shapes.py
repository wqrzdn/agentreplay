"""Secrets must be redacted whatever shape ``encode`` gives the value that holds them."""

from __future__ import annotations

import base64
import collections
import enum
import json
from pathlib import Path, PurePosixPath
from typing import NamedTuple

import pytest
from pydantic import BaseModel, RootModel

from agentreplay.canonical import JsonValue, decode, encode
from agentreplay.importer import import_transcript
from agentreplay.recorder import Recorder
from agentreplay.redact import CustomRule, RedactionPolicy
from agentreplay.replayer import Replayer

PASSWORD = "planted-pw-91xq"
AWS = "AKIA" + "ABCDEFGHIJKLMNOP"  # assembled so scanners do not flag this file


class Login(NamedTuple):
    user: str
    password: str


class Field(enum.Enum):
    PASSWORD = "password"


class ByteField(enum.Enum):
    PASSWORD = b"password"


class Account(BaseModel):
    typed: Login
    untyped: object
    nested: dict[str, list[Login]]
    members: set[Login]


class Accounts(RootModel[list[object]]):
    pass


def account() -> Account:
    login = Login("bob", PASSWORD)
    return Account(typed=login, untyped=login, nested={"k": [login]}, members={login})


Legacy = collections.namedtuple("Legacy", ["password"])


@pytest.mark.parametrize(
    "payload",
    [
        {1: "x", "password": PASSWORD},
        {"__agentreplay__": "mine", "password": PASSWORD},
        Login("bob", PASSWORD),
        Legacy(PASSWORD),
        {"outer": [{2: {"password": PASSWORD}}]},
        {b"password": PASSWORD},
        {Field.PASSWORD: PASSWORD},
        {1: "x", "password\udcff": PASSWORD},
        account(),
        Accounts([Login("bob", PASSWORD)]),
        {ByteField.PASSWORD: PASSWORD},
        {PurePosixPath("password"): PASSWORD},
    ],
    ids=[
        "non-str-key",
        "tag-key",
        "namedtuple",
        "collections-namedtuple",
        "nested",
        "bytes-key",
        "enum-key",
        "surrogate-key",
        "model",
        "root-model",
        "bytes-enum-key",
        "path-key",
    ],
)
def test_password_never_reaches_disk_and_strict_replay_matches(
    tmp_path: Path, payload: object
) -> None:
    def echo(value: object) -> object:
        return value

    with Recorder("s1", directory=tmp_path) as rec:
        rec.wrap(echo, tool="t")(payload)

    raw = rec.path.read_bytes()
    assert PASSWORD.encode() not in raw
    assert b"[REDACTED:key:*password*]" in raw

    with Replayer("s1", directory=tmp_path) as rep:
        rep.wrap(echo, tool="t")(payload)


@pytest.mark.parametrize(
    "payload",
    [f"{AWS} \udcff", f"id={AWS}".encode(), bytearray(f"\xff {AWS}", "latin-1")],
    ids=["surrogate-str", "bytes", "non-utf8-bytearray"],
)
def test_value_rules_see_inside_base64_shapes(tmp_path: Path, payload: object) -> None:
    def echo(value: object) -> object:
        return value

    with Recorder("s1", directory=tmp_path) as rec:
        rec.wrap(echo, tool="t")(payload)

    prepared = RedactionPolicy().prepare(payload).value
    restored = decode(prepared)
    assert type(restored) is type(payload)
    text = restored if isinstance(restored, str) else bytes(restored).decode("latin-1")  # type: ignore[call-overload]
    assert AWS not in text
    assert "[REDACTED:aws-access-key-id]" in text
    original = (
        payload.encode("utf-8", "surrogatepass") if isinstance(payload, str) else bytes(payload)  # type: ignore[call-overload]
    )
    assert base64.b64encode(original) not in rec.path.read_bytes()

    with Replayer("s1", directory=tmp_path) as rep:
        rep.wrap(echo, tool="t")(payload)


def test_bytes_without_secrets_are_unchanged() -> None:
    data = b"\x00\xff\xfe plain"
    assert decode(RedactionPolicy().prepare(data).value) == data


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ({"password": "aaa", 1: 2}, {"password": "zzz", 1: 2}),
        # "AKIA..." sorts before "AM" and "ASIA..." after it; both become the same marker.
        ({"AM", "AKIA" + "A" * 16}, {"AM", "ASIA" + "A" * 16}),
    ],
    ids=["tagged-dict", "set-order"],
)
def test_identity_does_not_depend_on_the_secret(first: object, second: object) -> None:
    policy = RedactionPolicy()
    assert policy.identity("t", "o", first) == policy.identity("t", "o", second)


@pytest.mark.parametrize("field", ["typed", "untyped", "nested", "members"])
def test_every_namedtuple_in_a_model_keeps_its_field_names(field: str) -> None:
    out = str(RedactionPolicy().prepare(account()).value)
    assert PASSWORD not in out
    assert field in out


def test_identity_does_not_depend_on_the_order_of_secret_keys() -> None:
    policy = RedactionPolicy()
    # The keys sort differently against "AM" but redact to the same marker.
    first: dict[object, int] = {1: 0, "AM": 1, "AKIA" + "A" * 16: 2}
    second: dict[object, int] = {1: 0, "AM": 1, "ASIA" + "A" * 16: 2}
    assert policy.identity("t", "o", first) == policy.identity("t", "o", second)


def test_custom_rule_replacement_of_a_bytes_payload_is_kept() -> None:
    def is_payload(path: tuple[str | int, ...], value: JsonValue) -> bool:
        return path == ("value",)

    policy = RedactionPolicy(custom_rules=[CustomRule("blob", is_payload)])
    out = policy.prepare(b"private").value
    assert out == {"__agentreplay__": "bytes", "value": "[REDACTED:blob]"}


def test_tag_shaped_transcript_input_with_bad_base64_is_imported(tmp_path: Path) -> None:
    key = {"__agentreplay__": "bytes", "value": "abc"}
    call = {
        "tool": "t",
        "operation": "o",
        "input": {"__agentreplay__": "dict", "value": [[key, 1]]},
    }
    source = tmp_path / "calls.json"
    source.write_text(
        json.dumps({"format": "agentreplay-transcript/1", "calls": [call]}), encoding="utf-8"
    )
    import_transcript(source, tmp_path, session_id="s1")


@pytest.mark.parametrize("names", [5, (object(),), ("only-one",)])
def test_tuple_subclass_with_unusable_fields_is_a_plain_tuple(names: object) -> None:
    odd = type("Odd", (tuple,), {"_fields": names})((1, 2))
    assert encode(odd).value == {"__agentreplay__": "tuple", "value": [1, 2]}
