"""Render a :class:`SessionDiff` as Markdown or self-contained HTML.

Output is deterministic: no timestamps, no external assets, no scripts. All session-derived
text is escaped (HTML) or neutralised (Markdown table cells), so a hostile tool name or
input cannot inject markup.
"""

from __future__ import annotations

import html

from agentreplay.compare import SessionDiff

__all__ = ["render_html", "render_markdown", "verdict"]

_HEADERS = ("Kind", "A#", "B#", "Call", "Detail")


def _seq(value: int | None) -> str:
    return "-" if value is None else str(value)


def _md_cell(text: str) -> str:
    text = (
        text.replace("\\", "\\\\")
        .replace("|", "\\|")
        .replace("[", "\\[")
        .replace("\n", " ")
        .replace("\r", " ")
    )
    return html.escape(text, quote=False)  # Markdown renderers may pass raw HTML through


def verdict(diff: SessionDiff) -> str:
    if diff.identical:
        return f"IDENTICAL: {diff.a_calls} tool calls on each side"
    counts = f"A has {diff.a_calls} tool calls, B has {diff.b_calls}"
    if not diff.incomplete:
        return f"DIFFERENT: {counts}"
    unfinished = " and ".join(diff.incomplete) + " did not finish"
    return f"{'DIFFERENT' if diff.differences else 'INCOMPLETE'}: {unfinished}; {counts}"


def render_markdown(diff: SessionDiff, a_label: str = "A", b_label: str = "B") -> str:
    lines = [
        "# AgentReplay comparison",
        "",
        f"- A (baseline): `{_md_cell(a_label)}`",
        f"- B (candidate): `{_md_cell(b_label)}`",
        f"- Result: **{verdict(diff)}**",
    ]
    first = diff.first_divergence
    if first is not None:
        lines.append(
            f"- First divergence: {first.kind.value} `{_md_cell(first.call)}` "
            f"- {_md_cell(first.detail)}"
        )
        lines += ["", "## Differences", "", "| " + " | ".join(_HEADERS) + " |"]
        lines.append("|" + "|".join("---" for _ in _HEADERS) + "|")
        for d in diff.differences:
            cells = (
                d.kind.value,
                _seq(d.a_sequence),
                _seq(d.b_sequence),
                _md_cell(d.call),
                _md_cell(d.detail),
            )
            lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines) + "\n"


_STYLE = (
    "body{font-family:sans-serif;margin:2em}table{border-collapse:collapse}"
    "th,td{border:1px solid #999;padding:4px 8px;text-align:left}"
    "th{background:#eee}.same{color:#060}.diff{color:#900}"
)


def render_html(diff: SessionDiff, a_label: str = "A", b_label: str = "B") -> str:
    esc = html.escape
    cls = "same" if diff.identical else "diff"
    parts = [
        "<!DOCTYPE html>",
        '<html lang="en">',
        '<head><meta charset="utf-8"><title>AgentReplay comparison</title>',
        f"<style>{_STYLE}</style></head>",
        "<body>",
        "<h1>AgentReplay comparison</h1>",
        f"<p>A (baseline): <code>{esc(a_label)}</code><br>"
        f"B (candidate): <code>{esc(b_label)}</code></p>",
        f'<p class="{cls}"><strong>{esc(verdict(diff))}</strong></p>',
    ]
    first = diff.first_divergence
    if first is not None:
        parts.append(
            f"<p>First divergence: {esc(first.kind.value)} "
            f"<code>{esc(first.call)}</code> - {esc(first.detail)}</p>"
        )
        parts.append("<table>")
        parts.append("<tr>" + "".join(f"<th>{h}</th>" for h in _HEADERS) + "</tr>")
        for d in diff.differences:
            cells = (d.kind.value, _seq(d.a_sequence), _seq(d.b_sequence), d.call, d.detail)
            parts.append("<tr>" + "".join(f"<td>{esc(c)}</td>" for c in cells) + "</tr>")
        parts.append("</table>")
    parts += ["</body>", "</html>"]
    return "\n".join(parts) + "\n"
