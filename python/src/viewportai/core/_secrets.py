"""Secret arguments in recorded trajectories, identical in TypeScript (``ts/src/secrets.ts``).

A tool declares a secret argument with ``writeOnly: true`` in its input schema (pydantic's ``SecretStr`` and
``SecretBytes`` emit exactly that). Middleware, gates and the tool see the real value, so a digest covers what runs;
every recorded ``tool_call`` event holds ``[redacted hmac:<first 12 hex of HMAC-SHA256(tenant key, value)>]`` instead,
the marker HITL shows approvers, so one secret reads the same in a trajectory and in an approval: values can be told
apart, and without the key nobody can brute-force a low-entropy secret from it.

One master key for every package: ``VIEWPORT_REDACT_KEY`` (``hex:...``, ``base64:...`` or plain text; at least 32
bytes with at least 16 distinct byte values), else a random key per process. Each tenant gets its own key,
HMAC-SHA256(master, "viewport.redact:" + ("t:" + tenant | "none")).
"""

from __future__ import annotations

import base64
import binascii
import dataclasses
import hashlib
import hmac
import json
import os
import re
import secrets as _random
from collections.abc import Iterable, Mapping, Sequence
from typing import Any, Final, cast

from pydantic import BaseModel

from ._canonical import jcs
from ._errors import ViewportError
from ._json import _member_key, to_json_value  # pyright: ignore[reportPrivateUsage]
from ._jsonschema import _resolve_pointer, _type_matches  # pyright: ignore[reportPrivateUsage]
from ._regex import try_compile_regex
from ._steps import Step, run

__all__ = ["decode_redact_key", "derive_redact_key", "mask_secrets", "redaction_key", "redaction_marker"]

_MAX_DEPTH: Final = 256
_NON_JSON: Final = "[non-JSON value]"
"""What a value with no JSON form is masked as, in both languages."""
_MAX_STEPS: Final = 100_000
"""Schema nodes visited per call. Past it the value is masked: an analysis that ran out never shows a secret."""
# Keywords whose value is one schema, a list of schemas, or a map of schemas: every place a schema can sit.
_ONE: Final = [
    "not",
    "if",
    "then",
    "else",
    "items",
    "contains",
    "additionalProperties",
    "additionalItems",
    "unevaluatedProperties",
    "unevaluatedItems",
    "propertyNames",
    "contentSchema",
]
_LISTS: Final = ["allOf", "anyOf", "oneOf", "prefixItems", "items"]
_MAPS: Final = ["properties", "patternProperties", "dependentSchemas", "$defs", "definitions"]
_IN_PLACE: Final = ["allOf", "anyOf", "oneOf", "not", "if", "then", "else"]
_HEX: Final = re.compile(r"(?:[0-9a-fA-F]{2})+")
_BASE64: Final = re.compile(r"[A-Za-z0-9+/]*={0,2}")
_SURROGATE: Final = re.compile("[\ud800-\udfff]")
_process_key: bytes | None = None


def _utf8(text: str) -> bytes:
    """UTF-8 as TypeScript's TextEncoder writes it: a lone surrogate becomes U+FFFD."""
    return _SURROGATE.sub("\ufffd", text).encode("utf-8")


def _invalid(why: str) -> ViewportError:
    return ViewportError("core.redact_key_invalid", f"redaction key: {why}; generate one with: openssl rand -hex 32")


def _base64_bytes(text: str) -> bytes | None:
    """Canonical padded standard base64 (it re-encodes to the same text), decoded; else None."""
    if _BASE64.fullmatch(text) is None or len(text) % 4 != 0:
        return None
    try:
        raw = base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError):
        return None
    return raw if base64.b64encode(raw).decode("ascii") == text else None


def decode_redact_key(text: str) -> bytes:
    """A master redaction key from its text, identical in TypeScript (``decodeRedactKey``):

    - ``hex:`` and an even number of hex digits, or ``base64:`` and canonical padded standard base64 (prefixes win);
    - unprefixed, at least 64 hex digits (what ``openssl rand -hex 32`` prints) are hex, and canonical base64 of at
      least 32 bytes (``openssl rand -base64 32``) is base64;
    - anything else is the text's UTF-8, at least 32 bytes with at least 10 distinct byte values.

    Decoded keys need at least 32 bytes with at least 16 distinct byte values (random keys always have them)."""
    key: bytes | None = None
    if text.startswith("hex:"):
        if _HEX.fullmatch(text[4:]) is None:
            raise _invalid("hex: needs an even number of hex digits")
        key = bytes.fromhex(text[4:])
    elif text.startswith("base64:"):
        key = _base64_bytes(text[7:])
        if key is None:
            raise _invalid("base64: needs canonical padded standard base64")
    elif len(text) >= 64 and _HEX.fullmatch(text) is not None:
        key = bytes.fromhex(text)
    else:
        b64 = _base64_bytes(text)
        if b64 is not None and len(b64) >= 32:
            key = b64
    if key is None:
        utf8 = _utf8(text)
        if len(utf8) < 32:
            raise _invalid("needs at least 32 bytes")
        if len(set(utf8)) < 10:
            raise _invalid("text needs at least 10 distinct characters")
        return utf8
    if len(key) < 32:
        raise _invalid("needs at least 32 bytes")
    if len(set(key)) < 16:
        raise _invalid("needs at least 16 distinct byte values")
    return key


def derive_redact_key(master: bytes | str, tenant: str | None = None) -> bytes:
    """A tenant's redaction key: HMAC-SHA256(master, "viewport.redact:" + ("t:" + tenant, or "none"))."""
    tag = "none" if tenant is None else f"t:{tenant}"
    raw = _utf8(master) if isinstance(master, str) else master
    return hmac.new(raw, f"viewport.redact:{tag}".encode(), hashlib.sha256).digest()


def redaction_key() -> bytes:
    """The master redaction key: ``VIEWPORT_REDACT_KEY`` (decoded), else one random key for this process."""
    global _process_key  # noqa: PLW0603 - one key per process, created on first use
    env = os.environ.get("VIEWPORT_REDACT_KEY")
    if env:
        return decode_redact_key(env)
    if _process_key is None:
        _process_key = _random.token_bytes(32)
    return _process_key


def redaction_marker(value: object, key: bytes | str) -> str:
    """The marker for one secret value: strings as their UTF-8, anything else as its JCS (RFC 8785) text."""
    text = value if isinstance(value, str) else jcs(value)
    raw = _utf8(key) if isinstance(key, str) else key
    return f"[redacted hmac:{hmac.new(raw, _utf8(text), hashlib.sha256).hexdigest()[:12]}]"


class _Unsure(Exception):
    """The schema could not be fully analyzed here: the part (or the whole value) becomes one marker."""


def _items(x: object) -> list[object]:
    return cast("list[object]", x) if isinstance(x, list) else []


def _map(x: object) -> Mapping[str, object]:
    return cast("Mapping[str, object]", x) if isinstance(x, Mapping) else {}


_ANNOTATION_WORDS: Final = frozenset(
    ["title", "description", "default", "examples", "$comment", "deprecated", "readOnly", "$schema", "$id", "$anchor"]
)


def _assertive(x: object) -> object:
    """A catch-all subschema (``additionalProperties``, ``items``, ``unevaluated*``) that asserts nothing, such as
    ``{}``, means the same as ``true``: it does not cover a value, so with secrets in the schema the value is masked."""
    if isinstance(x, Mapping):
        schema: Mapping[str, object] = cast("Mapping[str, object]", x)
        if any(k not in _ANNOTATION_WORDS for k in schema):
            return schema
    return None


def _schemas(xs: list[object]) -> list[object]:
    return [x for x in xs if isinstance(x, Mapping)]


def _is_secret_node(o: Mapping[str, object]) -> bool:
    """A schema node that marks its value secret: ``writeOnly: true``, ``x-viewport-secret: true`` (a secret a policy
    names), or ``format: "password"``."""
    return o.get("writeOnly") is True or o.get("x-viewport-secret") is True or o.get("format") == "password"


_SECRET_TEXT: Final = ('"writeOnly":true', '"x-viewport-secret":true', '"format":"password"')


def _has_secret_text(schema: Mapping[str, Any]) -> bool:
    text = json.dumps(schema, separators=(",", ":"), default=str)
    return any(t in text for t in _SECRET_TEXT)


def _count_write_only(node: object, known: bool, refs: bool) -> Step:
    """How many objects carry ``writeOnly: true`` (or, with ``refs``, a ``$ref``) anywhere in ``node`` (``known``: only
    where a schema can sit)."""
    if isinstance(node, list):
        if known:
            return 0
        total = 0
        for x in cast("list[object]", node):
            total += yield _count_write_only(x, known, refs)
        return total
    if not isinstance(node, Mapping):
        return 0
    o = cast("Mapping[str, object]", node)
    n = 1 if _is_secret_node(o) or (refs and "$ref" in o) else 0
    if not known:
        for v in o.values():
            n += yield _count_write_only(v, known, refs)
        return n
    for k in _ONE:
        if isinstance(o.get(k), Mapping):
            n += yield _count_write_only(o[k], known, refs)
    for k in _LISTS:
        for x in _items(o.get(k)):
            n += yield _count_write_only(x, known, refs)
    for k in _MAPS:
        for x in _map(o.get(k)).values():
            n += yield _count_write_only(x, known, refs)
    return n


def _count(node: object, known: bool, refs: bool = False) -> int:
    return cast("int", run(_count_write_only(node, known, refs)))


_OBJECT_WORDS: Final = (
    "properties",
    "patternProperties",
    "additionalProperties",
    "required",
    "unevaluatedProperties",
    "dependentSchemas",
    "propertyNames",
)
_ARRAY_WORDS: Final = ("items", "prefixItems", "contains", "unevaluatedItems")


def _types_of(s: Mapping[str, object]) -> list[object]:
    t: object = s.get("type")
    if t is None:
        return []
    return list(cast("list[object]", t)) if isinstance(t, list) else [t]


def _mismatch(every: Sequence[Mapping[str, object]], v: object) -> bool:
    """No schema with a ``type`` admits ``v``, and some schema's type or shape keywords say it is the wrong kind."""
    if any(_type_matches(t, v) for s in every for t in _types_of(s)):
        return False
    return any(
        _types_of(s)
        or (not isinstance(v, dict) and any(k in s for k in _OBJECT_WORDS))
        or (not isinstance(v, list) and any(k in s for k in _ARRAY_WORDS))
        for s in every
    )


def _container(v: object) -> object:
    """Any Mapping as a dict and any non-text Sequence as a list (shallow), so tuples and mapping proxies are walked."""
    value: object = v
    if isinstance(value, Mapping) and not isinstance(value, dict):
        return dict(cast("Mapping[object, object]", value))
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray, list)):
        return list(cast("Sequence[object]", value))
    return value  # pyright: ignore[reportUnknownVariableType]  # narrowed by the isinstance checks above


def mask_secrets(schema: object, value: object, key: bytes | str, *, rejected: bool = False) -> object:
    """``value`` with every part its schema marks ``writeOnly: true`` replaced by its marker. It fails closed: every
    applicator counts (``properties``, ``patternProperties``, ``additionalProperties``, ``items``, ``prefixItems``,
    ``contains``, ``allOf``, ``anyOf``, ``oneOf``, ``not``, ``if`` / ``then`` / ``else``, ``dependentSchemas``, the
    ``unevaluated*`` keywords) whether or not it would apply, ``writeOnly`` beside a ``$ref`` counts, and ``$ref``
    resolves as the validator resolves it (``#``, any local JSON pointer). When the schema cannot be fully analyzed (a
    ``writeOnly`` outside any schema position, a ``$ref`` that does not resolve, ``$dynamicRef``, an invalid pattern,
    more than 256 levels or 100,000 steps) the part that could not be analyzed, or the whole value, becomes one
    marker. ``key`` is the tenant's key (``derive_redact_key``). Returns ``value`` itself when nothing is secret.

    Any ``Mapping`` is walked as an object and any ``Sequence`` other than text as an array; a value of any other
    non-JSON type under a secret-bearing schema becomes one marker. With any ``writeOnly`` in the schema, every value
    no subschema covers (an undeclared key such as ``cardToken`` beside ``card_token``, an item past the tuple) is
    masked on every call. ``rejected=True`` is for arguments that failed validation, where the value may not have the
    schema's shape at all: then every value of the wrong type for its schema (a JSON string where an object belongs)
    is masked too."""
    if not isinstance(schema, Mapping) or not _has_secret_text(cast("Mapping[str, Any]", schema)):
        return value
    root = cast("Mapping[str, Any]", schema)
    steps = 0

    def marker(v: object) -> object:
        # A value with no JSON form (NaN, an int past the double range, a set) still gets a marker, never an
        # exception: it can come straight from model output, and a rejected call must still be recorded.
        if v is None:
            return v
        if isinstance(v, (str, bool, int, float, dict, list)):
            try:
                return redaction_marker(cast("object", v), key)
            except (ViewportError, TypeError, ValueError, RecursionError):
                pass
        return redaction_marker(_NON_JSON, key)

    def expand(nodes: Sequence[object]) -> list[Mapping[str, object]]:
        nonlocal steps
        out: list[Mapping[str, object]] = []
        seen: set[int] = set()
        queue: list[object] = list(nodes)
        while queue:
            n: object = queue.pop(0)
            if not isinstance(n, Mapping):
                continue
            if id(cast("object", n)) in seen:
                continue
            steps += 1
            if steps > _MAX_STEPS:
                raise _Unsure
            o = cast("Mapping[str, object]", n)
            seen.add(id(o))
            out.append(o)
            if "$dynamicRef" in o or "$recursiveRef" in o:
                raise _Unsure
            if "$ref" in o:
                ref = o["$ref"]
                target = _resolve_pointer(root, ref) if isinstance(ref, str) else None
                if target is None:
                    raise _Unsure
                queue.append(target)
            for k in _IN_PLACE:
                queue.extend(_items(o.get(k)) if isinstance(o.get(k), list) else [o.get(k)])
            queue.extend(_map(o.get("dependentSchemas")).values())
        return out

    def walk(nodes: Sequence[object], v: object, depth: int) -> Step:
        v = _container(v)
        if not nodes:
            # No subschema covers this value (an undeclared key, an item past the tuple): with secrets in the schema
            # it may be one under another name, so it is masked on every call.
            return marker(v)
        try:
            if depth > _MAX_DEPTH:
                raise _Unsure
            every = expand(nodes)
            if any(
                # contentSchema and propertyNames are not walked: a secret or any $ref under them masks the value.
                _is_secret_node(s)
                or _count(s.get("propertyNames"), False, True) + _count(s.get("contentSchema"), False, True) > 0
                for s in every
            ):
                return marker(v)
            if rejected and _mismatch(every, v):
                return marker(v)
        except _Unsure:
            return marker(v)
        if v is not None and not isinstance(v, (str, bool, int, float, dict, list)):
            return marker(v)
        if isinstance(v, dict):
            copy: dict[object, object] = {}
            for key_, item in cast("dict[object, object]", v).items():
                name = key_ if isinstance(key_, str) else str(key_)
                subs: list[object] = []
                unsure = False
                for s in every:
                    props = _map(s.get("properties"))
                    named = name in props
                    if named:
                        subs.append(props[name])
                    for p, sub in _map(s.get("patternProperties")).items():
                        rx = try_compile_regex(p)
                        if isinstance(rx, str) or _SURROGATE.search(name):
                            unsure = True
                        elif rx.test(name):
                            named = True
                            subs.append(sub)
                    if not named:
                        subs.append(_assertive(s.get("additionalProperties")))
                    subs.append(_assertive(s.get("unevaluatedProperties")))
                copy[key_] = marker(item) if unsure else (yield walk(_schemas(subs), item, depth + 1))
            return copy
        if isinstance(v, list):
            out: list[object] = []
            for i, item in enumerate(cast("list[object]", v)):
                subs = []
                for s in every:
                    listed = s.get("prefixItems") if isinstance(s.get("prefixItems"), list) else s.get("items")
                    prefix = _items(listed)
                    if i < len(prefix):
                        subs.append(prefix[i])
                    else:
                        rest = s.get("additionalItems") if isinstance(s.get("items"), list) else s.get("items")
                        subs.append(_assertive(rest))
                    subs.append(s.get("contains"))
                    subs.append(_assertive(s.get("unevaluatedItems")))
                out.append((yield walk(_schemas(subs), item, depth + 1)))
            return out
        return v

    # A secret, or a $ref, outside every position the walker resolves (an unknown or future keyword) masks it all.
    if _count(root, False, True) > _count(root, True, True):
        return marker(value)
    return run(walk([root], value, 0))


def _is_secret_object(v: object) -> bool:
    return hasattr(type(v), "get_secret_value") and callable(getattr(v, "get_secret_value", None))


def secret_positions(value: object) -> list[tuple[tuple[str | int, ...], object]]:
    """Internal to core: the paths of every pydantic secret object (``SecretStr``, ``SecretBytes``, ``Secret[T]``)
    inside plain dicts, lists and tuples, so a secret passed where the schema declares none (``dict[str, Any]``) is
    still recorded as a marker. At most 256 levels deep."""
    found: list[tuple[tuple[str | int, ...], object]] = []

    def walk(v: object, at: tuple[str | int, ...]) -> None:
        if _is_secret_object(v):
            found.append((at, v))
        elif len(at) > _MAX_DEPTH:
            return
        elif isinstance(v, BaseModel):  # by the keys its dump uses
            for name, info in type(v).model_fields.items():
                walk(getattr(v, name, None), (*at, info.serialization_alias or info.alias or name))
        elif dataclasses.is_dataclass(v) and not isinstance(v, type):
            for f in dataclasses.fields(v):
                walk(getattr(v, f.name, None), (*at, f.name))
        elif isinstance(v, Mapping):
            for k, x in cast("Mapping[object, object]", v).items():
                walk(x, (*at, str(k)))
        elif isinstance(v, (set, frozenset)):  # in the canonical order the view lists them
            members = sorted(cast("Iterable[object]", v), key=lambda m: _member_key(to_json_value(m)))
            for i, x in enumerate(members):
                walk(x, (*at, i))
        elif isinstance(v, (list, tuple)):
            for i, x in enumerate(cast("Sequence[object]", v)):
                walk(x, (*at, i))

    walk(value, ())
    return found


def mark_positions(masked: object, positions: list[tuple[tuple[str | int, ...], object]], key: bytes | str) -> object:
    """Internal to core: ``masked`` (a fresh structure, changed in place) with each position that held a secret object
    replaced by that secret's marker, where the position still exists."""
    for at, secret in positions:
        if not at:
            return _secret_marker(secret, key)
        parent: object = masked
        for seg in at[:-1]:
            parent = _child(parent, seg)
        last = at[-1]
        if isinstance(parent, dict) and last in parent:
            cast("dict[object, object]", parent)[last] = _secret_marker(secret, key)
        elif isinstance(parent, list) and isinstance(last, int) and 0 <= last < len(cast("list[object]", parent)):
            cast("list[object]", parent)[last] = _secret_marker(secret, key)
    return masked


def _child(v: object, seg: str | int) -> object:
    if isinstance(v, dict):
        return cast("dict[object, object]", v).get(seg)
    if isinstance(v, list) and isinstance(seg, int) and 0 <= seg < len(cast("list[object]", v)):
        return cast("list[object]", v)[seg]
    return None


def _secret_marker(secret: object, key: bytes | str) -> str:
    try:
        raw: object = getattr(secret, "get_secret_value")()  # noqa: B009 - a duck-typed pydantic secret
        if isinstance(raw, bytes):  # lossless, so two different keys never share a marker
            data: bytes = raw
            try:
                raw = data.decode("utf-8")
            except UnicodeDecodeError:
                raw = "base64:" + base64.b64encode(data).decode("ascii")
        return redaction_marker(raw, key)
    except Exception:
        return redaction_marker(_NON_JSON, key)
