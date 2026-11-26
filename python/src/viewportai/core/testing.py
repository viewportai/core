"""``viewportai.core.testing``: deterministic fakes and builders for tests (FOUNDATIONS 9), the twin of
``@viewportai/core/testing``. Public API, semver covered, used by core's own tests."""

from __future__ import annotations

import asyncio
import copy
import inspect
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final, Generic, Literal, Protocol, Self, TypeVar, cast, overload

from pydantic import BaseModel

from ._errors import ViewportError
from ._generated import ErrorInfo, Event, Trajectory
from ._matcher import match
from ._recorder import MISSING, Missing
from ._time import check_sleep_ms, iso_timestamp
from ._tool import Tool, ToolContext
from ._trajectory import TRAJECTORY_SCHEMA_URL

__all__ = [
    "FAKE_EPOCH",
    "CollectingSink",
    "CrashAdapter",
    "CrashResult",
    "FakeClock",
    "FakeTool",
    "FakeToolCall",
    "SequentialIds",
    "TrajectoryBuilder",
    "collect",
    "fake_tool",
    "normalize",
    "run_crash_scenarios",
    "trajectory",
]

R = TypeVar("R")

FAKE_EPOCH: Final = 1767225600000
"""The instant fakes start at, in epoch milliseconds: 2026-01-01T00:00:00.000Z."""


def _to_ms(t: float | str | datetime) -> float:
    if isinstance(t, datetime):
        return (t if t.tzinfo is not None else t.replace(tzinfo=UTC)).timestamp() * 1000
    if isinstance(t, str):
        return _to_ms(datetime.fromisoformat(t))
    return t


class FakeClock:
    """A clock that only moves when told to. ``start`` is epoch milliseconds, an ISO 8601 string or a ``datetime``
    (naive means UTC).

    ``sleep`` waits for ``advance()`` or ``set()`` to reach its due time; due sleepers wake in due-time order (ties in
    the order they started). ``sleep(0)`` returns at once. A cancelled sleeper is dropped."""

    __slots__ = ("_ms", "_seq", "_sleepers")

    def __init__(self, start: float | str | datetime = FAKE_EPOCH) -> None:
        self._ms = _to_ms(start)
        self._seq = 0
        self._sleepers: list[tuple[float, int, asyncio.Future[None]]] = []

    def now(self) -> float:
        """The current fake time in epoch milliseconds."""
        return self._ms

    @property
    def pending(self) -> int:
        """Sleepers still waiting, so a test can check a timer is armed before it advances."""
        return len(self._sleepers)

    async def sleep(self, ms: float) -> None:
        """Wait until this clock reaches ``now() + ms``."""
        check_sleep_ms(ms)
        if ms == 0:
            return
        entry = (self._ms + ms, self._seq, asyncio.get_running_loop().create_future())
        self._seq += 1
        self._sleepers.append(entry)
        try:
            await entry[2]
        finally:
            if entry in self._sleepers:
                self._sleepers.remove(entry)

    def advance(self, ms: float) -> Self:
        """Move forward by ``ms`` milliseconds, waking every sleeper now due. Raises ``ValueError`` for a negative
        or NaN step."""
        if not ms >= 0:
            raise ValueError("FakeClock.advance needs a non-negative number")
        self._ms += ms
        return self._wake()

    def set(self, to: float | str | datetime) -> Self:
        """Jump to an instant, waking every sleeper now due (a jump back wakes nothing)."""
        self._ms = _to_ms(to)
        return self._wake()

    def _wake(self) -> Self:
        due = sorted((s for s in self._sleepers if s[0] <= self._ms), key=lambda s: (s[0], s[1]))
        self._sleepers = [s for s in self._sleepers if s[0] > self._ms]
        for _, _, future in due:
            if not future.done():
                future.set_result(None)
        return self

    def __repr__(self) -> str:
        return f"FakeClock({iso_timestamp(self._ms)!r})"


class SequentialIds:
    """Readable ids with a counter per prefix: ``evt_1``, ``evt_2``, ``trj_1``."""

    __slots__ = ("_counters",)

    def __init__(self) -> None:
        self._counters: dict[str, int] = {}

    def next(self, prefix: str) -> str:
        """The next id for this prefix."""
        n = self._counters.get(prefix, 0) + 1
        self._counters[prefix] = n
        return f"{prefix}_{n}"


class CollectingSink:
    """A sink that keeps every event, and every span opening in ``started``. Also usable as a bare function."""

    __slots__ = ("events", "started")

    def __init__(self) -> None:
        self.events: list[Event] = []
        """Finished events, in order."""
        self.started: list[Event] = []
        """Events opened by spans (``start``), in order."""

    def emit(self, event: Event, /) -> None:
        """Keep a finished event."""
        self.events.append(event)

    def start(self, event: Event, /) -> None:
        """Keep a span opening."""
        self.started.append(event)

    def clear(self) -> None:
        """Forget everything collected."""
        self.events.clear()
        self.started.clear()

    def __call__(self, event: Event, /) -> None:
        self.emit(event)


def collect() -> CollectingSink:
    """A new ``CollectingSink``: ``with with_sink(sink := collect()): ...``."""
    return CollectingSink()


# ---------------------------------------------------------------- trajectory builder


def _plain(value: object) -> object:
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json", by_alias=True, exclude_unset=True)
    return value


def _error(error: str | ErrorInfo | Mapping[str, Any] | None) -> object:
    return {"type": "Error", "message": error} if isinstance(error, str) else _plain(error)


class TrajectoryBuilder:
    """Fluent, deterministic trajectories for tests: ids ``evt_1...``, ``trj_1``, a fixed ``started_at``, no latency
    unless set::

        trj = trajectory().agent("support").tool("issue_refund", args={"amount": 42.5}, result={"ok": True}).build()

    Events after ``agent()`` get it as ``parent_id`` until the next ``agent()``. Fields are keyword arguments and may be
    plain values or wire models (``usage=Usage(...)``).
    """

    __slots__ = ("_last_agent", "_n", "_t")

    def __init__(self) -> None:
        self._t: dict[str, Any] = {
            "$schema": TRAJECTORY_SCHEMA_URL,
            "id": "trj_1",
            "started_at": iso_timestamp(FAKE_EPOCH),
            "events": [],
        }
        self._n = 0
        self._last_agent: str | None = None

    def input(self, value: object) -> Self:
        """Set ``trajectory.input``."""
        self._t["input"] = _plain(value)
        return self

    def output(self, value: object) -> Self:
        """Set ``trajectory.output``."""
        self._t["output"] = _plain(value)
        return self

    def error(self, error: str | ErrorInfo | Mapping[str, Any]) -> Self:
        """Set ``trajectory.error``; a string becomes ``{"type": "Error", "message": ...}``."""
        self._t["error"] = _error(error)
        return self

    def latency(self, ms: float) -> Self:
        """Set ``trajectory.latency_ms``."""
        self._t["latency_ms"] = ms
        return self

    def attributes(self, attributes: Mapping[str, Any]) -> Self:
        """Set ``trajectory.attributes``."""
        self._t["attributes"] = dict(attributes)
        return self

    def event(self, event: Event | Mapping[str, Any]) -> Self:
        """Add any event as is. It gets the next ``evt_`` id unless it has one."""
        e = event.to_dict() if isinstance(event, BaseModel) else {k: _plain(v) for k, v in event.items()}
        if e.get("id") is None:
            self._n += 1
            e["id"] = f"evt_{self._n}"
        self._t["events"].append(e)
        return self

    def agent(self, name: str, **fields: Any) -> Self:  # noqa: ANN401 - any event field
        """An agent span. Later events get it as ``parent_id`` until the next ``agent()``."""
        self.event({"type": "agent", "name": name, **fields})
        self._last_agent = self._t["events"][-1]["id"]
        return self

    def model(self, model: str, **fields: Any) -> Self:  # noqa: ANN401 - any event field
        """A model call; ``usage`` may be a mapping or a ``Usage``."""
        return self._child({"type": "model_call", "model": model, **fields})

    def tool(
        self,
        name: str,
        *,
        error: str | ErrorInfo | Mapping[str, Any] | Missing | None = MISSING,
        **fields: Any,  # noqa: ANN401 - any event field
    ) -> Self:
        """A tool call; ``error`` may be a message string."""
        e: dict[str, Any] = {"type": "tool_call", "tool_name": name, **fields}
        if not isinstance(error, Missing):
            e["error"] = _error(error)
        return self._child(e)

    def message(
        self,
        role: Literal["system", "user", "assistant", "tool"],
        content: object,
        **fields: Any,  # noqa: ANN401 - any event field
    ) -> Self:
        """A conversational message."""
        return self._child({"type": "message", "role": role, "content": content, **fields})

    def approval(self, decision: Literal["allow", "deny", "ask"], **fields: Any) -> Self:  # noqa: ANN401
        """A HITL approval event."""
        return self._child({"type": "approval", "decision": decision, **fields})

    def skill_load(self, skill: str, **fields: Any) -> Self:  # noqa: ANN401 - any event field
        """A Context skill load."""
        return self._child({"type": "skill_load", "skill": skill, **fields})

    def handoff(self, to_agent: str, **fields: Any) -> Self:  # noqa: ANN401 - any event field
        """Control passed to another agent; ``from_agent`` is optional."""
        return self._child({"type": "handoff", "to_agent": to_agent, **fields})

    def build(self) -> Trajectory:
        """The trajectory, validated. The builder can keep going and build again."""
        return Trajectory.model_validate(copy.deepcopy(self._t))

    def _child(self, e: dict[str, Any]) -> Self:
        if self._last_agent is not None and "parent_id" not in e:
            e["parent_id"] = self._last_agent
        return self.event(e)


def trajectory() -> TrajectoryBuilder:
    """Start a trajectory builder: ``trajectory().tool("issue_refund", args=..., result=...).build()``."""
    return TrajectoryBuilder()


def normalize(trajectory: Trajectory) -> Trajectory:
    """Strip what varies between runs so trajectories can be snapshotted: drops ``started_at`` and ``latency_ms``,
    renumbers ids in order (``trj_1``, ``evt_1``...) and remaps ``parent_id`` and ``tool_call_id`` to match."""
    data = trajectory.to_dict()
    ids: dict[str, str] = {}
    for i, e in enumerate(data["events"]):
        if isinstance(e.get("id"), str):
            ids[e["id"]] = f"evt_{i + 1}"

    def remap(v: object) -> object:
        return ids.get(v, v) if isinstance(v, str) else v

    data.pop("started_at", None)
    data.pop("latency_ms", None)
    if "id" in data:
        data["id"] = "trj_1"
    events: list[dict[str, Any]] = []
    for e in data["events"]:
        c = {k: v for k, v in e.items() if k not in ("started_at", "latency_ms")}
        for key in ("id", "parent_id", "tool_call_id"):
            if key in c:
                c[key] = remap(c[key])
        events.append(c)
    data["events"] = events
    return Trajectory.model_validate(data)


# ---------------------------------------------------------------- fake tools


@dataclass(frozen=True, slots=True)
class FakeToolCall:
    """One call a fake tool received."""

    args: dict[str, Any]
    context: ToolContext


class FakeTool(Tool[R], Generic[R]):
    """A recorded tool whose behavior is scripted. Inspect ``.calls`` afterwards."""

    calls: list[FakeToolCall]
    """Every call, in order."""


@overload
def fake_tool(
    name: str,
    behavior: Callable[[dict[str, Any], ToolContext], Awaitable[R]],
    *,
    description: str | None = None,
    input_schema: Mapping[str, Any] | None = None,
) -> FakeTool[R]: ...
@overload
def fake_tool(
    name: str,
    behavior: Callable[[dict[str, Any], ToolContext], R],
    *,
    description: str | None = None,
    input_schema: Mapping[str, Any] | None = None,
) -> FakeTool[R]: ...
@overload
def fake_tool(
    name: str,
    behavior: Sequence[R | BaseException] = (),
    *,
    description: str | None = None,
    input_schema: Mapping[str, Any] | None = None,
) -> FakeTool[R]: ...
def fake_tool(
    name: str,
    behavior: Callable[[dict[str, Any], ToolContext], object] | Sequence[object] = (),
    *,
    description: str | None = None,
    input_schema: Mapping[str, Any] | None = None,
) -> FakeTool[Any]:
    """A fake tool. ``behavior`` is a function of ``(args, context)`` (sync or async), or a list of responses
    returned in order (an exception in the list is raised; dicts and lists are deep-copied). Running past the list
    raises ``ViewportError`` ``core.fake_exhausted``."""
    calls: list[FakeToolCall] = []
    position = 0

    async def respond(args: dict[str, Any], context: ToolContext) -> object:
        nonlocal position
        calls.append(FakeToolCall(args=args, context=context))
        if callable(behavior):
            out = behavior(args, context)
            return await out if inspect.isawaitable(out) else out
        if position >= len(behavior):
            raise ViewportError("core.fake_exhausted", f'fake tool "{name}" has no response for call {position + 1}')
        r = behavior[position]
        position += 1
        if isinstance(r, BaseException):
            raise r
        return copy.deepcopy(cast("object", r)) if isinstance(r, (dict, list)) else r

    fake: FakeTool[Any] = FakeTool(
        name=name,
        description=description,
        input_schema=dict(input_schema) if input_schema is not None else {"type": "object"},
        execute=respond,
    )
    fake.calls = calls
    return fake


# ---------------------------------------------------------------- crash conformance (FOUNDATIONS 12.3)


@dataclass(frozen=True, slots=True)
class CrashResult:
    """One scenario case: whether it passed, and one line per failed step or final expectation."""

    name: str
    passed: bool
    failures: tuple[str, ...]


class CrashAdapter(Protocol):
    """A package's durable boundaries for ``run_crash_scenarios``. ``reset`` empties the durable state,
    ``process(name)`` builds fresh in-memory objects over it, ``ops`` run steps (sync or async), and ``final``
    returns what a case's ``expect`` is matched against."""

    def reset(self) -> object: ...
    def process(self, name: str) -> object: ...
    @property
    def ops(self) -> Mapping[str, Callable[[Any, Mapping[str, Any]], object]]: ...
    def final(self) -> object: ...


async def run_crash_scenarios(doc: Mapping[str, Any], adapter: CrashAdapter) -> list[CrashResult]:
    """The shared crash-conformance harness, the twin of TypeScript's ``runCrashScenarios``. A scenario is data:
    steps run by named processes that share only durable state; switching to a new process name is a crash of the
    previous one. Step and case ``expect`` values are Matcher specs. Never raises for a scenario failure."""

    async def resolve(v: object) -> object:
        return await v if inspect.isawaitable(v) else v

    results: list[CrashResult] = []
    for case in doc["cases"]:
        failures: list[str] = []
        await resolve(adapter.reset())
        current: tuple[str, object] | None = None
        for i, step in enumerate(case["steps"]):
            name = step.get("process") or (current[0] if current else "A")
            if current is None or current[0] != name:
                current = (name, await resolve(adapter.process(name)))
            op = adapter.ops.get(step["do"])
            if op is None:
                failures.append(f"step {i} ({step['do']}): no such operation")
                break
            try:
                result = await resolve(op(current[1], step))
            except Exception as err:
                code = getattr(err, "code", None)
                shown = code if isinstance(code, str) else str(err)
                result = {"error": shown}
                # A throw is only a result when the step expected one; otherwise it is a failure, never swallowed.
                if "expect" not in step:
                    failures.append(f"step {i} ({step['do']} in {name}): threw {shown}")
            if "expect" in step:
                r = match(step["expect"], result)
                if not r.passed:
                    failures.append(f"step {i} ({step['do']} in {name}): {r.message}")
        if "expect" in case:
            if not hasattr(adapter, "final"):
                failures.append("final: the case has an expect but the adapter has no final()")
            else:
                r = match(case["expect"], await resolve(adapter.final()))
                if not r.passed:
                    failures.append(f"final: {r.message}")
        results.append(CrashResult(case["name"], not failures, tuple(failures)))
    return results
