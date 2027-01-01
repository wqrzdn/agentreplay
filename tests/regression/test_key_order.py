"""Replay returns dicts in the order the tool produced, and URL rules stay inside one value."""

from __future__ import annotations

import datetime as dt
import itertools
import json
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import pytest

from agentreplay.canonical import decode, encode, identity_hash
from agentreplay.recorder import Recorder
from agentreplay.redact import RedactionPolicy
from agentreplay.replayer import Replayer
from agentreplay.verifier import VerifyStatus, verify_session

ROWS = [{"name": "bob", "age": 3, "nested": {"z": 1, "b": 2}}, {"name": "al", "age": 4}]


def test_a_result_passed_on_as_text_still_matches(tmp_path: Path) -> None:
    def agent(session: Any) -> str:
        rows = session.wrap(lambda: ROWS, tool="db", operation="rows")()
        return str(session.wrap(lambda body: body, tool="http", operation="post")(json.dumps(rows)))

    with Recorder("s", directory=tmp_path) as rec:
        live = agent(rec)
    assert verify_session(rec.path).ok
    with Replayer("s", directory=tmp_path) as replayer:
        assert agent(replayer) == live == json.dumps(ROWS)


def test_changing_the_stored_order_is_detected(tmp_path: Path) -> None:
    with Recorder("s", directory=tmp_path) as rec:
        rec.wrap(lambda: {"b": 1, "a": 2}, tool="t", operation="o")()
    text = rec.path.read_text(encoding="utf-8")
    assert '{"b":1,"a":2}' in text
    rec.path.write_text(text.replace('{"b":1,"a":2}', '{"a":2,"b":1}'), encoding="utf-8")
    assert verify_session(rec.path).status is VerifyStatus.INTEGRITY_FAILURE


def test_key_order_does_not_change_the_identity() -> None:
    policy = RedactionPolicy()
    first, second = ({"b": 1, "a": 2}, {"a": 2, "b": 1})
    assert policy.identity("t", "o", first) == policy.identity("t", "o", second)
    assert identity_hash("t", "o", first) == identity_hash("t", "o", second)


@pytest.mark.parametrize(
    "template",
    [
        '{{"callback":"http://localhost:8000","owner":"{0}"}}',
        '{{"callback":"http://localhost","owner":"{0}"}}',
        '{{"callback":"http://localhost:8000?q","owner":"{0}"}}',
        '{{\\"callback\\":\\"http://localhost:8000\\",\\"owner\\":\\"{0}\\"}}',
        '["http://localhost:80","{0}"]',
        "http://localhost:8080,{0}",
        "http://localhost:8080;{0}",
        "<http://localhost:8080>{0}",
        "https://example.com?to=mailto:{0}",
        '{{"image":"docker://alpine:3.19","notify":"{0}"}}',
        '{{"url":"http://localhost:{{port}}","notify":"{0}"}}',
        "{{'url': 'http://localhost:$PORT','notify':'{0}'}}",
        '{{\\"url\\":\\"tcp://*:*\\",\\"notify\\":\\"{0}\\"}}',
        "http://localhost:8080&to={0}",
    ],
)
def test_url_rule_does_not_reach_into_the_next_value(template: str) -> None:
    text = template.format("alice@example.com")
    assert RedactionPolicy().redact(text) == text


@pytest.mark.parametrize("password", ["hunter2", "12345", "1234x,y", "p@ss,word"])
def test_url_passwords_in_json_are_still_removed(password: str) -> None:
    text = json.dumps({"a": f"postgres://app:{password}@db", "b": "x@y"}, separators=(",", ":"))
    redacted = str(RedactionPolicy().redact(text))
    assert redacted == '{"a":"postgres://[REDACTED:url-credentials]@db","b":"x@y"}'


@pytest.mark.parametrize(
    ("template", "expected"),
    [
        ('{{"p":"http://svc:{0}@proxy.corp:3128","to":"a@x.com"}}', "@proxy.corp:3128"),
        ('{{"p":"redis://:{0}@cache:6379","to":"a@x.com"}}', "@cache:6379"),
        ('{{\\"p\\":\\"amqp://app:{0}@mq\\",\\"to\\":\\"a@x.com\\"}}', "@mq"),
        ("http://svc:{0}@proxy:3128,a@x.com", "@proxy:3128"),
        ("http://svc:{0}@proxy.corp;a@x.com", "@proxy.corp"),
        ("https://svc:{0}@api.example.com?email=a@x.com", "@api.example.com?email="),
        ("postgres://svc:{0}@localhost,a@x.com", "@localhost"),
        ("smtp://bob@corp.com:{0}@smtp.corp.com:587,a@x.com", "@smtp.corp.com:587"),
        ("sqs://AKIAABCDEFGHIJKLMNOP:{0}@q.aws:443,a@x.com", "@q.aws:443"),
        ('{{"u":"amqp:\\/\\/app:{0}@mq.corp\\/x","to":"a@x.com"}}', "@mq.corp"),
    ],
)
@pytest.mark.parametrize("password", ["hunter2", "p@ss,word", "12345"])
def test_only_the_credentials_of_a_url_are_removed(
    template: str, expected: str, password: str
) -> None:
    redacted = str(RedactionPolicy().redact(template.format(password)))
    assert redacted.count("a@x.com") == 1
    assert f"[REDACTED:url-credentials]{expected}" in redacted
    assert password not in redacted


def test_a_url_password_with_a_raw_quote_is_removed() -> None:
    redacted = RedactionPolicy().redact("postgres://app:pa\"ss'1@db/x")
    assert redacted == "postgres://[REDACTED:url-credentials]@db/x"


class Settings(Mapping[str, Any]):
    """Shaped like Scrapy's settings: ``getlist`` converts one value."""

    def __init__(self, **values: Any) -> None:
        self.values_by_key = values

    def __getitem__(self, key: str) -> Any:
        return self.values_by_key[key]

    def __iter__(self) -> Any:
        return iter(self.values_by_key)

    def __len__(self) -> int:
        return len(self.values_by_key)

    def getlist(self, key: str) -> list[Any]:
        value = self[key]
        return value.split(",") if isinstance(value, str) else list(value)


@pytest.mark.parametrize("values", [{"n": 16}, {"d": "a,b"}, {"d": ["a", "b"]}, {"empty": []}])
def test_a_converting_getlist_is_not_a_multi_value_mapping(values: dict[str, Any]) -> None:
    assert decode(encode(Settings(**values)).value) == values


class Query(dict[str, list[str]]):
    """Shaped like Django's ``QueryDict``."""

    def __getitem__(self, key: str) -> Any:
        values = super().__getitem__(key)
        return values[-1] if values else []

    def getlist(self, key: str) -> list[str]:
        return super().__getitem__(key)

    def items(self) -> Any:
        return [(key, self[key]) for key in self]


def test_an_empty_list_does_not_hide_the_other_repeated_keys() -> None:
    encoded = encode(Query(id=["1", "9"], empty=[])).value
    assert encoded == {
        "__agentreplay__": "multidict",
        "value": [["id", "1"], ["id", "9"], ["empty", []]],
    }


USERS = ["", "app", "bob@corp.com", "AKIAABCDEFGHIJKLMNOP"]
PASSWORDS = [
    "hunter2",
    "12345",
    "p@ss",
    "p:w",
    "p,w;x",
    "w?a=b",
    "w#1",
    "w(1)",
    "w&z",
    "w'z",
    'w"z',
]
HOSTS = ["db", "localhost", "db.corp", "db:5432", "db.corp:5432", "10.0.0.1:80", "[::1]:80"]
TAILS = ["", "/x", " next"]


@pytest.mark.parametrize("user", USERS)
@pytest.mark.parametrize("host", HOSTS)
def test_every_common_credential_is_removed_and_the_rest_kept(user: str, host: str) -> None:
    policy = RedactionPolicy()
    for password, tail in itertools.product(PASSWORDS, TAILS):
        url = f"postgres://{user}:{password}@{host}{tail}"
        expected = f"postgres://[REDACTED:url-credentials]@{host}{tail}"
        assert policy.redact(url) == expected, url
        for separators in ((",", ":"), (", ", ": ")):
            body = json.dumps({"url": url, "to": "a@x.com"}, separators=separators)
            if '"' not in password:  # escaped as \\" in JSON; see LIMITATIONS
                want = json.dumps({"url": expected, "to": "a@x.com"}, separators=separators)
                assert policy.redact(body) == want, body
                assert policy.redact(want) == want


@pytest.mark.parametrize("kind", [dt.datetime(2026, 10, 25, 2, 30), dt.time(2, 30)])
def test_the_repeated_hour_is_told_apart(kind: Any) -> None:
    later = kind.replace(fold=1)
    assert encode(later) != encode(kind)
    assert decode(encode(later).value).fold == 1


@pytest.mark.parametrize("text", ["://" + "[REDACTED:x]" * 9000, "://[REDACTED:x" * 20000])
def test_a_long_run_of_markers_does_not_hang(text: str) -> None:
    # Each took about 10 s or more when a marker could match in several ways.
    assert RedactionPolicy().redact(text) == text


@pytest.mark.parametrize("host", ["cache:6379", "mq.corp", "db"])
@pytest.mark.parametrize("newline", ["\n", "\t", "\r\n", "\u2028"])
@pytest.mark.parametrize("quote", [json.dumps, repr])
def test_an_escaped_line_break_ends_the_url(
    host: str, newline: str, quote: Callable[[str], str]
) -> None:
    text = quote(f"URL=redis://:s3cret@{host}{newline}LEVEL=debug{newline}MAIL=a@x.com")
    expected = text.replace(":s3cret@", "[REDACTED:url-credentials]@")
    assert RedactionPolicy().redact(text) == expected


@pytest.mark.parametrize("end", ['"|a@x.com', '"&a@x.com', '"\\na@x.com'])
def test_a_closing_quote_ends_the_url(end: str) -> None:
    redacted = RedactionPolicy().redact(f'curl "http://u:s3cret@db{end}')
    assert redacted == f'curl "http://[REDACTED:url-credentials]@db{end}'


def test_a_windows_domain_user_is_removed() -> None:
    redacted = RedactionPolicy().redact(r"http://CORP\bob:s3cret@proxy:8080/")
    assert redacted == "http://[REDACTED:url-credentials]@proxy:8080/"
