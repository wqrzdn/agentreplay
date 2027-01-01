# AgentReplay

> **Status: v0.2.0, alpha.** The API and the on-disk format (schema 1.0) may still change.

A Python library and CLI that records the tool calls an AI agent makes, replays their
recorded results without running the tools, and compares two runs. When an agent causes a
regression, you can hold the tool results constant, change the agent and see what differs.

This is tool-interaction replay, not LLM determinism. Model sampling, hidden state and tools
you did not wrap can still change what an agent does. See
[docs/LIMITATIONS.md](docs/LIMITATIONS.md).

## Install

Python 3.11 or newer, from a checkout (not published to PyPI):

```console
python -m pip install -e .
```

## Quickstart

Save as `demo.py`:

```python
import agentreplay


def add(a: int, b: int) -> int:
    print("really adding")           # a real side effect, to show replay skips it
    return a + b


# Recorder, Replayer or no-op, chosen by environment variables
with agentreplay.session() as ar:
    add = ar.wrap(add, tool="math", operation="add")
    print(add(2, 3))
```

```console
$ export AGENTREPLAY_DIR=./sessions
$ AGENTREPLAY_MODE=record AGENTREPLAY_SESSION=demo python demo.py
really adding
5
$ agentreplay verify demo
OK: sessions/demo/events.jsonl
  events: 3 (1 tool calls)
$ agentreplay inspect demo
SEQ  TOOL.OPERATION  STATUS  MS     INPUT
0    session_start   -       -
1    math.add        ok      0.003  {"a":2,"b":3}
2    session_end     ok      -
$ AGENTREPLAY_MODE=replay AGENTREPLAY_SESSION=demo python demo.py
5
```

The replay prints `5` without `really adding`: the real function was not called. See
[examples/README.md](examples/README.md) for a changed agent and a replay mismatch.

## How it works

- Each session is an append-only `events.jsonl`, hash-chained and fsynced per event.
- Secrets matching the redaction rules are removed before anything is hashed or written.
  Unknown secret formats are not detected, so treat session files as sensitive.
- Replay matches on tool, operation, SHA-256 of the redacted input and the occurrence count of
  that call. Strict mode (the default) raises `ReplayMismatchError` on any divergence.
- `AGENTREPLAY_MODE` is `record`, `replay` or `off` (default). `AGENTREPLAY_SESSION` names the
  session and `AGENTREPLAY_DIR` the store (default `.agentreplay`). The `Recorder` and
  `Replayer` classes can also be used directly.

## Commands

A session is given as an id (under `--dir`) or a path. All commands accept `--json`.

| Command | Purpose | Exit codes other than 0 |
| --- | --- | --- |
| `verify S` | check hash chain, sequence, schema, start and end | 1 integrity, 2 incomplete, 3 not found |
| `inspect S` | timeline of calls | 1 error, 3 not found |
| `compare A B` | differences between two sessions (`--format md\|html`, `--show-diff`) | 1 different, unfinished or error, 3 not found |
| `analyze S` | first failure, loops, retries (`--loop-threshold N`) | 1 error, 3 not found |
| `import FILE` | session from a JSON transcript ([format](docs/TRANSCRIPT_FORMAT.md)) | 1 error |
| `version` | print the version | |

Usage errors, such as a bad option, exit 2.

[Architecture](docs/ARCHITECTURE.md), [design decisions](docs/DESIGN_DECISIONS.md),
[limitations](docs/LIMITATIONS.md), [performance](docs/PERFORMANCE.md),
[development](docs/DEVELOPMENT.md), [contributing](CONTRIBUTING.md),
[security](SECURITY.md), [changelog](CHANGELOG.md). MIT licence, see [LICENSE](LICENSE).
