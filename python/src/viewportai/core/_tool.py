"""Stack-neutral tools, the twin of ``tool.ts``. A ``Tool`` is a descriptor (what the model sees) plus ``execute``.
Middlewares are ``(tool) -> tool``, so HITL gating and Context binding compose in any order.

Recording is built in: a tool made with ``Tool(...)`` or ``@tool`` (or wrapped with ``wrap_tool``) emits exactly one
``tool_call`` span per call when a sink is in scope, with middlewares running inside it. A gate that refuses a call
still leaves a recorded ``tool_call`` with an error, and events the gate emits get the call as their parent.
"""

# The free functions below are part of the Tool implementation and use its private fields.
# pyright: reportPrivateUsage=false

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import copy
import functools
import inspect
import json
import math
import os
import re
import sys
import threading
import warnings
from collections.abc import Awaitable, Callable, Coroutine, Generator, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from enum import Enum
from types import MappingProxyType
from typing import (
    TYPE_CHECKING,
    Any,
    Final,
    Generic,
    NoReturn,
    ParamSpec,
    Protocol,
    TypeAlias,
    TypeVar,
    cast,
    get_args,
    get_type_hints,
    overload,
)

from pydantic import BaseModel, ConfigDict, PlainSerializer, ValidationError, WrapSerializer, create_model
from pydantic.json_schema import GenerateJsonSchema, JsonSchemaMode, JsonSchemaValue

from ._canonical import jcs, jcs_digest
from ._errors import SpecError, SpecIssue, ViewportError
from ._generated import ErrorInfo, ToolCallEvent, ToolDescriptor
from ._json import MAX_SAFE_INTEGER, format_number, format_value, reveal_secrets, to_json_value
from ._jsonschema import compile_json_schema
from ._path import JsonPathSelector, PathSegment, format_path, parse_path, select_nodes
from ._secrets import (
    _has_secret_text,  # pyright: ignore[reportPrivateUsage]
    derive_redact_key,
    mark_positions,
    mask_secrets,
    redaction_key,
    redaction_marker,
    secret_positions,
)
from ._sink import InScope, SinkLike, current_scope, deliver, deliver_final, resolve_sink
from ._time import DEFAULT_IDS, SYSTEM_CLOCK, iso_timestamp, round_ms
from ._trajectory import to_error_info

if TYPE_CHECKING:
    from pydantic_core import CoreSchema

__all__ = [
    "SPAN_ATTRIBUTES",
    "FunctionTool",
    "SyncFunctionTool",
    "Tool",
    "ToolCall",
    "ToolContext",
    "ToolDecorator",
    "ToolMiddleware",
    "ToolNext",
    "ToolServer",
    "compose",
    "execute_sync",
    "tool",
    "tool_middleware",
    "tool_server",
    "wrap_tool",
]

P = ParamSpec("P")
R = TypeVar("R")
R_co = TypeVar("R_co", covariant=True)
M = TypeVar("M", bound=BaseModel)

_NO_ATTRIBUTES: Final[Mapping[str, Any]] = MappingProxyType({})


@dataclass(frozen=True, slots=True)
class ToolContext:
    """What a tool call carries besides its arguments."""

    call_id: str | None = None
    """The provider's tool call id. Adapters set it; it is recorded as ``call_id``."""
    sink: SinkLike | None = None
    """Record this call here instead of the ambient scope."""
    attributes: Mapping[str, Any] = field(default_factory=lambda: _NO_ATTRIBUTES)
    """Free-form data from the adapter or caller."""


_Runner: TypeAlias = Callable[[object, "ToolContext | None"], Awaitable[Any]]


class _Unset(Enum):
    UNSET = "UNSET"


_UNSET: Final = _Unset.UNSET


class Tool(Generic[R_co]):
    """A tool: the descriptor a model sees plus ``execute``.

    Construct one directly with a JSON Schema (arguments are validated by core's interpreter and ``execute`` gets a
    dict) or a pydantic model class (``execute`` receives the model instance). Invalid arguments raise ``SpecError``
    with code ``core.tool_args_invalid``. ``validate=False`` (JSON Schema only) records and copies the arguments but
    does not check them, for a tool that turns bad arguments into a readable result itself::

        refund = Tool(
            name="issue_refund",
            description="Refund an order.",
            input_schema=RefundArgs,
            execute=lambda args, ctx: issue(args.order_id, args.amount),
        )

    ``execute`` may be sync or async and may take ``(args)`` or ``(args, context)``. Most code uses ``@tool``.
    """

    _loop_bound: tuple[str, ...] = ()
    """Names of middlewares on this tool that wait on the event loop (``tool_middleware(loop_bound=True)``)."""

    name: str
    """Unique tool name."""
    description: str | None
    """What the tool does, written for the model."""
    input_schema: Mapping[str, Any]
    """JSON Schema for the arguments object."""
    output_schema: Mapping[str, Any] | None
    """JSON Schema for the result, when known."""
    attributes: Mapping[str, Any] | None
    """Free-form metadata with namespaced keys."""
    provider_options: Mapping[str, Any] | None
    """Provider-specific hints keyed by provider slug, passed through untouched."""
    _run: _Runner
    _recorded: bool

    @overload
    def __init__(
        self: Tool[R],
        *,
        name: str,
        input_schema: type[M],
        execute: Callable[[M, ToolContext], Awaitable[R]] | Callable[[M], Awaitable[R]],
        description: str | None = None,
        output_schema: Mapping[str, Any] | None = None,
        attributes: Mapping[str, Any] | None = None,
        provider_options: Mapping[str, Any] | None = None,
        validate: bool = True,
    ) -> None: ...
    @overload
    def __init__(
        self: Tool[R],
        *,
        name: str,
        input_schema: type[M],
        execute: Callable[[M, ToolContext], R] | Callable[[M], R],
        description: str | None = None,
        output_schema: Mapping[str, Any] | None = None,
        attributes: Mapping[str, Any] | None = None,
        provider_options: Mapping[str, Any] | None = None,
        validate: bool = True,
    ) -> None: ...
    @overload
    def __init__(
        self: Tool[R],
        *,
        name: str,
        input_schema: Mapping[str, Any],
        execute: Callable[[dict[str, Any], ToolContext], Awaitable[R]] | Callable[[dict[str, Any]], Awaitable[R]],
        description: str | None = None,
        output_schema: Mapping[str, Any] | None = None,
        attributes: Mapping[str, Any] | None = None,
        provider_options: Mapping[str, Any] | None = None,
        validate: bool = True,
    ) -> None: ...
    @overload
    def __init__(
        self: Tool[R],
        *,
        name: str,
        input_schema: Mapping[str, Any],
        execute: Callable[[dict[str, Any], ToolContext], R] | Callable[[dict[str, Any]], R],
        description: str | None = None,
        output_schema: Mapping[str, Any] | None = None,
        attributes: Mapping[str, Any] | None = None,
        provider_options: Mapping[str, Any] | None = None,
        validate: bool = True,
    ) -> None: ...
    def __init__(
        self,
        *,
        name: str,
        input_schema: type[BaseModel] | Mapping[str, Any],
        execute: Callable[..., Any],
        description: str | None = None,
        output_schema: Mapping[str, Any] | None = None,
        attributes: Mapping[str, Any] | None = None,
        provider_options: Mapping[str, Any] | None = None,
        validate: bool = True,
    ) -> None:
        if not isinstance(name, str) or not name:  # pyright: ignore[reportUnnecessaryIsInstance]
            raise TypeError("a tool needs a non-empty name")
        if not validate and not isinstance(input_schema, Mapping):
            raise TypeError("validate=False needs a JSON Schema input_schema; a pydantic model always validates")
        if isinstance(input_schema, type) and issubclass(input_schema, BaseModel):  # pyright: ignore[reportUnnecessaryIsInstance]  # untyped callers
            schema = _model_schema(input_schema, keep_title=True)
            parse: Callable[[object], object] = _model_parser(name, input_schema)
            _refuse_unstable_model(name, input_schema)
            checker = _Validate(
                name, parse, schema, _model_schema(input_schema, keep_title=True, mode="serialization"), True
            )
        elif isinstance(input_schema, Mapping):  # pyright: ignore[reportUnnecessaryIsInstance]  # untyped callers
            schema = dict(input_schema)
            parse = _json_schema_parser(name, schema) if validate else _copy_args
            checker = _Validate(name, parse, schema, schema, validate)
        else:
            raise TypeError(
                f"input_schema must be a JSON Schema mapping or a pydantic model class, got {input_schema!r}"
            )
        self._init(
            name=name,
            description=description,
            input_schema=schema,
            output_schema=output_schema,
            attributes=attributes,
            provider_options=provider_options,
            run=_runner(name, execute, parse),
            recorded=True,
            validate=checker,
        )

    def _init(
        self,
        *,
        name: str,
        description: str | None,
        input_schema: Mapping[str, Any],
        output_schema: Mapping[str, Any] | None,
        attributes: Mapping[str, Any] | None,
        provider_options: Mapping[str, Any] | None,
        run: _Runner,
        recorded: bool,
        validate: Callable[[object], object] | None = None,
        identity: object | None = None,
    ) -> None:
        self.name = name
        self.description = description
        self.input_schema = input_schema
        self.output_schema = output_schema
        self.attributes = attributes
        self.provider_options = provider_options
        self._run = run
        self._recorded = recorded
        self._validate = validate
        """Validates and normalizes arguments to JSON before any middleware runs (``None``: taken as given)."""
        self._identity = identity if identity is not None else object()
        """Stable across ``replace`` and ``wrap_tool``, so one logical tool is never recorded twice per call."""

    async def execute(self, args: object, context: ToolContext | None = None) -> R_co:
        """Run the tool with a JSON arguments object, recording one ``tool_call`` span when a sink is in scope. This
        is the form adapters use."""
        if self._recorded:
            return cast("R_co", await _record(self, args, context))
        return cast("R_co", await self._run(args, context))

    def descriptor(self) -> ToolDescriptor:
        """The serializable part: what a model sees."""
        data: dict[str, Any] = {"name": self.name, "input_schema": dict(self.input_schema)}
        if self.description is not None:
            data["description"] = self.description
        if self.output_schema is not None:
            data["output_schema"] = dict(self.output_schema)
        if self.attributes is not None:
            data["attributes"] = dict(self.attributes)
        if self.provider_options is not None:
            data["provider_options"] = dict(self.provider_options)
        return ToolDescriptor.model_validate(data)

    @overload
    def replace(
        self,
        *,
        name: str | None = None,
        description: str | _Unset | None = _UNSET,
        input_schema: Mapping[str, Any] | None = None,
        output_schema: Mapping[str, Any] | _Unset | None = _UNSET,
        attributes: Mapping[str, Any] | _Unset | None = _UNSET,
        provider_options: Mapping[str, Any] | _Unset | None = _UNSET,
        execute: None = None,
    ) -> Tool[R_co]: ...
    @overload
    def replace(
        self,
        *,
        name: str | None = None,
        description: str | _Unset | None = _UNSET,
        input_schema: Mapping[str, Any] | None = None,
        output_schema: Mapping[str, Any] | _Unset | None = _UNSET,
        attributes: Mapping[str, Any] | _Unset | None = _UNSET,
        provider_options: Mapping[str, Any] | _Unset | None = _UNSET,
        execute: Callable[[object, ToolContext | None], Awaitable[R]],
    ) -> Tool[R]: ...
    def replace(
        self,
        *,
        name: str | None = None,
        description: str | _Unset | None = _UNSET,
        input_schema: Mapping[str, Any] | None = None,
        output_schema: Mapping[str, Any] | _Unset | None = _UNSET,
        attributes: Mapping[str, Any] | _Unset | None = _UNSET,
        provider_options: Mapping[str, Any] | _Unset | None = _UNSET,
        execute: Callable[[object, ToolContext | None], Awaitable[Any]] | None = None,
    ) -> Tool[Any]:
        """A new tool with some fields changed, the twin of ``{ ...tool, description }`` in TypeScript. With a new
        ``execute`` the result runs it as given (a middleware uses this); otherwise it calls this tool's ``execute``.
        The result is not itself recorded: recording stays where it was, or comes from ``wrap_tool``."""
        out = _blank_tool()
        out._init(
            name=self.name if name is None else name,
            description=self.description if isinstance(description, _Unset) else description,
            input_schema=self.input_schema if input_schema is None else input_schema,
            output_schema=self.output_schema if isinstance(output_schema, _Unset) else output_schema,
            attributes=self.attributes if isinstance(attributes, _Unset) else attributes,
            provider_options=self.provider_options if isinstance(provider_options, _Unset) else provider_options,
            run=execute if execute is not None else self.execute,
            recorded=False,
            # A new schema (a middleware rewording a description) never drops validation: the tool still checks.
            validate=self._validate,
            identity=self._identity,
        )
        return out

    def _with_recording(self, recorded: bool) -> Tool[R_co]:
        if self._recorded == recorded and type(self) is Tool:
            return self
        out = _blank_tool()
        out._init(
            name=self.name,
            description=self.description,
            input_schema=self.input_schema,
            output_schema=self.output_schema,
            attributes=self.attributes,
            provider_options=self.provider_options,
            run=self._run,
            recorded=recorded,
            validate=self._validate,
            identity=self._identity,
        )
        return out

    @property
    def is_recorded(self) -> bool:
        """True when ``execute`` records a ``tool_call`` span (tools from ``Tool(...)``, ``@tool``, ``wrap_tool``)."""
        return self._recorded

    def __repr__(self) -> str:
        return f"{type(self).__name__}(name={self.name!r})"


def _blank_tool() -> Tool[Any]:
    # Tools derived from tools skip __init__ (which builds a runner from a user function) and call _init directly.
    return object.__new__(Tool)  # pyright: ignore[reportUnknownVariableType]  # an unparameterized class


# ---------------------------------------------------------------- recording


async def _record(tool: Tool[Any], args: object, context: ToolContext | None) -> object:
    scope = current_scope()
    explicit = context.sink if context is not None else None
    sinks = (resolve_sink(explicit),) if explicit is not None else scope.sinks
    if scope.recording is tool._identity and explicit is None:
        # An outer layer of this same tool validated this call; the body reuses it, or validates substituted args.
        return await tool._run(args, context)
    if not sinks:
        checked = _validated(tool, args)
        mark = _CALL.set(_CallState(_checker(tool), checked))
        try:
            with InScope(replace(scope, recording=tool._identity)):
                return await tool._run(checked, context)
        finally:
            _CALL.reset(mark)
    clock = scope.clock or SYSTEM_CLOCK
    ids = scope.ids or DEFAULT_IDS
    t0 = clock.now()
    data: dict[str, Any] = {"id": ids.next("evt"), "started_at": iso_timestamp(t0), "tool_name": tool.name}
    if scope.parent_id is not None:
        data["parent_id"] = scope.parent_id
    if scope.tenant is not None:
        data["tenant"] = scope.tenant
    if context is not None and context.call_id is not None:
        data["call_id"] = context.call_id
    # Secret arguments (``writeOnly: true`` in the schema) run with their real value but are recorded as markers.
    redact = derive_redact_key(redaction_key(), scope.tenant)
    # Masking reads the validator's own schemas, so a middleware replacing input_schema never switches it off. Not
    # validated yet, the args may not have the schema's shape: anything the schema does not cover is masked.
    checker = _checker(tool)
    # A secret object passed where the schema declares none (``dict[str, Any]``) is still recorded as a marker.
    hidden = secret_positions(args)
    try:
        raw = to_json_value(args)
    except Exception:
        raw, hidden = _UNREADABLE, []
    data["args"] = mark_positions(
        mask_secrets(checker.schema if checker else tool.input_schema, raw, redact, rejected=True), hidden, redact
    )
    event = ToolCallEvent.model_validate(data)
    served = [False]
    state = _CallState(checker, None)
    mark = _CALL.set(state)
    started = [False]
    requested: list[object] = [None]  # the approved view as requested, before any substitution

    def concrete(view: object) -> list[list[PathSegment]]:
        return [list(n.segments) for selectors in state.masks for n in select_nodes(view, selectors)]

    def masked(view: object, recorded: object) -> object:
        # Parts a middleware marked secret for this call (call.mask) are masked in every recorded view.
        return _apply_masks(recorded, view, concrete(view), redact)

    def start() -> None:
        # The start event waits until the call reaches its body (or ends), so paths a middleware marks secret on the
        # way are masked in it too.
        if not started[0]:
            started[0] = True
            state.started = True
            deliver(sinks, event.model_copy(update={"args": masked(requested[0], event.args)}), start=True)

    state.start = start

    def recorded_args(view: object, *originals: object) -> object:
        masked = (
            mask_secrets(checker.out_schema, view, redact, rejected=not checker.checked)
            if checker
            else mask_secrets(tool.input_schema, view, redact, rejected=True)
        )
        # Secret objects the caller passed where the schema declares none stay masked at their positions, also on
        # a view a middleware substituted.
        positions = [p for original in originals for p in secret_positions(original)]
        positions += cast("list[tuple[tuple[str | int, ...], object]]", getattr(view, "_viewport_secrets", []))
        return mark_positions(copy.deepcopy(masked), positions, redact)

    def secrets() -> list[str]:
        # The call's secret string values (masked by the schema, call.mask or a secret object): scrubbed wherever they
        # appear verbatim in what is recorded or thrown.
        found: set[str] = set()
        if requested[0] is None:  # rejected before validation: the raw arguments, as recorded
            with contextlib.suppress(Exception):
                _collect_secrets(to_json_value(args), event.args, found)
        _collect_secrets(requested[0], masked(requested[0], event.args), found)
        if state.ran is not None:
            view, _, raw = state.ran
            _collect_secrets(view, masked(view, recorded_args(view, raw, args)), found)
        return sorted(found, key=len, reverse=True)

    def final(update: dict[str, Any]) -> ToolCallEvent:
        # The attempt that last reached the tool body is what ran. If a middleware substituted its arguments through
        # next(args), record them, plus a digest of what was requested and the middleware that substituted; a
        # substitution that never reached the body (it failed, and the middleware fell back) is not recorded.
        recorded = masked(requested[0], event.args)
        update.setdefault("args", recorded)
        attributes = dict(event.attributes or {})
        if state.ran is not None and state.ran[1] is not None:
            view, by, raw = state.ran
            update["args"] = masked(view, recorded_args(view, raw, args))
            attributes[SPAN_ATTRIBUTES["args_requested_digest"]] = _digest(recorded)
            attributes[SPAN_ATTRIBUTES["args_substituted_by"]] = by
        found = secrets()
        if found:
            if "result" in update:
                update["result"] = _scrub_deep(update["result"], found, redact)
            if isinstance(update.get("error"), ErrorInfo):
                error = cast("ErrorInfo", update["error"])
                update["error"] = error.model_copy(update={"message": _scrub_text(error.message, found, redact)})
            for k, v in list(attributes.items()):
                if isinstance(v, str):
                    attributes[k] = _scrub_text(v, found, redact)
        if attributes:
            update["attributes"] = attributes
        return event.model_copy(update=_served(event, served, update))

    try:
        # Arguments are validated into one frozen view before any middleware runs: gates approve it, the trajectory
        # records it, and the tool body runs on a fresh parse of it on every attempt.
        view = _validated(tool, args)
        state.view = requested[0] = view
        event = event.model_copy(update={"args": recorded_args(view, args)})
        with InScope(replace(scope, sinks=sinks, parent_id=event.id, recording=tool._identity, served=served)):
            result = await tool._run(view, context)
    except BaseException as raw_err:
        start()
        # Errors are withheld over every view the call held (requested, substituted, run), for call.mask paths.
        err = _withhold_paths(raw_err, _masked_paths(state, [state.view, state.ran[0] if state.ran else None]))
        err = _scrub_error(err, secrets(), redact)
        if (
            state.body is not None
        ):  # the body ran, then a middleware failed: record the result and the failure beside it
            info = to_error_info(err)
            update: dict[str, Any] = {"result": state.body[0], "latency_ms": _since(clock, t0)}
            event = event.model_copy(
                update={
                    "attributes": {
                        **(event.attributes or {}),
                        SPAN_ATTRIBUTES["middleware_error"]: f"{info.type}: {info.message}",
                    }
                }
            )
            deliver_final(sinks, final(update))
        else:
            shown: BaseException = err
            driven = _DRIVEN.get()
            if isinstance(err, GeneratorExit) and driven is not None and driven.abandoned:
                # The sync caller was refused and no loop could finish the pipeline: record what the caller saw.
                shown = ViewportError("core.tool_sync_in_loop", _sync_refused(tool.name))
            deliver_final(sinks, final({"error": to_error_info(shown), "latency_ms": _since(clock, t0)}))
        if err is not raw_err:
            raise err from None
        raise
    finally:
        _CALL.reset(mark)
    start()
    deliver_final(sinks, final({"result": result, "latency_ms": _since(clock, t0)}))
    return result


def _collect_secrets(view: object, recorded: object, out: set[str], depth: int = 0) -> None:
    """Secret strings: the string leaves (or integers) of ``view`` wherever ``recorded`` holds a marker, 6 or more
    characters, the twin of TypeScript's."""
    if depth > 256 or view is None:
        return
    if _is_marker(recorded):

        def leaves(v: object, d: int) -> None:
            if d > 256:
                return
            if isinstance(v, str) and len(v) >= 6:
                out.add(v)
            elif isinstance(v, int) and not isinstance(v, bool) and len(str(v)) >= 6:
                out.add(str(v))
            elif isinstance(v, Mapping):
                for x in cast("Mapping[object, object]", v).values():
                    leaves(x, d + 1)
            elif isinstance(v, (list, tuple)):
                for x in cast("Sequence[object]", v):
                    leaves(x, d + 1)

        leaves(view, 0)
        return
    if isinstance(view, Mapping) and isinstance(recorded, Mapping):
        rec = cast("Mapping[object, object]", recorded)
        for k, x in cast("Mapping[object, object]", view).items():
            _collect_secrets(x, rec.get(k), out, depth + 1)
    elif isinstance(view, (list, tuple)) and isinstance(recorded, (list, tuple)):
        rec_items = cast("Sequence[object]", recorded)
        for i, x in enumerate(cast("Sequence[object]", view)):
            _collect_secrets(x, rec_items[i] if i < len(rec_items) else None, out, depth + 1)


def _scrub_text(text: str, secrets: list[str], key: bytes) -> str:
    """``text`` with every exact occurrence of a secret replaced by its marker."""
    for s in secrets:
        if s in text:
            text = text.replace(s, redaction_marker(s, key))
    return text


def _scrub_deep(value: object, secrets: list[str], key: bytes, depth: int = 0) -> object:
    if not secrets or depth > 256:
        return value
    if isinstance(value, str):
        return _scrub_text(value, secrets, key)
    if isinstance(value, dict):
        return {k: _scrub_deep(x, secrets, key, depth + 1) for k, x in cast("dict[object, object]", value).items()}
    if isinstance(value, list):
        return [_scrub_deep(x, secrets, key, depth + 1) for x in cast("list[object]", value)]
    return value


def _scrub_error(err: BaseException, secrets: list[str], key: bytes) -> BaseException:
    """``err`` with every exact occurrence of a secret in its message (and its issues') replaced, in place."""
    if not secrets:
        return err
    if any(isinstance(a, str) and any(s in a for s in secrets) for a in err.args):
        err.args = tuple(_scrub_text(a, secrets, key) if isinstance(a, str) else a for a in err.args)
    if isinstance(err, SpecError):
        err.issues = [replace(i, message=_scrub_text(i.message, secrets, key)) for i in err.issues]
    return err


def _apply_masks(recorded: object, view: object, paths: list[list[PathSegment]], key: bytes) -> object:
    """``recorded`` (a fresh copy is made) with the value at each of ``paths`` replaced by its marker, read from
    ``view``. An empty path (``$``) masks the whole value as one marker. It fails closed: a path the view has a value
    at, but the recorded copy cannot be walked to (and no masked ancestor covers), masks the whole value too."""
    if not paths:
        return recorded

    def whole() -> object:
        return recorded if _is_marker(recorded) else _mask_one(recorded if view is None else view, key)

    if any(not p for p in paths) or not isinstance(recorded, (dict, list)):
        return whole()
    out: object = copy.deepcopy(cast("object", recorded))
    for path in paths:
        target: object = out
        source: object = view
        covered = False
        for step in path[:-1]:
            if _is_marker(target):
                covered = True
            target = _step(target, step)
            source = _step(source, step)
        if covered or _is_marker(target):
            continue
        last = path[-1]
        value = _step(source, last)
        if isinstance(target, dict) and last in target:
            here = cast("dict[object, object]", target)
        elif isinstance(target, list) and isinstance(last, int) and 0 <= last < len(cast("list[object]", target)):
            here = cast("dict[object, object]", target)  # indexes work the same on a list
        else:
            if value is not None:
                return whole()
            continue
        current = here[last]
        if _is_marker(current):
            continue
        here[last] = _mask_one(current if value is None else value, key)
    return out


def _step(node: object, step: PathSegment) -> object:
    if isinstance(node, Mapping):
        return cast("Mapping[object, object]", node).get(step)
    if isinstance(node, (list, tuple)) and isinstance(step, int) and 0 <= step < len(cast("Sequence[object]", node)):
        return cast("Sequence[object]", node)[step]
    return None


def _mask_one(value: object, key: bytes) -> str:
    try:
        return redaction_marker(value, key)
    except Exception:
        return redaction_marker("[non-JSON value]", key)


def _masked_paths(state: _CallState | None, views: Sequence[object]) -> list[list[PathSegment]]:
    """The concrete argument paths ``call.mask`` selectors pick in each of ``views``."""
    if state is None:
        return []
    return [list(n.segments) for selectors in state.masks for view in views for n in select_nodes(view, selectors)]


def _withhold_paths(err: BaseException, paths: list[list[PathSegment]]) -> BaseException:
    """``err`` with the message of every validation issue that touches one of ``paths`` (at, inside or above it)
    withheld, so a validator echoing a secret only a policy knows (``call.mask``) never puts it in front of the caller
    or the model."""
    if not paths or not isinstance(err, SpecError):
        return err
    changed = False
    issues: list[SpecIssue] = []
    for issue in err.issues:
        steps = _issue_steps(issue.path)
        if any(all(n >= len(steps) or steps[n] == s for n, s in enumerate(p)) for p in paths):
            issues.append(replace(issue, message=_WITHHELD))
            changed = True
        else:
            issues.append(issue)
    if not changed:
        return err
    first = err.message.split("\n", 1)[0]
    subject = first.split(" is invalid (")[0] if " is invalid (" in first else None
    return SpecError(issues, code=err.code, subject=subject)


def _checker(tool: Tool[Any]) -> _Validate | None:
    return tool._validate if isinstance(tool._validate, _Validate) else None


def _digest(value: object) -> str:
    try:
        return jcs_digest(value)
    except Exception:
        return jcs_digest(repr(value))


SPAN_ATTRIBUTES: Final = MappingProxyType(
    {
        "tool_served": "viewport.tool.served",
        "args_requested_digest": "viewport.args.requested_digest",
        "args_substituted_by": "viewport.args.substituted_by",
        "middleware_error": "viewport.tool.middleware_error",
    }
)
"""Pinned span attribute keys, identical in TypeScript (``SPAN_ATTRIBUTES``)."""

ToolServer: TypeAlias = Callable[[dict[str, Any]], object]
"""Answers a tool call (``{"tool_name", "args", "call_id"?, "tenant"?}``) with ``{"result": ...}``,
``{"error": {"type", "message"}}`` (recorded verbatim) or ``None`` to run the tool; may be async."""

_NOT_SERVED: Final = object()
_UNREADABLE: Final = "[unreadable arguments]"
_warned_server = False


def _under_test() -> bool:
    return "pytest" in sys.modules or "PYTEST_CURRENT_TEST" in os.environ or os.environ.get("NODE_ENV") == "test"


def tool_server(server: ToolServer, *, warn: bool = True) -> InScope:
    """Serve tool results instead of running tools inside a ``with`` / ``async with`` block (Evals replay serves what
    production recorded). The server is asked where the tool body would run: after argument validation, inside every
    middleware and the recording span, so gates still decide first and a served call records as an ordinary
    ``tool_call``, plus the span attribute ``viewport.tool.served``. The innermost server answers; ``None`` runs the
    tool. Outside a test runner the first use warns once, since it replaces real tools; ``warn=False`` acknowledges
    it."""
    global _warned_server  # noqa: PLW0603 - warn once per process
    if warn and not _warned_server and not _under_test():
        _warned_server = True
        warnings.warn(
            "viewport: a tool server is answering tool calls instead of running the tools (tool_server)",
            stacklevel=2,
        )
    return InScope(replace(current_scope(), tool_server=server))


async def _serve(name: str, args: object, context: ToolContext | None) -> object:
    scope = current_scope()
    server = scope.tool_server
    if server is None:
        return _NOT_SERVED
    call: dict[str, Any] = {"tool_name": name, "args": args}
    if context is not None and context.call_id is not None:
        call["call_id"] = context.call_id
    if scope.tenant is not None:
        call["tenant"] = scope.tenant
    out = cast("ToolServer", server)(call)
    if inspect.isawaitable(out):
        out = await out
    if out is None:
        return _NOT_SERVED
    answer = _check_served(out, name)
    if scope.served is not None:
        scope.served[0] = True
    if "error" in answer:
        raise ViewportError(answer["error"]["type"], answer["error"]["message"])
    return answer["result"]


def _check_served(answer: object, name: str) -> dict[str, Any]:
    """A tool server's answer, checked: exactly ``{"result": ...}`` or ``{"error": {"type", "message"}}`` with string
    ``type`` and ``message``. Anything else is ``core.tool_server_invalid``, so a typo in a replay fixture never passes
    as an empty success."""
    keys = list(cast("Mapping[str, object]", answer)) if isinstance(answer, dict) else []
    if keys == ["result"]:
        return {"result": cast("dict[str, object]", answer)["result"]}
    error: object = cast("dict[str, object]", answer)["error"] if keys == ["error"] else None
    if isinstance(error, dict):
        e = cast("dict[str, object]", error)
        if isinstance(e.get("type"), str) and isinstance(e.get("message"), str):
            return {"error": {"type": e["type"], "message": e["message"]}}
    shown = format_value(to_json_value(answer))  # pyright: ignore[reportUnknownArgumentType]  # any answer at all
    message = (
        f"the tool server answered {name} with {shown}; answer {{ result }} or "
        "{ error: { type, message } }, or nothing to run the tool"
    )
    raise ViewportError("core.tool_server_invalid", message)


def _served(event: ToolCallEvent, served: list[bool], update: dict[str, Any]) -> dict[str, Any]:
    if served[0]:
        update["attributes"] = {**(event.attributes or {}), SPAN_ATTRIBUTES["tool_served"]: True}
    return update


def _validated(tool: Tool[Any], args: object) -> object:
    return tool._validate(args) if tool._validate is not None else args  # pyright: ignore[reportPrivateUsage]


def _since(clock: Any, t0: float) -> float:  # noqa: ANN401 - a Clock
    return round_ms(clock.now() - t0)


# ---------------------------------------------------------------- execute adapters


def _takes_context(fn: Callable[..., Any]) -> bool:
    try:
        params = inspect.signature(fn).parameters.values()
    except (TypeError, ValueError):  # builtins without a signature: assume (args, context)
        return True
    positional = [
        p for p in params if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    if any(p.kind is inspect.Parameter.VAR_POSITIONAL for p in params):
        return True
    # (args, context): a second positional parameter without a default. `def run(args, retries=3)` takes no context.
    return len(positional) >= 2 and positional[1].default is inspect.Parameter.empty


@dataclass(slots=True)
class _CallState:
    """One recorded call: its validator, the frozen view in force (the approved one, or one a middleware substituted
    through ``next(args)``: ``by`` names that middleware and ``raw`` holds the arguments it passed, for their secret
    positions), and ``ran``: the view, middleware and raw arguments of the last attempt that reached the tool body or
    tool server, which is what the trajectory records as what ran."""

    validate: _Validate | None
    view: object
    by: str | None = None
    raw: object = None
    ran: tuple[object, str | None, object] | None = None
    body: tuple[object] | None = None
    """The tool body's result, once it returned: a middleware failing after that cannot undo the side effect."""
    masks: list[list[JsonPathSelector]] = field(default_factory=lambda: [])
    """JSONPath selectors over the arguments a middleware marked secret for this call (``call.mask``)."""
    start: Callable[[], None] | None = None
    """Delivers the call's start event, once: when the call reaches its body, or ends."""
    started: bool = False
    """Set once the start event was delivered: ``call.mask`` after that is too late."""


_CALL: ContextVar[_CallState | None] = ContextVar("viewportai_tool_call", default=None)


def _parsed(parse: Callable[[object], object], args: object) -> tuple[object, object]:
    """The view a tool server is asked with, and what the tool body runs on: always a fresh parse of the frozen view
    in force, on every attempt, so a body that mutates its arguments never changes what a retry runs with. Args that
    are not that view (substituted without ``next``) are validated into a view first; unvalidated args never run. The
    attempt is noted as the one that ran."""
    state = _CALL.get()
    if state is not None and state.validate is not None and state.validate.parse is parse:
        approved = args is state.view or _same_args(args, state.view)
        view = state.view if approved else state.validate(args)
        # Args changed on the way without next() (a plain middleware) still ran: recorded as substituted by the
        # middleware that did use next(), or by an unrecorded one.
        by = state.by if approved else (state.by or "unrecorded middleware")
        state.ran = (view, by, state.raw if approved else args)
        if state.start is not None:
            state.start()
        # The body parses the view's canonical text, never the live object a bypass could have changed.
        text = getattr(view, "_viewport_text", None)
        fresh = state.validate.reparse(json.loads(text) if isinstance(text, str) else view)
        # The fresh parse must give back the approved view: a validator with state cannot hand the body something else.
        if isinstance(fresh, BaseModel) and _canon(_view_of(state.validate.name, fresh)) != _canon(view):
            raise _unstable(state.validate.name, view, _view_of(state.validate.name, fresh))
        return view, fresh
    return args, parse(args)


def _same_args(a: object, b: object) -> bool:
    try:
        return jcs(a) == jcs(b)
    except Exception:
        return False


class _own_body:
    """The tool's own body runs outside this call's recording and validation, so a tool that calls itself records
    every call."""

    __slots__ = ("_body", "_driven", "_mark", "_scope")

    def __enter__(self) -> None:
        self._mark = _CALL.set(None)
        self._body = _IN_BODY.set(True)
        self._driven = _DRIVEN.set(None)
        self._scope = InScope(replace(current_scope(), recording=None))
        self._scope.__enter__()

    def __exit__(self, *exc: object) -> None:
        self._scope.__exit__(*exc)
        _DRIVEN.reset(self._driven)
        _IN_BODY.reset(self._body)
        _CALL.reset(self._mark)


class _Driven:
    """A sync tool call run in place: whether its body returned, and with what."""

    __slots__ = ("abandoned", "done", "result", "started")

    def __init__(self) -> None:
        self.done = False
        self.started = False
        self.abandoned = False
        """Set when the caller was refused before the body started: the body must never start afterwards."""
        self.result: object = None


_DRIVEN: ContextVar[_Driven | None] = ContextVar("viewportai_tool_driven", default=None)


def _body_starting(name: str) -> None:
    """A tool body (or its tool server) is about to run. If the sync call that drove it was already refused, it never
    starts: the caller was told it did not run, and the recording says the same."""
    driven = _DRIVEN.get()
    if driven is None:
        return
    if driven.abandoned:
        raise ViewportError("core.tool_sync_in_loop", _sync_refused(name))
    driven.started = True


def _sync_refused(name: str) -> str:
    return (
        f"{name} was run synchronously, but a middleware on it waited on the event loop before the body ran; mark "
        "that middleware `tool_middleware(loop_bound=True)`, or make the caller async and use "
        f"`await {name}.execute({{...}})`"
    )


def _body_returned(result: object) -> None:
    """Note that a tool body returned: for the recording (a middleware failing afterwards is recorded beside the
    result) and for a sync call run in place (which then returns that result whatever the middleware does)."""
    state = _CALL.get()
    if state is not None:
        state.body = (result,)
    driven = _DRIVEN.get()
    if driven is not None and not driven.done:
        driven.done, driven.result = True, result


class _Resume:
    """Awaitable that hands a partly driven coroutine to a Task: it yields what the coroutine is waiting on, and sends
    the Task's answers back in, so the rest of the coroutine runs as an ordinary awaited coroutine."""

    __slots__ = ("step", "waiting")

    def __init__(self, step: Coroutine[Any, Any, Any], waiting: object) -> None:
        self.step = step
        self.waiting = waiting

    def __await__(self) -> Generator[Any, Any, Any]:
        value = self.waiting
        while True:
            try:
                sent = yield value
            except BaseException as err:
                try:
                    value = self.step.throw(err)
                except StopIteration as done:
                    return done.value
                continue
            try:
                value = self.step.send(sent)
            except StopIteration as done:
                return done.value


_PENDING: set[asyncio.Task[Any]] = set()
"""Tasks finishing sync calls' pipelines, kept alive until they end."""


def _finish_later(step: Coroutine[Any, Any, Any], waiting: object, ctx: contextvars.Context) -> None:
    """Let the rest of a sync call's pipeline (a middleware after ``next()``) finish as a Task on this thread's running
    loop, in the context the call ran in (its scope and recording stay intact), after the call already returned its
    body's result; with no loop, end it (the recording notes the cut)."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        ctx.run(step.close)
        return

    async def rest() -> object:
        return await _Resume(step, waiting)

    task = loop.create_task(rest(), context=ctx)
    _PENDING.add(task)
    task.add_done_callback(_PENDING.discard)
    task.add_done_callback(lambda t: t.cancelled() or t.exception())  # recorded by the call itself


_IN_BODY: ContextVar[bool] = ContextVar("viewportai_tool_body", default=False)
"""True while a tool's own body runs, so a plain-def tool it calls runs synchronously in place."""


def _drive(name: str, step: Coroutine[Any, Any, Any]) -> Any:  # noqa: ANN401 - the tool's result
    """Run a sync tool call to completion in place. The pipeline of a sync tool with sync middleware never suspends.

    - Suspended before the body started (a middleware awaiting an approval, ``gather``, ``wait_for``): the caller is
      refused with ``core.tool_sync_in_loop`` and the body never starts afterwards, even from a task the pipeline
      already scheduled; the rest of the pipeline finishes on the running loop and records that same refusal.
    - Suspended after the body started but before it returned: the body cannot be stopped, so the caller is told it
      is still running (``core.tool_sync_in_loop``, do not retry) and the recording waits for its real outcome.
    - Once the body returned, the call returns its result no matter what a middleware does afterwards.
    """
    driven = _Driven()
    # The call runs in a context of its own, so the rest of it can resume in the very same context later, and every
    # task it schedules sees `driven`.
    ctx = contextvars.copy_context()
    ctx.run(_DRIVEN.set, driven)
    try:
        waiting = ctx.run(step.send, None)
    except StopIteration as done:
        return done.value
    except BaseException:
        if driven.done:  # the body ran, then a middleware failed: its side effect stands, so does its result
            return driven.result
        raise
    if driven.done:  # the body ran and a middleware waits after next(): never fail the call now
        _finish_later(step, waiting, ctx)
        return driven.result
    if driven.started:  # the body is running: it cannot be undone, so let it finish and record its real outcome
        _finish_later(step, waiting, ctx)
        message = (
            f"{name} started but did not finish synchronously (it awaits the event loop); it is still running and "
            f"its outcome is recorded when it ends: do not retry it. Use `await {name}.execute({{...}})` instead"
        )
        raise ViewportError("core.tool_sync_in_loop", message)
    driven.abandoned = True  # nothing has run: the body must never start now
    _finish_later(step, waiting, ctx)
    raise ViewportError("core.tool_sync_in_loop", _sync_refused(name))


def _runner(name: str, execute: Callable[..., Any], parse: Callable[[object], object] | None) -> _Runner:
    takes_context = _takes_context(execute)

    async def run(args: object, context: ToolContext | None) -> object:
        view, value = _parsed(parse, args) if parse is not None else (args, args)
        _body_starting(name)
        served = await _serve(name, view, context)
        if served is not _NOT_SERVED:
            return served
        with _own_body():
            out = execute(value, context if context is not None else ToolContext()) if takes_context else execute(value)
            out = await out if inspect.isawaitable(out) else out
        _body_returned(out)
        return out

    return run


def _args_error(name: str, err: ValidationError) -> SpecError:
    issues = [
        SpecIssue(path=format_path(list(e["loc"])), code="tool_args_invalid", message=e["msg"])
        for e in err.errors(include_url=False)
    ]
    return SpecError(issues, code="core.tool_args_invalid", subject=f"{name} arguments")


_MAX_DOUBLE: Final = 1.7976931348623157e308
_UNSAFE_INTEGER: Final = "integer outside +/-(2^53 - 1) cannot be approved exactly; pass large ids as strings"
_LONE_SURROGATE: Final = "a lone surrogate is not valid Unicode text"
_SURROGATE: Final = re.compile("[\ud800-\udfff]")


def _inexact(name: str, view: object) -> None:
    """Refuse a view holding a value its JCS digest cannot tell apart from another: an integer past 2^53 (two of
    them share one double) or a lone surrogate. The same check TypeScript makes when it copies arguments."""
    issues: list[SpecIssue] = []

    def walk(v: object, at: list[PathSegment]) -> None:
        if isinstance(v, bool) or v is None:
            return
        if isinstance(v, str):
            if _SURROGATE.search(v):
                issues.append(SpecIssue(path=format_path(at), code="tool_args_invalid", message=_LONE_SURROGATE))
        elif isinstance(v, (int, float)):
            if (isinstance(v, int) or v.is_integer()) and abs(v) > MAX_SAFE_INTEGER and math.isfinite(v):
                issues.append(SpecIssue(path=format_path(at), code="tool_args_invalid", message=_UNSAFE_INTEGER))
        elif isinstance(v, Mapping):
            for k, x in cast("Mapping[object, object]", v).items():
                if isinstance(k, str) and _SURROGATE.search(k):
                    issues.append(
                        SpecIssue(path=format_path([*at, k]), code="tool_args_invalid", message=_LONE_SURROGATE)
                    )
                walk(x, [*at, str(k)])
        elif isinstance(v, (list, tuple)):
            for i, x in enumerate(cast("Sequence[object]", v)):
                walk(x, [*at, i])

    walk(view, [])
    if issues:
        raise SpecError(issues, code="core.tool_args_invalid", subject=f"{name} arguments")


def _json_args(name: str, args: object) -> object:
    """A deep copy of JSON data. Anything JSON cannot hold (NaN, Infinity, ints past the double range, objects that
    are not dicts or lists) is an issue, never kept by reference: a gate must check exactly what the tool gets, and a
    caller must not be able to change it while the gate awaits an approval."""
    issues: list[SpecIssue] = []

    def bad(at: list[PathSegment], message: str) -> None:
        issues.append(SpecIssue(path=format_path(at), code="tool_args_invalid", message=message))

    def own(v: object, at: list[PathSegment]) -> object:
        if v is None or isinstance(v, bool):
            return v
        if isinstance(v, str):
            if _SURROGATE.search(v):
                bad(at, _LONE_SURROGATE)
            return str.__str__(v)  # an exact str, never the caller's subclass with its own methods
        if isinstance(v, int):
            v = int.__int__(v)  # an exact int, never a subclass
            if abs(v) > _MAX_DOUBLE:
                bad(at, "integer too large for a double is not JSON")
            elif abs(v) > MAX_SAFE_INTEGER:
                bad(at, _UNSAFE_INTEGER)
            return v
        if isinstance(v, float):
            v = float.__float__(v)  # an exact float, never a subclass
            if not math.isfinite(v):
                bad(at, f"{format_number(v)} is not JSON")
            elif v.is_integer() and abs(v) > MAX_SAFE_INTEGER:
                bad(at, _UNSAFE_INTEGER)
            return v
        if isinstance(v, dict):
            out: dict[str, object] = {}
            for k, x in cast("dict[object, object]", v).items():
                if not isinstance(k, str):
                    bad(at, f"key {k!r} is not a string")
                    continue
                if _SURROGATE.search(k):
                    bad([*at, k], _LONE_SURROGATE)
                out[k] = own(x, [*at, k])
            return out
        if isinstance(v, list):
            return [own(x, [*at, i]) for i, x in enumerate(cast("list[object]", v))]
        bad(at, f"{type(v).__name__} is not JSON")
        return None

    try:
        copied = own(to_json_value(args), [])
    except RecursionError:
        bad([], "arguments are nested too deeply")
        copied = None
    if issues:
        raise SpecError(issues, code="core.tool_args_invalid", subject=f"{name} arguments")
    return copied


def _copy_args(args: object) -> object:
    """``validate=False``: no schema check, but still the JSON check and a copy, so a caller cannot change the args
    after a gate saw them."""
    return _json_args("tool", args)


def _json_schema_parser(name: str, schema: Mapping[str, Any]) -> Callable[[object], object]:
    """Validate arguments with core's JSON Schema interpreter: the same answers and messages as TypeScript. The
    schema is compiled now, so an invalid one fails when the tool is defined, not on its first call. The validator
    keeps a private copy: changing the tool's ``input_schema`` in place cannot switch validation off."""
    schema = copy.deepcopy(dict(schema))
    compiled = compile_json_schema(schema)
    if isinstance(compiled, list):
        raise SpecError(
            [SpecIssue(path=p.path, code="schema_invalid", message=p.message) for p in compiled],
            code="core.tool_schema_invalid",
            subject=f"{name} input_schema",
        )

    def parse(args: object) -> object:
        # Copy first, then validate the copy: a caller mutating its dict while a gate awaits an approval cannot
        # change what the tool runs with.
        args = _json_args(name, args)
        errors = compiled.validate(args)
        if errors:
            raise SpecError(
                [SpecIssue(path=e.path, code="tool_args_invalid", message=e.message) for e in errors],
                code="core.tool_args_invalid",
                subject=f"{name} arguments",
            )
        return args

    return parse


def _has_non_finite(v: object, depth: int = 0) -> bool:
    """NaN, Infinity or an int past the double range anywhere. Too deep to tell counts as found (fail closed)."""
    if isinstance(v, float):
        return not math.isfinite(v)
    if isinstance(v, int) and not isinstance(v, bool):
        return abs(v) > _MAX_DOUBLE
    if depth > 256:
        return True
    if isinstance(v, Mapping):
        return any(_has_non_finite(x, depth + 1) for x in cast("Mapping[object, object]", v).values())
    if isinstance(v, (list, tuple)):
        return any(_has_non_finite(x, depth + 1) for x in cast("Sequence[object]", v))
    return False


def _types_in(annotation: object, depth: int = 0) -> list[object]:
    """Every type named inside an annotation (``list[Card]``, ``Annotated[Card | None, ...]``)."""
    if depth > 16:
        return []
    out: list[object] = [annotation]
    for arg in get_args(annotation):
        out.extend(_types_in(arg, depth + 1))
    return out


def _refuse_unstable_model(name: str, model: type[BaseModel]) -> None:
    """Refuse, when the tool is defined, an argument model whose dump does not validate back to itself: an excluded
    field, a field or model serializer, a computed field. A gate approves the dump; the tool runs on a parse of it, so
    anything the dump hides or reshapes would run without a gate or the trajectory ever seeing it."""
    issues: list[SpecIssue] = []
    seen: set[type[BaseModel]] = set()
    hint = "; use a plain model (no exclude, serializers or computed fields) so what a gate approves is what runs"

    def check(m: type[BaseModel], at: str) -> None:
        if m in seen:
            return
        seen.add(m)
        decorators = m.__pydantic_decorators__
        if decorators.field_serializers or decorators.model_serializers:
            issues.append(
                SpecIssue(path=at, code="schema_invalid", message=f"{m.__name__} has a custom serializer{hint}")
            )
        for field_name in decorators.computed_fields:
            path = f"{at}.{field_name}" if at else field_name
            issues.append(SpecIssue(path=path, code="schema_invalid", message=f"a computed field{hint}"))
        for field_name, info in m.model_fields.items():
            path = f"{at}.{field_name}" if at else field_name
            if info.exclude:
                issues.append(SpecIssue(path=path, code="schema_invalid", message=f"excluded from the dump{hint}"))
            if any(isinstance(meta, (PlainSerializer, WrapSerializer)) for meta in info.metadata):
                issues.append(SpecIssue(path=path, code="schema_invalid", message=f"a custom serializer{hint}"))
            for t in _types_in(info.annotation):
                if isinstance(t, type) and issubclass(t, BaseModel):
                    check(t, path)

    check(model, "")
    for path in _custom_serializers(model.__pydantic_core_schema__):
        if not any(i.path == path for i in issues):
            issues.append(SpecIssue(path=path, code="schema_invalid", message=f"a custom serializer{hint}"))
    for path in _one_sided_aliases(model):
        issues.append(
            SpecIssue(
                path=path,
                code="schema_invalid",
                message="its dump key is not a key validation accepts (a one-sided alias), so the approved value "
                "cannot be validated again; give it one `alias`, or enable validate_by_name",
            )
        )
    if issues:
        raise SpecError(issues, code="core.tool_schema_invalid", subject=f"{name} input_schema")


def _custom_serializers(schema: object) -> list[str]:
    """Paths of every serializer in a pydantic core schema that is not pydantic's own, at any depth (inside lists,
    optionals, nested models and dataclasses). A dump that runs one is not what the body receives."""
    found: list[str] = []
    seen: set[int] = set()

    def walk(node: object, at: str) -> None:
        if isinstance(node, list):
            for x in cast("list[object]", node):
                walk(x, at)
            return
        if not isinstance(node, dict):
            return
        d = cast("dict[str, object]", node)
        if id(d) in seen:
            return
        seen.add(id(d))
        ser = d.get("serialization")
        if isinstance(ser, dict):
            fn: object = cast("dict[str, object]", ser).get("function")
            if fn is not None and not str(getattr(fn, "__module__", "")).startswith("pydantic"):
                found.append(at)
        fields = d.get("fields")
        if isinstance(fields, dict):
            for key, field_schema in cast("dict[str, object]", fields).items():
                walk(field_schema, f"{at}.{key}" if at else key)
        elif isinstance(fields, list):
            for field_schema in cast("list[object]", fields):
                entry: dict[str, object] = (
                    cast("dict[str, object]", field_schema) if isinstance(field_schema, dict) else {}
                )
                key = str(entry.get("name", ""))
                walk(entry, f"{at}.{key}" if at and key else key or at)
        for k, v in d.items():
            if k not in ("fields", "serialization"):
                walk(v, at)

    walk(schema, "")
    return sorted(set(found))


def _one_sided_aliases(model: type[BaseModel], at: str = "", seen: set[type[BaseModel]] | None = None) -> list[str]:
    """Fields whose dump key (serialization alias) is not a key validation accepts: the view could never be
    validated again."""
    seen = set() if seen is None else seen
    if model in seen:
        return []
    seen.add(model)
    by_name = bool(model.model_config.get("validate_by_name") or model.model_config.get("populate_by_name"))
    out: list[str] = []
    for name, info in model.model_fields.items():
        path = f"{at}.{name}" if at else name
        dumped = info.serialization_alias or info.alias or name
        accepted: set[str] = {info.alias or name}
        va: object = info.validation_alias
        if isinstance(va, str):
            accepted = {va}
        elif va is not None:
            choices: object = getattr(va, "choices", None)
            if isinstance(choices, list):
                accepted = {c for c in cast("list[object]", choices) if isinstance(c, str)}
        if by_name:
            accepted.add(name)
        if dumped not in accepted:
            out.append(path)
        for t in _types_in(info.annotation):
            if isinstance(t, type) and issubclass(t, BaseModel):
                out.extend(_one_sided_aliases(t, path, seen))
    return out


def _instance_args(name: str, model: type[BaseModel], instance: BaseModel) -> BaseModel:
    """A model instance passed as arguments, validated again from a deep copy of its fields: the caller keeps the
    instance and could change it while a gate awaits an approval, and ``model_construct`` skips every constraint."""
    try:
        fields = copy.deepcopy(instance.model_dump(mode="python", by_alias=False, round_trip=True))
    except Exception as err:
        raise SpecError(
            [SpecIssue(path="", code="tool_args_invalid", message=f"arguments cannot be read: {type(err).__name__}")],
            code="core.tool_args_invalid",
            subject=f"{name} arguments",
        ) from err
    try:
        return model.model_validate(fields, strict=True, by_name=True, by_alias=False)
    except ValidationError as err:
        raise _args_error(name, err) from err
    except TypeError as err:  # pydantic older than 2.11 cannot validate by field name: pass a dict instead
        message = "pass the arguments as a dict, not a model instance (this pydantic cannot re-validate one)"
        raise SpecError(
            [SpecIssue(path="", code="tool_args_invalid", message=message)],
            code="core.tool_args_invalid",
            subject=f"{name} arguments",
        ) from err


def _model_parser(name: str, model: type[BaseModel]) -> Callable[[object], object]:
    def parse(args: object) -> object:
        if isinstance(args, model):
            return _instance_args(name, model, args)  # never taken by reference: validated again from a copy
        try:
            # Strict JSON semantics: "false" is not a boolean and "42" is not a number, exactly as a JSON Schema
            # validator sees them, so what a policy matched is what the tool runs with. Values that are not JSON
            # (direct Python calls passing a datetime) are validated strictly as Python objects.
            if _has_non_finite(args):
                raise SpecError(
                    [SpecIssue(path="", code="tool_args_invalid", message="NaN and Infinity are not JSON numbers")],
                    code="core.tool_args_invalid",
                    subject=f"{name} arguments",
                )
            try:
                text = json.dumps(to_json_value(args), allow_nan=False)
            except (TypeError, ValueError):
                # Not JSON (a datetime from a direct Python call): validate a deep copy, so nothing the caller still
                # holds can change after a gate saw it. An uncopyable value is refused.
                try:
                    own = copy.deepcopy(args)
                except Exception as err:
                    raise SpecError(
                        [SpecIssue(path="", code="tool_args_invalid", message=f"arguments cannot be copied: {err}")],
                        code="core.tool_args_invalid",
                        subject=f"{name} arguments",
                    ) from err
                return model.model_validate(own, strict=True)
            return model.model_validate_json(text, strict=True)
        except ValidationError as err:
            raise _args_error(name, err) from err

    return parse


class _Validate:
    """Validates a call's arguments into one frozen, canonical JSON view before any middleware runs: gates approve
    it, the trajectory records it, and the tool body runs on a fresh parse of it (``what you approve is what runs``).
    Validation must be idempotent on the view: parsing the view again must give the same view, else the call is
    refused (``core.tool_args_unstable``), so nothing the gate saw can differ from what runs. It also knows the schemas
    masking reads: ``schema`` for raw arguments (the keys a caller sends) and ``out_schema`` for the view (a pydantic
    model dumps by serialization alias), private copies a change to ``input_schema`` cannot reach. ``checked=False``
    (``validate=False``) masks the call as if it were rejected."""

    __slots__ = ("checked", "name", "out_schema", "parse", "schema")

    def __init__(
        self,
        name: str,
        parse: Callable[[object], object],
        schema: Mapping[str, Any],
        out_schema: Mapping[str, Any],
        checked: bool,
    ) -> None:
        self.name = name
        self.parse = parse
        self.schema = copy.deepcopy(dict(schema))
        self.out_schema = copy.deepcopy(dict(out_schema))
        self.checked = checked

    def __call__(self, args: object) -> object:
        parsed = self._parse(args, args)
        view = _view_of(self.name, parsed)
        _inexact(self.name, view)
        if isinstance(parsed, BaseModel):
            _refuse_placeholders(self.name, view)
            again = _view_of(self.name, self.reparse(view))
            if _canon(again) != _canon(view):
                raise _unstable(self.name, view, again)
            # Secret objects found on the parsed model, by the keys the view uses (an alias, a reordering
            # validator), so recording masks them wherever the caller put them.
            if isinstance(view, _FrozenDict):
                view._viewport_secrets = secret_positions(parsed)
        if isinstance(view, (_FrozenDict, _FrozenList)):
            with contextlib.suppress(Exception):
                view._viewport_text = jcs(view)
        return view

    def reparse(self, view: object) -> object:
        """Parse an approved view again (the idempotence check, and the tool body on every attempt). A failure here
        means validation is not idempotent on the view: ``core.tool_args_unstable``, with the same withholding."""
        try:
            return self._parse(view, view)
        except SpecError as err:
            raise SpecError(
                [replace(i, code="tool_args_unstable") for i in err.issues],
                code="core.tool_args_unstable",
                subject=f"{self.name} arguments",
            ) from err

    def _parse(self, args: object, shown: object) -> object:
        """``parse(args)``, with every failure a ``core.tool_args_invalid`` whose messages at secret positions are
        withheld. A validator that raises instead of reporting issues has its message withheld whenever the schema
        holds a secret: a lookup that fails on a card number would otherwise print the card."""
        try:
            return self.parse(args)
        except SpecError as err:
            raise _withhold(err, self.schema, shown, f"{self.name} arguments") from None
        except Exception as err:
            secret = _has_secret_text(self.schema)
            message = _WITHHELD if secret else f"{type(err).__name__}: {err}"
            raise SpecError(
                [SpecIssue(path="", code="tool_args_invalid", message=message)],
                code="core.tool_args_invalid",
                subject=f"{self.name} arguments",
            ) from None


def _view_of(name: str, parsed: object) -> object:
    out = parsed
    if isinstance(parsed, BaseModel):
        try:
            # Secrets keep their real value: what a gate digests and the tool runs with is what the caller sent.
            out = reveal_secrets(parsed, parsed.model_dump(mode="json", by_alias=True))
        except (TypeError, ValueError) as err:  # a value with no JSON form cannot be approved or recorded
            message = f"a value has no JSON form ({type(err).__name__}); gates approve and the trajectory records JSON"
            raise SpecError(
                [SpecIssue(path="", code="tool_args_invalid", message=message)],
                code="core.tool_args_invalid",
                subject=f"{name} arguments",
            ) from err
    return _freeze(out)


def _canon(v: object) -> str:
    try:
        return jcs(v)
    except Exception:
        return repr(v)


_PLACEHOLDER: Final = "**********"


def _refuse_placeholders(name: str, view: object) -> None:
    """A pydantic secret core could not reveal (inside a type it cannot walk) would reach the gate as ``**********``:
    two different cards would look the same and one approval could redeem for the other. Refused."""
    found: list[str] = []

    def walk(v: object, at: list[PathSegment]) -> None:
        if v == _PLACEHOLDER:
            found.append(format_path(at))
        elif isinstance(v, Mapping):
            for k, x in cast("Mapping[str, object]", v).items():
                walk(x, [*at, str(k)])
        elif isinstance(v, (list, tuple)):
            for i, x in enumerate(cast("Sequence[object]", v)):
                walk(x, [*at, i])

    walk(view, [])
    if found:
        raise SpecError(
            [
                SpecIssue(
                    path=p,
                    code="tool_args_invalid",
                    message="a secret here could not be read (core reveals secrets in models, dataclasses, lists, "
                    "tuples, sets and dicts); use a pydantic model or SecretStr field",
                )
                for p in found
            ],
            code="core.tool_args_invalid",
            subject=f"{name} arguments",
        )


def _unstable(name: str, view: object, again: object) -> SpecError:
    """Validation changed the view: name the top-level keys that differ."""
    keys: list[str] = []
    if isinstance(view, Mapping) and isinstance(again, Mapping):
        a, b = cast("Mapping[str, object]", view), cast("Mapping[str, object]", again)
        keys = [k for k in sorted({*a, *b}) if _canon(a.get(k)) != _canon(b.get(k))]
    issues = [
        SpecIssue(
            path=k,
            code="tool_args_unstable",
            message="validating the approved value again gives a different value (a serializer, an excluded field "
            "or a non-idempotent validator); use a plain model whose dump validates back to itself",
        )
        for k in keys or [""]
    ]
    return SpecError(issues, code="core.tool_args_unstable", subject=f"{name} arguments")


_WITHHELD: Final = "invalid value (message withheld: the value sits at a secret position)"


def _withhold(err: SpecError, schema: Mapping[str, Any], args: object, subject: str) -> SpecError:
    """``err`` with the message of every issue at a masked position replaced, so a validator that echoes its input
    never puts a secret into an error or the trajectory."""
    try:
        masked = mask_secrets(schema, to_json_value(args), "viewport-withhold-check-key-0000", rejected=True)
    except Exception:
        masked = _PLACEHOLDER
    issues: list[SpecIssue] = []
    changed = False
    for issue in err.issues:
        if _at_marker(masked, issue.path):
            issues.append(replace(issue, message=_WITHHELD))
            changed = True
        else:
            issues.append(issue)
    if not changed:
        return err
    return SpecError(issues, code=err.code, subject=subject)


_STEP: Final = re.compile(r'\[(\d+)\]|\[("(?:[^"\\]|\\.)*")\]|\.?([^.\[]+)')


def _issue_steps(path: str) -> list[PathSegment]:
    """Steps of an issue path as ``format_path`` writes it (``a.b[0]["c.d"]``), the twin of TypeScript's."""
    out: list[PathSegment] = []
    for m in _STEP.finditer(path):
        index, quoted, plain = m.group(1), m.group(2), m.group(3)
        out.append(int(index) if index is not None else cast("str", json.loads(quoted)) if quoted else plain)
    return out


def _is_marker(v: object) -> bool:
    return isinstance(v, str) and v.startswith("[redacted hmac:")


def _holds_marker(v: object, depth: int = 0) -> bool:
    if _is_marker(v):
        return True
    if depth >= 256:
        return False
    if isinstance(v, dict):
        return any(_holds_marker(x, depth + 1) for x in cast("dict[object, object]", v).values())
    if isinstance(v, list):
        return any(_holds_marker(x, depth + 1) for x in cast("list[object]", v))
    return False


def _at_marker(masked: object, path: str) -> bool:
    """Whether an issue at ``path`` sits at, inside or above a masked value: a message about a container can quote
    its secrets."""
    if masked is _PLACEHOLDER:
        return True
    node: object = masked
    for step in _issue_steps(path):
        if _is_marker(node):
            return True
        if isinstance(node, dict):
            node = cast("dict[object, object]", node).get(step)
        elif isinstance(node, list) and isinstance(step, int) and 0 <= step < len(cast("list[object]", node)):
            node = cast("list[object]", node)[step]
        else:
            return False
    return _holds_marker(node)


class _FrozenDict(dict[str, Any]):
    """Validated arguments as a read-only dict: still a dict (JSON, pydantic and ``isinstance`` work), but any change
    raises, as a frozen object does in TypeScript. ``copy.deepcopy`` gives a plain, mutable dict."""

    _viewport_secrets: list[tuple[tuple[str | int, ...], object]]
    """Secret objects found on the parsed arguments (by the keys this view uses), for the recording."""
    _viewport_text: str
    """The view's canonical JSON, what the tool body parses."""

    def _refuse(self, *_: object, **__: object) -> NoReturn:
        raise TypeError("tool arguments are read-only after validation; pass changed arguments to next(...)")

    __setitem__ = __delitem__ = update = pop = popitem = clear = setdefault = __ior__ = _refuse  # pyright: ignore[reportAssignmentType]

    def __deepcopy__(self, memo: dict[int, object]) -> dict[str, Any]:
        return {k: copy.deepcopy(v, memo) for k, v in self.items()}

    def __copy__(self) -> dict[str, Any]:
        return dict(self)

    def __reduce__(self) -> tuple[object, ...]:
        return (dict, (dict(self),))


class _FrozenList(list[Any]):
    """Validated arguments as a read-only list (see ``_FrozenDict``)."""

    _viewport_text: str

    def _refuse(self, *_: object, **__: object) -> NoReturn:
        raise TypeError("tool arguments are read-only after validation; pass changed arguments to next(...)")

    __setitem__ = __delitem__ = append = extend = insert = pop = remove = clear = sort = reverse = _refuse  # pyright: ignore[reportAssignmentType]
    __iadd__ = __imul__ = _refuse  # pyright: ignore[reportAssignmentType]

    def __deepcopy__(self, memo: dict[int, object]) -> list[Any]:
        return [copy.deepcopy(v, memo) for v in self]

    def __copy__(self) -> list[Any]:
        return list(self)

    def __reduce__(self) -> tuple[object, ...]:
        return (list, (list(self),))


def _freeze(v: object) -> object:
    # Numbers in canonical form, as TypeScript holds them: -0 is 0 and an integral float is an int, so two values
    # that share a digest also reach the body as one value.
    if isinstance(v, float) and v.is_integer() and abs(v) <= MAX_SAFE_INTEGER:
        return int(v)
    if isinstance(v, dict):
        return _FrozenDict({k: _freeze(x) for k, x in cast("dict[str, object]", v).items()})
    if isinstance(v, list):
        return _FrozenList(_freeze(x) for x in cast("list[object]", v))
    return v


class _ToolSchema(GenerateJsonSchema):
    """JSON Schema without pydantic's generated field titles: what a model reads is the names and descriptions. Every
    pydantic secret is ``writeOnly``, the generic ``Secret[T]`` included (pydantic marks only the string and bytes
    ones), so masking sees it."""

    def json_or_python_schema(self, schema: Any) -> JsonSchemaValue:  # noqa: ANN401 - pydantic's own signature
        out = super().json_or_python_schema(schema)
        serializer: object = cast("dict[str, Any]", schema).get("serialization", {}).get("function")
        if getattr(serializer, "__name__", "") == "_serialize_secret":
            out = {**out, "writeOnly": True}
        return out

    def field_title_should_be_set(self, schema: Any) -> bool:  # noqa: ANN401 - pydantic's own signature
        return False

    def generate(self, schema: CoreSchema, mode: JsonSchemaMode = "validation") -> JsonSchemaValue:
        return super().generate(schema, mode)


def _model_schema(model: type[BaseModel], *, keep_title: bool, mode: JsonSchemaMode = "validation") -> dict[str, Any]:
    schema = model.model_json_schema(schema_generator=_ToolSchema, mode=mode)
    if not keep_title:
        schema.pop("title", None)
    return schema


# ---------------------------------------------------------------- @tool


def _is_context(annotation: object) -> bool:
    if annotation is ToolContext:
        return True
    args: object = getattr(annotation, "__args__", None)
    if not isinstance(args, tuple):
        return False
    members = cast("tuple[object, ...]", args)
    return ToolContext in members and all(a is ToolContext or a is type(None) for a in members)


class FunctionTool(Tool[R_co], Generic[P, R_co]):
    """A ``Tool`` made by ``@tool`` that is still callable with the function's own signature::

    await issue_refund("A-1001", 42.5)          # validated, recorded
    await issue_refund.execute({"order_id": "A-1001", "amount": 42.5}, ctx)  # what adapters call
    """

    __wrapped__: Callable[P, Any]
    """The decorated function."""
    __name__: str
    __qualname__: str
    _signature: inspect.Signature
    _context_params: frozenset[str]

    def __call__(self, *args: P.args, **kwargs: P.kwargs) -> Coroutine[Any, Any, R_co]:
        """Call the tool like the function. Arguments are validated and the call is recorded."""
        return self.execute(*self._bind(args, kwargs))

    def _bind(
        self, args: tuple[object, ...], kwargs: dict[str, object]
    ) -> tuple[dict[str, object], ToolContext | None]:
        try:
            bound: dict[str, object] = dict(self._signature.bind(*args, **kwargs).arguments)
        except TypeError:
            # A wrong or missing keyword is recorded like any invalid call (as TypeScript records it): validation
            # refuses it with core.tool_args_invalid. Arguments that cannot be lined up at all still raise TypeError.
            names = list(self._signature.parameters)
            if len(args) > len(names) or any(k in names[: len(args)] for k in kwargs):
                raise
            bound = {**dict(zip(names, args, strict=False)), **kwargs}
        context: ToolContext | None = None
        data: dict[str, object] = {}
        for key, value in bound.items():
            if key in self._context_params:
                context = cast("ToolContext | None", value)
            else:
                data[key] = value
        return data, context


class SyncFunctionTool(FunctionTool[P, R_co]):
    """A ``Tool`` made by ``@tool`` from a plain ``def``. Calling it runs the function and returns its value (validated
    and recorded): on the main thread with no loop on a fresh loop, anywhere else in place. It raises
    ``core.tool_sync_in_loop`` only when a middleware on it waits on the event loop before the body ran
    (``tool_middleware(loop_bound=True)``); use ``await tool.execute({...})`` on that loop then::

        echo("hi")                                   # "hi", recorded (sync code)
        await echo.execute({"text": "hi"}, ctx)      # async code, and what adapters call
    """

    def __call__(self, *args: P.args, **kwargs: P.kwargs) -> R_co:  # type: ignore[override]  # pyright: ignore[reportIncompatibleMethodOverride]
        """Call the tool like the function: validated, recorded, and its value returned. With no event loop running
        on the main thread it runs on a fresh loop. Anywhere else (inside a running loop, inside another tool's body,
        on a worker thread) it runs in place, synchronously, unless a middleware on it waits on the event loop
        (``tool_middleware(loop_bound=True)``): then it raises ``core.tool_sync_in_loop`` naming that middleware."""
        data, context = self._bind(args, kwargs)
        try:
            asyncio.get_running_loop()
            in_loop = True
        except RuntimeError:
            in_loop = False
        if not in_loop and not _IN_BODY.get() and threading.current_thread() is threading.main_thread():
            return asyncio.run(self.execute(data, context))
        if self._loop_bound:
            names = ", ".join(self._loop_bound)
            message = (
                f"{self.name} is a sync tool called from sync code while an event loop may be needed, and its "
                f"middleware {names} waits on that loop; use `await {self.name}.execute({{...}})` on the loop"
            )
            raise ViewportError("core.tool_sync_in_loop", message)
        return cast("R_co", _drive(self.name, self.execute(data, context)))


def execute_sync(tool: Tool[R], args: object, context: ToolContext | None = None) -> R:
    """Run a tool to completion from sync code, in place, even under a running event loop: the bridge for hosts that
    drive sync agents from async code (an eval runner). Validated and recorded like any call. Raises
    ``core.tool_sync_in_loop`` if a middleware waits on the event loop (an approval wait), which sync code cannot do."""
    if tool._loop_bound:
        names = ", ".join(tool._loop_bound)
        message = f"{tool.name} has middleware {names} that waits on the event loop; await tool.execute(...) instead"
        raise ViewportError("core.tool_sync_in_loop", message)
    if isinstance(tool, FunctionTool) and not isinstance(tool, SyncFunctionTool):
        message = f"{tool.name} has an async body, which sync code cannot run to completion; await tool.execute(...)"
        raise ViewportError("core.tool_sync_in_loop", message)
    return cast("R", _drive(tool.name, tool.execute(args, context)))


def _function_tool(
    fn: Callable[..., Any],
    *,
    name: str | None,
    description: str | None,
    output_schema: Mapping[str, Any] | None,
    attributes: Mapping[str, Any] | None,
    provider_options: Mapping[str, Any] | None,
) -> FunctionTool[Any, Any]:
    tool_name = name if name is not None else fn.__name__
    signature = inspect.signature(fn)
    hints = get_type_hints(fn, include_extras=True)
    fields: dict[str, Any] = {}
    context_params: set[str] = set()
    positional_only: list[str] = []
    for p in signature.parameters.values():
        if p.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD):
            raise TypeError(f"@tool {tool_name}: *args and **kwargs are not supported; name every argument")
        annotation = hints.get(p.name, Any)
        if _is_context(annotation):
            context_params.add(p.name)
            continue
        if p.kind is inspect.Parameter.POSITIONAL_ONLY:
            positional_only.append(p.name)
        fields[p.name] = (annotation, ... if p.default is inspect.Parameter.empty else p.default)
    model = create_model(  # pyright: ignore[reportCallIssue, reportUnknownVariableType]  # dynamic fields
        f"{tool_name}_args",
        __config__=ConfigDict(extra="forbid", protected_namespaces=(), arbitrary_types_allowed=True),
        **fields,
    )
    args_model: type[BaseModel] = model
    _refuse_unstable_model(tool_name, args_model)
    parse = _model_parser(tool_name, args_model)
    names = tuple(fields)

    async def run(args: object, context: ToolContext | None) -> object:
        view, parsed = _parsed(parse, args)
        _body_starting(tool_name)
        served = await _serve(tool_name, view, context)
        if served is not _NOT_SERVED:
            return served
        ctx = context if context is not None else ToolContext()
        pos = [getattr(parsed, n) for n in positional_only]
        kw: dict[str, object] = {n: getattr(parsed, n) for n in names if n not in positional_only}
        for n in context_params:
            kw[n] = ctx
        with _own_body():
            out = fn(*pos, **kw)
            out = await out if inspect.isawaitable(out) else out
        _body_returned(out)
        return out

    doc = inspect.getdoc(fn)
    input_schema = _model_schema(args_model, keep_title=False)
    out = _blank_function_tool(FunctionTool if inspect.iscoroutinefunction(fn) else SyncFunctionTool)
    out._init(
        name=tool_name,
        description=description if description is not None else doc,
        input_schema=input_schema,
        output_schema=output_schema,
        attributes=attributes,
        provider_options=provider_options,
        run=run,
        recorded=True,
        validate=_Validate(
            tool_name, parse, input_schema, _model_schema(args_model, keep_title=False, mode="serialization"), True
        ),
    )
    functools.update_wrapper(out, fn)
    out._signature = signature
    out._context_params = frozenset(context_params)
    return out


def _blank_function_tool(cls: type[FunctionTool[..., Any]]) -> FunctionTool[..., Any]:
    return object.__new__(cls)


class ToolDecorator(Protocol):
    """What ``@tool(...)`` with options returns."""

    @overload
    def __call__(self, fn: Callable[P, Awaitable[R]], /) -> FunctionTool[P, R]: ...  # type: ignore[overload-overlap]  # pyright: ignore[reportOverlappingOverload]
    @overload
    def __call__(self, fn: Callable[P, R], /) -> SyncFunctionTool[P, R]: ...


@overload
def tool(fn: Callable[P, Awaitable[R]], /) -> FunctionTool[P, R]: ...  # type: ignore[overload-overlap]  # pyright: ignore[reportOverlappingOverload]
@overload
def tool(fn: Callable[P, R], /) -> SyncFunctionTool[P, R]: ...
@overload
def tool(
    *,
    name: str | None = None,
    description: str | None = None,
    output_schema: Mapping[str, Any] | None = None,
    attributes: Mapping[str, Any] | None = None,
    provider_options: Mapping[str, Any] | None = None,
) -> ToolDecorator: ...
def tool(
    fn: Callable[..., Any] | None = None,
    /,
    *,
    name: str | None = None,
    description: str | None = None,
    output_schema: Mapping[str, Any] | None = None,
    attributes: Mapping[str, Any] | None = None,
    provider_options: Mapping[str, Any] | None = None,
) -> FunctionTool[Any, Any] | ToolDecorator:
    """Make a recorded tool from a sync or async function::

        @tool
        async def issue_refund(order_id: str, amount: float) -> dict[str, str]:
            \"\"\"Refund an order.\"\"\"

    ``input_schema`` comes from the signature (pydantic; use ``Annotated[str, Field(description=...)]`` for argument
    docs), the description from the docstring, and arguments are validated (``core.tool_args_invalid``). A parameter
    annotated ``ToolContext`` receives the call's context and is left out of the schema. ``@tool(name=...,
    description=...)`` overrides either. The result is still callable with the function's own signature: an
    ``async def`` tool returns an awaitable, a plain ``def`` tool runs and returns its value (``SyncFunctionTool``).
    """

    def decorate(f: Callable[..., Any]) -> FunctionTool[Any, Any]:
        return _function_tool(
            f,
            name=name,
            description=description,
            output_schema=output_schema,
            attributes=attributes,
            provider_options=provider_options,
        )

    if fn is not None:
        return decorate(fn)
    return cast("ToolDecorator", decorate)


# ---------------------------------------------------------------- middlewares

ToolMiddleware: TypeAlias = Callable[[Tool[Any]], Tool[Any]]
"""A function from tool to tool, e.g. a HITL gate or a Context binder."""


def compose(*middlewares: ToolMiddleware) -> ToolMiddleware:
    """Apply middlewares, first one outermost (it sees the call first): ``compose(a, b)(t)`` is ``a(b(t))``."""

    def apply(t: Tool[Any]) -> Tool[Any]:
        for mw in reversed(middlewares):
            t = mw(t)
        return t

    bound = _loop_bound_of(middlewares)
    if bound:
        apply._viewport_loop_bound = bound  # type: ignore[attr-defined]  # pyright: ignore[reportFunctionMemberAccess]
    return apply


@overload
def wrap_tool(tool: SyncFunctionTool[P, R], *middlewares: ToolMiddleware) -> SyncFunctionTool[P, R]: ...
@overload
def wrap_tool(tool: FunctionTool[P, R], *middlewares: ToolMiddleware) -> FunctionTool[P, R]: ...
@overload
def wrap_tool(tool: Tool[R], *middlewares: ToolMiddleware) -> Tool[R]: ...
def wrap_tool(tool: Tool[R], *middlewares: ToolMiddleware) -> Tool[R]:
    """Apply middlewares inside the tool's recording span and return a recorded tool. Works on any Tool, including
    foreign ones from adapters. Wrapping again adds the new middlewares around the existing ones, still inside the
    one span; nothing is recorded twice. A ``@tool`` stays callable with its own signature."""
    raw = tool._with_recording(False)
    wrapped = compose(*middlewares)(raw)._with_recording(True)
    if isinstance(tool, FunctionTool):
        source = cast("FunctionTool[..., Any]", tool)
        out = _blank_function_tool(type(source))
        out._init(
            name=wrapped.name,
            description=wrapped.description,
            input_schema=wrapped.input_schema,
            output_schema=wrapped.output_schema,
            attributes=wrapped.attributes,
            provider_options=wrapped.provider_options,
            run=wrapped._run,
            recorded=True,
            validate=wrapped._validate,
            identity=wrapped._identity,
        )
        functools.update_wrapper(out, source.__wrapped__)
        out._signature = source._signature
        out._context_params = source._context_params
        out._loop_bound = (*tool._loop_bound, *_loop_bound_of(middlewares))
        return cast("Tool[R]", out)
    wrapped._loop_bound = (*tool._loop_bound, *_loop_bound_of(middlewares))
    return cast("Tool[R]", wrapped)


@dataclass(frozen=True, slots=True)
class ToolCall:
    """The call a ``tool_middleware`` sees."""

    tool: Tool[Any]
    args: object
    """The frozen view this call validated (or a substituted view): what gates approve and the trajectory records."""
    context: ToolContext

    async def revalidate(self, args: object) -> object:
        """``args`` validated into a fresh frozen view, exactly as this call's own arguments were: what to compare
        (by JCS digest) with an approved grant before running it. Raises ``core.tool_args_invalid`` when invalid and
        ``core.tool_args_unstable`` when validating the view again would change it. Pass the view to ``next``."""
        state = _CALL.get()
        try:
            if state is not None and state.validate is not None:
                return state.validate(args)
            return _freeze(_json_args(self.tool.name, args))
        except SpecError as err:
            withheld = _withhold_paths(err, _masked_paths(state, [args, state.view if state else None]))
            if withheld is err:
                raise
            raise withheld from None

    def mask(self, paths: Sequence[str]) -> None:
        """Mark parts of this call's arguments secret: JSONPaths over the arguments (``$.headers.Authorization``,
        ``$.cards[*].number``), for a secret only a policy knows at call time. Unioned with the schema's secret
        positions and applied to everything core records from this call: the requested and run arguments (the start
        event waits until the call reaches its body, so a middleware calls this before ``next()``) and errors that
        touch them. An invalid JSONPath raises ``core.path_invalid``."""
        selectors = [parse_path(p) for p in paths]
        state = _CALL.get()
        if state is None:
            return
        if state.started:
            raise ViewportError(
                "core.mask_too_late",
                "call.mask must run before next(): the call's start event already holds its arguments",
            )
        state.masks.extend(selectors)


class ToolNext(Protocol):
    """Continue to the next middleware or the tool, optionally with new args or context."""

    def __call__(self, args: object = _UNSET, context: ToolContext | None = None, /) -> Awaitable[object]:
        """Run the rest of the chain; omitted arguments keep the current call's."""
        ...


async def _substitute(inner: Tool[Any], new_args: object, ctx: ToolContext, by: str) -> object:
    """``next(args)`` with different args: validated into a fresh frozen view (never run unvalidated), recorded as the
    args that ran (with a digest of the requested ones and the substituting middleware), and passed inward as the
    call's view, so inner gates and the body see it and every attempt re-parses it."""
    state = _CALL.get()
    if state is None or state.validate is None:
        return await inner.execute(new_args, ctx)
    try:
        view = state.validate(new_args)
    except SpecError as err:
        withheld = _withhold_paths(err, _masked_paths(state, [new_args, state.view]))
        if withheld is err:
            raise
        raise withheld from None
    before = (state.view, state.by, state.raw)
    state.view, state.by, state.raw = view, by, new_args
    try:
        return await inner.execute(view, ctx)
    finally:
        state.view, state.by, state.raw = before


@overload
def tool_middleware(fn: Callable[[ToolCall, ToolNext], Awaitable[object]], /) -> ToolMiddleware: ...
@overload
def tool_middleware(
    *, loop_bound: bool = False
) -> Callable[[Callable[[ToolCall, ToolNext], Awaitable[object]]], ToolMiddleware]: ...
def tool_middleware(
    fn: Callable[[ToolCall, ToolNext], Awaitable[object]] | None = None, /, *, loop_bound: bool = False
) -> ToolMiddleware | Callable[[Callable[[ToolCall, ToolNext], Awaitable[object]]], ToolMiddleware]:
    """Write a middleware as an interceptor::

    @tool_middleware
    async def gate(call: ToolCall, next: ToolNext) -> object:
        if call.args.get("amount", 0) > 100:
            raise ViewportError("hitl.denied", "needs approval")
        return await next()

    ``@tool_middleware(loop_bound=True)`` declares a middleware that waits on the event loop (an approval wait): a
    plain-def tool wrapped with one cannot be called synchronously under a running loop, and says so by name."""
    if fn is None:

        def decorate(f: Callable[[ToolCall, ToolNext], Awaitable[object]]) -> ToolMiddleware:
            return _tool_middleware(f, loop_bound=loop_bound)

        return decorate
    return _tool_middleware(fn, loop_bound=loop_bound)


def _tool_middleware(fn: Callable[[ToolCall, ToolNext], Awaitable[object]], *, loop_bound: bool) -> ToolMiddleware:
    by = getattr(fn, "__name__", "middleware")

    def middleware(inner: Tool[Any]) -> Tool[Any]:
        async def run(args: object, context: ToolContext | None) -> object:
            ctx = context if context is not None else ToolContext()

            def next_(new_args: object = _UNSET, new_context: ToolContext | None = None, /) -> Awaitable[object]:
                if new_args is _UNSET or new_args is args:
                    return inner.execute(args, new_context or ctx)
                return _substitute(inner, new_args, new_context or ctx, by)

            return await fn(ToolCall(inner, args, ctx), next_)

        return inner.replace(execute=run)

    if loop_bound:
        middleware._viewport_loop_bound = (by,)  # type: ignore[attr-defined]  # pyright: ignore[reportFunctionMemberAccess]
    return middleware


def _loop_bound_of(middlewares: Sequence[ToolMiddleware]) -> tuple[str, ...]:
    out: list[str] = []
    for mw in middlewares:
        out.extend(cast("tuple[str, ...]", getattr(mw, "_viewport_loop_bound", ())))
    return tuple(out)
