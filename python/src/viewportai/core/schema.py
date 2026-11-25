"""``viewportai.core.schema``: validate documents against JSON Schema with issues normalized identically to
``@viewportai/core/schema``: one issue per unknown key (with did-you-mean), ``required`` points at the missing key,
issues sorted by path, code and message in code point order, messages written by core (never by the validator).

TypeScript validates with ajv standalone functions; Python uses ``jsonschema`` (Draft 2020-12) with every core
schema preloaded in an offline registry, so ``$ref`` never fetches. The conformance vectors in
``spec/conformance/valid`` and ``invalid`` pin the issue lists both languages produce.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import replace
from typing import TYPE_CHECKING, Any, Final, Generic, Literal, Protocol, TypeAlias, TypeVar, cast, overload

from jsonschema import Draft202012Validator
from referencing import Registry, Resource
from referencing.jsonschema import DRAFT202012

from ._errors import SpecError, SpecIssue
from ._generated import Budget, ToolDescriptor, Trajectory
from ._json import format_number, format_value, json_type, to_json_value
from ._matcher import compile_matcher
from ._path import PathSegment, format_path
from ._schemas import SCHEMAS
from ._suggest import did_you_mean

if TYPE_CHECKING:
    from jsonschema.exceptions import ValidationError

    from .yaml import SourcePosition

__all__ = [
    "SCHEMAS",
    "VALIDATORS",
    "SchemaId",
    "SpecSource",
    "Validator",
    "define_validator",
    "finish",
    "issue_message",
    "parse",
    "parse_issue_path",
    "validate",
]

SchemaId: TypeAlias = Literal["budget/v1", "invariant/v1", "matcher/v1", "range/v1", "tool/v1", "trajectory/v1"]
"""A core schema id."""

T = TypeVar("T")


class SpecSource(Protocol):
    """Where a value came from, so issues can carry file, line and column (``load_yaml`` returns one)."""

    @property
    def file(self) -> str | None: ...

    def locate(self, path: Sequence[PathSegment], part: Literal["key", "value"] = "value") -> SourcePosition | None: ...


Refine: TypeAlias = Callable[[Any], list[SpecIssue]]
"""Semantic checks JSON Schema cannot express. Runs when the schema passes; issue paths are relative."""

_KEY_CODES: Final = frozenset({"unknown_key", "mixed_keys", "suspicious_key"})


class Validator(Generic[T]):
    """Validates one schema. ``validate`` returns every issue, sorted; ``parse`` returns the value or raises."""

    __slots__ = ("_check", "_convert", "id", "schema")

    def __init__(
        self,
        id: str,
        schema: Mapping[str, Any],
        check: Callable[[object], list[SpecIssue]],
        convert: Callable[[object], T],
    ) -> None:
        self.id = id
        self.schema = schema
        self._check = check
        self._convert = convert

    def validate(
        self,
        value: object,
        *,
        at: Sequence[PathSegment] = (),
        source: SpecSource | None = None,
        file: str | None = None,
    ) -> list[SpecIssue]:
        """Every issue, sorted. Empty means valid. ``at`` prefixes issue paths when the value is embedded in a larger
        document; ``source`` adds file, line and column; ``file`` names the file when there is no source."""
        return finish(self._check(to_json_value(value)), at=at, source=source, file=file)

    def parse(
        self,
        value: object,
        *,
        at: Sequence[PathSegment] = (),
        source: SpecSource | None = None,
        file: str | None = None,
    ) -> T:
        """The value (a pydantic model where core has one), or a ``SpecError`` listing every issue."""
        plain = to_json_value(value)
        issues = self.validate(plain, at=at, source=source, file=file)
        if issues:
            subject = (source.file if source is not None else None) or file or self.id
            raise SpecError(issues, code=self._error_code(), subject=subject)
        return self._convert(plain)

    def is_valid(self, value: object) -> bool:
        """True when ``validate`` finds nothing."""
        return not self.validate(value)

    def _error_code(self) -> str:
        return "core.matcher_invalid" if self.id == "matcher/v1" else "core.spec_invalid"


def _registry(extra: Iterable[Mapping[str, Any]] = ()) -> Registry[Any]:
    """Every core schema plus ``extra``. No retrieve function, so an unknown ``$ref`` fails instead of fetching."""
    resources: list[tuple[str, Resource[Any]]] = [
        (str(s["$id"]), Resource.from_contents(dict(s), default_specification=DRAFT202012))
        for s in [*SCHEMAS.values(), *extra]
    ]
    empty: Registry[Any] = Registry()
    registry: Registry[Any] = empty.with_resources(resources)
    return registry


def define_validator(
    schema: Mapping[str, Any],
    *,
    id: str | None = None,
    refine: Refine | None = None,
    registry: Iterable[Mapping[str, Any]] = (),
) -> Validator[Any]:
    """A validator for a package's own schema (for example ``evals/case/v1``).

    ``id`` names the schema in messages (default: derived from ``$id``, ``https://getviewport.com/schemas/x/v1.json``
    gives ``x/v1``). ``refine`` adds semantic checks. ``registry`` holds further schemas (each with a ``$id``) that
    ``$ref`` may point at; every core schema is always available and nothing is fetched over the network.
    """
    name = id or _id_of(schema)
    reg = _registry([schema, *registry]) if "$id" in schema else _registry(registry)
    checker: Any = Draft202012Validator(dict(schema), registry=reg)  # jsonschema's overloads are partially untyped

    def check(value: object) -> list[SpecIssue]:
        errors: list[ValidationError] = list(checker.iter_errors(cast("Any", value)))
        if not errors:
            return refine(value) if refine is not None else []
        return normalize_errors(errors, value)

    return Validator(name, schema, check, lambda v: v)


_ID: Final = re.compile(r"^https://getviewport\.com/schemas/(.+)\.json$")


def _id_of(schema: Mapping[str, Any]) -> str:
    m = _ID.match(str(schema.get("$id", "")))
    return m.group(1) if m else str(schema.get("$id") or schema.get("title") or "schema")


def finish(
    issues: Iterable[SpecIssue],
    *,
    at: Sequence[PathSegment] = (),
    source: SpecSource | None = None,
    file: str | None = None,
) -> list[SpecIssue]:
    """Prefix, locate and sort issues. Shared by every validator."""
    out: list[SpecIssue] = []
    name = (source.file if source is not None else None) or file
    for i in issues:
        segs = [*at, *parse_issue_path(i.path)]
        issue = replace(i, path=format_path(segs), file=name if name is not None else i.file)
        if source is not None:
            part: Literal["key", "value"] = "key" if i.code in _KEY_CODES else "value"
            loc = source.locate(segs, part)
            n = len(segs) - 1
            while loc is None and n >= 0:
                loc = source.locate(segs[:n], "value")
                n -= 1
            if loc is not None:
                issue = replace(issue, line=loc.line, column=loc.column)
        out.append(issue)
    return sorted(out, key=lambda x: (x.path, x.code, x.message))


_ISSUE_PATH: Final = re.compile(r'\.?([A-Za-z_][A-Za-z0-9_]*)|\[(\d+)\]|\[("(?:[^"\\]|\\.)*")\]')


def parse_issue_path(path: str) -> list[PathSegment]:
    """Parse an issue path (``a.b[0]["c d"]``) back to segments."""
    segs: list[PathSegment] = []
    i = 0
    while i < len(path):
        m = _ISSUE_PATH.match(path, i)
        if m is None or m.end() == i:
            raise ValueError(f"invalid issue path {path}")
        if m.group(1) is not None:
            segs.append(m.group(1))
        elif m.group(2) is not None:
            segs.append(int(m.group(2)))
        else:
            segs.append(cast("str", json.loads(m.group(3))))
        i = m.end()
    return segs


def issue_message(keyword: str, schema_value: object, value: object) -> tuple[str, str]:
    """The single message table, shared with TypeScript's ``issueMessage``: ``(code, message)`` for a failed
    keyword given the keyword's value in the schema and the value that failed."""

    def n() -> str:
        return format_number(cast("float", schema_value))

    def unit(word: str) -> str:
        return f"{word}{'' if schema_value == 1 else 's'}"

    if keyword == "type":
        t = schema_value
        shown = " or ".join(cast("list[str]", t)) if isinstance(t, list) else str(t)
        return "type", f"expected {shown}, got {json_type(value)}"
    if keyword == "enum":
        return "enum", f"expected one of {', '.join(format_value(x) for x in cast('list[object]', schema_value))}"
    if keyword == "const":
        return "const", f"expected {format_value(schema_value)}"
    if keyword == "minimum":
        return "minimum", f"expected >= {n()}"
    if keyword == "maximum":
        return "maximum", f"expected <= {n()}"
    if keyword == "exclusiveMinimum":
        return "exclusive_minimum", f"expected > {n()}"
    if keyword == "exclusiveMaximum":
        return "exclusive_maximum", f"expected < {n()}"
    if keyword == "minLength":
        return "min_length", f"expected at least {n()} {unit('character')}"
    if keyword == "minItems":
        return "min_items", f"expected at least {n()} {unit('item')}"
    if keyword == "minProperties":
        return "min_properties", f"expected at least {n()} {unit('key')}"
    if keyword == "pattern":
        return "pattern", f"expected to match /{schema_value}/"
    return re.sub(r"[A-Z]", lambda m: f"_{m.group().lower()}", keyword), f"failed {keyword}"


def normalize_errors(errors: Iterable[ValidationError], value: object) -> list[SpecIssue]:
    """``jsonschema`` errors to issues, matching what TypeScript derives from ajv. Exported for packages that run
    ``jsonschema`` themselves."""
    out: list[SpecIssue] = []
    seen: set[tuple[str, str]] = set()

    def add(issue: SpecIssue) -> None:
        key = (issue.path, issue.code)
        if key not in seen:
            seen.add(key)
            out.append(issue)

    for e in errors:
        segs: list[PathSegment] = list(e.absolute_path)
        keyword = str(e.validator)
        if keyword in ("if", "then", "else"):  # pragma: no cover - jsonschema reports the inner errors instead
            continue
        if keyword == "required":
            missing = _missing_key(e)
            add(SpecIssue(path=format_path([*segs, missing]), code="required", message="missing"))
        elif keyword == "additionalProperties":
            schema = cast("Mapping[str, Any]", e.schema)
            props = schema.get("properties")
            known = list(cast("Mapping[str, object]", props)) if isinstance(props, Mapping) else []
            for key in _extra_keys(cast("Mapping[str, object]", e.instance), schema):
                add(
                    SpecIssue(
                        path=format_path([*segs, key]),
                        code="unknown_key",
                        message="unknown key",
                        suggestion=did_you_mean(key, known) if known else None,
                    )
                )
        else:
            code, message = issue_message(keyword, e.validator_value, e.instance)
            add(SpecIssue(path=format_path(segs), code=code, message=message))
    return out


_QUOTED: Final = re.compile(r"^'((?:[^'\\]|\\.)*)' is a required property$")


def _missing_key(e: ValidationError) -> str:
    instance = cast("Mapping[str, object]", e.instance)
    for key in cast("list[str]", e.validator_value):
        if key not in instance and repr(key) in e.message:
            return key
    m = _QUOTED.match(e.message)  # pragma: no cover - the loop above always finds the key
    return m.group(1) if m else ""  # pragma: no cover


def _extra_keys(instance: Mapping[str, object], schema: Mapping[str, Any]) -> list[str]:
    props = schema.get("properties")
    patterns = schema.get("patternProperties")
    known = set(cast("Mapping[str, object]", props)) if isinstance(props, Mapping) else set[str]()
    regexes = [re.compile(p) for p in cast("Mapping[str, object]", patterns)] if isinstance(patterns, Mapping) else []
    return [k for k in instance if k not in known and not any(r.search(k) for r in regexes)]


# ---------------------------------------------------------------- core validators


def _range_refine(v: object) -> list[SpecIssue]:
    if isinstance(v, Mapping):
        m = cast("Mapping[str, object]", v)
        lo, hi = m.get("min"), m.get("max")
        if isinstance(lo, (int, float)) and isinstance(hi, (int, float)) and lo > hi:
            return [SpecIssue(path="", code="range_order", message="min must be <= max")]
    return []


def _matcher_check(value: object) -> list[SpecIssue]:
    try:
        compile_matcher(value)
    except SpecError as err:
        return list(err.issues)
    return []


def _core(id: SchemaId, convert: Callable[[object], T], refine: Refine | None = None) -> Validator[T]:
    inner = define_validator(SCHEMAS[id], id=id, refine=refine)
    return Validator(id, SCHEMAS[id], inner._check, convert)  # pyright: ignore[reportPrivateUsage]


VALIDATORS: Final[Mapping[str, Validator[Any]]] = {
    "budget/v1": _core("budget/v1", Budget.model_validate),
    # Structure only; viewportai.core.invariants.parse_invariants adds names, paths, globs and durations.
    "invariant/v1": _core("invariant/v1", lambda v: v),
    "matcher/v1": Validator("matcher/v1", SCHEMAS["matcher/v1"], _matcher_check, lambda v: v),
    "range/v1": _core("range/v1", lambda v: v, _range_refine),
    "tool/v1": _core("tool/v1", ToolDescriptor.model_validate),
    "trajectory/v1": _core("trajectory/v1", Trajectory.model_validate),
}
"""Core's validators by schema id."""


def validate(
    id: SchemaId,
    value: object,
    *,
    at: Sequence[PathSegment] = (),
    source: SpecSource | None = None,
    file: str | None = None,
) -> list[SpecIssue]:
    """Validate a value against a core schema. Returns every issue, sorted; empty means valid."""
    return VALIDATORS[id].validate(value, at=at, source=source, file=file)


@overload
def parse(
    id: Literal["trajectory/v1"],
    value: object,
    *,
    at: Sequence[PathSegment] = ...,
    source: SpecSource | None = ...,
    file: str | None = ...,
) -> Trajectory: ...
@overload
def parse(
    id: Literal["budget/v1"],
    value: object,
    *,
    at: Sequence[PathSegment] = ...,
    source: SpecSource | None = ...,
    file: str | None = ...,
) -> Budget: ...
@overload
def parse(
    id: Literal["tool/v1"],
    value: object,
    *,
    at: Sequence[PathSegment] = ...,
    source: SpecSource | None = ...,
    file: str | None = ...,
) -> ToolDescriptor: ...
@overload
def parse(
    id: SchemaId,
    value: object,
    *,
    at: Sequence[PathSegment] = ...,
    source: SpecSource | None = ...,
    file: str | None = ...,
) -> object: ...
def parse(
    id: SchemaId,
    value: object,
    *,
    at: Sequence[PathSegment] = (),
    source: SpecSource | None = None,
    file: str | None = None,
) -> object:
    """Validate and return the value: a ``Trajectory``, ``Budget`` or ``ToolDescriptor`` model for those schemas,
    the plain value for ``matcher/v1`` and ``range/v1``. Raises ``SpecError`` listing every issue."""
    return VALIDATORS[id].parse(value, at=at, source=source, file=file)
