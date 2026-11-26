"""The ambient sink (FOUNDATIONS 8.1), the twin of ``sink.ts``.

Events emitted anywhere inside a ``trace()`` or ``with_sink()`` scope reach every enclosing sink, so HITL ``approval``
and Context ``skill_load`` events show up in an Evals trajectory with zero config. Every API that reads the ambient
scope also accepts an explicit sink.

The scope lives in a ``ContextVar``. Each asyncio task gets a copy of the scope it was created in, so concurrent tasks
never see each other's spans. A new thread starts with no scope; run work under ``contextvars.copy_context().run``
(``asyncio.to_thread`` does this) to carry the scope into it.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from contextvars import ContextVar, Token
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Final, Protocol, TypeAlias, runtime_checkable

from pydantic import TypeAdapter, ValidationError

from ._generated import Event
from ._time import DEFAULT_IDS, SYSTEM_CLOCK, Clock, IdGenerator, iso_timestamp, round_ms
from ._trajectory import to_error_info

if TYPE_CHECKING:
    from types import TracebackType

__all__ = [
    "Sink",
    "SinkLike",
    "Span",
    "SpanHandle",
    "current_clock",
    "current_ids",
    "emit",
    "has_sink",
    "span",
    "with_ids",
    "with_sink",
]


@runtime_checkable
class Sink(Protocol):
    """Receives events. ``emit`` is synchronous and never awaited: sinks that do IO buffer and expose ``flush``.

    Two optional methods are discovered with ``getattr``: ``start(event)``, called when a span opens (the event has
    ``id`` and ``started_at``, no outcome yet), for live views; and ``flush()``, for buffering sinks.
    """

    def emit(self, event: Event, /) -> None:
        """Receive one finished event."""
        ...


SinkLike: TypeAlias = Sink | Callable[[Event], None]
"""A ``Sink``, or a bare function that receives each event."""


@dataclass(frozen=True, slots=True)
class SinkTarget:
    """Internal to core: a sink with its hooks resolved once."""

    emit: Callable[[Event], object]
    start: Callable[[Event], object] | None
    owner: object | None = None
    """The sink object this target was resolved from, so ``durable_step`` can reach its ``flush``."""


def resolve_sink(sink: SinkLike) -> SinkTarget:
    """Internal to core: resolve ``emit`` and the optional ``start`` hook once."""
    emit_fn = getattr(sink, "emit", None)
    if callable(emit_fn):
        start_fn = getattr(sink, "start", None)
        return SinkTarget(emit=emit_fn, start=start_fn if callable(start_fn) else None, owner=sink)
    if callable(sink):
        return SinkTarget(emit=sink, start=None, owner=sink)
    raise TypeError(f"a sink needs an emit(event) method or must be callable, got {type(sink).__name__}")


@dataclass(frozen=True, slots=True)
class Scope:
    """Internal to core: the ambient scope. Read it with ``current_scope()``, enter one with ``InScope``."""

    sinks: tuple[SinkTarget, ...] = ()
    parent_id: str | None = None
    clock: Clock | None = None
    ids: IdGenerator | None = None
    tenant: str | None = None
    """Filled into events that have no ``tenant`` (FOUNDATIONS 12.2)."""
    recording: object | None = None
    """Identity of the tool whose call is being recorded, so one call is never recorded twice."""
    tool_server: object | None = None
    """The innermost tool server (``tool_server``), consulted where a tool body would run."""
    served: list[bool] | None = None
    """Set by the tool body when a server answered, so the recorded ``tool_call`` says the call never ran for real."""


_LOG: Final = logging.getLogger("viewportai.core")

_SCOPE: Final[ContextVar[Scope | None]] = ContextVar("viewportai.sink", default=None)
_EMPTY: Final = Scope()
_EVENT: Final[TypeAdapter[Event]] = TypeAdapter(Event)


def current_scope() -> Scope:
    """Internal to core: the innermost scope, or an empty one."""
    return _SCOPE.get() or _EMPTY


class InScope:
    """Internal to core. Runs a ``with`` / ``async with`` block inside a scope and restores the previous one after."""

    __slots__ = ("_scope", "_token")

    def __init__(self, scope: Scope) -> None:
        self._scope = scope
        self._token: Token[Scope | None] | None = None

    def __enter__(self) -> None:
        if self._token is not None:
            raise RuntimeError("this scope is already entered; create a new one per with block")
        self._token = _SCOPE.set(self._scope)

    def __exit__(self, *exc: object) -> None:
        if self._token is not None:
            _SCOPE.reset(self._token)
            self._token = None

    async def __aenter__(self) -> None:
        self.__enter__()

    async def __aexit__(self, *exc: object) -> None:
        self.__exit__()


def deliver(sinks: tuple[SinkTarget, ...], event: Event, *, start: bool = False) -> None:
    """Internal to core: give ``event`` to every sink's ``emit`` (or ``start``), then raise the first sink error."""
    failure: BaseException | None = None
    for s in sinks:
        hook = s.start if start else s.emit
        if hook is None:
            continue
        try:
            hook(event)
        except Exception as err:
            if failure is None:
                failure = err
    # Every sink sees the event; then the first sink error surfaces to the emitter. Never swallowed.
    if failure is not None:
        raise failure


def deliver_final(sinks: tuple[SinkTarget, ...], event: Event) -> None:
    """Internal to core: the closing event of a span or tool call. A sink failure here is logged
    (``viewportai.core``) instead of raised, so a failing sink never turns a completed side effect into an error
    that a caller would retry, and never replaces the error a failed call raised (a HITL denial stays a denial)."""
    try:
        deliver(sinks, event)
    except Exception:
        _LOG.exception("a sink failed on the closing %s event %s", event.type, event.id)


def coerce_event(event: Event | Mapping[str, Any]) -> Event:
    """Internal to core: validate a mapping into its event model; models pass through."""
    return _EVENT.validate_python(event) if isinstance(event, Mapping) else event


def missing_parent(event: Event) -> bool:
    """Internal to core: true when the event has no ``parent_id`` at all."""
    # TypeScript tests `parent_id === undefined`: an explicit null parent is kept (null is not missing).
    return event.parent_id is None and "parent_id" not in event.model_fields_set


def current_clock() -> Clock:
    """The clock of the innermost ``trace()`` that set one, else ``SYSTEM_CLOCK``."""
    return current_scope().clock or SYSTEM_CLOCK


def current_span_id() -> str | None:
    """The id of the innermost open span (a ``span()`` or a recorded tool call), else ``None``. Events emitted now
    get it as ``parent_id``; HITL uses it to name the ``tool_call`` an approval is about."""
    return current_scope().parent_id


def current_ids() -> IdGenerator:
    """The id generator of the innermost ``trace()`` that set one, else ULIDs."""
    return current_scope().ids or DEFAULT_IDS


def has_sink() -> bool:
    """True when an emitted event would reach at least one sink. Cheap; lets emitters skip building events."""
    return len(current_scope().sinks) > 0


def emit(event: Event | Mapping[str, Any], *, sink: SinkLike | None = None) -> None:
    """Emit an event to ``sink``, or to every sink in the ambient scope (innermost first). Gives an event without an
    ``id`` one ``evt_`` id shared by every sink, and fills ``parent_id`` from the innermost open span when it has
    none. A mapping is validated into its event model first.

    Every sink sees the event; then the first exception a sink raised is re-raised here.
    """
    scope = current_scope()
    sinks = (resolve_sink(sink),) if sink is not None else scope.sinks
    if not sinks:
        return
    e = coerce_event(event)
    update: dict[str, Any] = {}
    if e.id is None:
        # One id, so every sink and every nested trace agrees on it (TypeScript does the same).
        update["id"] = (scope.ids or DEFAULT_IDS).next("evt")
    if scope.parent_id is not None and missing_parent(e):
        update["parent_id"] = scope.parent_id
    if scope.tenant is not None and e.tenant is None:
        update["tenant"] = scope.tenant
    deliver(sinks, e.model_copy(update=update) if update else e)


def with_ids(ids: IdGenerator) -> InScope:
    """Make every id in a ``with`` / ``async with`` block with ``ids``. A durable host seeds each step with its
    execution identity, ``with with_ids(SeededIds(f"{workflow_id}:{step_id}")):``, so a step that re-executes emits
    the same ids and readers dedupe it (FOUNDATIONS 12.1)."""
    return InScope(replace(current_scope(), ids=ids))


def with_sink(sink: SinkLike) -> InScope:
    """Add ``sink`` to the ambient scope for a ``with`` or ``async with`` block. Events still reach enclosing sinks
    too::

        with with_sink(events.append):
            run_agent()
    """
    scope = current_scope()
    return InScope(replace(scope, sinks=(resolve_sink(sink), *scope.sinks)))


class SpanHandle:
    """What a span body gets: the span's ``id`` and ``set(**fields)`` to add fields to the final event (``output``,
    ``result``, ``usage``...)."""

    __slots__ = ("_fields", "_live", "id")

    def __init__(self, id: str, *, live: bool) -> None:
        self.id: str = id
        """The event id (``""`` when no sink is in scope and the event had none)."""
        self._fields: dict[str, Any] = {}
        self._live = live

    def set(self, **fields: Any) -> None:  # noqa: ANN401 - any event field
        """Add or replace fields on the event emitted when the span closes."""
        if self._live:
            self._fields.update(fields)

    @property
    def fields(self) -> Mapping[str, Any]:
        """The fields set so far (a copy)."""
        return dict(self._fields)

    def __repr__(self) -> str:
        return f"SpanHandle(id={self.id!r})"


class Span:
    """A span as a context manager: ``with span(event) as s:`` or ``async with span(event) as s:``.

    On entry the event gets ``id`` and ``started_at`` (and ``parent_id`` from the enclosing span), every ``start``
    hook sees it, and it becomes the ambient parent. On exit it is emitted with ``latency_ms`` and, when the block
    raised, ``error`` (an ``ErrorInfo``). Exceptions propagate unchanged. With no sink in scope the block just runs.
    """

    __slots__ = ("_clock", "_event", "_handle", "_opened", "_scope", "_sink", "_sinks", "_t0")

    def __init__(self, event: Event | Mapping[str, Any], *, sink: SinkLike | None = None) -> None:
        self._event = coerce_event(event)
        self._sink = sink
        self._handle: SpanHandle | None = None
        self._scope: InScope | None = None
        self._opened: Event | None = None
        self._sinks: tuple[SinkTarget, ...] = ()
        self._clock: Clock = SYSTEM_CLOCK
        self._t0 = 0.0

    def __enter__(self) -> SpanHandle:
        if self._handle is not None:
            raise RuntimeError("a span can be entered once; create a new span per with block")
        outer = current_scope()
        self._sinks = (resolve_sink(self._sink),) if self._sink is not None else outer.sinks
        if not self._sinks:
            self._handle = SpanHandle(self._event.id or "", live=False)
            return self._handle
        self._clock = outer.clock or SYSTEM_CLOCK
        span_id = self._event.id if self._event.id is not None else (outer.ids or DEFAULT_IDS).next("evt")
        self._t0 = self._clock.now()
        update: dict[str, Any] = {"id": span_id, "started_at": iso_timestamp(self._t0)}
        if outer.parent_id is not None and missing_parent(self._event):
            update["parent_id"] = outer.parent_id
        if outer.tenant is not None and self._event.tenant is None:
            update["tenant"] = outer.tenant
        self._opened = self._event.model_copy(update=update)
        self._handle = SpanHandle(span_id, live=True)
        deliver(self._sinks, self._opened, start=True)
        self._scope = InScope(replace(outer, sinks=self._sinks, parent_id=span_id))
        self._scope.__enter__()
        return self._handle

    def __exit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> None:
        if self._scope is None or self._opened is None or self._handle is None:
            return
        self._scope.__exit__()
        data = self._opened.model_dump(mode="python", by_alias=True, exclude_unset=True)
        fields = {k: v for k, v in self._handle.fields.items() if k not in ("type", "id")}
        data.update(fields)
        data["latency_ms"] = round_ms(self._clock.now() - self._t0)
        if exc is not None and "error" not in fields:
            data["error"] = to_error_info(exc)
        try:
            done = coerce_event(data)
        except ValidationError as err:
            if exc is not None:
                # Never hide the block's own exception behind a bad span field: emit what validates.
                done = coerce_event({k: v for k, v in data.items() if k not in fields})
                _LOG.warning("span %s: fields set on the span were invalid and dropped: %s", self._handle.id, err)
            else:
                raise
        deliver_final(self._sinks, done)

    async def __aenter__(self) -> SpanHandle:
        return self.__enter__()

    async def __aexit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> None:
        self.__exit__(exc_type, exc, tb)


def span(event: Event | Mapping[str, Any], *, sink: SinkLike | None = None) -> Span:
    """Open a span around a block::

        with span(AgentEvent(name="support")) as s:
            ...
            s.set(output=answer)

    The event gets ``id`` and ``started_at`` now, events emitted inside get it as ``parent_id``, and it is emitted when
    the block ends with ``latency_ms`` and, if the block raised, ``error``. ``async with`` works the same way.
    """
    return Span(event, sink=sink)
