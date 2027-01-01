# Architecture

AgentReplay is a library plus a CLI. Nothing runs in the background; every component is a
plain Python module under `src/agentreplay/`.

## Data flow

```text
                 record                                         replay
 tool call ──► Recorder.wrap ──► bind_arguments            tool call ──► Replayer.wrap
                    │                 │                                      │
                    │            canonical.encode                       bind_arguments
                    │                 │                                      │
                    │         RedactionPolicy.prepare                 canonical.encode
                    │                 │                                      │
                    │      identity_hash (redacted form)            RedactionPolicy.prepare
                    │                 │                                      │
                    ▼                 ▼                                      ▼
              real tool runs    Event(model) ──► SessionWriter       identity + occurrence
                                                    │                lookup in SessionLog
                                  events.jsonl (hash chain,                  │
                                  flush + fsync, writer.lock)         recorded output/exception
                                                    │                 (real tool NOT called)
                                                    ▼
                                SessionReader / read_session ◄──────── used by Replayer
                                      │
              ┌───────────────┬───────┴────────┬────────────────┐
              ▼               ▼                ▼                ▼
        verify_session   timeline (inspect)  compare        analyze
              └───────────────┴──── cli.py (Typer) ───────────┘
```

`agentreplay.session()` (`session.py`) reads `AGENTREPLAY_MODE`, `AGENTREPLAY_SESSION` and
`AGENTREPLAY_DIR` and returns a `Recorder`, a `Replayer` or a `NoOpSession`, so an agent
script is wired once and switched by environment.

## Modules

| Module | Responsibility |
| --- | --- |
| `canonical.py` | `canonical_json`, `encode`/`decode` (type-tagged fallbacks), `identity_hash` |
| `models.py` | Pydantic `Event`, `SessionMetadata`, schema versioning (`SCHEMA_VERSION`) |
| `redact.py` | `RedactionPolicy`: key patterns, value regexes, custom rules; `prepare`, `identity` |
| `store.py` | `SessionWriter` (append, fsync, hash chain, advisory lock), `SessionReader`, `read_session`, `IncompleteTail` |
| `recorder.py` | `Recorder`: `tool` decorator, `wrap`, `bind_arguments`, sequence assignment under a lock |
| `replayer.py` | `Replayer`: identity + occurrence matching, strict/unordered modes, `ReplayReport` |
| `session.py` | environment-driven mode switch, `NoOpSession` |
| `verifier.py` | `verify_session` -> `VerifyReport` (ok / integrity_failure / incomplete) |
| `timeline.py` | rows for `inspect` |
| `compare.py` | exact LCS alignment over identity keys; difference classification |
| `report.py` | Markdown and HTML rendering of a `compare` result |
| `importer.py` | build a session from a JSON transcript |
| `analyze.py` | first failure, loop suspicion, retries after failure, errors per tool |
| `cli.py` | Typer commands `verify`, `inspect`, `compare`, `analyze`, `import`, `version` |
| `errors.py` | one exception hierarchy rooted at `AgentReplayError` |

## On-disk layout

```text
<AGENTREPLAY_DIR>/<session_id>/events.jsonl    one JSON event per line, keys sorted except in `output`
<AGENTREPLAY_DIR>/<session_id>/writer.lock     OS advisory lock, never deleted
```

A session is `session_start`, zero or more `tool_call` events, then `session_end`. Each event
carries `schema_version`, `prev_hash` and `hash`. The exact chain definition, durability
rules and truncated-tail handling are in `DESIGN_DECISIONS.md` (D3, D4, D7).

## Invariants the modules rely on

1. Identity is `(tool, operation, SHA-256 of canonical JSON of the redacted, encoded input)`.
   Recorder and replayer use the same `bind_arguments` -> `encode` -> `policy.prepare` ->
   `policy.identity` pipeline (D5, D8, D9, D10).
2. Redaction happens before anything is hashed or written.
3. Replay never calls the real tool; a mismatch raises instead of guessing.
4. Readers treat only a missing final newline as an incomplete tail; any other damage is an
   `IntegrityError` naming the line.
