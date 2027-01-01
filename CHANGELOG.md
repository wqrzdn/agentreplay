# Changelog

All notable changes are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project aims to follow
[Semantic Versioning](https://semver.org/) once released.

## [Unreleased]

## [0.2.0] - 2026-12-31

### Fixed
- An interrupted write leaves a session reported as incomplete, not as tampered with.
- A forked child cannot write into its parent's session.
- A call whose result cannot be stored stays in the log and is refused on replay, so later
  results do not shift onto earlier calls.
- Bad input (empty or deeply nested logs, extreme transcript values, invalid labels or
  session ids) gives an error message instead of a traceback, and a refused import writes
  nothing.
- `compare` no longer reports an unfinished or empty session as identical.
- The Markdown report does not turn recorded text into links.
- Methods, callable instances and `functools.partial` include the bound object and arguments
  in the call identity, so replay cannot answer one object with another's result. This also
  holds for classes that define `__get__`, state kept in `__slots__`, and a `partial` inside
  another wrapper.
- Nested Pydantic models keep their class in the identity, and a model or dataclass holding
  values that are not stored is refused on replay. Sessions recorded earlier with a nested
  model as input have to be recorded again.
- A Pydantic field is redacted if its name or any of its aliases matches a key rule (see
  LIMITATIONS for custom serializers), and a
  Pydantic dataclass honours `exclude=True` and its serializers.
- Pydantic 2.10 or later is required.
- Replay returns dicts with the key order the tool produced. Existing logs stay valid,
  but an older AgentReplay may report a new log as edited.
- The URL password rule stops at the end of a URL in JSON, CSV or Python text in most cases
  (see LIMITATIONS), so two different calls no longer look the same because of it. It now also covers e-mail
  addresses and access keys as user names, and `:\/\/` in JSON.
- Repeated keys in a mapping, such as HTTP headers or query parameters, are all recorded.
- A `(str, Enum)` dict key is stored, redacted and replayed by its value.
- A secret inside a dict key no longer makes an identical call fail to match on replay.
- A `time` keeps its zone in the identity, and a `deque` is stored and restored as one.
- A call that could not be written to the log leaves the session incomplete.
- URLs with a port and an `@` in the query are no longer redacted as credentials.
- Cancelled calls are recorded and refused on replay; a call still being prepared or
  running at exit leaves the session incomplete.
- A mismatch the agent catches is logged and marks the replay report as not ok.

### Added
- `agentreplay compare --show-diff` adds unified diffs of changed outputs (text and JSON
  line diffs; binary outputs summarised) to text and `--json` output.
- `agentreplay import FILE`: build a hash-chained, replayable session from a generic JSON
  transcript of tool calls (`docs/TRANSCRIPT_FORMAT.md`); inputs and outputs are redacted.
- `agentreplay compare --format md|html` renders a deterministic report (HTML is
  self-contained and escaped); `--format` cannot be combined with `--json` (exit 2).
- `async def` tools can be wrapped by `Recorder` and `Replayer` (awaited and recorded on
  completion; replay never calls or awaits the real tool).

### Changed
- `compare` reports outputs that differ only in JSON type, such as `true` and `1` or `1` and
  `1.0`, as `changed_output`.
- `compare` needs much less memory for large sessions; the alignment it picks is unchanged.
- Replay returns bytes, tuples, sets, datetimes, decimals, UUIDs, paths, NaN and dicts with
  non-string keys as those types, not as lists or tagged dicts.
- The importer escapes an `__agentreplay__` key in a transcript, so it is replayed as data.
- Replay refuses (`ambiguous_input`) a call whose input holds an object shown only by its
  memory address, or a model with excluded fields, instead of possibly answering it with
  another call's result.
- Redaction also covers URL passwords with no user name or holding `@`, tokens that follow
  `_` or an escaped newline, and PGP private key blocks.
- Generator and async-generator functions are rejected with `RecorderError`, including
  objects whose `__call__` is one.
- A tool's input is recorded as it was passed, even if the tool changes its arguments. An
  input that cannot be recorded now raises before the tool runs.
- A tool error whose message holds a lone surrogate is recorded (escaped) and the original
  exception reaches the caller.
- Objects with `async def __call__` record and replay the awaited result.
- Redaction now covers namedtuple fields, dicts with non-string keys or an `__agentreplay__`
  key, and text inside `bytes`, `bytearray` and surrogate strings. Namedtuples are stored with
  their field names, so a session recorded earlier with a namedtuple input does not
  replay-match and has to be recorded again.

## [0.1.0] - 2026-11-30

First release. Release-candidate review: every README command was run and its output
checked; branch coverage 96% (see docs/DEVELOPMENT.md).

### Added

- Event model with schema versioning, canonical JSON and call-identity hashing.
- Append-only, hash-chained, fsynced JSONL session store with single-writer locking and
  truncated-tail detection.
- Redaction policy applied before hashing and writing.
- `Recorder` SDK (decorator and `wrap`) and `Replayer` with identity + occurrence matching,
  strict and unordered modes.
- Environment-driven mode switch (`AGENTREPLAY_MODE`, `AGENTREPLAY_SESSION`,
  `AGENTREPLAY_DIR`).
- CLI: `verify`, `inspect`, `compare`, `analyze` (all with `--json`).
- Toy agent example and end-to-end walkthrough.
- Documentation, CI workflow and packaging metadata.
