"""Canonical JSON, the type-tagged fallback for non-JSON values, and call identity.

Two layers, kept deliberately separate:

* :func:`encode` turns an *arbitrary* Python value into the JSON data model. Values JSON
  cannot represent (bytes, tuples, sets, NaN, datetimes, objects, ...) become a documented
  *type-tagged* object ``{"__agentreplay__": "<tag>", "value": ...}`` and the tags used are
  reported so the caller can flag them in event metadata. :func:`decode` reverses the tags
  that are losslessly reversible.
* :func:`canonical_json` serialises data that is *already* in the JSON data model, and is
  strict: it rejects NaN/Infinity, non-string keys, tuples, subclasses of the JSON types and
  strings that are not valid Unicode scalar sequences. It never guesses.

The canonical form is: keys sorted by code point, separators ``,`` and ``:`` with no
whitespace, non-ASCII characters emitted as raw UTF-8 (no ``\\u`` escapes), floats in
Python's shortest round-trip ``repr``. Strings are *not* Unicode-normalised: NFC and NFD
spellings of the same text are different inputs, exactly as they are different file names
on most file systems.

Call identity is ``SHA-256(canonical_json({"v": 1, "tool": ..., "operation": ...,
"input": ...}))`` over the already-encoded and already-redacted input.

The fallback tags (see ``docs/DESIGN_DECISIONS.md`` D4 for the rationale):

==============  ===========================================  ==========
tag             ``value``                                    reversible
==============  ===========================================  ==========
``float``       ``"nan"``, ``"inf"`` or ``"-inf"``           yes
``str``         base64 of UTF-8 with ``surrogatepass``       yes
``bytes``       base64                                       yes
``bytearray``   base64                                       yes
``tuple``       list of encoded items; a namedtuple also     yes
                has ``"fields"``
``set``         list of encoded items, canonically sorted    yes
``frozenset``   list of encoded items, canonically sorted    yes
``dict``        list of ``[key, value]`` pairs, sorted       yes
``datetime``    ISO 8601 string                              yes
``date``        ISO 8601 string                              yes
``time``        ISO 8601 string                              yes
``timedelta``   ``[days, seconds, microseconds]``            yes
``decimal``     ``str(value)``                               yes
``uuid``        canonical hyphenated string                  yes
``deque``       list of encoded items; plus ``"maxlen"``     yes
``path``        POSIX-style string (``as_posix()``)          as ``Path``
``multidict``   list of ``[key, value]`` pairs in order,     no
                used when a key repeats
``enum``        encoded ``.value``; plus ``"class"``         no
``model``       encoded ``model_dump()``; plus ``"class"``   no
``dataclass``   encoded field dict; plus ``"class"``         no
``object``      ``repr()`` with ``at 0x...`` scrubbed;       no
                plus ``"class"``
==============  ===========================================  ==========

A ``model`` or ``dataclass`` also has ``"partial": true`` when it holds values that were not
stored, such as excluded fields or private attributes; replay refuses such an input.

They also list ``"aliases"`` as ``[name, alias]`` pairs, so that redaction sees every name a
field goes by. A ``time`` with a named zone has ``"zone"``, as its text shows no offset.

The ``dict`` tag is used when a mapping has a non-string key, a key that is not valid
Unicode, or a key literally named ``__agentreplay__``; this last rule guarantees that any
encoded object containing ``__agentreplay__`` is a tag and never user data.
"""

from __future__ import annotations

import base64
import collections
import contextlib
import dataclasses
import datetime as dt
import decimal
import enum
import functools
import hashlib
import inspect
import json
import math
import pathlib
import re
import uuid
from collections.abc import Iterator, Mapping
from typing import Any, Final, cast

from pydantic import AliasChoices, AliasPath, BaseModel, JsonValue, RootModel, TypeAdapter

from agentreplay.errors import CanonicalizationError

__all__ = [
    "IDENTITY_VERSION",
    "MARKER_PREFIX",
    "TAG_KEY",
    "Encoded",
    "JsonValue",
    "canonical_bytes",
    "canonical_json",
    "decode",
    "encode",
    "identity_hash",
    "instance_attributes",
    "is_ambiguous",
    "sha256_hex",
]

TAG_KEY: Final = "__agentreplay__"
"""Key that marks a type-tagged fallback object."""

IDENTITY_VERSION: Final = 1
"""Version of the identity-hash payload layout; bumping it changes every identity."""

MARKER_PREFIX: Final = "[REDACTED:"
"""Start of every redaction marker."""

_EMPTY_CONTAINERS: Final = (dict, list, set, collections.deque, collections.OrderedDict)
_ADDRESS_RE: Final = re.compile(r" at 0x[0-9A-Fa-f]+")
_CONTAINERS: Final = (Mapping, list, tuple, set, frozenset, collections.deque, BaseModel)


@dataclasses.dataclass(frozen=True, slots=True)
class Encoded:
    """Result of :func:`encode`: JSON-model data plus the fallback tags that were needed."""

    value: JsonValue
    fallbacks: frozenset[str]

    @property
    def is_plain_json(self) -> bool:
        """True when the original value needed no type-tagged fallback."""
        return not self.fallbacks


# --------------------------------------------------------------------------- canonical


def canonical_json(data: JsonValue, *, sort_keys: bool = True) -> str:
    """Serialise JSON-model *data* canonically. Strict: see the module docstring.

    With ``sort_keys=False`` keys keep the order of *data*, which a stored output needs.

    Raises:
        CanonicalizationError: *data* is outside the JSON data model. Pass arbitrary Python
            values through :func:`encode` first.
    """
    try:
        _check_json_model(data, "$", set())
        return json.dumps(
            data, sort_keys=sort_keys, separators=(",", ":"), ensure_ascii=False, allow_nan=False
        )
    except CanonicalizationError:
        raise
    except (
        ValueError,
        RecursionError,
    ) as exc:  # e.g. an int beyond the interpreter's int->str digit limit
        raise CanonicalizationError(f"cannot serialise value canonically: {exc}") from exc


def canonical_bytes(data: JsonValue) -> bytes:
    """UTF-8 bytes of :func:`canonical_json`."""
    return canonical_json(data).encode("utf-8")


def sha256_hex(data: bytes) -> str:
    """Lower-case hex SHA-256 of *data*."""
    return hashlib.sha256(data).hexdigest()


def identity_hash(tool: str, operation: str, input_data: JsonValue) -> str:
    """Return the call identity hash for ``(tool, operation, input)``.

    *input_data* must already be in the JSON data model (the output of :func:`encode`, after
    redaction). Hashing never encodes on the caller's behalf, so a stored event and a live
    call hash identically only if both went through the same encode/redact pipeline.
    """
    payload: JsonValue = {
        "v": IDENTITY_VERSION,
        "tool": tool,
        "operation": operation,
        "input": input_data,
    }
    return sha256_hex(canonical_bytes(payload))


def _check_json_model(data: object, path: str, active: set[int]) -> None:
    # Exact type checks: subclasses (IntEnum, OrderedDict, str subclasses) are rejected so
    # that serialisation can never depend on a subclass's custom __repr__ or iteration.
    kind = type(data)
    if data is None or kind is bool or kind is int:
        return
    if isinstance(data, float) and kind is float:
        if not math.isfinite(data):
            raise CanonicalizationError(
                f"{path}: {data!r} is not valid JSON; encode() maps it to a tagged float"
            )
        return
    if isinstance(data, str) and kind is str:
        _check_unicode(data, path)
        return
    if isinstance(data, list | dict) and kind in (list, dict):
        if id(data) in active:
            raise CanonicalizationError(f"{path}: structure refers to itself")
        active.add(id(data))
        if isinstance(data, list):
            for i, item in enumerate(data):
                _check_json_model(item, f"{path}[{i}]", active)
        else:
            for key, value in data.items():
                if type(key) is not str:
                    raise CanonicalizationError(
                        f"{path}: key {key!r} is a {type(key).__name__}; JSON keys must be str"
                    )
                _check_unicode(key, f"{path} key")
                _check_json_model(value, f"{path}.{key}", active)
        active.discard(id(data))
        return
    raise CanonicalizationError(
        f"{path}: {kind.__name__} is not part of the JSON data model; pass the value "
        "through agentreplay.canonical.encode() first"
    )


def _check_unicode(text: str, path: str) -> None:
    if not _is_utf8_encodable(text):
        raise CanonicalizationError(
            f"{path}: string contains a lone surrogate and is not valid UTF-8; "
            "encode() maps it to a tagged str"
        )


def _is_utf8_encodable(text: str) -> bool:
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


# --------------------------------------------------------------------------- encode


def encode(value: object) -> Encoded:
    """Convert an arbitrary Python value to the JSON data model.

    Plain JSON values (including subclasses such as ``OrderedDict`` or ``str`` subclasses)
    come back as their plain JSON equivalents. Everything else is type-tagged; the set of
    tags used is returned in :attr:`Encoded.fallbacks`.

    Raises:
        CanonicalizationError: *value* contains a reference cycle or nests too deeply.
    """
    tags: set[str] = set()
    try:
        result = _encode(value, tags, set())
    except RecursionError as exc:
        raise CanonicalizationError("value nests too deeply to encode") from exc
    return Encoded(result, frozenset(tags))


def _tagged(
    tag: str, payload: JsonValue, tags: set[str], cls: type | None = None
) -> dict[str, JsonValue]:
    tags.add(tag)
    out: dict[str, JsonValue] = {TAG_KEY: tag, "value": payload}
    if cls is not None:
        out["class"] = f"{cls.__module__}.{cls.__qualname__}"
    return out


def _sort_key(item: JsonValue) -> str:
    return canonical_json(item)


def _encode(value: object, tags: set[str], active: set[int]) -> JsonValue:  # noqa: PLR0911, PLR0912
    # Order matters: bool before int, Enum before int/str, datetime before date.
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, enum.Enum):
        return _tagged("enum", _encode(value.value, tags, active), tags, type(value))
    if isinstance(value, int):
        return int(value)
    if isinstance(value, float):
        if math.isfinite(value):
            return float(value)
        spelled = "nan" if math.isnan(value) else ("inf" if value > 0 else "-inf")
        return _tagged("float", spelled, tags)
    if isinstance(value, str):
        text = str.__str__(value)  # the content, whatever a subclass prints
        if _is_utf8_encodable(text):
            return text
        raw = text.encode("utf-8", "surrogatepass")
        return _tagged("str", base64.b64encode(raw).decode("ascii"), tags)
    if isinstance(value, bytes | bytearray | memoryview):
        tag = "bytearray" if isinstance(value, bytearray) else "bytes"
        return _tagged(tag, base64.b64encode(bytes(value)).decode("ascii"), tags)
    if isinstance(value, dt.datetime):
        return _tagged("datetime", value.isoformat(), tags) | _fold(value)
    if isinstance(value, dt.date):
        return _tagged("date", value.isoformat(), tags)
    if isinstance(value, dt.time):
        out = _tagged("time", value.isoformat(), tags) | _fold(value)
        if value.tzinfo is not None and value.utcoffset() is None:
            out["zone"] = _encode(value.tzinfo, tags, active)
        return out
    if isinstance(value, dt.timedelta):
        return _tagged("timedelta", [value.days, value.seconds, value.microseconds], tags)
    if isinstance(value, decimal.Decimal):
        return _tagged("decimal", str(value), tags)
    if isinstance(value, uuid.UUID):
        return _tagged("uuid", str(value), tags)
    if isinstance(value, pathlib.PurePath):
        return _tagged("path", value.as_posix(), tags)
    if isinstance(value, _CONTAINERS) or (
        dataclasses.is_dataclass(value) and not isinstance(value, type)
    ):
        return _encode_container(value, tags, active)
    text = _ADDRESS_RE.sub(" at 0x?", repr(value))
    # An iterator cannot show what it will yield, and its repr does not always say so.
    return _tagged_class("object", text, tags, value, partial=isinstance(value, Iterator))


def _fold(value: dt.datetime | dt.time) -> dict[str, JsonValue]:
    """Marks the second pass of an hour repeated by a clock change; isoformat() omits it."""
    return {"fold": 1} if value.fold else {}


def _encode_container(value: object, tags: set[str], active: set[int]) -> JsonValue:
    if id(value) in active:
        raise CanonicalizationError(
            f"cannot encode a {type(value).__name__} that contains itself (reference cycle)"
        )
    active.add(id(value))
    try:
        return _encode_container_body(value, tags, active)
    finally:
        active.discard(id(value))


def _encode_container_body(  # noqa: PLR0911
    value: object, tags: set[str], active: set[int]
) -> JsonValue:
    if isinstance(value, Mapping):
        items = [(k, _encode(v, tags, active)) for k, v in _mapping_items(value)]
        return _encode_items(items, tags, active)
    if isinstance(value, list):
        return [_encode(v, tags, active) for v in value]
    if isinstance(value, tuple):
        return _tagged_tuple([_encode(v, tags, active) for v in value], value, tags)
    if isinstance(value, set | frozenset):
        members = sorted((_encode(v, tags, active) for v in value), key=_sort_key)
        tag = "frozenset" if isinstance(value, frozenset) else "set"
        return _tagged(tag, members, tags)
    if isinstance(value, collections.deque):
        return _tagged_deque([_encode(v, tags, active) for v in value], value, tags)
    # not is_pydantic_dataclass: that misses an undecorated subclass of one
    if isinstance(value, BaseModel) or hasattr(type(value), "__pydantic_fields__"):
        return _encode_dumped(_dump(value), value, tags, active)
    if not dataclasses.is_dataclass(value) or isinstance(value, type):  # pragma: no cover
        raise TypeError(f"unexpected container {type(value).__name__}")
    fields = {
        f.name: getattr(value, f.name)
        for f in dataclasses.fields(value)
        if hasattr(value, f.name)  # a field(init=False) may not be set yet
    }
    encoded = _encode(fields, tags, active)
    return _tagged_class("dataclass", encoded, tags, value, partial=_has_hidden_attributes(value))


def _dump(value: object) -> object:
    try:
        # by_alias=False: the dump is matched with the attributes by field name
        if isinstance(value, BaseModel):
            return value.model_dump(by_alias=False)
        return TypeAdapter(type(value)).dump_python(value, by_alias=False)
    except Exception as exc:
        raise CanonicalizationError(
            f"cannot record a {type(value).__name__}: Pydantic could not dump it "
            f"({type(exc).__name__}: {exc}). Pass plain data, or change the field that fails."
        ) from exc


def _tagged_class(
    tag: str, payload: JsonValue, tags: set[str], source: object, *, partial: bool
) -> JsonValue:
    out = _tagged(tag, payload, tags, type(source))
    if partial:
        # The values stay off disk (often secrets), so replay cannot compare them.
        out["partial"] = True
    aliases = [] if tag == "object" else _aliases(source, payload)
    if aliases:
        out["aliases"] = aliases
    return out


def _aliases(source: object, payload: JsonValue) -> list[JsonValue]:
    """``[key, other name]`` for every other name that a Pydantic field in *payload* goes by."""
    cls = type(source)
    fields = getattr(cls, "__pydantic_fields__", {}) | getattr(cls, "model_computed_fields", {})
    pairs: set[tuple[str, str]] = set()
    for name, field in fields.items():
        for attribute in ("alias", "serialization_alias", "validation_alias"):
            alias = getattr(field, attribute, None)
            choices = alias.choices if isinstance(alias, AliasChoices) else [alias]
            for choice in choices:
                parts = choice.path if isinstance(choice, AliasPath) else [choice]
                pairs |= {(name, part) for part in parts if isinstance(part, str) and part != name}
    if isinstance(payload, dict):
        # An overridden model_dump may use aliases as keys. A key that is a field or an extra
        # of its own is not one, even if it also appears in the alias of another field.
        known = {*fields, *(getattr(source, "model_extra", None) or {})}
        pairs |= {(alias, name) for name, alias in pairs if alias in payload and alias not in known}
    return [[key, other] for key, other in sorted(pairs)]


def _encode_dumped(  # noqa: PLR0911
    dumped: object, source: object, tags: set[str], active: set[int]
) -> JsonValue:
    """Encode ``model_dump`` output alongside the object it came from.

    The dump decides which values are stored, so excluded and masked ones stay off disk. The
    source adds what the dump loses: nested classes, namedtuple field names, and whether a
    field was left out (excluded, or unknown to the declared type of a subclass instance).
    """
    if dumped is source:
        return _encode(source, tags, active)
    if isinstance(source, RootModel):
        inner = _encode_dumped(dumped, source.root, tags, active)
        # Without field names there is no telling what a custom serializer left out.
        custom = bool(type(source).__pydantic_decorators__.model_serializers)
        partial = custom or _has_private_state(source)
        return _tagged_class("model", inner, tags, source, partial=partial)
    if isinstance(source, BaseModel):
        names = [*type(source).model_fields, *(source.model_extra or {})]
        payload, complete = _encode_members(dumped, source, names, tags, active)
        partial = not complete or _has_private_state(source)
        return _tagged_class("model", payload, tags, source, partial=partial)
    if dataclasses.is_dataclass(source) and not isinstance(source, type):
        names = [f.name for f in dataclasses.fields(source)]
        payload, complete = _encode_members(dumped, source, names, tags, active)
        partial = not complete or _has_hidden_attributes(source)
        return _tagged_class("dataclass", payload, tags, source, partial=partial)
    if isinstance(dumped, dict) and isinstance(source, Mapping):
        entries = [
            (k, _encode_dumped(v, source.get(k, v), tags, active)) for k, v in dumped.items()
        ]
        if len(dumped) == len(_mapping_items(source)):
            return _encode_items(entries, tags, active)
        # An excluded or repeated key is missing. Only a tagged dict can carry the mark.
        return _tagged_dict(entries, tags, active) | {"partial": True}
    sequences = (list, tuple, collections.deque)
    if isinstance(dumped, sequences) and isinstance(source, sequences) and source:
        # A custom serializer may change the length. Any source item still gives the aliases.
        last = len(source) - 1
        items = [
            _encode_dumped(item, source[min(i, last)], tags, active)
            for i, item in enumerate(dumped)
        ]
        if isinstance(source, collections.deque):
            return _tagged_deque(items, source, tags)
        return items if isinstance(dumped, list) else _tagged_tuple(items, source, tags)
    if isinstance(dumped, set | frozenset) and dumped == source:
        return _encode(source, tags, active)  # its members may be namedtuples
    return _encode(dumped, tags, active)


def _encode_members(
    dumped: object, source: object, names: list[str], tags: set[str], active: set[int]
) -> tuple[JsonValue, bool]:
    """Encode the dumped fields of *source*, and say whether every one of *names* is there."""
    if not isinstance(dumped, dict):  # a serializer chose another form, which may lose fields
        return _encode(dumped, tags, active), False
    items = [
        (key, _encode_dumped(item, getattr(source, str(key), item), tags, active))
        for key, item in dumped.items()
    ]
    return _encode_items(items, tags, active), all(name in dumped for name in names)


def _mapping_items(mapping: Mapping[Any, Any]) -> list[tuple[Any, Any]]:
    """Every pair, also from a multi-value mapping whose ``items()`` shows one value per key."""
    # Looked up on the class: an instance may turn any attribute into a key.
    cls: Any = type(mapping)
    if callable(getattr(cls, "multi_items", None)):  # httpx, Starlette
        return list(cls.multi_items(mapping))
    if callable(getattr(cls, "getlist", None)):  # Werkzeug, Django
        # fromkeys: Starlette's Headers repeats a key when iterated
        keys = list(dict.fromkeys(mapping))
        with contextlib.suppress(Exception):  # a getlist with another meaning may fail
            lists = [cls.getlist(mapping, key) for key in keys]
            pairs = list(zip(keys, lists, strict=True))
            # Elsewhere getlist converts one value, and then mapping[key] is not in the list.
            if all(not values or any(mapping[key] is v for v in values) for key, values in pairs):
                # An empty list has no value to pair up, so the key keeps what it maps to.
                return [(key, v) for key, values in pairs for v in values or [mapping[key]]]
    return list(mapping.items())


def _encode_items(
    items: list[tuple[object, JsonValue]], tags: set[str], active: set[int]
) -> JsonValue:
    """Build a mapping from raw keys and encoded values, tagged if it does not fit JSON."""
    if len({k for k, _ in items}) < len(items):
        return _tagged("multidict", [[_encode(k, tags, active), v] for k, v in items], tags)
    if all(isinstance(k, str) and _is_utf8_encodable(k) and k != TAG_KEY for k, _ in items):
        # not str(k): for a (str, Enum) member that is its name, not its content
        return {str.__str__(cast("str", k)): v for k, v in items}
    return _tagged_dict(items, tags, active)


def _tagged_dict(
    items: list[tuple[object, JsonValue]], tags: set[str], active: set[int]
) -> dict[str, JsonValue]:
    pairs: list[JsonValue] = [[_encode(k, tags, active), v] for k, v in items]
    pairs.sort(key=lambda p: _sort_key(p[0]))  # type: ignore[index]
    return _tagged("dict", pairs, tags)


def _tagged_tuple(items: list[JsonValue], source: object, tags: set[str]) -> JsonValue:
    out = _tagged("tuple", items, tags)
    names = _field_names(source) if isinstance(source, tuple) else None
    if names is not None:
        # Redaction matches on these names and decode() restores them.
        out["fields"] = list(names)
    return out


def _tagged_deque(
    items: list[JsonValue], source: collections.deque[Any], tags: set[str]
) -> JsonValue:
    return _tagged("deque", items, tags) | {"maxlen": source.maxlen}


def _has_private_state(model: BaseModel) -> bool:
    """True if a private attribute of *model* differs from its declared default."""
    declared = type(model).__private_attributes__
    for name, value in (model.__pydantic_private__ or {}).items():
        try:
            attribute = declared[name]
            factory = attribute.default_factory
            if factory is None:
                default: object = attribute.default
            elif factory in _EMPTY_CONTAINERS:
                default = factory()
            else:
                return True  # calling user code here could open a connection, say
            unchanged = value is default or bool(type(value) is type(default) and value == default)
        except Exception:  # an array, for instance, has no single truth value
            unchanged = False
        if not unchanged:
            return True
    return False


def _has_hidden_attributes(value: object) -> bool:
    """True if a dataclass instance holds attributes that are not fields."""
    cls = type(value)
    shown = {f.name for f in dataclasses.fields(cls)}  # type: ignore[arg-type]
    shown.add("__orig_class__")  # set by typing when a generic class is subscripted
    return any(
        name not in shown
        # derived from the fields, and only present once it has been read
        and not isinstance(inspect.getattr_static(cls, name, None), functools.cached_property)
        for name in instance_attributes(value)
    )


def instance_attributes(obj: object) -> dict[str, object]:
    """Attributes stored on *obj* itself, in its ``__dict__`` or in slots."""
    found: dict[str, object] = {}
    for cls in type(obj).__mro__:
        for name, member in vars(cls).items():
            if inspect.ismemberdescriptor(member):
                with contextlib.suppress(AttributeError):  # a slot that was never assigned
                    found[name] = member.__get__(obj)
    return found | getattr(obj, "__dict__", {})


def is_ambiguous(value: JsonValue) -> bool:
    """True if encoded *value* may be identical for two different originals.

    That is the case for an object whose ``repr`` relied on a memory address, and for a
    model or dataclass marked ``partial`` because it holds values that are not stored.
    """
    if isinstance(value, list):
        return any(is_ambiguous(item) for item in value)
    if not isinstance(value, dict):
        return False
    tag = value.get(TAG_KEY)
    if tag == "object" and " at 0x?" in str(value.get("value")):
        return True
    if tag is not None and value.get("partial"):
        return True
    return any(is_ambiguous(item) for item in value.values())


def _field_names(value: tuple[object, ...]) -> tuple[str, ...] | None:
    """The field names of a namedtuple, or ``None`` for any other tuple."""
    names = getattr(value, "_fields", None)
    if not isinstance(names, tuple) or len(names) != len(value):
        return None
    return names if all(isinstance(name, str) for name in names) else None


# --------------------------------------------------------------------------- decode

_IRREVERSIBLE: Final = frozenset({"enum", "model", "dataclass", "multidict", "object"})


def decode(data: JsonValue) -> object:
    """Reverse :func:`encode` for every losslessly reversible tag.

    Irreversible tags (``enum``, ``model``, ``dataclass``, ``multidict``, ``object``) are
    returned as the tagged ``dict`` unchanged, because the original class may not be importable or
    constructible. ``path`` decodes to :class:`pathlib.Path`, and a namedtuple to a stand-in
    namedtuple with the same field names.

    Redaction can leave data that no longer fits its tag. A payload replaced as a whole
    decodes to the marker string. A tagged value that holds a marker and cannot be rebuilt,
    and a ``set`` or ``dict`` whose members are unhashable or were made equal by redaction,
    are returned tagged so that nothing is dropped.

    Raises:
        CanonicalizationError: a tagged object is malformed or uses an unknown tag.
    """
    if isinstance(data, list):
        return [decode(v) for v in data]
    if not isinstance(data, dict):
        return data
    if TAG_KEY not in data:
        return {k: decode(v) for k, v in data.items()}
    tag = data[TAG_KEY]
    if tag in _IRREVERSIBLE:
        return data
    try:
        return _decode_tagged(tag, data)
    except CanonicalizationError:
        raise
    # ArithmeticError: Decimal reports bad text as decimal.InvalidOperation
    except (ArithmeticError, KeyError, TypeError, ValueError) as exc:
        if MARKER_PREFIX in repr(data):
            return data
        raise CanonicalizationError(f"malformed {tag!r} tagged value: {exc}") from exc


def _decode_tagged(tag: object, data: dict[str, JsonValue]) -> object:
    payload = data["value"]
    if isinstance(payload, str) and payload.startswith(MARKER_PREFIX):
        return payload
    if tag == "tuple" and "fields" in data:
        return _decode_namedtuple(_as_list(data["fields"]), _as_list(payload))
    if tag == "deque":
        return collections.deque(
            map(decode, _as_list(payload)), cast("int | None", data.get("maxlen"))
        )
    if tag in ("set", "frozenset", "dict"):
        return _decode_hashed(str(tag), data)
    decoded = _decode_tag(tag, payload)
    if "fold" in data and isinstance(decoded, dt.datetime | dt.time):
        return decoded.replace(fold=1)
    return decoded


def _decode_namedtuple(names: list[JsonValue], items: list[JsonValue]) -> tuple[object, ...]:
    # rename=True gives back the positional names (_0, ...) that namedtuple itself assigned
    cls = collections.namedtuple("namedtuple", [_as_str(n) for n in names], rename=True)  # type: ignore[misc]
    return cls._make(decode(v) for v in items)


def _decode_hashed(tag: str, data: dict[str, JsonValue]) -> object:
    """Rebuild a set or dict, or return *data* if Python cannot hold every member."""
    members: list[object]
    out: set[object] | frozenset[object] | dict[object, object]
    if tag == "dict":
        pairs = [_as_list(pair) for pair in _as_list(data["value"])]
        members = [(decode(key), decode(value)) for key, value in pairs]
    else:
        members = [decode(v) for v in _as_list(data["value"])]
    try:
        if tag == "dict":
            out = dict(cast("list[tuple[object, object]]", members))
        else:
            out = set(members) if tag == "set" else frozenset(members)
    except TypeError:  # enum, model and the like stay dicts, which are unhashable
        return data
    return out if len(out) == len(members) else data


def _decode_tag(tag: object, payload: JsonValue) -> object:  # noqa: PLR0911
    if tag == "float":
        spelled = {"nan": math.nan, "inf": math.inf, "-inf": -math.inf}
        return spelled[payload]  # type: ignore[index]
    if tag == "str":
        return base64.b64decode(_as_str(payload), validate=True).decode("utf-8", "surrogatepass")
    if tag == "bytes":
        return base64.b64decode(_as_str(payload), validate=True)
    if tag == "bytearray":
        return bytearray(base64.b64decode(_as_str(payload), validate=True))
    if tag == "tuple":
        return tuple(decode(v) for v in _as_list(payload))
    if tag == "datetime":
        return dt.datetime.fromisoformat(_as_str(payload))
    if tag == "date":
        return dt.date.fromisoformat(_as_str(payload))
    if tag == "time":
        return dt.time.fromisoformat(_as_str(payload))
    if tag == "timedelta":
        days, seconds, micros = _as_list(payload)
        return dt.timedelta(days=days, seconds=seconds, microseconds=micros)  # type: ignore[arg-type]
    if tag == "decimal":
        return decimal.Decimal(_as_str(payload))
    if tag == "uuid":
        return uuid.UUID(_as_str(payload))
    if tag == "path":
        return pathlib.Path(_as_str(payload))
    raise CanonicalizationError(
        f"unknown fallback tag {tag!r}; the data may come from a newer AgentReplay version"
    )


def _as_str(payload: JsonValue) -> str:
    if not isinstance(payload, str):
        raise TypeError(f"expected a string payload, got {type(payload).__name__}")
    return payload


def _as_list(payload: JsonValue) -> list[JsonValue]:
    if not isinstance(payload, list):
        raise TypeError(f"expected a list payload, got {type(payload).__name__}")
    return payload
