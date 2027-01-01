# Example: the toy coding agent

`toy_agent/agent.py` is a scripted agent (no LLM, no network) that fixes a bug in
`toy_agent/sample_repo/` using three tools: `fs.read`, `fs.write` and `shell.tests`
(runs `python -m unittest`). It has two versions:

- **v1**: read `calc.py`, read `test_calc.py`, run tests (fail), write the fix, run tests (pass).
- **v2**: the same, but it reads `README.md` first and writes a slightly different fix.

The script is wired with `agentreplay.session()`, so the same file records, replays or runs
untouched according to `AGENTREPLAY_MODE`. This walkthrough is executed end to end by
`tests/integration/test_walkthrough.py`.

Remember: this is **tool-interaction** replay. A real LLM agent's own behaviour can still
vary between runs; here the "agent" is deterministic code, which keeps the demo exact.

## Setup

Run from the repository root (Windows users: use `.venv\Scripts\python.exe` and set the
environment variables with `$env:NAME = "value"` in PowerShell).

```bash
cp -r examples/toy_agent/sample_repo /tmp/repo        # the agent edits this copy
export AGENTREPLAY_DIR=/tmp/agentreplay-store          # where sessions are stored
AGENT="python examples/toy_agent/agent.py --workdir /tmp/repo"
```

## 1. Record v1

```bash
AGENTREPLAY_MODE=record AGENTREPLAY_SESSION=v1 $AGENT --version v1
# tests before fix: fail
# tests after fix: pass
agentreplay verify v1          # exit 0: hash chain intact, session complete
agentreplay inspect v1         # timeline of the 5 tool calls
```

The real tools ran: `/tmp/repo/calc.py` is now fixed.

## 2. Replay v1 (no tools executed)

Restore the buggy repo, then replay:

```bash
rm -rf /tmp/repo && cp -r examples/toy_agent/sample_repo /tmp/repo
AGENTREPLAY_MODE=replay AGENTREPLAY_SESSION=v1 $AGENT --version v1
# tests before fix: fail
# tests after fix: pass
grep "a - b" /tmp/repo/calc.py    # the bug is still there: write_file never ran
```

The output is identical to the recording, yet no file was written and no test process was
started: recorded results were substituted for the real calls.

## 3. Change the agent (v2) and replay v1 strictly

```bash
AGENTREPLAY_MODE=replay AGENTREPLAY_SESSION=v1 $AGENT --version v2
# REPLAY MISMATCH: replay of session 'v1' has no recorded call matching this request:
#   expected seq 1 fs.read(...calc.py...); got fs.read(...README.md...). ...
# (exit code 4)
```

v2 asks for `README.md`, which v1 never read. Strict replay refuses to guess: it raises
`ReplayMismatchError` with expected vs actual instead of substituting a different file's
contents.

## 4. Record v2 and compare

```bash
AGENTREPLAY_MODE=record AGENTREPLAY_SESSION=v2 $AGENT --version v2
agentreplay compare v1 v2
# DIFFERENT: A has 5 tool calls, B has 6
# first divergence: added fs.read - only in B
#   ... changed_input for the write (different fix text)
agentreplay compare v1 v1      # IDENTICAL, exit 0
agentreplay analyze v1         # first failure, retries, per-tool error counts
```

`compare` exits 1 when sessions differ, 0 when identical.
