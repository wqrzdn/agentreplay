# Limitations

## What replay is, and is not

AgentReplay replays **tool interactions**. It is not guaranteed reproduction of an LLM
conversation. Model sampling, hidden state (caches, clocks, environment) and side effects of
code that is not wrapped can still change an agent's behaviour between runs. Replay holds the
*tool results* constant; it does not hold the *agent* constant.

- **Only wrapped tools are captured.** A call that bypasses `wrap` / `@tool` is neither
  recorded nor replayed, and runs for real in replay.
- **LLM responses are not recorded or replayed.**
- **Four kinds of value are not restored on replay:** enum, Pydantic model, dataclass and any
  other object. They come back as tagged dicts
  (`{"__agentreplay__": ..., "class": ..., "value": ...}`), because replay does not import or
  construct recorded classes. A set or dict that holds one as a member or key comes back
  tagged too. An agent that reads attributes of such a result, or passes it to a later tool,
  behaves differently in replay.
- A replayed dict keeps its key order, except one with non-string keys, which comes back sorted
  by key. Inputs that differ only in key order count as the same call, and `compare` ignores it
  too. The order of pairs does count in a mapping that repeats a key.
- **Restored values have the plain type.** A subclass of `str`, `int`, `dict` and the like
  comes back as the base type, `memoryview` as `bytes`, any path as `pathlib.Path`, and a
  namedtuple as a namedtuple with the same field names but another class name. A datetime
  keeps its UTC offset, not its zone name, also for identity. A `time` comes back without its
  named zone.
- **Redacted values stay as `[REDACTED:<rule>]` markers**, so their type can differ from the
  original. A set or dict whose members become equal after redaction comes back tagged, so
  that none is dropped.
- **Exceptions** are rebuilt as the original type only if its module is already imported and
  `cls(message)` works; otherwise `ReplayedToolError` carries the original type name.
  `str()` of some exception types (e.g. `KeyError`) differs from the original.
- **Changes a tool makes to its arguments are not replayed.** The input is recorded as it
  was passed in, but replay never runs the tool, so a list or object the real tool would have
  changed stays unchanged. A later call that passes it again will not match.
- Lone surrogates in an exception message are stored, and replayed, as `\udcff`-style text.
- A plain `def` that returns a coroutine or other awaitable is treated as synchronous, and the
  awaited result is not recorded. Declare the tool `async def`.
- **Non-deterministic inputs break matching.** If a tool's input contains a timestamp, random
  id or temp-dir path, the call identity differs on every run and strict replay reports a
  mismatch. Arbitrary objects fall back to `repr()` (with `at 0x...` scrubbed); a `repr` with
  other volatile data gives unstable identities.
- **Some inputs cannot be replayed.** A call whose input holds an object with only a memory
  address in its `repr` (a class instance, an iterator, a function) is recorded, but replay
  refuses it with `ambiguous_input`. That includes the object behind a method, unless it has
  no attributes and no base class.
  So is a Pydantic model or dataclass holding values that are not stored: `exclude=True` fields,
  fields left out or renamed by a `model_serializer` (or any serializer that turns a model into
  something other than a dict), `Iterable[...]` fields, fields of a subclass that the declared
  type does not have (use `SerializeAsAny`), attributes that are not dataclass fields, and
  private attributes that do not equal their default (or whose `default_factory` is not a plain
  container type such as `dict`).
- A model that Pydantic cannot dump in Python mode, such as one with a `set` of frozen models,
  cannot be recorded. The call raises before the tool runs.
- **A custom `__repr__` is trusted.** If it leaves out or shortens something that matters
  (`Big([0, 1, ...])`, a large NumPy array, a compiled regex over 200 characters), two different
  objects share an identity and replay answers one with the other's result. The same goes for
  values that a Pydantic serializer changes, and for `SecretStr`, which always shows as
  `**********`.
- A `dict`, `list` or other container subclass is stored by its contents only. Its class and
  any attributes set on it are not part of the identity. A mapping that repeats a key, such as
  HTTP headers, is recorded in full but comes back on replay as a tagged dict of pairs. Inside
  a Pydantic model it may not be recorded in full, and replay then refuses the call.
- An attribute on a Pydantic model that is not a field (one forced on with `object.__setattr__`,
  an extra `__slots__` entry, a SQLModel `Relationship`) is not seen.
- A `model_dump` override is used. If it takes no `**kwargs` the call cannot be recorded, and if
  it drops fields replay refuses the call.
- **Threads:** the sequence number is completion order. Use `Replayer(strict=False)`
  (unordered) for concurrent tools. `session()` always replays strictly.
- `async def` tools are supported; generator and async-generator tools are rejected
  (`RecorderError`). Concurrent awaits record in completion order, so use
  `Replayer(strict=False)` when an agent gathers tasks.
- A call that is cancelled or interrupted (`CancelledError`, `KeyboardInterrupt`) is recorded
  as such, and replay refuses it because the outcome cannot be reproduced.
- A session that ends while a call is still running has no `session_end` (incomplete).
- **Nested wrapped tools** cannot be replayed strictly: the inner call is recorded first, and
  replay never runs the outer tool. Wrap one level only.
- A mismatch the agent catches does not raise again. It is logged when the block ends and
  `report().ok` is `False`; check it if the agent handles tool errors broadly.
- **State in closures, globals, function attributes or class attributes is not part of a
  call's identity**, even if a wrapper object reads an attribute copied from its function. Nor
  is the state of a transparent proxy (as `wrapt` makes), which looks like its function. The
  arguments are, including those fixed by `functools.partial`, and so is the object a method
  or callable instance belongs to. If a tool changes state that its object's `repr` shows (a
  call counter, say), later calls will not match on replay, which never runs the tool.
- A class-based decorator that sets attributes of its own counts as such an object, so it
  needs a `__repr__` that shows them, or replay refuses it.
- An incomplete session can be replayed; check `session_complete`, or run `verify` first. If
  a call is missing from it, a later result can be returned for that call.
- A session is write-once: an existing session cannot be resumed or appended to.
- Only the process that opened a session can write to it. A forked child that calls a wrapped
  tool gets a `StoreError`.
- A result that cannot be stored (a reference cycle, an integer of thousands of digits) makes
  the recording call raise. The call stays in the log without its output, and replay refuses
  it.
- A replayed `OSError` such as `FileNotFoundError` carries the message but not `errno` or
  `filename`. Any exception is rebuilt from its message alone, so attributes that its class
  sets from other arguments (`status`) are missing or wrong.
- A session must be replayed with the redaction policy it was recorded with.

## Integrity

The hash chain is tamper-*evident*, not tamper-*proof*.

- It detects edited, deleted, inserted, duplicated and swapped lines in the middle of a log.
  Reordering the keys of a line, other than in its `output`, changes no value and is not reported.
- It does **not** detect someone rewriting the whole file with a freshly computed chain; it
  is not a signature. Removing whole lines from the end shows up only as a missing
  `session_end` (reported as incomplete).
- A session whose process died is reported as incomplete (`verify` exit 2).
- The session id inside a log is not checked against its directory name, so a log copied into
  another session's directory verifies.

## Redaction

- Only known patterns are removed: key names (`*token*`, `password`, `api_key`, ...) and a set
  of common secret formats. **Secrets in unknown formats are not detected.**
- Default key patterns are deliberately broad (`*token*` also matches `max_tokens`), which can
  reduce replay fidelity when the redacted field distinguished two calls.
- Value patterns are applied to `bytes` read as UTF-8. Secrets in compressed, encrypted or
  UTF-16 data, or inside `memoryview` slices of such data, are not detected.
- An enum dict key is matched by its value, not its member name, so `Field.PASSWORD = auto()`
  used as a key is not recognised.
- Key names do not apply inside text. An object stored as its `repr()` (any class that is not
  a dataclass, Pydantic model or namedtuple) is checked by value patterns only, so
  `Login(password='...')` in a custom class's `repr` is kept unless the value itself matches.
- A URL password is not detected if it holds a raw `/`; if it looks like a port, meaning 1 to 5
  digits followed by a quote, backslash, closing bracket, `&`, `,`, `;` or `|`, or by `?` or `#`
  with a `=` or quote before any `@` (`12?a=`); if it or the user name holds a quote that is
  followed by punctuation such as `,` or `)`, or a backslash before a quote, slash, backslash or
  one of `nrtux`, because that is how a URL ends inside JSON or Python text; or if the user name
  holds `?` or `#`. Of a password with an `@` and after that something like `host.name,` or
  `host.name?`, only the first part is redacted.
- In turn, the URL rule can remove too much. Whatever stands between a `:` after `://` and a
  later `@` counts as a password when no space, slash, closing quote or port is between them:
  `http://h:80?q@x`, or `db://u:pw@h1,a@x`, where `h1` could be part of the password. Calls that
  differ only there share one identity.
- Pydantic models are dumped in Python mode, so a serializer with `when_used="json"` does not
  mask anything in the log. A standard dataclass field is stored even if it has `repr=False`.
- A custom serializer or `model_dump` override that wraps, reorders or renames data can hide
  which model a value came from. Fields in it are then redacted by the names it wrote, not by
  their aliases.
- An object stored as its `repr()` shows whatever that text shows. A model inside one, such as
  in `some_dict.values()` or a `SimpleNamespace`, shows its `exclude=True` fields too.
- An exception message is checked by value patterns only. Pydantic's `ValidationError`, for
  one, quotes the rejected input.
- Key names cannot apply where there is no name: to the arguments of a call that does not fit
  the tool's signature, or to an alias of a `TypedDict` key.
- A credential split from its name, such as `["Authorization", "Basic dXNlcjpwYXNz"]` in a
  list of header pairs, is not detected.
- The user name in a URL is redacted together with the password.
- Because identity is hashed over the redacted form, two calls that differ only in a redacted
  secret share one identity.

## Scale

- `compare` uses an exact alignment whose time and memory grow with the product of the two
  call counts.
- Readers load a whole session; there is no streaming index and no performance guarantee
  for very large logs.
- Sessions are local files. There is no distributed storage and no UI.

## Out of scope (not built)

Claude Code / Codex integration, universal framework adapters, replay of LLM responses,
distributed storage, a UI.

## Platforms

Developed on Linux and intended to work on Windows (`msvcrt` locking, no directory fsync).
CI runs on both (see `.github/workflows/ci.yml`), but Windows has had less manual use.
