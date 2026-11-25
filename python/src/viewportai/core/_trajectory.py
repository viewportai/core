"""Reading trajectories: typed event filters, totals, budgets and error normalization. The twin of
``trajectory.ts``; ``Trajectory`` also offers the filters as methods (``trj.tool_calls()``)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final, Literal, TypeAlias, overload

from ._errors import SpecError, SpecIssue, ViewportError
from ._generated import Budget, ErrorInfo, ModelCallEvent, ToolCallEvent, Trajectory, Usage
from ._json import format_number, is_number
from ._path import format_path
from ._suggest import did_you_mean

if TYPE_CHECKING:
    from ._generated import (
        AgentEvent,
        ApprovalEvent,
        ContextAssemblyEvent,
        Event,
        HandoffEvent,
        MessageEvent,
        SkillLoadEvent,
        SkillUnloadEvent,
    )

__all__ = [
    "TRAJECTORY_SCHEMA_URL",
    "BudgetCheck",
    "BudgetKey",
    "TrajectorySummary",
    "check_budget",
    "events_of",
    "model_calls",
    "summarize",
    "to_error_info",
    "tool_calls",
]

TRAJECTORY_SCHEMA_URL: Final = "https://getviewport.com/schemas/trajectory/v1.json"
"""Written as ``$schema`` on every trajectory core produces."""


def _as_trajectory(trajectory: Trajectory | Mapping[str, Any]) -> Trajectory:
    return trajectory if isinstance(trajectory, Trajectory) else Trajectory.model_validate(trajectory)


@overload
def events_of(trajectory: Trajectory, type: Literal["agent"]) -> list[AgentEvent]: ...  # pyright: ignore[reportOverlappingOverload]  # list is invariant; the literal overloads narrow the str one
@overload
def events_of(trajectory: Trajectory, type: Literal["model_call"]) -> list[ModelCallEvent]: ...
@overload
def events_of(trajectory: Trajectory, type: Literal["tool_call"]) -> list[ToolCallEvent]: ...
@overload
def events_of(trajectory: Trajectory, type: Literal["approval"]) -> list[ApprovalEvent]: ...
@overload
def events_of(trajectory: Trajectory, type: Literal["skill_load"]) -> list[SkillLoadEvent]: ...
@overload
def events_of(trajectory: Trajectory, type: Literal["skill_unload"]) -> list[SkillUnloadEvent]: ...
@overload
def events_of(trajectory: Trajectory, type: Literal["context_assembly"]) -> list[ContextAssemblyEvent]: ...
@overload
def events_of(trajectory: Trajectory, type: Literal["handoff"]) -> list[HandoffEvent]: ...
@overload
def events_of(trajectory: Trajectory, type: Literal["message"]) -> list[MessageEvent]: ...
@overload
def events_of(trajectory: Trajectory, type: str) -> list[Event]: ...
def events_of(trajectory: Trajectory, type: str) -> list[Any]:
    """Events of one ``type``, in order, typed by the event model for known types."""
    return trajectory.events_of(type)


def tool_calls(trajectory: Trajectory, name: str | None = None) -> list[ToolCallEvent]:
    """Tool calls, optionally only those to ``name``."""
    return trajectory.tool_calls(name)


def model_calls(trajectory: Trajectory) -> list[ModelCallEvent]:
    """Model calls (round trips)."""
    return trajectory.model_calls()


def to_error_info(error: object) -> ErrorInfo:
    """Normalize anything raised into ``ErrorInfo(type, message)``. A ``ViewportError`` reports its code as the type,
    any other exception its class name; a non-exception becomes ``type="Error"``."""
    try:
        if isinstance(error, ViewportError):
            return ErrorInfo(type=error.code, message=error.message)
        if isinstance(error, BaseException):
            return ErrorInfo(type=type(error).__name__, message=str(error))
        return ErrorInfo(type="Error", message=str(error))
    except Exception:
        # A hostile error (a raising __str__) must never replace the error being recorded.
        return ErrorInfo(type=type(error).__name__, message="error could not be described")


@dataclass(frozen=True, slots=True)
class TrajectorySummary:
    """Totals over a trajectory, keyed like ``Budget`` so ``check_budget`` can read it directly."""

    model_calls: int = 0
    tool_calls: int = 0
    tool_errors: int = 0
    """Tool calls whose ``error`` is set."""
    tokens: int = 0
    """``input_tokens + output_tokens``."""
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    reasoning_tokens: int = 0
    cost_usd: float | None = None
    """Sum of reported costs. ``None`` when any model call has no ``usage.cost_usd`` (price it, then compare)."""
    unpriced_model_calls: int = 0
    """Model calls with no reported cost."""
    latency_ms: float | None = None
    """``trajectory.latency_ms``, else the sum of top-level event latencies, else ``None``."""

    def to_dict(self) -> dict[str, int | float]:
        """The JSON shape TypeScript produces: ``cost_usd`` and ``latency_ms`` are omitted when ``None``."""
        out: dict[str, int | float] = {
            "model_calls": self.model_calls,
            "tool_calls": self.tool_calls,
            "tool_errors": self.tool_errors,
            "tokens": self.tokens,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cache_read_tokens": self.cache_read_tokens,
            "cache_write_tokens": self.cache_write_tokens,
            "reasoning_tokens": self.reasoning_tokens,
            "unpriced_model_calls": self.unpriced_model_calls,
        }
        if self.cost_usd is not None:
            out["cost_usd"] = self.cost_usd
        if self.latency_ms is not None:
            out["latency_ms"] = self.latency_ms
        return out


def _is_top_level(event: Event) -> bool:
    # TypeScript tests `parent_id === undefined`: an explicit null parent is not top-level (null is not missing).
    return event.parent_id is None and "parent_id" not in event.model_fields_set


def summarize(trajectory: Trajectory | Mapping[str, Any]) -> TrajectorySummary:
    """Count model and tool calls, sum token usage and cost, and work out the latency. A mapping is validated as a
    ``Trajectory`` first."""
    trj = _as_trajectory(trajectory)
    model = tools = tool_errors = unpriced = 0
    input_tokens = output_tokens = cache_read = cache_write = reasoning = 0
    cost: float = 0
    top_latency: float | None = None
    for e in trj.events:
        if _is_top_level(e) and is_number(e.latency_ms):
            top_latency = (top_latency or 0) + (e.latency_ms or 0)
        if isinstance(e, ModelCallEvent):
            model += 1
            u = e.usage if e.usage is not None else Usage()
            input_tokens += u.input_tokens or 0
            output_tokens += u.output_tokens or 0
            cache_read += u.cache_read_tokens or 0
            cache_write += u.cache_write_tokens or 0
            reasoning += u.reasoning_tokens or 0
            if is_number(u.cost_usd):
                cost += u.cost_usd or 0
            else:
                unpriced += 1
        elif isinstance(e, ToolCallEvent):
            tools += 1
            if e.error is not None:
                tool_errors += 1
    latency = trj.latency_ms if is_number(trj.latency_ms) else top_latency
    return TrajectorySummary(
        model_calls=model,
        tool_calls=tools,
        tool_errors=tool_errors,
        tokens=input_tokens + output_tokens,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_read_tokens=cache_read,
        cache_write_tokens=cache_write,
        reasoning_tokens=reasoning,
        cost_usd=cost if unpriced == 0 else None,
        unpriced_model_calls=unpriced,
        latency_ms=latency,
    )


BudgetKey: TypeAlias = Literal["tokens", "input_tokens", "output_tokens", "cost_usd", "latency_ms"]
"""A Budget field."""

_BUDGET_KEYS: Final[tuple[BudgetKey, ...]] = ("tokens", "input_tokens", "output_tokens", "cost_usd", "latency_ms")


@dataclass(frozen=True, slots=True)
class BudgetCheck:
    """One budget limit compared to its measurement."""

    key: BudgetKey
    limit: int | float
    passed: bool
    message: str
    """``812 <= 1000``, ``1240 exceeds 1000``, or ``not measured``."""
    actual: int | float | None = None
    """``None`` when the summary has no measurement (e.g. unpriced cost)."""

    def to_dict(self) -> dict[str, object]:
        """The JSON shape TypeScript produces: ``actual`` is omitted when ``None``."""
        out: dict[str, object] = {"key": self.key, "limit": self.limit}
        if self.actual is not None:
            out["actual"] = self.actual
        out["passed"] = self.passed
        out["message"] = self.message
        return out


def check_budget(
    budget: Budget | Mapping[str, int | float | None],
    actuals: TrajectorySummary | Mapping[str, int | float | None],
) -> list[BudgetCheck]:
    """One check per budget key that is set, in a fixed order (tokens, input_tokens, output_tokens, cost_usd,
    latency_ms). Unmeasured actuals fail. Pass ``summarize(trajectory)`` or any mapping of measurements.

    An unknown budget key raises ``SpecError`` (``core.spec_invalid``): a typo like ``token`` would otherwise check
    nothing and pass."""
    limits: Mapping[str, int | float | None] = budget.to_dict() if isinstance(budget, Budget) else budget
    unknown = [k for k in limits if k not in _BUDGET_KEYS]
    if unknown:
        raise SpecError(
            [
                SpecIssue(
                    path=format_path([k]),
                    code="unknown_key",
                    message="unknown key",
                    suggestion=did_you_mean(k, _BUDGET_KEYS),
                )
                for k in unknown
            ],
            subject="budget",
        )
    measured: Mapping[str, int | float | None] = (
        actuals.to_dict() if isinstance(actuals, TrajectorySummary) else actuals
    )
    out: list[BudgetCheck] = []
    for key in _BUDGET_KEYS:
        limit = limits.get(key)
        if limit is None:
            continue
        actual = measured.get(key)
        if actual is None:
            out.append(BudgetCheck(key=key, limit=limit, passed=False, message="not measured"))
        elif actual <= limit:
            message = f"{format_number(actual)} <= {format_number(limit)}"
            out.append(BudgetCheck(key=key, limit=limit, actual=actual, passed=True, message=message))
        else:
            message = f"{format_number(actual)} exceeds {format_number(limit)}"
            out.append(BudgetCheck(key=key, limit=limit, actual=actual, passed=False, message=message))
    return out
