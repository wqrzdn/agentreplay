# Design decisions

Each entry: the decision, why, and what would make us revisit it.

## D1 - Runtime dependencies: pydantic v2 and typer only

- **pydantic>=2.10** (earlier versions do not expose field aliases on the class): validates event records at the disk boundary (reading `events.jsonl`
  produced by another process or an older version), gives precise error messages, and
  serialises to JSON-compatible dicts. Writing that validation by hand would be more code
  and more bugs.
- **typer>=0.12**: CLI with typed options and `--help` generated from annotations; it brings
  `click` transitively. The CLI is the main user-facing surface, so this is worth one
  dependency.

Everything else (hashing, JSON, file locking, diffing) uses the standard library.

## D2 - Toolchain configuration

- Build backend: hatchling; the version lives in `src/agentreplay/__init__.py`
  (`[tool.hatch.version]`) so there is a single source of truth.
- ruff rule sets: E, F, W, I, B, UP, SIM, RUF (required) plus C4, PT, PL, N. `PLR2004`
  (magic values) is ignored globally because it is noisy for small literal comparisons.
- mypy `strict = true` with the pydantic plugin and `warn_unreachable`.
- pytest: `--strict-markers --strict-config`, `xfail_strict`, and `filterwarnings = error`
  so new warnings fail loudly instead of accumulating. Markers `live` and `slow` are
  registered; the gate runs `-m "not live"`.
- The development venv on the build machine is Python 3.14; the package declares
  `>=3.11` and targets 3.11 syntax (`ruff target-version = py311`, mypy
  `python_version = 3.11`). CI runs 3.11-3.13.

## D3 - Schema versioning: `"<major>.<minor>"` string on every event

- Every event carries `schema_version` (currently `"1.0"`, `agentreplay.models.SCHEMA_VERSION`).
- `Event.from_dict` / `from_json` check the version *before* field validation and raise
  `SchemaVersionError` for: a missing or malformed version, a different major, or a minor
  newer than the reader. Older minors of the same major are accepted.
- Models use `extra="forbid"`, so an unknown field is an error rather than silently dropped
  (silently dropping fields would also make the hash chain unverifiable). This is why a
  newer minor is rejected with "upgrade AgentReplay" instead of being read best-effort.
- Revisit when a second schema version is needed.

## D4 - Canonical JSON is strict; arbitrary values go through a separate `encode()` step

- `canonical_json(data)`: sorted keys (by code point), separators `,`/`:`, raw UTF-8
  (`ensure_ascii=False`), Python's shortest round-trip float repr, `allow_nan=False`. It
  only accepts the exact JSON types (`dict` with `str` keys, `list`, `str`, `int`, `float`,
  `bool`, `None`), rejects NaN/Infinity, lone surrogates, tuples and subclasses, and raises
  `CanonicalizationError` naming the JSON path. Strictness means a stored event can be
  re-serialised byte-for-byte, which the hash chain relies on.
- `encode(value)` maps arbitrary Python values into the JSON model using type-tagged
  objects `{"__agentreplay__": tag, "value": ...}` and reports the tags used
  (`Encoded.fallbacks`) so the recorder can flag them in event metadata. The full tag table
  is in the `agentreplay.canonical` module docstring. NaN/Infinity are *encoded* (tag
  `float`) rather than rejected, because tools legitimately return them.
- A user mapping that itself contains the key `__agentreplay__` (or has non-string keys)
  is stored with the `dict` tag as sorted `[key, value]` pairs, so a tag can never be
  confused with user data.
- Strings are not Unicode-normalised (NFC and NFD are distinct inputs, as they are distinct
  file names). `1` and `1.0` are distinct inputs.
- Arbitrary objects fall back to `repr()` with ` at 0x...` scrubbed, so two equal-looking
  instances share an identity. A custom `__repr__` that embeds other volatile data will
  still produce unstable identities; that is documented, not solved.
- Replay refuses input whose encoded form may stand for two different values
  (`is_ambiguous`), because answering it could return another call's result. Storing the
  object's state or the excluded fields instead was rejected: it would write to disk values
  that are kept out today, often secrets.
- A Pydantic model is stored as its `model_dump()`, so the author's exclusions and serializers
  decide what reaches disk. The dump is walked together with the model to tag nested classes
  and to mark (`"partial": true`) a model or dataclass that holds more than was stored.
- `decode()` restores the reversible tags (bytes, tuple, set, datetime, NaN, ...). `enum`,
  `model`, `dataclass` and `object` are left as tagged dicts because the class may not be
  importable or constructible at replay time.
- Two layers instead of one "smart" serialiser: if `canonical_json` also encoded, then
  re-serialising a stored (already encoded) value would re-escape it and change its hash.

## D5 - Call identity

- `identity_hash(tool, operation, input) = sha256(canonical_json({"v": 1, "tool": ...,
  "operation": ..., "input": ...}))`, lowercase hex. Putting the fields in a JSON object
  (rather than concatenating strings) makes field boundaries unambiguous. `v` lets the
  layout change in future without colliding with old identities.
- The input must already be encoded and redacted; `identity_hash` refuses
  non-JSON data instead of encoding on the caller's behalf, so recorder and replayer are
  forced through the same pipeline.
- The identity is derived from stored fields (`Event.identity()`), not stored separately,
  so it cannot disagree with the input it describes. A test pins the exact hash of one
  input so an accidental layout change fails loudly.

## D6 - Event shape and invariants

- Fields: `schema_version, session_id, event_id (uuid4 hex), sequence, kind, tool,
  operation, input, output, error{type, message}, status, started_at, duration_ns,
  metadata`. Every field is serialised, nulls included, so every line has the same shape.
- `error.type` is the qualified name (`builtins.FileNotFoundError`) so replay can
  find the type again if its module is already loaded.
- Invariants are enforced at construction: `tool_call` needs tool, operation, status and
  duration; `error` status needs an `error` and null `output`; session events carry no
  tool fields. `started_at` must be timezone-aware and is normalised to UTC.
- `from_json` rejects duplicate keys and NaN/Infinity/overflowing number literals, which
  `json.loads` would otherwise accept silently.
- Session ids become directory names, so they are restricted to 1-128 characters of
  `[A-Za-z0-9._-]`, must start with a letter or digit, must not end with `.` and must not
  be a reserved Windows device name.
- Session facts (`SessionMetadata`: id, AgentReplay and Python versions, platform, user
  labels) live in `metadata["session"]` of the `session_start` event, so a session is
  fully described by its event log alone.

## D7 - Hash chain and append-only JSONL store

- **Layout.** `<root>/<session_id>/events.jsonl` plus `writer.lock`. One canonical JSON event
  per line, `\n`-terminated, raw UTF-8. `.gitattributes` marks `*.jsonl` binary so Git on
  Windows never rewrites line endings in fixture logs.
- **Key order.** Only `output` keeps the key order the tool produced, because replay hands it
  back and an agent may depend on it (`json.dumps(rows)`). Everything else is sorted.
- **Chain.** `hash = sha256(event without the "hash" key, serialised as it is stored)`, so it covers
  `prev_hash`; `prev_hash` is the previous line's `hash`, and `GENESIS_HASH` (64 zeros)
  for line 1. The reader recomputes the hash over the *raw decoded line*, not over a
  pydantic re-dump, so chain checking does not depend on model normalisation. Both fields
  are optional on `Event` (an event that has not been appended has neither) but must be
  set together; the reader requires them on every committed line.
- **What it detects.** An edited line (hash mismatch on that line), an edited-and-rehashed
  line (the *next* line's `prev_hash` no longer links), deleted, inserted, duplicated or
  swapped lines, and a removed first line (`prev_hash` != genesis). The reader also checks
  consecutive `sequence` from 0 and a single `session_id`. **Not detected by the chain:**
  removing whole lines from the end, or rewriting the entire file with a freshly computed
  chain - the hash chain is tamper-*evident* for partial edits, not a signature. A missing
  `session_end` (checked by `verify`) covers the first case; nothing in v0.1 covers the
  second, and LIMITATIONS.md will say so.
- **Durability.** Each event is one `write` of the full line, then `flush`, then
  `os.fsync`, before `append` returns. On POSIX the session directory (and its parent when
  the directory is created) is fsynced so the new entries survive a power loss; Windows
  cannot fsync a directory and relies on NTFS metadata journaling. A failed write marks the
  writer broken: it refuses further appends, since the file may now end in a partial line.
- **Committed vs incomplete.** A line is committed iff its terminating `\n` is present.
  Because only the final line can lack one, the reader reports it as `IncompleteTail(line,
  offset, length)` and does not yield it, *even if its JSON happens to parse*: one simple
  rule instead of guessing. Every problem in a terminated line, including the last one, is
  an `IntegrityError` naming the 1-based line number. An unsupported schema version on a
  line raises `SchemaVersionError` (also naming the line) rather than an integrity error,
  so the user is told to upgrade rather than that the file is damaged.
- **Single writer.** An OS advisory lock on `writer.lock`: `fcntl.flock` on POSIX,
  `msvcrt.locking` on Windows. Chosen over an `O_EXCL` lock file because the OS releases
  it when the process dies, so a crashed recorder never leaves a stale lock (tested by
  killing a lock-holding child process). Both lock kinds also conflict between two handles
  inside one process (`flock` locks are per open file description, not per process as
  `lockf`/`fcntl` record locks are), so a second writer in the same program is rejected
  too. The lock file is never deleted, because unlinking a lock file another process may
  be opening is racy. Readers take no lock and can read a log while it is being written.
- **Write-once sessions.** Opening a writer on a log that already contains bytes raises
  `SessionExistsError`; an empty log (a writer opened and closed without appending) may be
  reused. Resuming or appending to an existing session is not supported: it would
  require re-validating the whole chain and deciding what to do with an incomplete tail.
- **Writer enforces order.** `append` requires the session's own id, sequence exactly
  `next_sequence` and an unchained event, and is serialised by a `threading.Lock`. The
  recorder assigns sequence numbers and appends under one lock so they cannot
  interleave.

## D8 - Redaction

- **Pipeline order.** `encode` -> `redact` -> hash/write (`RedactionPolicy.prepare`).
  Identity is hashed over the redacted form (`RedactionPolicy.identity`), which the recorder
  and replayer must both call with the same policy. Consequence, by design: two
  calls differing only in a redacted secret share one identity, and the stored hash cannot
  be brute-forced to recover the secret. A different policy yields different identities, so
  a session must be replayed with the policy it was recorded with.
- **Rules.** Key rules (case-insensitive fnmatch; the whole value under a matching key is
  replaced, any type), value rules (regex, in-place replacement, also applied to mapping
  keys), custom predicates `(path, value) -> bool`. Marker `[REDACTED:<rule_id>]`; key rule
  ids are `key:<lowercased pattern>`. Rule ids are restricted to `[A-Za-z0-9_.:*?-]` so a
  marker is unambiguous and is recognised for idempotence.
- **Defaults are broad on purpose** (`*token*` also hits `max_tokens`). Over-redaction costs
  some replay fidelity only when the redacted field would have distinguished two calls;
  leaking costs more. Users can pass their own `key_patterns`.
- **Fail closed.** A custom rule that raises aborts with `RedactionError`; nothing is written.
- **Key collisions.** Redacting mapping keys may map two keys to one text; later ones get a
  `#n` suffix (keys visited in sorted order, so this is deterministic).
- **Type-tagged shapes.** Encoding can move a field name out of a mapping key (a `dict` tag
  holds `[key, value]` pairs; a namedtuple is a `tuple` tag with `fields`) or hide text in
  base64 (`bytes`, `bytearray`, `str` with a lone surrogate). Redaction reads these tags, and
  re-sorts `dict` and `set` members afterwards so their order cannot depend on a secret.
- **Known gaps** (in LIMITATIONS.md): secrets in unknown formats are not detected; key rules
  do not apply inside the text of an `object` `repr`; `redact_event` refuses chained events
  because the hash would no longer match.

## D9 - Recorder

- **Events are written when a call finishes.** Sequence is assigned under the recorder lock
  at append time, so sequence = completion order; `started_at` can be out of order across
  threads. The tool itself runs outside the lock (slow tools do not serialise).
- **Input = bound arguments by parameter name, defaults applied** (`bind_arguments`, shared
  with replay). `f(1)` and `f(1, flag=False)` have one identity. Unbindable calls fall
  back to `{"__args__", "__kwargs__"}` and the tool's own `TypeError` is recorded.
- **Recording failures are loud.** If an input/output cannot be encoded (cycle) or the log
  cannot be written, the recording error is raised rather than returning the tool result,
  because a silent gap would make replay wrong. Exceptions from
  tools are recorded; one that is not an `Exception` (`KeyboardInterrupt`, `CancelledError`)
  is marked as interrupted, and replay refuses it.
- **Async tools:** `async def` tools are wrapped by an `async` wrapper that awaits the
  tool and records on completion (same path as sync, same identity). Replay returns an
  `async` stand-in that never calls or awaits the real tool. Generators and async
  generators are rejected with `RecorderError`: their output is a stream, not one value.
- **Incomplete sessions**: no `session_end` is written on process death; `verify` reports
  it. `session_end` carries `status=error` when the `with` body raised, plus call/error
  counts in metadata.
- **Metadata**: `encoding_fallbacks` (input/output type tags) and `redacted_rules` per call.

## D10 - Replayer

- **Identity + occurrence, never position alone.** Live input is bound with the same
  `bind_arguments`, redacted with the replayer's policy, hashed with `policy.identity`.
  The n-th live call of an identity is served by the n-th recorded call of that identity.
- **Ordered (`strict=True`, default) vs unordered (`strict=False`).** Strict raises
  `ReplayMismatchError` with kind `unknown_call`, `extra_call`, `order_divergence`, or
  `unconsumed_calls` (recorded calls left at normal `with` exit). Unordered tolerates only
  order divergence; unknown/extra calls still raise because there is no recorded answer.
  A matched call whose recording has no usable result raises `unreplayable_call` and counts
  as used; every other rejected call consumes nothing. Under threads, use unordered: sequence is completion order.
- **Exceptions**: rebuilt as the original type only if its module is already in
  `sys.modules` (a tampered log must not trigger imports), it is an `Exception` subclass
  and `cls(message)` constructs; else `ReplayedToolError(original_type, original_message)`.
  `str()` of some types (e.g. `KeyError`) therefore differs from the original.
- **Outputs are decoded from the on-disk form** with `canonical.decode`, so an agent gets
  bytes, tuples, sets and so on as the real tool returned them, and a later call that passes
  one on has the recorded identity. Classes are never imported or constructed (see D4), and
  redacted values stay markers. The limits are listed in LIMITATIONS.
- Incomplete recordings replay, but `session_complete` is False; `verify` is the
  integrity gate.

## D11 - Environment mode switch

- `agentreplay.session()` reads `AGENTREPLAY_MODE` (`record|replay|off`, default `off`),
  `AGENTREPLAY_SESSION`, `AGENTREPLAY_DIR`; keyword args override. Returns `Recorder`,
  `Replayer` or `NoOpSession` (wrap/tool return the function unchanged).
- Unknown mode and replay-without-session raise `ConfigError` (no silent fallback to `off`,
  which could run real tools when replay was intended).
- `session()` always replays in strict mode; for unordered replay construct `Replayer`
  directly (keeps the signature small; lint limit is 5 arguments).

## D12 - verify and inspect

- `verify_session()` wraps `SessionReader` and returns a `VerifyReport` instead of raising.
  Verdicts: `ok` (0), `integrity_failure` (1), `incomplete` (2). Integrity failure wins over
  incomplete. Only the first bad line is reported (the chain cannot be trusted past it).
- Incomplete = intact lines but no `session_end` and/or an unterminated final line. Framing
  violations (first event not `session_start`, duplicate start, events after end) are
  integrity failures. Whole lines deleted from the tail show as incomplete (D7 limit).
- Missing session -> exit 3; other AgentReplay errors -> exit 1. Click usage errors also
  exit 2; this overlap is inherent to the required 0/1/2 scheme and is documented in cli.py.
- `inspect` uses the strict reader: it refuses tampered logs (exit 1) and notes an
  incomplete tail. Input summary is canonical JSON truncated to 60 chars.
- Target resolution: an existing path wins unless `--dir` is given; otherwise the argument is
  a session id under `--dir` / `$AGENTREPLAY_DIR` / `.agentreplay`.

## D13 - Session comparison

- Alignment is an exact LCS (O(n*m) dynamic program) over identity keys
  `(tool, operation, SHA-256 of canonical input)`, not `difflib.SequenceMatcher`: difflib is a
  heuristic (junk handling, not always a longest match) and a comparator should be exact.
  The table is filled with the bit-parallel method of Crochemore and Hyyro: each row is one
  Python integer, one bit per cell. It picks the same pairs as the plain table, which needed
  about 800 MB for two sessions of 10,000 calls. Time and memory still grow with n*m.
- Outputs are compared as canonical JSON, because Python's `==` treats `True`, `1` and `1.0`
  as equal and a change between them would be missed.
- After alignment: matched pair -> `changed_status` (ok/error differ) else `changed_output`
  (output or error differ). Unmatched identical identities on both sides -> `reordered`.
  Inside a gap, same tool.operation on both sides with different input (paired in order) ->
  `changed_input`. Leftovers -> `removed` (A only) / `added` (B only).
- Only `tool_call` events are compared; timestamps, durations, event ids and session ids are
  ignored. A is the baseline, B the candidate. First divergence = first difference in order.
- CLI: `compare A B` exits 0 identical, 1 different, 3 session missing. Logs are read with the
  strict reader, so a tampered log is refused (exit 1).

## D14 - Failure analysis

- Operates on tool_call events via the strict reader (tampered logs are refused; use verify).
- Loop suspicion: identity key (tool, operation, input hash) occurring >= --loop-threshold
  times (default 3, minimum 2), regardless of adjacency, since agents often interleave a loop.
- Retry after failure: an error call followed later by any call with the same identity, reported
  with the retry status; one entry per failed call (next occurrence only).
- Incomplete termination: no session_end event or an incomplete final line.
- Errors counted per tool. analyze exits 0 whenever it ran (findings are information), 1 on
  error, 3 if the session is missing, so scripts can parse --json.

## D15 - Toy agent example
- The example agent uses paths relative to `--workdir` (it chdirs into it), so recorded call
  identities do not depend on the temp directory location; absolute temp paths would make every
  replay in a fresh directory a mismatch.
- `shell.tests` returns only `returncode` and `passed`, not raw unittest output, because the
  output contains timings that would make recordings of identical runs differ.
- Mismatch exits with code 4 in the example script only (not an AgentReplay CLI exit code).

## D16 - Documentation and CI
- The README quickstart is extracted from README.md and executed by
  `tests/integration/test_readme_quickstart.py`, so it cannot drift from the code.
- `ci.yml` runs ruff check, ruff format --check, mypy and pytest on ubuntu and windows
  for Python 3.11-3.13, plus a build job. The workflow has not been executed on GitHub from this
  environment (no network); it is untested until the first push.
- The sdist includes docs, examples and top-level policy files so the README links resolve.
- The version has a single source (`agentreplay.__version__`).

## D17 - Transcript importer

- Format `agentreplay-transcript/1`: a bare JSON list of calls, or an object with `calls`.
  Unknown keys are errors, not ignored, so a typo like `outptu` cannot silently become a
  recorded `null` output that replay would then serve.
- Imported sessions go through the normal `SessionWriter` and `RedactionPolicy`, so they are
  chained, framed by start/end events, redacted and replayable like recorded ones. Calls are
  marked `metadata.imported = true`; labels carry `imported_from` (file name only, not the
  path) and `transcript_format`.
- Validation happens for the whole file before anything is written, so a bad call leaves no
  partial session. Omitted `started_at` means the import time; omitted `duration_ms` means 0.
- Replay identity is computed from the imported `input` as given. A wrapped Python tool binds
  its arguments into a mapping, so import inputs as `{"param": value}` objects to match a
  tool called with keyword/positional arguments.
- No new dependency.
