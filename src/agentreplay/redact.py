"""Redaction policy: remove secrets before anything is hashed or written.

The pipeline for every captured value is ``encode`` (arbitrary Python -> JSON model) ->
``redact`` (this module) -> hash / write. Because call identity is hashed over the
*redacted* form, a stored hash never depends on a secret, so secrets cannot be recovered by
brute-forcing hashes. Replay runs the live input through the same pipeline with the same
policy before matching (see :meth:`RedactionPolicy.identity`).

Three kinds of rule exist:

* **key rules**: ``fnmatch`` patterns (case-insensitive) on mapping keys and namedtuple
  field names; a match replaces the entire value under that name, whatever its type;
* **value rules**: regular expressions applied to every string (including mapping keys),
  replacing each match in place;
* **custom rules**: ``predicate(path, value) -> bool``; ``True`` replaces the value.

A replaced value becomes ``[REDACTED:<rule_id>]``. Redaction is idempotent (an existing
marker is never rewritten), deterministic, and fails closed: a rule that raises produces a
:class:`~agentreplay.errors.RedactionError` rather than letting unredacted data through.
"""

from __future__ import annotations

import base64
import dataclasses
import fnmatch
import re
from collections.abc import Callable, Iterable
from typing import Final

from agentreplay.canonical import (
    MARKER_PREFIX,
    TAG_KEY,
    JsonValue,
    canonical_json,
    encode,
    identity_hash,
)
from agentreplay.errors import EventValidationError, RedactionError
from agentreplay.models import Event

__all__ = [
    "DEFAULT_KEY_PATTERNS",
    "DEFAULT_VALUE_RULES",
    "NO_REDACTION",
    "CustomRule",
    "Path",
    "Redacted",
    "RedactionPolicy",
    "ValueRule",
    "marker",
]

Path = tuple[str | int, ...]
"""Location of a value: mapping keys and list indexes from the root."""

_RULE_ID_RE: Final = re.compile(r"^[A-Za-z0-9_.:*?-]+$")
_MARKER_RE: Final = re.compile(r"^\[REDACTED:[A-Za-z0-9_.:*?-]+\]$")
_MARKER_IN_TEXT_RE: Final = re.compile(r"\[REDACTED:[A-Za-z0-9_.:*?-]+\]")
# Not \b: "_" is a word character, and so is the "n" of an escaped newline in JSON text.
_START: Final = r"(?:(?<![A-Za-z0-9])|(?<=\\[nrtfb]))"


def marker(rule_id: str) -> str:
    """The replacement text for a value removed by rule *rule_id*."""
    return f"{MARKER_PREFIX}{rule_id}]"


@dataclasses.dataclass(frozen=True, slots=True)
class ValueRule:
    """Replace every match of *pattern* inside any string with ``[REDACTED:<rule_id>]``."""

    rule_id: str
    pattern: re.Pattern[str]


@dataclasses.dataclass(frozen=True, slots=True)
class CustomRule:
    """Replace any value for which ``predicate(path, value)`` is true.

    The predicate sees the JSON-model value (after encoding) and must be deterministic.
    """

    rule_id: str
    predicate: Callable[[Path, JsonValue], bool]


DEFAULT_KEY_PATTERNS: Final[tuple[str, ...]] = (
    "*token*",
    "*password*",
    "*passwd*",
    "*secret*",
    "*api_key*",
    "*api-key*",
    "*apikey*",
    "*private_key*",
    "*credential*",
    "authorization",
    "proxy-authorization",
    "cookie",
    "set-cookie",
)
"""Mapping keys whose values are redacted by default. Deliberately broad: it also hits
harmless keys such as ``max_tokens``; over-redaction is preferred to leaking."""

# The parts of the url-credentials rule. Too little leaks a password. Too much swallows the text
# after the URL, and then two different calls look the same to replay.
#
# One character of a user name or password. A quote that closes a JSON or Python string ends the
# URL, and so does a backslash that starts an escape such as \n. Others are part of it.
_URL_CHAR: Final = r"""(?:[^/\s"'\\]|["'](?!\s*(?:[,:;>)\]}|&\\]|$))|\\(?![nrtux"'\\/]))"""
# "@host:port," or "@host.name?": this is the host, and a later "@" belongs to something else.
_HOST_END: Final = (
    r"@(?:[\w.-]*(?::\d{1,5}|\.[A-Za-z][\w-]*)|localhost)"
    r"(?:[,;|)\]}>?&#]|$)"
)
# A port, not a password that starts with digits: the URL ends there, or a query follows.
_PORT: Final = r"""\d{1,5}(?:[?#][^/\s@="'\\]*[="'\\]|["'\\,;|)\]}>&])"""
_URL_CREDENTIALS: Final = (
    r"(?:(?<=://)|(?<=:\\/\\/))"
    r"(?!\[(?!REDACTED:)|\[REDACTED:url-credentials\])"  # an IPv6 host, or already done
    # The user name may be empty (redis), an e-mail address, or redacted by an earlier rule.
    rf"(?:\[REDACTED:[A-Za-z0-9_.:*?-]+\]|(?![:?#]|\[REDACTED:|{_HOST_END}){_URL_CHAR})*"
    rf":(?!{_PORT})"
    rf"(?:(?!{_HOST_END}){_URL_CHAR})+(?=@)"
)

DEFAULT_VALUE_RULES: Final[tuple[ValueRule, ...]] = (
    ValueRule(
        "private-key-block",
        re.compile(
            r"-----BEGIN [A-Z ]*PRIVATE KEY(?: BLOCK)?-----.*?"
            r"(?:-----END [A-Z ]*PRIVATE KEY(?: BLOCK)?-----|\Z)",
            re.DOTALL,
        ),
    ),
    ValueRule("aws-access-key-id", re.compile(_START + r"(?:AKIA|ASIA)[0-9A-Z]{16}(?![0-9A-Z])")),
    ValueRule(
        "github-token",
        re.compile(_START + r"(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_\w{20,})"),
    ),
    ValueRule("slack-token", re.compile(_START + r"xox[abeprs]-[A-Za-z0-9-]{10,}")),
    ValueRule("google-api-key", re.compile(_START + r"AIza[0-9A-Za-z_-]{35}(?![0-9A-Za-z_-])")),
    ValueRule("api-key-sk", re.compile(_START + r"sk-[A-Za-z0-9_-]{20,}")),
    ValueRule(
        "jwt",
        re.compile(_START + r"eyJ[A-Za-z0-9_-]{5,}\.eyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]*"),
    ),
    ValueRule("bearer-token", re.compile(_START + r"(?i:bearer)\s+[A-Za-z0-9._~+/=-]{16,}")),
    ValueRule("url-credentials", re.compile(_URL_CREDENTIALS)),
)
"""Common secret formats. Best effort: a secret in an unknown format is not caught."""


@dataclasses.dataclass(frozen=True, slots=True)
class Redacted:
    """A value after encode + redact."""

    value: JsonValue
    fallbacks: frozenset[str]
    """Type-tag names that encoding needed (see :func:`agentreplay.canonical.encode`)."""
    rule_ids: frozenset[str]
    """Ids of the rules that fired at least once."""


class RedactionPolicy:
    """An ordered set of redaction rules. Immutable once built."""

    def __init__(
        self,
        *,
        key_patterns: Iterable[str] = DEFAULT_KEY_PATTERNS,
        value_rules: Iterable[ValueRule] = DEFAULT_VALUE_RULES,
        custom_rules: Iterable[CustomRule] = (),
    ) -> None:
        self._key_patterns = tuple(key_patterns)
        self._value_rules = tuple(value_rules)
        self._custom_rules = tuple(custom_rules)
        self._key_ids = tuple(f"key:{p.lower()}" for p in self._key_patterns)
        ids = [*self._key_ids]
        ids += [r.rule_id for r in self._value_rules]
        ids += [r.rule_id for r in self._custom_rules]
        for rule_id in ids:
            if not _RULE_ID_RE.match(rule_id):
                raise RedactionError(
                    f"invalid redaction rule id {rule_id!r}: use letters, digits and "
                    "_ . : * ? - only"
                )
        if len(set(ids)) != len(ids):
            raise RedactionError("redaction rule ids must be unique within a policy")
        self._rule_ids = tuple(ids)

    def extended(
        self,
        *,
        key_patterns: Iterable[str] = (),
        value_rules: Iterable[ValueRule] = (),
        custom_rules: Iterable[CustomRule] = (),
    ) -> RedactionPolicy:
        """A new policy with extra rules appended to this one's."""
        return RedactionPolicy(
            key_patterns=(*self._key_patterns, *key_patterns),
            value_rules=(*self._value_rules, *value_rules),
            custom_rules=(*self._custom_rules, *custom_rules),
        )

    @property
    def rule_ids(self) -> tuple[str, ...]:
        """Every rule id in this policy, in application order."""
        return self._rule_ids

    # ------------------------------------------------------------------ application

    def prepare(self, value: object) -> Redacted:
        """Encode an arbitrary Python value, then redact it."""
        encoded = encode(value)
        hits: set[str] = set()
        out = self._walk(encoded.value, (), hits)
        return Redacted(out, encoded.fallbacks, frozenset(hits))

    def redact(self, value: JsonValue) -> JsonValue:
        """Redact a value already in the JSON model."""
        return self._walk(value, (), set())

    def identity(self, tool: str, operation: str, input_value: object) -> str:
        """Identity hash of a live call: encode, redact, then hash.

        Recording and replay both use this, so the same policy yields the same identity.
        """
        return identity_hash(tool, operation, self.prepare(input_value).value)

    def redact_event(self, event: Event) -> Event:
        """Redact input, output, error and metadata of an *unchained* event.

        Raises:
            EventValidationError: *event* already carries a hash; redacting it would
                invalidate the hash, so redact before chaining.
        """
        if event.is_chained:
            raise EventValidationError(
                "cannot redact a chained event: its hash covers the unredacted content. "
                "Redact before the event is appended to a store."
            )
        record = event.to_dict()
        for name in ("input", "output", "error", "metadata"):
            record[name] = self.redact(record[name])
        return Event.from_dict(record)

    # ------------------------------------------------------------------ internals

    def _key_rule_id(self, key: str) -> str | None:
        # The name of an earlier marker must not match, or redacting twice would change the value.
        lowered = _MARKER_IN_TEXT_RE.sub("\0", key).lower()
        for pattern, rule_id in zip(self._key_patterns, self._key_ids, strict=True):
            if fnmatch.fnmatchcase(lowered, pattern.lower()):
                return rule_id
        return None

    def _walk(self, value: JsonValue, path: Path, hits: set[str]) -> JsonValue:
        if isinstance(value, str) and _MARKER_RE.match(value):
            return value  # idempotence: never rewrite an existing marker
        for custom in self._custom_rules:
            try:
                matched = custom.predicate(path, value)
            except Exception as exc:
                raise RedactionError(
                    f"redaction rule {custom.rule_id!r} raised {type(exc).__name__}: {exc}. "
                    "Nothing was written; fix or remove the rule."
                ) from exc
            if matched:
                hits.add(custom.rule_id)
                return marker(custom.rule_id)
        if isinstance(value, str):
            return self._redact_string(value, hits)
        if isinstance(value, list):
            return [self._walk(item, (*path, i), hits) for i, item in enumerate(value)]
        if isinstance(value, dict):
            out = self._walk_mapping(value, path, hits)
            if TAG_KEY in value:
                self._redact_tagged(value, out, hits)
            return out
        return value

    def _redact_tagged(
        self,
        original: dict[str, JsonValue],
        out: dict[str, JsonValue],
        hits: set[str],
    ) -> None:
        """Apply the rules to what a type tag hides from the plain walk.

        *out* is the walked copy of *original* and is changed in place. Names and base64
        text are read from *original*, before any value rule could have altered them.
        """
        tag, payload, result = original.get(TAG_KEY), original.get("value"), out.get("value")
        if tag in ("str", "bytes", "bytearray") and isinstance(payload, str):
            if result != payload and isinstance(result, str) and _MARKER_RE.match(result):
                return  # a custom rule already replaced the whole payload
            out["value"] = self._redact_base64(tag, payload, hits)
        elif tag == "tuple" and isinstance(result, list):
            names = original.get("fields")
            if isinstance(names, list):
                for i, name in enumerate(names[: len(result)]):
                    self._redact_named(name, result, i, hits)
        elif (
            tag in ("dict", "multidict") and isinstance(payload, list) and isinstance(result, list)
        ):
            for pair, new_pair in zip(payload, result, strict=True):
                if isinstance(pair, list) and isinstance(new_pair, list) and len(pair) == 2:
                    self._redact_named(pair[0], new_pair, 1, hits)
            if tag == "dict":
                # encode() sorted by the unredacted keys, so the order could depend on a secret
                result.sort(key=canonical_json)
        elif tag in ("model", "dataclass"):
            self._redact_aliases(original.get("aliases"), result, hits)
        elif tag in ("set", "frozenset") and isinstance(result, list):
            result.sort(key=canonical_json)

    def _redact_aliases(self, aliases: JsonValue, result: JsonValue, hits: set[str]) -> None:
        """Replace fields of a walked model in place if a key rule matches one of their aliases."""
        if not isinstance(aliases, list) or not isinstance(result, dict):
            return
        for pair in aliases:
            if not isinstance(pair, list) or len(pair) != 2:
                continue  # imported input is not produced by encode()
            name, alias = pair
            if TAG_KEY not in result:
                if isinstance(name, str) and name in result:
                    holder = [result[name]]
                    self._redact_named(alias, holder, 0, hits)
                    result[name] = holder[0]
                continue
            entries = result.get("value")  # a key that does not fit JSON: [key, value] pairs
            for entry in entries if isinstance(entries, list) else []:
                if isinstance(entry, list) and len(entry) == 2 and entry[0] == name:
                    self._redact_named(alias, entry, 1, hits)

    def _redact_named(
        self, name: JsonValue, holder: list[JsonValue], index: int, hits: set[str]
    ) -> None:
        """Replace ``holder[index]`` if a key rule matches *name*, an encoded dict key."""
        text = _key_text(name)
        rule_id = None if text is None else self._key_rule_id(text)
        current = holder[index]
        if rule_id is None or (isinstance(current, str) and _MARKER_RE.match(current)):
            return
        hits.add(rule_id)
        holder[index] = marker(rule_id)

    def _redact_base64(self, tag: str, payload: str, hits: set[str]) -> str:
        """Apply value rules to the text inside a base64 payload."""
        # surrogatepass and surrogateescape give back exactly the original bytes
        errors = "surrogatepass" if tag == "str" else "surrogateescape"
        try:
            text = base64.b64decode(payload, validate=True).decode("utf-8", errors)
        except ValueError:
            return payload  # not produced by encode(); the plain walk has already seen it
        redacted = self._redact_string(text, hits)
        if redacted == text:
            return payload
        return base64.b64encode(redacted.encode("utf-8", errors)).decode("ascii")

    def _walk_mapping(
        self, mapping: dict[str, JsonValue], path: Path, hits: set[str]
    ) -> dict[str, JsonValue]:
        out: dict[str, JsonValue] = {}
        new_keys: dict[str, str] = {}
        for key in sorted(mapping):  # sorted so key-collision handling is deterministic
            new_key = self._redact_string(key, hits)
            child = mapping[key]
            rule_id = self._key_rule_id(key)
            if rule_id is not None and not (isinstance(child, str) and _MARKER_RE.match(child)):
                hits.add(rule_id)
                new_value: JsonValue = marker(rule_id)
            else:
                new_value = self._walk(child, (*path, key), hits)
            candidate, n = new_key, 1
            while candidate in out:  # two keys redacted to the same text must not merge
                n += 1
                candidate = f"{new_key}#{n}"
            out[candidate] = new_value
            new_keys[key] = candidate
        return {new_keys[key]: out[new_keys[key]] for key in mapping}  # in the original order

    def _redact_string(self, text: str, hits: set[str]) -> str:
        for rule in self._value_rules:
            replacement = marker(rule.rule_id)
            # rule ids cannot contain a backslash, so the marker is a safe literal template
            text, count = rule.pattern.subn(replacement, text)
            if count:
                hits.add(rule.rule_id)
        return text


def _key_text(key: JsonValue) -> str | None:  # noqa: PLR0911
    """The name an encoded mapping key stands for, or ``None`` if it has no text."""
    if isinstance(key, str):
        return key
    if not isinstance(key, dict):
        return None
    tag, payload = key.get(TAG_KEY), key.get("value")
    if tag == "enum":
        return _key_text(payload)
    if not isinstance(payload, str):
        return None
    if tag == "path":
        return payload
    if tag not in ("str", "bytes"):
        return None
    try:
        # replacement characters still match the key patterns
        return base64.b64decode(payload).decode("utf-8", "replace")
    except ValueError:
        return None  # imported input is not produced by encode()


NO_REDACTION: Final = RedactionPolicy(key_patterns=(), value_rules=())
"""A policy that changes nothing. Explicit opt-out for tests and trusted data."""
