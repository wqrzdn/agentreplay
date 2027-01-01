"""Redaction policy."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from agentreplay.canonical import JsonValue, identity_hash
from agentreplay.errors import EventValidationError, RedactionError
from agentreplay.models import ErrorInfo, Event, EventKind
from agentreplay.redact import (
    NO_REDACTION,
    CustomRule,
    RedactionPolicy,
    ValueRule,
    marker,
)
from agentreplay.store import SessionWriter, events_path

# Fake secrets, assembled at runtime so no scanner mistakes this file for a leak.
AWS = "AKIA" + "ABCDEFGHIJKLMNOP"
GH = "ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8"
SK = "sk-" + "proj_AbCdEfGhIjKlMnOpQrStUv"
JWT = "eyJhbGciOiJIUzI1NiJ9" + ".eyJzdWIiOiIxMjM0NSJ9" + ".c2lnbmF0dXJl"
PEM = "-----BEGIN RSA PRIVATE KEY-----\nMIIBOgIBAAJBAKj34GkxFhD90\n-----END RSA PRIVATE KEY-----"

policy = RedactionPolicy()


@pytest.mark.parametrize(
    ("secret", "rule"),
    [
        (AWS, "aws-access-key-id"),
        (GH, "github-token"),
        (SK, "api-key-sk"),
        (JWT, "jwt"),
        (PEM, "private-key-block"),
        ("Bearer abcdefghijklmnop1234", "bearer-token"),
        ("xoxb-1234567890-abcdef", "slack-token"),
        ("AIza" + "A" * 35, "google-api-key"),
    ],
)
def test_value_rules_replace_in_place(secret: str, rule: str) -> None:
    out = policy.redact({"msg": f"before {secret} after"})
    assert out == {"msg": f"before {marker(rule)} after"}


def test_url_credentials_keep_host() -> None:
    out = policy.redact("git clone https://bob:hunter2pw@example.com/repo.git")
    assert out == f"git clone https://{marker('url-credentials')}@example.com/repo.git"


@pytest.mark.parametrize(
    "key", ["token", "API_KEY", "db_password", "Authorization", "client_secret", "x-api-key"]
)
@pytest.mark.parametrize("value", ["plain", 42, None, {"a": 1}, ["x"]])
def test_key_rules_replace_whole_value(key: str, value: JsonValue) -> None:
    out = policy.redact({key: value, "keep": "ok"})
    assert isinstance(out, dict)
    assert out["keep"] == "ok"
    assert re.fullmatch(r"\[REDACTED:key:[^\]]+\]", str(out[key]))


def test_recursion_through_lists_and_nesting() -> None:
    out = policy.redact({"a": [{"b": {"password": "p"}}, f"x {AWS}"]})
    assert out == {
        "a": [{"b": {"password": marker("key:*password*")}}, f"x {marker('aws-access-key-id')}"]
    }


def test_secret_in_mapping_key_is_redacted_and_collisions_do_not_merge() -> None:
    out = policy.redact({AWS: 1, "AKIA" + "ZZZZZZZZZZZZZZZZ": 2})
    assert isinstance(out, dict)
    assert sorted(out.values()) == [1, 2]
    assert AWS not in str(out)


def test_custom_rule_predicate_gets_path() -> None:
    rule = CustomRule("ssn", lambda path, v: path == ("user", "ssn"))
    p = RedactionPolicy(custom_rules=[rule])
    out = p.redact({"user": {"ssn": "123-45-6789", "name": "x"}, "ssn": "keep"})
    assert out == {"user": {"ssn": marker("ssn"), "name": "x"}, "ssn": "keep"}


def test_custom_rule_failure_fails_closed() -> None:
    def boom(path: tuple[str | int, ...], value: JsonValue) -> bool:
        raise ValueError("nope")

    p = RedactionPolicy(custom_rules=[CustomRule("bad", boom)])
    with pytest.raises(RedactionError, match="bad"):
        p.redact("anything")


def test_idempotent_and_deterministic() -> None:
    data = {"token": "t", "n": [AWS, {"password": "p"}], "x": JWT}
    once = policy.redact(data)
    assert policy.redact(once) == once
    assert policy.redact(data) == once


def test_bad_or_duplicate_rule_ids_rejected() -> None:
    with pytest.raises(RedactionError, match="invalid"):
        RedactionPolicy(value_rules=[ValueRule("has space", re.compile("x"))])
    with pytest.raises(RedactionError, match="unique"):
        RedactionPolicy(key_patterns=["a", "A"])


def test_extended_adds_rules() -> None:
    p = policy.extended(key_patterns=["ssn"], value_rules=[ValueRule("pin", re.compile(r"PIN\d+"))])
    assert p.redact({"ssn": "1", "m": "PIN1234"}) == {"ssn": marker("key:ssn"), "m": marker("pin")}
    assert "key:ssn" in p.rule_ids


def test_no_redaction_policy_is_identity() -> None:
    data = {"token": "t", "m": AWS}
    assert NO_REDACTION.redact(data) == data


def test_prepare_reports_fallbacks_and_rules() -> None:
    result = policy.prepare({"b": b"\x00\x01", "token": "t"})
    assert result.fallbacks
    assert result.rule_ids == {"key:*token*"}


def _call(seq: int, **kw: object) -> Event:
    return Event(
        session_id="s1", sequence=seq, kind=EventKind.TOOL_CALL, tool="http", operation="get", **kw
    )  # type: ignore[arg-type]


def test_redact_event_covers_input_output_error_metadata() -> None:
    ok = _call(
        1,
        input={"cmd": f"curl -H 'Authorization: Bearer abcdefghijklmnop1234' {AWS}"},
        output={"api_key": "zzz"},
        status="ok",
        duration_ns=1,
        metadata={"password": "pw-meta"},
    )
    failed = _call(
        2,
        input={"x": 1},
        error=ErrorInfo(type="builtins.OSError", message=f"failed with {GH}"),
        status="error",
        duration_ns=1,
    )
    dumped = policy.redact_event(ok).to_json() + policy.redact_event(failed).to_json()
    for secret in (AWS, GH, "zzz", "pw-meta", "abcdefghijklmnop1234"):
        assert secret not in dumped
    assert "[REDACTED:" in dumped


def test_redact_event_rejects_chained_event() -> None:
    event = Event(session_id="s", sequence=0, kind=EventKind.SESSION_START)
    with pytest.raises(EventValidationError, match="chained"):
        policy.redact_event(event.chained("0" * 64))


def test_planted_secret_never_reaches_disk(tmp_path: Path) -> None:
    secrets = [AWS, GH, SK, JWT, "hunter2-super-secret", "pw-in-metadata"]
    start = Event(session_id="s1", sequence=0, kind=EventKind.SESSION_START)
    call = _call(
        1,
        input={"url": f"https://u:hunter2-super-secret@h/x?k={AWS}", "token": GH},
        output={"body": f"{SK} {JWT}", "password": "hunter2-super-secret"},
        status="ok",
        duration_ns=5,
        metadata={"password": "pw-in-metadata"},
    )
    failed = _call(
        2,
        input={"q": 1},
        error=ErrorInfo(type="builtins.OSError", message=f"denied {GH}"),
        status="error",
        duration_ns=5,
    )
    with SessionWriter(tmp_path, "s1") as writer:
        writer.append(policy.redact_event(start))
        writer.append(policy.redact_event(call))
        writer.append(policy.redact_event(failed))
    raw = events_path(tmp_path, "s1").read_bytes()
    for secret in secrets:
        assert secret.encode() not in raw
    assert b"[REDACTED:" in raw


def test_identity_is_over_redacted_form() -> None:
    a = policy.identity("http", "get", {"url": "u", "token": "secret-one"})
    b = policy.identity("http", "get", {"url": "u", "token": "secret-two"})
    assert a == b  # the secret does not influence identity ...
    redacted = {"url": "u", "token": marker("key:*token*")}
    assert a == identity_hash("http", "get", redacted)  # ... the hash is of the marker form
    assert a != identity_hash("http", "get", {"url": "u", "token": "secret-one"})
    assert a != policy.identity("http", "get", {"url": "other", "token": "secret-one"})


def test_replay_side_matches_recorded_event() -> None:
    """A recorded (redacted) event and the live call hash identically under one policy."""
    live_input = {"path": "a.py", "api_key": "live-secret"}
    recorded = policy.redact_event(
        _call(1, input=live_input, output="x", status="ok", duration_ns=1)
    )
    assert recorded.identity() == policy.identity("http", "get", live_input)
    # identity depends on the policy: no-redaction hashes the raw secret instead
    assert recorded.identity() != NO_REDACTION.identity("http", "get", live_input)
