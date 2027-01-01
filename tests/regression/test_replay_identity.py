"""Replay must refuse input whose stored form cannot tell two different values apart."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel, Field

from agentreplay.errors import ReplayMismatchError
from agentreplay.recorder import Recorder
from agentreplay.replayer import Replayer


class Repo:
    def __init__(self, root: str) -> None:
        self.root = root

    def read(self, name: str) -> str:
        return f"{self.root}/{name}"


class Query(BaseModel):
    name: str
    tenant: str = Field(exclude=True)


class Wrapper(BaseModel):
    queries: list[Query]


def read(value: Any) -> str:
    return "recorded"


@pytest.mark.parametrize(
    ("recorded", "live"),
    [
        (Repo("prod"), Repo("staging")),
        ([Repo("prod")], [Repo("staging")]),
        (iter([1, 2]), iter([5, 5])),
        (Query(name="u", tenant="acme"), Query(name="u", tenant="globex")),
        (
            Wrapper(queries=[Query(name="u", tenant="acme")]),
            Wrapper(queries=[Query(name="u", tenant="globex")]),
        ),
    ],
    ids=["default-repr", "nested", "iterator", "excluded-field", "nested-excluded-field"],
)
@pytest.mark.parametrize("strict", [True, False])
def test_indistinct_input_is_never_answered(
    tmp_path: Path, recorded: Any, live: Any, strict: bool
) -> None:
    with Recorder("s", directory=tmp_path) as rec:
        rec.wrap(read, tool="t")(recorded)
    replayer = Replayer("s", directory=tmp_path, strict=strict).start()
    wrapped: Callable[[Any], str] = replayer.wrap(read, tool="t")

    with pytest.raises(ReplayMismatchError) as caught:
        wrapped(live)

    assert caught.value.kind == "ambiguous_input"
    assert replayer.report().consumed == 0


def test_excluded_field_value_is_not_written(tmp_path: Path) -> None:
    with Recorder("s", directory=tmp_path) as rec:
        rec.wrap(read, tool="t")(Query(name="u", tenant="hidden-tenant"))

    assert b"hidden-tenant" not in (tmp_path / "s" / "events.jsonl").read_bytes()
