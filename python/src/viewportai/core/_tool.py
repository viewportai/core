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
import copy
import functools
import inspect
import json
import math
import os
import sys
import threading
import warnings
from collections.abc import Awaitable, Callable, Coroutine, Mapping, Sequence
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
    get_type_hints,
    overload,
)

from pydantic import BaseModel, ConfigDict, ValidationError, create_model
from pydantic.json_schema import GenerateJsonSchema, JsonSchemaMode, JsonSchemaValue

from ._canonical import jcs
from ._errors import SpecError, SpecIssue, ViewportError
from ._generated import ToolCallEvent, ToolDescriptor
from ._json import format_number, format_value, reveal_secrets, to_json_value
from ._jsonschema import compile_json_schema
from ._path import PathSegment, format_path
from ._secrets import derive_redact_key, mark_positions, mask_secrets, redaction_key, secret_positions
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
            checker = _Validate(parse, schema, _model_schema(input_schema, keep_title=True, mode="serialization"), True)
        elif isinstance(input_schema, Mapping):  # pyright: ignore[reportUnnecessaryIsInstance]  # untyped callers
            schema = dict(input_schema)
            parse = _json_schema_parser(name, schema) if validate else _copy_args
            checker = _Validate(parse, schema, schema, validate)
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
        mark = _CALL.set(None)
        try:
            checked = _validated(tool, args)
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
    checker = tool._validate if isinstance(tool._validate, _Validate) else None
    # A secret object passed where the schema declares none (``dict[str, Any]``) is still recorded as a marker.
    hidden = secret_positions(args)
    try:
        raw = to_json_value(args)
    except Exception:
        raw, hidden = _UNREADABLE, []
    data["args"] = mark_positions(
        mask_secrets(checker.schema if checker else tool.input_schema, raw, redact, rejected=True),
        args,
        hidden,
        redact,
    )
    event = ToolCallEvent.model_validate(data)
    deliver(sinks, event, start=True)
    served = [False]
    mark = _CALL.set(None)
    try:
        # Arguments are validated before any middleware runs, so a gate sees exactly what the tool will get. The
        # trajectory keeps its own copy, so nothing the tool does to its arguments rewrites the audit trail.
        args_in = args
        args = _validated(tool, args)
        masked = (
            mask_secrets(checker.out_schema, args, redact, rejected=not checker.checked)
            if checker
            else mask_secrets(tool.input_schema, args, redact, rejected=True)
        )
        event = event.model_copy(update={"args": mark_positions(copy.deepcopy(masked), args_in, hidden, redact)})
        with InScope(replace(scope, sinks=sinks, parent_id=event.id, recording=tool._identity, served=served)):
            result = await tool._run(args, context)
    except BaseException as err:
        failure = {"error": to_error_info(err), "latency_ms": _since(clock, t0)}
        deliver_final(sinks, event.model_copy(update=_served(event, served, failure)))
        raise
    finally:
        _CALL.reset(mark)
    deliver_final(
        sinks, event.model_copy(update=_served(event, served, {"result": result, "latency_ms": _since(clock, t0)}))
    )
    return result


SPAN_ATTRIBUTES: Final = MappingProxyType({"tool_served": "viewport.tool.served"})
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


_CALL: ContextVar[tuple[object, object, object] | None] = ContextVar("viewportai_tool_call", default=None)
"""This call's (validator, validated JSON args, parsed value), set while a recorded call runs its tool."""


def _parsed(parse: Callable[[object], object], args: object) -> object:
    """``parse(args)``, unless ``args`` are this call's validated args (the very object, or a copy canonically equal
    to it, such as a gate re-reading its grant): then the value already parsed, so a transforming validator never runs
    twice on one call. Different args are validated as input."""
    call = _CALL.get()
    if call is not None and call[0] is parse and (args is call[1] or _same_args(args, call[1])):
        return call[2]
    return parse(args)


def _same_args(a: object, b: object) -> bool:
    try:
        return jcs(a) == jcs(b)
    except Exception:
        return False


class _own_body:
    """The tool's own body runs outside this call's recording and validation, so a tool that calls itself records
    every call."""

    __slots__ = ("_body", "_mark", "_scope")

    def __enter__(self) -> None:
        self._mark = _CALL.set(None)
        self._body = _IN_BODY.set(True)
        self._scope = InScope(replace(current_scope(), recording=None))
        self._scope.__enter__()

    def __exit__(self, *exc: object) -> None:
        self._scope.__exit__(*exc)
        _IN_BODY.reset(self._body)
        _CALL.reset(self._mark)


_IN_BODY: ContextVar[bool] = ContextVar("viewportai_tool_body", default=False)
"""True while a tool's own body runs, so a plain-def tool it calls runs synchronously in place."""


def _drive(name: str, step: Coroutine[Any, Any, Any]) -> Any:  # noqa: ANN401 - the tool's result
    """Run a nested sync tool call to completion in place, inside the calling tool's body. The pipeline of a sync tool
    with sync middleware never suspends; one that does (a middleware awaiting an approval) cannot finish from sync
    code, so it is refused instead of blocking."""
    try:
        step.send(None)
    except StopIteration as done:
        return done.value
    step.close()
    message = (
        f"{name} was called from inside another tool's body, and its middleware waits on the event loop; "
        f"make the calling tool async and use `await {name}.execute({{...}})`"
    )
    raise ViewportError("core.tool_sync_in_loop", message)


def _runner(name: str, execute: Callable[..., Any], parse: Callable[[object], object] | None) -> _Runner:
    takes_context = _takes_context(execute)

    async def run(args: object, context: ToolContext | None) -> object:
        value = _parsed(parse, args) if parse is not None else args
        served = await _serve(name, args, context)
        if served is not _NOT_SERVED:
            return served
        with _own_body():
            out = execute(value, context if context is not None else ToolContext()) if takes_context else execute(value)
            return await out if inspect.isawaitable(out) else out

    return run


def _args_error(name: str, err: ValidationError) -> SpecError:
    issues = [
        SpecIssue(path=".".join(str(p) for p in e["loc"]), code="tool_args_invalid", message=e["msg"])
        for e in err.errors(include_url=False)
    ]
    return SpecError(issues, code="core.tool_args_invalid", subject=f"{name} arguments")


_MAX_DOUBLE: Final = 1.7976931348623157e308


def _json_args(name: str, args: object) -> object:
    """A deep copy of JSON data. Anything JSON cannot hold (NaN, Infinity, ints past the double range, objects that
    are not dicts or lists) is an issue, never kept by reference: a gate must check exactly what the tool gets, and a
    caller must not be able to change it while the gate awaits an approval."""
    issues: list[SpecIssue] = []

    def bad(at: list[PathSegment], message: str) -> None:
        issues.append(SpecIssue(path=format_path(at), code="tool_args_invalid", message=message))

    def own(v: object, at: list[PathSegment]) -> object:
        if v is None or isinstance(v, (str, bool)):
            return v
        if isinstance(v, int):
            if abs(v) > _MAX_DOUBLE:
                bad(at, "integer too large for a double is not JSON")
            return v
        if isinstance(v, float):
            if not math.isfinite(v):
                bad(at, f"{format_number(v)} is not JSON")
            return v
        if isinstance(v, dict):
            out: dict[str, object] = {}
            for k, x in cast("dict[object, object]", v).items():
                if not isinstance(k, str):
                    bad(at, f"key {k!r} is not a string")
                    continue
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
    schema is compiled now, so an invalid one fails when the tool is defined, not on its first call."""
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
    """Validates and normalizes a call's arguments to JSON before any middleware runs, and knows the schemas secret
    masking reads: ``schema`` for raw arguments (the keys a caller sends) and ``out_schema`` for the normalized ones
    (a pydantic model dumps by serialization alias, so its serialization-mode schema), both bound to the validator so
    a middleware replacing ``input_schema`` never switches masking off. ``checked=False`` (``validate=False``) masks
    the call as if it were rejected. The normalized arguments are read-only: what a gate approved is what runs."""

    __slots__ = ("checked", "out_schema", "parse", "schema")

    def __init__(
        self,
        parse: Callable[[object], object],
        schema: Mapping[str, Any],
        out_schema: Mapping[str, Any],
        checked: bool,
    ) -> None:
        self.parse = parse
        self.schema = schema
        self.out_schema = out_schema
        self.checked = checked

    def __call__(self, args: object) -> object:
        parsed = self.parse(args)
        out = parsed
        if isinstance(parsed, BaseModel):
            try:
                # Secrets keep their real value: what a gate digests and the tool runs with is what the caller sent.
                out = reveal_secrets(parsed, parsed.model_dump(mode="json", by_alias=True))
            except (TypeError, ValueError):  # a field with no JSON form: keep the validated Python values
                out = parsed.model_dump(mode="python", by_alias=True)
        out = _freeze(out)
        _CALL.set((self.parse, out, parsed))  # read by the tool body; the recording layer resets it after the call
        return out


class _FrozenDict(dict[str, Any]):
    """Validated arguments as a read-only dict: still a dict (JSON, pydantic and ``isinstance`` work), but any change
    raises, as a frozen object does in TypeScript. ``copy.deepcopy`` gives a plain, mutable dict."""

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
    """A ``Tool`` made by ``@tool`` from a plain ``def``. With no event loop running, calling it runs the function and
    returns its value (validated and recorded); inside a running loop it raises ``core.tool_sync_in_loop``, because
    middleware such as an approval wait belongs to that loop: use ``await tool.execute({...})`` there::

        echo("hi")                                   # "hi", recorded (sync code)
        await echo.execute({"text": "hi"}, ctx)      # async code, and what adapters call
    """

    def __call__(self, *args: P.args, **kwargs: P.kwargs) -> R_co:  # type: ignore[override]  # pyright: ignore[reportIncompatibleMethodOverride]
        """Call the tool like the function from sync code: validated, recorded, and its value returned."""
        if _IN_BODY.get():  # a tool body calling this tool (itself, too): run it here, synchronously
            data, context = self._bind(args, kwargs)
            return cast("R_co", _drive(self.name, self.execute(data, context)))
        try:
            asyncio.get_running_loop()
            where = "inside a running event loop"
        except RuntimeError:
            if threading.current_thread() is threading.main_thread():
                data, context = self._bind(args, kwargs)
                return asyncio.run(self.execute(data, context))
            where = "from a worker thread, whose event loop may own its middleware"
        message = (
            f"{self.name} is a sync tool called {where}; use `await {self.name}.execute({{...}})` on that loop "
            "(from a thread: asyncio.run_coroutine_threadsafe)"
        )
        raise ViewportError("core.tool_sync_in_loop", message)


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
    parse = _model_parser(tool_name, args_model)
    names = tuple(fields)

    async def run(args: object, context: ToolContext | None) -> object:
        parsed = _parsed(parse, args)
        served = await _serve(tool_name, args, context)
        if served is not _NOT_SERVED:
            return served
        ctx = context if context is not None else ToolContext()
        pos = [getattr(parsed, n) for n in positional_only]
        kw: dict[str, object] = {n: getattr(parsed, n) for n in names if n not in positional_only}
        for n in context_params:
            kw[n] = ctx
        with _own_body():
            out = fn(*pos, **kw)
            return await out if inspect.isawaitable(out) else out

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
            parse, input_schema, _model_schema(args_model, keep_title=False, mode="serialization"), True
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
        return cast("Tool[R]", out)
    return cast("Tool[R]", wrapped)


@dataclass(frozen=True, slots=True)
class ToolCall:
    """The call a ``tool_middleware`` sees."""

    tool: Tool[Any]
    args: object
    context: ToolContext


class ToolNext(Protocol):
    """Continue to the next middleware or the tool, optionally with new args or context."""

    def __call__(self, args: object = _UNSET, context: ToolContext | None = None, /) -> Awaitable[object]:
        """Run the rest of the chain; omitted arguments keep the current call's."""
        ...


def tool_middleware(fn: Callable[[ToolCall, ToolNext], Awaitable[object]]) -> ToolMiddleware:
    """Write a middleware as an interceptor::

    @tool_middleware
    async def gate(call: ToolCall, next: ToolNext) -> object:
        if call.args.get("amount", 0) > 100:
            raise ViewportError("hitl.denied", "needs approval")
        return await next()
    """

    def middleware(inner: Tool[Any]) -> Tool[Any]:
        async def run(args: object, context: ToolContext | None) -> object:
            ctx = context if context is not None else ToolContext()

            def next_(new_args: object = _UNSET, new_context: ToolContext | None = None, /) -> Awaitable[object]:
                return inner.execute(args if new_args is _UNSET else new_args, new_context or ctx)

            return await fn(ToolCall(inner, args, ctx), next_)

        return inner.replace(execute=run)

    return middleware
