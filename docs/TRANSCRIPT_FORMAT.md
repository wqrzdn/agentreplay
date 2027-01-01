# Transcript format (`agentreplay-transcript/1`)

`agentreplay import FILE` builds a normal session from a JSON file you or another tool
produced. It reconstructs *tool interactions only*; nothing is executed.

Two accepted shapes:

```json
[ {"tool": "fs", "operation": "read", "input": {"path": "a.py"}, "output": "print(1)"} ]
```

```json
{
  "format": "agentreplay-transcript/1",
  "session_id": "optional-id",
  "labels": {"source": "my-exporter"},
  "calls": [ ... ]
}
```

## Call object

| Key | Required | Meaning |
| --- | --- | --- |
| `tool` | yes | non-empty string |
| `operation` | yes | non-empty string |
| `input` | no | any JSON value (default `null`); part of the call identity |
| `output` | no | any JSON value (default `null`); mutually exclusive with `error` |
| `error` | no | `{"type": "pkg.ErrorName", "message": "..."}`; marks the call failed |
| `started_at` | no | ISO-8601 with a UTC offset, e.g. `2026-01-01T00:00:00Z` (default: import time) |
| `duration_ms` | no | number from 0 to 10^12 (default 0) |

Unknown keys (top level or per call), NaN/Infinity, duplicate keys and malformed values are
rejected with the call number; nothing is written on error.

## Behaviour

- `--session ID` overrides `session_id`; with neither, an id is generated. An existing
  session is never overwritten (exit 1).
- Redaction runs on input and output exactly as when recording.
- The result has `session_start`/`session_end`, a hash chain, and `imported: true` on each
  call, so `verify`, `inspect`, `compare` and replay work on it.
- For replay to match a wrapped Python tool, `input` must equal what the recorder would have
  stored: the bound-arguments mapping, e.g. `{"path": "a.py"}`.
- Limitation: imported data is only as trustworthy as its source; the hash chain proves the
  file has not changed since import, not that the transcript is accurate.
