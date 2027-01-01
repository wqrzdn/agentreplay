"""compare must tell apart JSON values that Python treats as equal, and stay exact while
using far less memory than a full alignment table."""

from __future__ import annotations

from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from agentreplay.compare import ChangeKind, _lcs, compare
from agentreplay.recorder import Recorder


def record(root: Path, sid: str, value: object) -> Path:
    with Recorder(sid, directory=root) as rec:
        rec.wrap(lambda key: value, tool="kv", operation="get")("k")
    return rec.path


@pytest.mark.parametrize(
    ("before", "after"),
    [
        (True, 1),
        (1, 1.0),
        (0, False),
        ({"count": 1}, {"count": 1.0}),
        ([True], [1]),
    ],
)
def test_outputs_equal_in_python_but_not_in_json_are_changed(
    tmp_path: Path, before: object, after: object
) -> None:
    diff = compare(record(tmp_path, "a", before), record(tmp_path, "b", after), show_diff=True)
    assert [d.kind for d in diff.differences] == [ChangeKind.CHANGED_OUTPUT]
    assert diff.differences[0].diff  # the diff shows the change too, it is not empty


def test_dict_key_order_is_not_a_change(tmp_path: Path) -> None:
    a = record(tmp_path, "a", {"x": 1, "y": 2})
    b = record(tmp_path, "b", {"y": 2, "x": 1})
    assert compare(a, b).identical


def table_lcs(a: list[str], b: list[str]) -> list[tuple[int, int]]:
    """The full dynamic program, as the reference for which pairs must be chosen."""
    table = [[0] * (len(b) + 1) for _ in range(len(a) + 1)]
    for i in reversed(range(len(a))):
        for j in reversed(range(len(b))):
            if a[i] == b[j]:
                table[i][j] = table[i + 1][j + 1] + 1
            else:
                table[i][j] = max(table[i + 1][j], table[i][j + 1])
    pairs, i, j = [], 0, 0
    while i < len(a) and j < len(b):
        if a[i] == b[j]:
            pairs.append((i, j))
            i, j = i + 1, j + 1
        elif table[i + 1][j] >= table[i][j + 1]:
            i += 1
        else:
            j += 1
    return pairs


# A small alphabet gives many repeated keys and ties; 150 items cross the 30-bit and 64-bit
# digit boundaries of Python integers.
keys = st.lists(st.sampled_from("abcd"), max_size=150)


@settings(max_examples=300, deadline=None)
@given(a=keys, b=keys)
def test_alignment_matches_the_full_table(a: list[str], b: list[str]) -> None:
    assert _lcs(a, b) == table_lcs(a, b)
