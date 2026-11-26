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
import hashlib
import hmac
import json
import os
import re
import secrets as _random
from collections.abc import Mapping, Sequence
from typing import Any, Final, cast

from ._canonical import jcs
from ._errors import ViewportError
from ._steps import Step, run

__all__ = ["decode_redact_key", "derive_redact_key", "mask_secrets", "redaction_key", "redaction_marker"]

_MAX_DEPTH: Final = 256
_REF: Final = re.compile(r"#/(?:\$defs|definitions)/(.+)")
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


def mask_secrets(schema: object, value: object, key: bytes | str) -> object:
    """``value`` with every part its schema marks ``writeOnly: true`` replaced by its marker. Follows local ``$ref``s
    (``#/$defs/...``, ``#/definitions/...``), ``properties``, ``additionalProperties``, ``items``, ``prefixItems`` and
    the branches of ``anyOf``, ``oneOf`` and ``allOf``, at most 256 levels deep. ``key`` is the tenant's key
    (``derive_redact_key``). Returns ``value`` itself when nothing is secret."""
    if not isinstance(schema, Mapping) or '"writeOnly":true' not in json.dumps(schema, separators=(",", ":")):
        return value
    root = cast("Mapping[str, Any]", schema)
    defs: dict[str, object] = {}
    for word in ("definitions", "$defs"):
        found = root.get(word)
        if isinstance(found, Mapping):
            defs.update(cast("Mapping[str, object]", found))

    def resolve(node: object) -> Mapping[str, Any] | None:
        s = node
        hops = 0
        while isinstance(s, Mapping) and isinstance(s.get("$ref"), str) and hops < 32:  # pyright: ignore[reportUnknownMemberType]
            m = _REF.fullmatch(cast("str", s["$ref"]))
            s = defs.get(m.group(1)) if m else None
            hops += 1
        return cast("Mapping[str, Any]", s) if isinstance(s, Mapping) else None

    def walk(node: object, v: object, depth: int) -> Step:
        s = resolve(node)
        if s is None or depth > _MAX_DEPTH:
            return v
        if s.get("writeOnly") is True and v is not None:
            return redaction_marker(v, key)
        out = v
        for word in ("allOf", "anyOf", "oneOf"):
            branches = s.get(word)
            if isinstance(branches, list):
                for b in cast("list[object]", branches):
                    out = yield walk(b, out, depth + 1)
        if isinstance(out, dict):
            found: object = s.get("properties")
            props: Mapping[str, object] = cast("Mapping[str, object]", found) if isinstance(found, Mapping) else {}
            more: object = s.get("additionalProperties")
            extra: object = cast("object", more) if isinstance(more, Mapping) else None
            copy: dict[str, object] = {}
            for name, item in cast("dict[str, object]", out).items():
                sub: object = props.get(name, extra)
                copy[name] = item if sub is None else (yield walk(sub, item, depth + 1))
            return copy
        if isinstance(out, list):
            listed: object = s.get("prefixItems")
            prefix: Sequence[object] = cast("Sequence[object]", listed) if isinstance(listed, list) else []
            every: object = s.get("items")
            items: list[object] = []
            for i, item in enumerate(cast("list[object]", out)):
                sub = prefix[i] if i < len(prefix) else every
                items.append(item if sub is None else (yield walk(sub, item, depth + 1)))
            return items
        return out

    return run(walk(root, value, 0))
