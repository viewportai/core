"""JSON semantics shared with TypeScript: deep equality, JSON types, ECMAScript number printing,
value formatting for messages, a stable serializer. Conformance vectors pin every function here.
"""

from __future__ import annotations

import dataclasses
import json
import math
from collections.abc import Iterable, Mapping, Sequence
from enum import Enum
from typing import Final, NoReturn, TypeAlias, cast

from pydantic import BaseModel

from ._errors import ViewportError

__all__ = [
    "MAX_SAFE_INTEGER",
    "JsonValue",
    "code_point_length",
    "deep_equal",
    "format_number",
    "format_value",
    "json_type",
    "parse_json",
    "reveal_secrets",
    "stable_json",
    "to_json_value",
]

JsonValue: TypeAlias = "bool | int | float | str | list[JsonValue] | dict[str, JsonValue] | None"

MAX_SAFE_INTEGER: Final = 9007199254740991
"""Largest integer both languages represent exactly: 2^53 - 1."""

FORMAT_VALUE_MAX: Final = 80
"""Maximum length of a value rendered in a message, in code points."""


def is_plain_object(v: object) -> bool:
    return isinstance(v, Mapping)


def is_array(v: object) -> bool:
    return isinstance(v, (list, tuple))


def is_number(v: object) -> bool:
    """Booleans are never numbers."""
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def json_type(v: object) -> str:
    """The JSON type of a value: null, boolean, number, string, array, object."""
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "boolean"
    if isinstance(v, (int, float)):
        return "number"
    if isinstance(v, str):
        return "string"
    if is_array(v):
        return "array"
    if isinstance(v, Mapping):
        return "object"
    return type(v).__name__


def is_integer(v: object) -> bool:
    """Finite with no fractional part. Booleans are never numbers."""
    if isinstance(v, bool):
        return False
    if isinstance(v, int):
        return True
    return isinstance(v, float) and math.isfinite(v) and v.is_integer()


def is_unsafe_integer(v: object) -> bool:
    """An integral number outside +/-(2^53 - 1): a load error in authored documents."""
    return is_integer(v) and abs(v) > MAX_SAFE_INTEGER  # type: ignore[arg-type]


def _num(x: int | float) -> int | float:
    # JavaScript holds every number as a double: integers beyond 2^53 compare as their nearest double, and integers
    # beyond the double range become Infinity (as `1e400` does in JavaScript) instead of raising OverflowError.
    if isinstance(x, int) and abs(x) > MAX_SAFE_INTEGER:
        try:
            return float(x)
        except OverflowError:
            return math.inf if x > 0 else -math.inf
    return x


def as_number(x: int | float) -> int | float:
    """A number as JavaScript sees it (big integers become their nearest double)."""
    return _num(x)


def deep_equal(a: object, b: object) -> bool:
    """Key order is irrelevant, array order matters, null is not missing, 1 == 1.0, booleans never equal numbers."""
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool) and a == b
    if is_number(a) and is_number(b):
        return _num(a) == _num(b)  # type: ignore[arg-type]
    if isinstance(a, str) and isinstance(b, str):
        return a == b
    if a is None or b is None:
        return a is None and b is None
    if is_array(a) and is_array(b):
        sa: Sequence[object] = a  # type: ignore[assignment]
        sb: Sequence[object] = b  # type: ignore[assignment]
        return len(sa) == len(sb) and all(deep_equal(x, y) for x, y in zip(sa, sb, strict=True))
    if isinstance(a, Mapping) and isinstance(b, Mapping):
        ma = cast("Mapping[str, object]", a)
        mb = cast("Mapping[str, object]", b)
        return ma.keys() == mb.keys() and all(deep_equal(ma[k], mb[k]) for k in ma)
    return False


def format_number(n: int | float) -> str:
    """ECMAScript ``Number::toString``: ``1e-7``, ``42.5``, ``1e+21``; ``-0`` prints ``0``."""
    if isinstance(n, bool):
        raise TypeError("booleans are not numbers")
    if isinstance(n, int):
        if abs(n) <= MAX_SAFE_INTEGER:
            return str(n)
        n = _num(n)
    if math.isnan(n):
        return "NaN"
    if math.isinf(n):
        return "Infinity" if n > 0 else "-Infinity"
    if n == 0:
        return "0"
    sign = "-" if n < 0 else ""
    text = repr(abs(n))  # shortest round-trip digits, like ECMAScript
    mantissa, _, exp_text = text.partition("e")
    int_part, _, frac = mantissa.partition(".")
    all_digits = int_part + frac
    lead = len(all_digits) - len(all_digits.lstrip("0"))
    digits = all_digits.lstrip("0").rstrip("0")
    k = len(digits)
    point = len(int_part) + int(exp_text or 0) - lead  # ECMAScript's n
    if k <= point <= 21:
        return sign + digits + "0" * (point - k)
    if 0 < point <= 21:
        return sign + digits[:point] + "." + digits[point:]
    if -6 < point <= 0:
        return sign + "0." + "0" * (-point) + digits
    e = point - 1
    exp = f"e{'+' if e >= 0 else '-'}{abs(e)}"
    return sign + (digits if k == 1 else digits[0] + "." + digits[1:]) + exp


_ESCAPES: Final = {'"': '\\"', "\\": "\\\\", "\b": "\\b", "\f": "\\f", "\n": "\\n", "\r": "\\r", "\t": "\\t"}


def quote(s: str) -> str:
    """JSON string literal with minimal escaping, byte-identical to ``JSON.stringify``."""
    out = ['"']
    for ch in s:
        esc = _ESCAPES.get(ch)
        if esc is not None:
            out.append(esc)
            continue
        o = ord(ch)
        out.append(f"\\u{o:04x}" if o < 0x20 or 0xD800 <= o <= 0xDFFF else ch)
    out.append('"')
    return "".join(out)


def code_point_length(s: str) -> int:
    return len(s)


def _render(v: object) -> str:
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return format_number(v)
    if isinstance(v, str):
        return quote(v)
    if is_array(v):
        return "[" + ",".join(_render(x) for x in v) + "]"  # type: ignore[attr-defined]
    if isinstance(v, Mapping):
        m = cast("Mapping[str, object]", v)
        return "{" + ",".join(f"{quote(k)}:{_render(m[k])}" for k in sorted(m)) + "}"
    return repr(v)


def format_value(v: object) -> str:
    """Render a value for a message, identically to TypeScript: compact JSON with keys sorted by code point, numbers
    per ``format_number``, truncated to 80 code points with ``...``."""
    s = _render(v)
    return s if len(s) <= FORMAT_VALUE_MAX else s[: FORMAT_VALUE_MAX - 3] + "..."


def _json_invalid(path: str, message: str) -> ViewportError:
    return ViewportError("core.json_invalid", f"{path.lstrip('.') or 'value'}: {message}", details={"path": path})


def stable_json(value: object, *, indent: int | None = None) -> str:
    """Deterministic JSON: keys sorted by code point, numbers per ``format_number``, no insignificant whitespace (or
    ``indent`` spaces per level, LF newlines). Floats are allowed; use ``canonical_json`` for receipts. Raises
    ``core.json_invalid`` for values JSON cannot represent."""
    return _stringify(value, "", indent or 0, "")


def _stringify(v: object, path: str, indent: int, pad: str) -> str:
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, str):
        return quote(v)
    if isinstance(v, (int, float)):
        if isinstance(v, float) and not math.isfinite(v):
            raise _json_invalid(path, f"{format_number(v)} is not JSON")
        return format_number(v)
    inner = pad + " " * indent if indent else ""
    nl = "\n" if indent else ""
    sep = ": " if indent else ":"
    if is_array(v):
        items: Sequence[object] = v  # type: ignore[assignment]
        if not items:
            return "[]"
        parts = [inner + _stringify(x, f"{path}[{i}]", indent, inner) for i, x in enumerate(items)]
        return "[" + nl + ("," + nl).join(parts) + nl + pad + "]"
    if isinstance(v, Mapping):
        m = cast("Mapping[object, object]", v)
        for k in m:
            if not isinstance(k, str):
                raise _json_invalid(path, f"object keys must be strings, got {type(k).__name__}")
        keys: list[str] = sorted(m)  # type: ignore[arg-type]
        if not keys:
            return "{}"
        parts = [f"{inner}{quote(k)}{sep}{_stringify(m[k], f'{path}.{k}', indent, inner)}" for k in keys]
        return "{" + nl + ("," + nl).join(parts) + nl + pad + "}"
    raise _json_invalid(path, f"a {type(v).__name__} is not JSON")


def _reject_constant(name: str) -> NoReturn:
    raise ValueError(name)


def parse_json(text: str) -> tuple[bool, object]:
    """Parse JSON the same way as TypeScript: ``(True, value)`` or ``(False, None)``. NaN and Infinity are invalid."""
    try:
        return True, json.loads(text, parse_constant=_reject_constant)
    except (ValueError, RecursionError):
        return False, None


class Missing(Enum):
    """The type of ``MISSING``."""

    MISSING = "MISSING"

    def __repr__(self) -> str:
        return "MISSING"


MISSING: Final = Missing.MISSING
"""The value is absent: not given, or no such field. Distinct from ``None``, which is JSON ``null``. What TypeScript
writes as ``undefined``: ``match(spec, MISSING)`` reads "got nothing", and recorders leave the field out."""


def reveal_secrets(model: BaseModel, dumped: object) -> object:
    """``dumped`` (``model``'s JSON-mode dump) with every pydantic secret (``SecretStr``, ``SecretBytes``,
    ``Secret[T]``) holding its real value instead of ``"**********"``. Arguments are compared, digested and run
    with what the caller sent: a masked value would let an approval for one card redeem for any card. A secret type
    hides a value from ``repr`` and logs, not from the trajectory; redact trajectories with a redaction policy."""
    if not isinstance(dumped, dict):
        return dumped
    out = cast("dict[str, object]", dumped)
    for name, info in type(model).model_fields.items():
        key = info.serialization_alias or info.alias or name
        if key in out:
            out[key] = _reveal(getattr(model, name, None), out[key])
    return out


def _reveal(value: object, dumped: object) -> object:
    reveal: object = getattr(value, "get_secret_value", None)
    if callable(reveal) and hasattr(type(value), "get_secret_value"):
        secret: object = reveal()
        if isinstance(secret, bytes):
            # Strict: secret bytes that are not UTF-8 raise (a tool refuses them as having no JSON form), never a
            # lossy decode under which two different keys would look the same.
            return secret.decode("utf-8")
        return to_json_value(secret)
    if isinstance(value, BaseModel):
        return reveal_secrets(value, dumped)
    if isinstance(value, (list, tuple)) and isinstance(dumped, list):
        items = cast("Sequence[object]", value)
        parts = cast("list[object]", dumped)
        if len(items) == len(parts):
            return [_reveal(v, d) for v, d in zip(items, parts, strict=True)]
        return parts
    if isinstance(value, Mapping) and isinstance(dumped, dict):
        by_key = {str(k): v for k, v in cast("Mapping[object, object]", value).items()}
        return {k: _reveal(by_key.get(k), d) for k, d in cast("dict[str, object]", dumped).items()}
    if dataclasses.is_dataclass(value) and not isinstance(value, type) and isinstance(dumped, dict):  # pyright: ignore[reportUnknownArgumentType]
        fields_dumped: dict[str, object] = cast("dict[str, object]", dumped)
        out = dict(fields_dumped)
        for f in dataclasses.fields(value):
            if f.name in out:
                out[f.name] = _reveal(getattr(value, f.name, None), out[f.name])
        return out
    if isinstance(value, (set, frozenset)) and isinstance(dumped, list):
        members = list(cast("set[object]", value))  # pydantic dumps a set in its iteration order
        parts = cast("list[object]", dumped)
        if len(members) == len(parts):
            revealed = [_reveal(v, d) for v, d in zip(members, parts, strict=True)]
            return sorted(revealed, key=_member_key)  # canonical order, not the hash seed's
    return dumped  # pyright: ignore[reportUnknownVariableType]  # narrowed by the isinstance checks above


def to_json_value(value: object) -> object:
    """Plain JSON data for anything core reads: pydantic models (dumped by alias; core's wire models leave out
    fields that were never set, so ``null`` is never confused with missing; other models keep every field), any
    ``Mapping`` (to ``dict``) and tuples (to ``list``), recursively, and pydantic secrets (``SecretStr``,
    ``SecretBytes``, ``Secret[T]``) to their real value, as ``reveal_secrets`` does inside models.
    Everything else is returned as is. The result shares no containers with the input that it had to convert."""
    if hasattr(type(value), "get_secret_value") and callable(getattr(value, "get_secret_value", None)):
        return _reveal(value, None)
    if isinstance(value, BaseModel):
        # Core's wire models leave out what was never set (null is not missing). Any other model is plain user
        # data: every field counts, defaults included, so a default can never hide from a policy condition.
        wire = any(
            c.__module__ == "viewportai.core._model_base" and c.__name__ == "WireModel" for c in type(value).__mro__
        )
        return reveal_secrets(value, value.model_dump(mode="json", by_alias=True, exclude_unset=wire))
    if isinstance(value, Mapping):
        m = cast("Mapping[object, object]", value)
        return {k: to_json_value(v) for k, v in m.items()}
    if isinstance(value, (set, frozenset)):  # in canonical order (by each member's JCS text), never the hash seed's
        return set_order([to_json_value(x) for x in cast("Iterable[object]", value)])
    if isinstance(value, (list, tuple)):
        items = cast("Sequence[object]", value)
        return [to_json_value(x) for x in items]
    return value


def _member_key(v: object) -> str:
    from ._canonical import jcs  # noqa: PLC0415 - _canonical imports this module

    try:
        return jcs(v)
    except Exception:
        return repr(v)


def set_order(items: list[object]) -> list[object]:
    """Internal to core: set members (already JSON) in canonical order, by each member's JCS text, so a set dumps and
    digests the same in every process."""
    return sorted(items, key=_member_key)
