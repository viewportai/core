"""Two deterministic encodings for hashing, byte-identical to ``canonical.ts``.

- ``canonical_json``: Viewport canonical JSON v1, the ``viewport.run_receipt/v1`` receipt rules. Strict on purpose:
  floats are banned (money is integer micro-USD), integers stay within +/-(2^53 - 1), keys are ASCII snake_case,
  strings must be well-formed. Use it for receipts and other Viewport-shaped records.
- ``jcs``: RFC 8785 JSON Canonicalization Scheme, for user data (tool args, skill content) with floats and any keys.
  Keys sort by UTF-16 code units and numbers print per ECMAScript, exactly as the RFC specifies, so any JCS
  implementation can verify the digests.

Both digests are ``"sha256:" + hex``. Python specifics: an integral float (``1.0``) is the integer ``1``, booleans are
never numbers, tuples are arrays, any surrogate code point in a ``str`` is a lone surrogate, and a non-``str`` key is
an error.
"""

from __future__ import annotations

import hashlib
import math
import re
from collections.abc import Mapping
from typing import Final

from ._errors import ViewportError
from ._json import MAX_SAFE_INTEGER, format_number, quote

__all__ = ["canonical_digest", "canonical_json", "jcs", "jcs_digest"]

_CANONICAL_KEY: Final = re.compile(r"[a-z][a-z0-9_]*")
_SURROGATE: Final = re.compile("[\ud800-\udfff]")

_CANONICAL: Final = "core.canonical_json_invalid"
_JCS: Final = "core.jcs_invalid"


def _invalid(code: str, path: str, message: str) -> ViewportError:
    return ViewportError(code, f"{path or 'value'}: {message}", details={"path": path})


def _child(path: str, key: str | int) -> str:
    if isinstance(key, int):
        return f"{path}[{key}]"
    return key if path == "" else f"{path}.{key}"


def _utf16_key(key: str) -> bytes:
    # Big-endian UTF-16 bytes compare exactly like UTF-16 code units (RFC 8785 section 3.2.3).
    return key.encode("utf-16-be", "surrogatepass")


def _type_name(v: object) -> str:
    return type(v).__name__


def canonical_json(value: object) -> str:
    """Viewport canonical JSON v1. Raises ``ViewportError`` ``core.canonical_json_invalid`` for anything the rules do
    not allow; the message starts with the path of the offending value."""
    return _canon(value, "")


def _canon(v: object, path: str) -> str:
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, int):
        if abs(v) > MAX_SAFE_INTEGER:
            raise _invalid(_CANONICAL, path, "integer outside +/-(2^53 - 1)")
        return str(v)
    if isinstance(v, float):
        if not v.is_integer():
            raise _invalid(
                _CANONICAL, path, "floats are not allowed in canonical JSON; use scaled integers (e.g. micro-USD)"
            )
        if abs(v) > MAX_SAFE_INTEGER:
            raise _invalid(_CANONICAL, path, "integer outside +/-(2^53 - 1)")
        return format_number(v)
    if isinstance(v, str):
        if _SURROGATE.search(v):
            raise _invalid(_CANONICAL, path, "string contains a lone surrogate")
        return quote(v)
    if isinstance(v, (list, tuple)):
        items: list[object] | tuple[object, ...] = v  # pyright: ignore[reportUnknownVariableType]
        return "[" + ",".join(_canon(x, _child(path, i)) for i, x in enumerate(items)) + "]"
    if isinstance(v, Mapping):
        m: Mapping[object, object] = v  # pyright: ignore[reportUnknownVariableType]
        keys = _string_keys(m, _CANONICAL, path)
        for k in keys:
            if not _CANONICAL_KEY.fullmatch(k):
                raise _invalid(_CANONICAL, path, f"key {quote(k)} is not ASCII snake_case")
        return "{" + ",".join(f"{quote(k)}:{_canon(m[k], _child(path, k))}" for k in keys) + "}"
    raise _invalid(_CANONICAL, path, f"{_type_name(v)} is not allowed in canonical JSON")


def _string_keys(m: Mapping[object, object], code: str, path: str) -> list[str]:
    keys: list[str] = []
    for k in m:
        if not isinstance(k, str):
            raise _invalid(code, path, f"object keys must be strings, got {_type_name(k)}")
        keys.append(k)
    keys.sort(key=_utf16_key)
    return keys


def _sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def canonical_digest(value: object, prev: str | None = None) -> str:
    """``"sha256:" + hex(sha256(canonical_json(value) + (prev or "")))``: the receipt hash chain step."""
    return f"sha256:{_sha256_hex(canonical_json(value) + (prev or ''))}"


def jcs(value: object) -> str:
    """RFC 8785 JSON Canonicalization Scheme. Raises ``ViewportError`` ``core.jcs_invalid`` for NaN, infinities, lone
    surrogates and values that are not JSON. Integers beyond 2^53 print as their nearest double, like JavaScript."""
    return _jcs(value, "")


def _jcs(v: object, path: str) -> str:
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        if isinstance(v, float) and not math.isfinite(v):
            raise _invalid(_JCS, path, f"{format_number(v)} is not JSON")
        text = format_number(v)
        if text in ("Infinity", "-Infinity"):  # an int past the double range (JavaScript reads it as Infinity)
            raise _invalid(_JCS, path, "integer too large for a double")
        return text
    if isinstance(v, str):
        if _SURROGATE.search(v):
            raise _invalid(_JCS, path, "string contains a lone surrogate")
        return quote(v)
    if isinstance(v, (list, tuple)):
        items: list[object] | tuple[object, ...] = v  # pyright: ignore[reportUnknownVariableType]
        return "[" + ",".join(_jcs(x, _child(path, i)) for i, x in enumerate(items)) + "]"
    if isinstance(v, Mapping):
        m: Mapping[object, object] = v  # pyright: ignore[reportUnknownVariableType]
        keys = _string_keys(m, _JCS, path)
        for k in keys:
            if _SURROGATE.search(k):
                raise _invalid(_JCS, path, f"key {quote(k)} contains a lone surrogate")
        return "{" + ",".join(f"{quote(k)}:{_jcs(m[k], _child(path, k))}" for k in keys) + "}"
    raise _invalid(_JCS, path, f"{_type_name(v)} is not JSON")


def jcs_digest(value: object) -> str:
    """``"sha256:" + hex(sha256(jcs(value)))``: the digest for user data."""
    return f"sha256:{_sha256_hex(jcs(value))}"
