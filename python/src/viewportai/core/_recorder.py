"""Building trajectories: the recorder sink adapters use, and the ``trace()`` scope most code uses. The twin of
``recorder.ts``."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from typing import TYPE_CHECKING, Any, Literal, Self, cast

from ._errors import ViewportError
from ._generated import ErrorInfo, Event, Trajectory
from ._json import MISSING, Missing, stable_json
from ._sink import InScope, coerce_event, current_scope, resolve_sink
from ._time import SYSTEM_CLOCK, Clock, IdGenerator, UlidIds, iso_timestamp, round_ms
from ._trajectory import TRAJECTORY_SCHEMA_URL, to_error_info

if TYPE_CHECKING:
    from collections.abc import Sequence
    from types import TracebackType

__all__ = ["MISSING", "Missing", "Trace", "TrajectoryRecorder", "trace"]


class TrajectoryRecorder:
    """A Sink that collects events into a ``Trajectory`` and gives ``evt_`` ids to events without one. Use it directly
    when translating a framework's callbacks or stream; otherwise prefer ``trace()``::

        recorder = TrajectoryRecorder(input=prompt)
        with with_sink(recorder):
            run_agent(prompt)
        trajectory = recorder.finish(output=answer)
    """

    __slots__ = ("_attributes", "_clock", "_events", "_ids", "_input", "_seen", "id", "started_at", "tenant")

    def __init__(
        self,
        *,
        input: object = MISSING,
        attributes: Mapping[str, Any] | None = None,
        clock: Clock | None = None,
        ids: IdGenerator | None = None,
        tenant: str | None = None,
        id: str | None = None,
    ) -> None:
        self.tenant = tenant
        """The tenant this run belongs to (FOUNDATIONS 12.2)."""
        self._clock: Clock = clock if clock is not None else SYSTEM_CLOCK
        self._ids: IdGenerator = ids if ids is not None else UlidIds(clock=self._clock)
        self.id: str = id if id is not None else self._ids.next("trj")
        """The trajectory id, ``trj_<ulid>``."""
        self.started_at: float = self._clock.now()
        """Epoch milliseconds when recording started."""
        self._input = input
        self._attributes = dict(attributes) if attributes is not None else None
        self._events: list[Event] = []
        self._seen: set[str] = set()

    def emit(self, event: Event | Mapping[str, Any], /) -> None:
        """Record a finished event, giving it an ``evt_`` id (from the ids in scope) when it has none. A repeated id
        (a step that re-executed with seeded ids) is recorded once: an identical re-run (only timing differs) keeps its
        first place, a different outcome of the same operation (a retry) replaces it at the new place, and a different
        event reusing the id is kept alongside. ``read_trajectory`` uses the same rule."""
        e = coerce_event(event)
        if e.id is None:
            e = e.model_copy(update={"id": (current_scope().ids or self._ids).next("evt")})
        key = cast("str", e.id)
        if key in self._seen:
            data = e.to_dict()
            same_id = [(x, x.to_dict()) for x in self._events if x.id == key]
            if any(_replay(d, data) for _, d in same_id):
                return  # an identical re-run keeps its place
            # A retry of the same operation replaces it at the new place; a different event reusing the id is kept too.
            retried = [x for x, d in same_id if _same_operation(d, data)]
            if retried:
                self._events[:] = [x for x in self._events if not any(x is y for y in retried)]
        self._seen.add(key)
        self._events.append(e)

    @property
    def events(self) -> Sequence[Event]:
        """Events so far, in completion order (a live view)."""
        return self._events

    def finish(self, *, output: object = MISSING, error: BaseException | ErrorInfo | object = None) -> Trajectory:
        """The trajectory so far, with ``$schema``, ``id``, ``started_at`` and ``latency_ms``. ``error`` is anything
        raised, or an ``ErrorInfo``. Can be called more than once."""
        data: dict[str, Any] = {
            "$schema": TRAJECTORY_SCHEMA_URL,
            "id": self.id,
            "started_at": iso_timestamp(self.started_at),
            "latency_ms": round_ms(self._clock.now() - self.started_at),
        }
        if self._input is not MISSING:
            data["input"] = self._input
        if output is not MISSING:
            data["output"] = output
        if error is not None:
            data["error"] = _error_info(error)
        if self._attributes is not None:
            data["attributes"] = self._attributes
        if self.tenant is not None:
            data["tenant"] = self.tenant
        data["events"] = list(self._events)
        return Trajectory.model_validate(data)


def _replay(a: Mapping[str, Any], b: Mapping[str, Any]) -> bool:
    """The same event emitted again by a re-run (only timing differs)."""

    def strip(e: Mapping[str, Any]) -> str:
        return stable_json({k: v for k, v in e.items() if k not in ("started_at", "latency_ms")})

    return strip(a) == strip(b)


def _same_operation(a: Mapping[str, Any], b: Mapping[str, Any]) -> bool:
    """The same operation (type, tool, call) finishing again, as opposed to a different event reusing an id."""
    missing = object()
    return all(a.get(k, missing) == b.get(k, missing) for k in ("type", "tool_name", "call_id"))


def _error_info(error: object) -> ErrorInfo:
    if isinstance(error, ErrorInfo):
        return error
    if not isinstance(error, Mapping):
        return to_error_info(error)
    info = cast("Mapping[str, object]", error)
    if isinstance(info.get("type"), str) and isinstance(info.get("message"), str):
        return ErrorInfo.model_validate(info)
    return to_error_info(info)


class Trace:
    """A recording scope: ``with trace() as t:`` or ``async with trace() as t:``.

    Inside the block every event emitted (by tools, spans, HITL gates, Context loaders) is recorded; events also reach
    enclosing sinks. ``t.events`` is live, ``t.output`` can be set inside the block, and ``t.trajectory`` is the
    finished trajectory after the block, even when it raised (the error is recorded as ``ErrorInfo`` and the
    exception propagates unchanged). The scope carries ``clock`` and ``ids``, so spans and tools inside use them.
    """

    __slots__ = (
        "_attributes",
        "_clock",
        "_id",
        "_ids",
        "_input",
        "_recorder",
        "_scope",
        "_tenant",
        "_trajectory",
        "output",
    )

    def __init__(
        self,
        *,
        input: object = MISSING,
        attributes: Mapping[str, Any] | None = None,
        clock: Clock | None = None,
        ids: IdGenerator | None = None,
        tenant: str | None = None,
        id: str | None = None,
    ) -> None:
        self._tenant = tenant
        self._id = id
        self._input = input
        self._attributes = attributes
        self._clock = clock
        self._ids = ids
        self._recorder: TrajectoryRecorder | None = None
        self._scope: InScope | None = None
        self._trajectory: Trajectory | None = None
        self.output: object = MISSING
        """Recorded as ``trajectory.output`` when set (``None`` records JSON null)."""

    @property
    def recorder(self) -> TrajectoryRecorder:
        """The recorder behind this trace. Raises ``RuntimeError`` before the block is entered."""
        if self._recorder is None:
            raise RuntimeError("trace() has not started; use it as `with trace() as t:`")
        return self._recorder

    @property
    def events(self) -> Sequence[Event]:
        """Events recorded so far, in completion order (a live view)."""
        return self.recorder.events

    @property
    def trajectory(self) -> Trajectory:
        """The finished trajectory after the block; inside the block, the trajectory so far."""
        if self._trajectory is not None:
            return self._trajectory
        return self.recorder.finish(output=self.output)

    def __enter__(self) -> Self:
        if self._recorder is not None:
            raise RuntimeError("a trace can be entered once; create a new trace() per with block")
        outer = current_scope()
        clock = self._clock if self._clock is not None else outer.clock
        ids = self._ids if self._ids is not None else outer.ids
        if self._tenant is not None and outer.tenant is not None and self._tenant != outer.tenant:
            raise ViewportError(
                "core.tenant_mismatch", f'a trace for tenant "{self._tenant}" inside tenant "{outer.tenant}"'
            )
        tenant = self._tenant if self._tenant is not None else outer.tenant
        self._recorder = TrajectoryRecorder(
            input=self._input, attributes=self._attributes, clock=clock, ids=ids, tenant=tenant, id=self._id
        )
        # Like trace.ts: a new recording scope with the recorder innermost; the enclosing span is not a parent.
        scope = replace(outer, sinks=(resolve_sink(self._recorder), *outer.sinks), parent_id=None, recording=None)
        self._scope = InScope(replace(scope, clock=clock, ids=ids, tenant=tenant))
        self._scope.__enter__()
        return self

    def __exit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> Literal[False]:
        if self._scope is not None:
            self._scope.__exit__()
            self._scope = None
        self._trajectory = self.recorder.finish(output=self.output, error=exc)
        return False

    async def __aenter__(self) -> Self:
        return self.__enter__()

    async def __aexit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> Literal[False]:
        return self.__exit__(exc_type, exc, tb)


def trace(
    *,
    input: object = MISSING,
    attributes: Mapping[str, Any] | None = None,
    clock: Clock | None = None,
    ids: IdGenerator | None = None,
    tenant: str | None = None,
    id: str | None = None,
) -> Trace:
    """Record everything emitted inside a block into a trajectory::

        async with trace(input="refund A-1001") as t:
            t.output = await agent.run("refund A-1001")
        assert t.trajectory.tool_calls("issue_refund")

    ``id`` fixes the trajectory id (default ``trj_<ulid>``); durable runs pass theirs.

    Pass ``FakeClock`` and ``SequentialIds`` (``viewportai.core.testing``) for deterministic snapshots.
    """
    return Trace(input=input, attributes=attributes, clock=clock, ids=ids, tenant=tenant, id=id)
