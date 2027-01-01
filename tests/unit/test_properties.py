"""Property-based tests: canonical JSON, hash-chain tamper detection, replay matching.

Every suite runs 200 examples, derandomized so the gate is reproducible.
"""

from __future__ import annotations

import json
import random
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from pydantic import JsonValue

from agentreplay.canonical import canonical_json, encode, identity_hash
from agentreplay.errors import CanonicalizationError, ReplayMismatchError
from agentreplay.recorder import Recorder
from agentreplay.replayer import Replayer
from agentreplay.verifier import VerifyStatus, verify_session

PROFILE = settings(max_examples=200, derandomize=True, deadline=None)

json_values = st.recursive(
    st.none()
    | st.booleans()
    | st.integers(min_value=-(10**15), max_value=10**15)
    | st.floats(allow_nan=False, allow_infinity=False)
    | st.text(max_size=12),
    lambda children: (
        st.lists(children, max_size=4) | st.dictionaries(st.text(max_size=6), children, max_size=4)
    ),
    max_leaves=12,
)


def reorder(value: JsonValue) -> JsonValue:
    """Same data with every dict's insertion order reversed."""
    if isinstance(value, dict):
        return {k: reorder(v) for k, v in reversed(list(value.items()))}
    if isinstance(value, list):
        return [reorder(v) for v in value]
    return value


# ----------------------------------------------------------------- canonical JSON


@PROFILE
@given(json_values)
def test_canonical_is_idempotent_and_parses_back(value: JsonValue) -> None:
    text = canonical_json(value)
    assert json.loads(text) == value
    assert canonical_json(json.loads(text)) == text


@PROFILE
@given(json_values)
def test_canonical_ignores_key_order(value: JsonValue) -> None:
    assert canonical_json(reorder(value)) == canonical_json(value)


@PROFILE
@given(json_values, st.sampled_from([float("nan"), float("inf"), float("-inf")]))
def test_non_finite_floats_rejected_wherever_they_hide(value: JsonValue, bad: float) -> None:
    with pytest.raises(CanonicalizationError):
        canonical_json([value, {"k": bad}])


@PROFILE
@given(st.from_regex(r"[a-z]{1,6}", fullmatch=True), st.from_regex(r"[a-z]{1,6}", fullmatch=True))
def test_identity_boundary_between_tool_and_operation(a: str, b: str) -> None:
    # Moving characters across the tool/operation boundary must change the identity.
    assert identity_hash(a + b, "x", {}) != identity_hash(a, b + "x", {})


@PROFILE
@given(json_values, json_values)
def test_identity_equal_iff_canonical_inputs_equal(x: JsonValue, y: JsonValue) -> None:
    same = canonical_json(x) == canonical_json(y)
    assert (identity_hash("t", "o", x) == identity_hash("t", "o", y)) == same


arbitrary_values = st.recursive(
    st.none()
    | st.booleans()
    | st.integers(min_value=-(10**15), max_value=10**15)
    | st.floats()
    | st.text(max_size=8)
    | st.binary(max_size=8)
    | st.sets(st.integers(0, 50), max_size=3)
    | st.tuples(st.integers(0, 9)),
    lambda c: st.lists(c, max_size=3) | st.dictionaries(st.text(max_size=4), c, max_size=3),
    max_leaves=8,
)


@PROFILE
@given(arbitrary_values)
def test_encode_always_yields_canonicalizable_data(value: object) -> None:
    encoded = encode(value)
    text = canonical_json(encoded.value)  # must never raise
    assert text == canonical_json(encode(value).value)  # deterministic


# ----------------------------------------------------------------- hash chain


def record_session(root: Path, count: int) -> Path:
    with Recorder("p", directory=root) as rec:

        @rec.tool("fs", operation="read")
        def read_file(path: str) -> str:
            return f"result-{path}-end"

        for i in range(count):
            read_file(f"f{i}")
    return rec.path


def lines_of(path: Path) -> list[bytes]:
    return path.read_bytes().splitlines(keepends=True)


@PROFILE
@given(st.integers(1, 8))
def test_untampered_session_verifies(count: int) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        report = verify_session(record_session(Path(tmp), count))
    assert report.status is VerifyStatus.OK
    assert report.tool_calls == count


@PROFILE
@given(st.integers(1, 8), st.data())
def test_deleting_any_line_is_detected(count: int, data: st.DataObject) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path = record_session(Path(tmp), count)
        lines = lines_of(path)
        del lines[data.draw(st.integers(0, len(lines) - 1))]
        path.write_bytes(b"".join(lines))
        assert verify_session(path).status is not VerifyStatus.OK


@PROFILE
@given(st.integers(2, 8), st.data())
def test_swapping_any_two_lines_is_detected(count: int, data: st.DataObject) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path = record_session(Path(tmp), count)
        lines = lines_of(path)
        i = data.draw(st.integers(0, len(lines) - 1))
        j = data.draw(st.integers(0, len(lines) - 1).filter(lambda n: n != i))
        lines[i], lines[j] = lines[j], lines[i]
        path.write_bytes(b"".join(lines))
        assert verify_session(path).status is not VerifyStatus.OK


@PROFILE
@given(st.integers(1, 8), st.data())
def test_editing_any_recorded_output_is_detected(count: int, data: st.DataObject) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path = record_session(Path(tmp), count)
        target = data.draw(st.integers(0, count - 1))
        lines = lines_of(path)
        old = f"result-f{target}-end".encode()
        idx = next(n for n, line in enumerate(lines) if old in line)
        lines[idx] = lines[idx].replace(old, b"result-EDITED-end")
        path.write_bytes(b"".join(lines))
        report = verify_session(path)
        assert report.status is VerifyStatus.INTEGRITY_FAILURE
        assert report.failed_line == idx + 1


@PROFILE
@given(st.integers(1, 6), st.data())
def test_truncation_is_never_reported_ok(count: int, data: st.DataObject) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path = record_session(Path(tmp), count)
        raw = path.read_bytes()
        path.write_bytes(raw[: data.draw(st.integers(0, 10**6)) % len(raw)])
        assert verify_session(path).status is not VerifyStatus.OK


# ----------------------------------------------------------------- replay matching

call_lists = st.lists(st.sampled_from(["a.py", "b.py", "c.py"]), min_size=1, max_size=8)


def record_calls(root: Path, paths: list[str]) -> list[str]:
    outputs: list[str] = []
    with Recorder("r", directory=root) as rec:

        @rec.tool("fs", operation="read")
        def read_file(path: str) -> str:
            out = f"{path}#{len(outputs)}"
            outputs.append(out)
            return out

        for p in paths:
            read_file(p)
    return outputs


def replay_tool(rep: Replayer) -> Callable[[str], Any]:
    def read_file(path: str) -> str:
        raise AssertionError("real tool must never run in replay")

    return rep.wrap(read_file, tool="fs", operation="read")


@PROFILE
@given(call_lists)
def test_replay_in_order_returns_recorded_outputs(paths: list[str]) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        outputs = record_calls(Path(tmp), paths)
        with Replayer("r", directory=tmp) as rep:
            fn = replay_tool(rep)
            assert [fn(p) for p in paths] == outputs


@PROFILE
@given(call_lists, st.integers(0, 10**6))
def test_unordered_replay_matches_identity_and_occurrence(paths: list[str], seed: int) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        outputs = record_calls(Path(tmp), paths)
        order = list(range(len(paths)))
        random.Random(seed).shuffle(order)
        # The k-th live call of a path must get the k-th recorded output of that path.
        recorded: dict[str, list[str]] = {}
        for p, o in zip(paths, outputs, strict=True):
            recorded.setdefault(p, []).append(o)
        seen: dict[str, int] = {}
        with Replayer("r", directory=tmp, strict=False) as rep:
            fn = replay_tool(rep)
            for i in order:
                p = paths[i]
                k = seen.get(p, 0)
                seen[p] = k + 1
                assert fn(p) == recorded[p][k]


@PROFILE
@given(call_lists, st.booleans())
def test_unknown_input_never_substituted(paths: list[str], strict: bool) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        record_calls(Path(tmp), paths)
        rep = Replayer("r", directory=tmp, strict=strict).start()
        fn = replay_tool(rep)
        with pytest.raises(ReplayMismatchError) as info:
            fn("never_recorded.py")
        assert info.value.kind == "unknown_call"
        rep.finish()
