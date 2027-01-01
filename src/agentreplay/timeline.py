"""Human-readable timeline of a session for ``agentreplay inspect``."""

from __future__ import annotations

import dataclasses

from agentreplay.canonical import JsonValue, canonical_json
from agentreplay.models import Event, EventKind

__all__ = ["TimelineRow", "format_timeline", "summarise_input", "timeline_rows"]

_SUMMARY_WIDTH = 60


@dataclasses.dataclass(frozen=True, slots=True)
class TimelineRow:
    sequence: int
    name: str
    status: str
    duration_ms: float | None
    input_summary: str

    def to_dict(self) -> dict[str, object]:
        return dataclasses.asdict(self)


def summarise_input(value: JsonValue, width: int = _SUMMARY_WIDTH) -> str:
    """One-line canonical rendering of *value*, truncated to *width* characters."""
    if value is None:
        return ""
    try:
        text = canonical_json(value)
    except ValueError:
        text = repr(value)
    text = text.replace("\n", " ")
    return text if len(text) <= width else text[: width - 3] + "..."


def timeline_rows(events: tuple[Event, ...] | list[Event]) -> list[TimelineRow]:
    rows: list[TimelineRow] = []
    for e in events:
        if e.kind is EventKind.TOOL_CALL:
            name = f"{e.tool}.{e.operation}"
            summary = summarise_input(e.input)
        else:
            name = e.kind.value
            summary = ""
        rows.append(
            TimelineRow(
                sequence=e.sequence,
                name=name,
                status=e.status.value if e.status else "-",
                duration_ms=None if e.duration_ns is None else round(e.duration_ns / 1e6, 3),
                input_summary=summary,
            )
        )
    return rows


def format_timeline(rows: list[TimelineRow]) -> str:
    """Fixed-width text table: seq, tool.operation, status, duration, input summary."""
    header = ("SEQ", "TOOL.OPERATION", "STATUS", "MS", "INPUT")
    body = [
        (
            str(r.sequence),
            r.name,
            r.status,
            "-" if r.duration_ms is None else f"{r.duration_ms:.3f}",
            r.input_summary,
        )
        for r in rows
    ]
    widths = [max([len(h), *(len(line[i]) for line in body)]) for i, h in enumerate(header)]
    return "\n".join(
        "  ".join(c.ljust(w) for c, w in zip(line, widths, strict=True)).rstrip()
        for line in [header, *body]
    )
