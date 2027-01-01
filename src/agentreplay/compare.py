"""Session comparator: align two sessions on call identity and classify the differences.

Alignment is a longest common subsequence (LCS) over identity keys, computed with an exact
dynamic program rather than ``difflib`` (see D13). Events matched by the LCS are the same
call; they may still differ in output or status. Unmatched events are then classified:

* ``reordered``      - the same identity occurs on both sides but outside the common order;
* ``changed_input``  - within one gap between anchors, an event of the same tool.operation
  appears on both sides with a different input (paired in order);
* ``removed`` / ``added`` - whatever remains on side A only / side B only.

Matched pairs yield ``changed_status`` (ok vs error) or ``changed_output`` (output or error
differ). Only ``tool_call`` events are compared.
"""

from __future__ import annotations

import dataclasses
import difflib
import enum
import json
from pathlib import Path

from agentreplay.canonical import TAG_KEY, canonical_json, identity_hash
from agentreplay.models import Event, EventKind
from agentreplay.store import EVENTS_FILE, read_session

__all__ = ["ChangeKind", "Difference", "SessionDiff", "compare", "compare_events", "output_diff"]


class ChangeKind(enum.StrEnum):
    ADDED = "added"
    REMOVED = "removed"
    CHANGED_INPUT = "changed_input"
    CHANGED_OUTPUT = "changed_output"
    CHANGED_STATUS = "changed_status"
    REORDERED = "reordered"


@dataclasses.dataclass(frozen=True, slots=True)
class Difference:
    """One difference; ``a_sequence`` / ``b_sequence`` are None on the side without the event."""

    kind: ChangeKind
    a_sequence: int | None
    b_sequence: int | None
    call: str
    detail: str
    diff: str | None = None  # unified output diff, only when requested (``show_diff``)

    def to_dict(self) -> dict[str, object]:
        out: dict[str, object] = {
            "kind": self.kind.value,
            "a_sequence": self.a_sequence,
            "b_sequence": self.b_sequence,
            "call": self.call,
            "detail": self.detail,
        }
        if self.diff is not None:
            out["diff"] = self.diff
        return out


@dataclasses.dataclass(frozen=True, slots=True)
class SessionDiff:
    a_calls: int
    b_calls: int
    differences: tuple[Difference, ...]
    incomplete: tuple[str, ...] = ()  # sides ("A", "B") whose recording did not finish

    @property
    def identical(self) -> bool:
        # An unfinished recording may be missing calls, so it proves nothing about sameness.
        return not self.differences and not self.incomplete

    @property
    def first_divergence(self) -> Difference | None:
        return self.differences[0] if self.differences else None

    def to_dict(self) -> dict[str, object]:
        first = self.first_divergence
        return {
            "identical": self.identical,
            "incomplete": list(self.incomplete),
            "a_calls": self.a_calls,
            "b_calls": self.b_calls,
            "first_divergence": first.to_dict() if first else None,
            "differences": [d.to_dict() for d in self.differences],
        }


def _key(event: Event) -> str:
    assert event.tool is not None
    assert event.operation is not None
    return identity_hash(event.tool, event.operation, event.input)


def _name(event: Event) -> str:
    return f"{event.tool}.{event.operation}"


def _lcs(a: list[str], b: list[str]) -> list[tuple[int, int]]:
    """Index pairs of one longest common subsequence (ties prefer earlier matches).

    A table of Python ints needed about 800 MB for two sessions of 10,000 calls, so each
    row is kept as one bit per cell (the bit-parallel LCS of Crochemore and Hyyro).
    """
    n, m = len(a), len(b)
    # Bit k stands for b[m - 1 - k]: the table is filled from the ends of both lists.
    positions: dict[str, int] = {}
    for k, key in enumerate(reversed(b)):
        positions[key] = positions.get(key, 0) | (1 << k)
    full = (1 << m) - 1
    rows = [full] * (n + 1)
    for i in range(n - 1, -1, -1):
        row = rows[i + 1]
        hits = row & positions.get(a[i], 0)
        rows[i] = ((row + hits) | (row - hits)) & full

    def length(i: int, j: int) -> int:
        """LCS length of a[i:] and b[j:]: the zero bits among the lowest m - j of row i."""
        width = m - j
        return width - (rows[i] & ((1 << width) - 1)).bit_count()

    pairs: list[tuple[int, int]] = []
    i = j = 0
    while i < n and j < m:
        if a[i] == b[j]:
            pairs.append((i, j))
            i += 1
            j += 1
        elif length(i + 1, j) >= length(i, j + 1):
            i += 1
        else:
            j += 1
    return pairs


def _removed(event: Event) -> Difference:
    return Difference(ChangeKind.REMOVED, event.sequence, None, _name(event), "only in A")


def _is_binary(value: object) -> bool:
    return isinstance(value, dict) and value.get(TAG_KEY) in ("bytes", "bytearray")


def _render(event: Event) -> list[str]:
    """Output (or error) of *event* as comparable text lines."""
    if event.error is not None:
        return [f"{event.error.type}: {event.error.message}"]
    value = event.output
    if isinstance(value, str):
        return value.splitlines()
    return json.dumps(value, sort_keys=True, indent=2, ensure_ascii=False).splitlines()


def _binary_summary(a: object, b: object) -> str:
    def size(v: object) -> str:
        if isinstance(v, dict) and _is_binary(v):
            payload = v.get("value")
            n = len(payload) if isinstance(payload, str) else "?"
            return f"{v[TAG_KEY]} (base64 length {n})"
        return type(v).__name__

    return f"binary output differs (not diffed): A is {size(a)}, B is {size(b)}"


def output_diff(ea: Event, eb: Event) -> str:
    """Unified diff of two events' outputs; binary outputs get a summary, not a diff."""
    if _is_binary(ea.output) or _is_binary(eb.output):
        return _binary_summary(ea.output, eb.output)
    lines = difflib.unified_diff(
        _render(ea),
        _render(eb),
        fromfile=f"A#{ea.sequence}",
        tofile=f"B#{eb.sequence}",
        lineterm="",
    )
    return "\n".join(lines)


def _matched_difference(ea: Event, eb: Event, show_diff: bool = False) -> Difference | None:
    if ea.status != eb.status:
        old = ea.status.value if ea.status else None
        new = eb.status.value if eb.status else None
        return Difference(
            ChangeKind.CHANGED_STATUS,
            ea.sequence,
            eb.sequence,
            _name(ea),
            f"status {old} -> {new}",
            output_diff(ea, eb) if show_diff else None,
        )
    # Compared as stored: Python's == treats True, 1 and 1.0 as the same value.
    unstored = "unrecorded_output" in ea.metadata or "unrecorded_output" in eb.metadata
    if unstored or canonical_json(ea.output) != canonical_json(eb.output) or ea.error != eb.error:
        detail = "output differs" if ea.error is None else "error differs"
        if unstored:
            detail = "output was not stored, so it cannot be compared"
        return Difference(
            ChangeKind.CHANGED_OUTPUT,
            ea.sequence,
            eb.sequence,
            _name(ea),
            detail,
            output_diff(ea, eb) if show_diff else None,
        )
    return None


def compare_events(
    a_events: list[Event], b_events: list[Event], *, show_diff: bool = False
) -> SessionDiff:
    """Compare the tool calls of two event lists."""
    a = [e for e in a_events if e.kind is EventKind.TOOL_CALL]
    b = [e for e in b_events if e.kind is EventKind.TOOL_CALL]
    a_keys = [_key(e) for e in a]
    b_keys = [_key(e) for e in b]
    matches = _lcs(a_keys, b_keys)
    matched_a = {i for i, _ in matches}
    matched_b = {j for _, j in matches}

    # Reordered: same identity unmatched on both sides, paired in order of occurrence.
    pending: dict[str, list[int]] = {}
    for i in range(len(a)):
        if i not in matched_a:
            pending.setdefault(a_keys[i], []).append(i)
    moved: dict[int, int] = {}  # b index -> a index
    for j in range(len(b)):
        if j not in matched_b and pending.get(b_keys[j]):
            moved[j] = pending[b_keys[j]].pop(0)
    moved_a = set(moved.values())

    out: list[Difference] = []

    def gap(i0: int, i1: int, j0: int, j1: int) -> None:
        free_a = [i for i in range(i0, i1) if i not in moved_a]
        for j in range(j0, j1):
            if j in moved:
                src = moved[j]
                detail = f"moved from A position {src + 1} to B position {j + 1}"
                out.append(
                    Difference(
                        ChangeKind.REORDERED, a[src].sequence, b[j].sequence, _name(b[j]), detail
                    )
                )
                continue
            partner = next((i for i in free_a if _name(a[i]) == _name(b[j])), None)
            if partner is None:
                out.append(
                    Difference(ChangeKind.ADDED, None, b[j].sequence, _name(b[j]), "only in B")
                )
                continue
            # A-side events skipped before the partner are removals, kept in order.
            while free_a[0] != partner:
                out.append(_removed(a[free_a.pop(0)]))
            free_a.pop(0)
            detail = f"input differs: A={a[partner].input!r} B={b[j].input!r}"
            out.append(
                Difference(
                    ChangeKind.CHANGED_INPUT,
                    a[partner].sequence,
                    b[j].sequence,
                    _name(b[j]),
                    detail,
                )
            )
        out.extend(_removed(a[i]) for i in free_a)

    ia = jb = 0
    for mi, mj in [*matches, (len(a), len(b))]:
        gap(ia, mi, jb, mj)
        if mi < len(a):
            diff = _matched_difference(a[mi], b[mj], show_diff)
            if diff is not None:
                out.append(diff)
        ia, jb = mi + 1, mj + 1
    return SessionDiff(len(a), len(b), tuple(out))


def _events_path(path: str | Path) -> Path:
    p = Path(path)
    return p / EVENTS_FILE if p.is_dir() else p


def compare(a: str | Path, b: str | Path, *, show_diff: bool = False) -> SessionDiff:
    """Compare two sessions given as ``events.jsonl`` paths or session directories."""
    log_a = read_session(_events_path(a))
    log_b = read_session(_events_path(b))
    diff = compare_events(list(log_a.events), list(log_b.events), show_diff=show_diff)
    unfinished = tuple(
        side
        for side, log in (("A", log_a), ("B", log_b))
        if log.incomplete_tail is not None
        or not log.events
        or log.events[-1].kind is not EventKind.SESSION_END
    )
    return dataclasses.replace(diff, incomplete=unfinished)
