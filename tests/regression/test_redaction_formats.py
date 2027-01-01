"""Known secret formats must be caught wherever they sit inside a string."""

from __future__ import annotations

import json

import pytest

from agentreplay.redact import RedactionPolicy

# Assembled so that secret scanners do not flag this file.
GITHUB = "ghp_" + "a" * 36
AWS = "AKIA" + "ABCDEFGHIJKLMNOP"
GOOGLE = "AIza" + "b" * 35
SK = "sk-" + "c" * 30


@pytest.mark.parametrize(
    ("text", "secret"),
    [
        ("redis://:hunter2supersecret@cache:6379/0", "hunter2supersecret"),
        ("postgres://admin:p@ssw0rdTAIL@db/x", "ssw0rdTAIL"),
        (f"KEY_{AWS}", AWS),
        (f"{AWS}_old", AWS),
        (f"TOKEN_{GITHUB}", GITHUB),
        (f"KEY_{GOOGLE}", GOOGLE),
        (f"OPENAI_{SK}", SK),
        (json.dumps(f"line\n{GITHUB}"), GITHUB),
        (json.dumps(f"line\t{AWS}"), AWS),
        (
            "-----BEGIN PGP PRIVATE KEY BLOCK-----\nsecretbody\n"
            "-----END PGP PRIVATE KEY BLOCK-----",
            "secretbody",
        ),
    ],
)
def test_secret_is_removed(text: str, secret: str) -> None:
    once = RedactionPolicy().redact(text)

    assert isinstance(once, str)
    assert secret not in once
    assert RedactionPolicy().redact(once) == once


@pytest.mark.parametrize(
    "text",
    [
        "a task-management-system-with-a-long-name",
        "http://host:8080/users/@me",
        "https://example.com/a@b",
    ],
)
def test_ordinary_text_is_kept(text: str) -> None:
    assert RedactionPolicy().redact(text) == text
