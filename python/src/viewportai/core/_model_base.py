"""Base classes for the generated wire models in ``_generated.py``.

Every wire shape is a pydantic model that serializes by alias and keeps "null is not missing" (FOUNDATIONS 2.5):
``to_dict()`` emits exactly the fields that were read or set, so an explicit ``None`` survives a round trip and an
untouched default never appears. Unknown fields and unknown event types are kept as they came.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Literal, Self, cast, overload

from pydantic import BaseModel, ValidationError

from ._json import parse_json, stable_json

if TYPE_CHECKING:
    from collections.abc import Mapping

    from ._generated import (
        AgentEvent,
        ApprovalEvent,
        ContextAssemblyEvent,
        Event,
        HandoffEvent,
        MessageEvent,
        ModelCallEvent,
        SkillLoadEvent,
        SkillUnloadEvent,
        ToolCallEvent,
    )
    from ._trajectory import TrajectorySummary

__all__ = ["EventMethods", "TrajectoryMethods", "WireModel"]


class WireModel(BaseModel):
    """A JSON wire shape: dumps by alias, omits what was never set, and round trips unknown fields."""

    def to_dict(self) -> dict[str, Any]:
        """The JSON object: aliases (``$schema``), only fields that were set, explicit ``None`` kept."""
        return self.model_dump(mode="json", by_alias=True, exclude_unset=True)

    def to_json(self, *, indent: int | None = None) -> str:
        """Deterministic JSON text (keys sorted, ECMAScript number printing), compact or with ``indent`` spaces."""
        return stable_json(self.to_dict(), indent=indent)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Self:
        """Validate a JSON object (aliases such as ``$schema`` accepted). Raises ``pydantic.ValidationError``."""
        return cls.model_validate(data)

    @classmethod
    def from_json(cls, text: str) -> Self:
        """Parse and validate JSON text. Invalid JSON, including NaN and Infinity (which JavaScript rejects and
        pydantic's parser accepts), raises ``pydantic.ValidationError`` with a ``json_invalid`` error."""
        ok, value = parse_json(text)
        if not ok:
            raise ValidationError.from_exception_data(
                cls.__name__,
                [{"type": "json_invalid", "loc": (), "input": text, "ctx": {"error": "not strict JSON"}}],
                input_type="json",
            )
        return cls.model_validate(value)


class EventMethods(WireModel):
    """Behavior shared by every event model. The ``type`` discriminator is always part of the dump, even when the
    event was built in code and ``type`` came from its default."""

    def model_post_init(self, context: object, /) -> None:
        """Mark ``type`` as set so ``to_dict()`` always carries the discriminator."""
        self.__pydantic_fields_set__.add("type")
        super().model_post_init(context)


class TrajectoryMethods(WireModel):
    """Reading helpers on ``Trajectory``: typed event filters and totals."""

    if TYPE_CHECKING:
        events: list[Event]

    def tool_calls(self, name: str | None = None) -> list[ToolCallEvent]:
        """Tool call events in order, optionally only those to ``name``."""
        calls = self.events_of("tool_call")
        return calls if name is None else [c for c in calls if c.tool_name == name]

    def model_calls(self) -> list[ModelCallEvent]:
        """Model call events (round trips) in order."""
        return self.events_of("model_call")

    @overload
    def events_of(self, type: Literal["agent"]) -> list[AgentEvent]: ...  # pyright: ignore[reportOverlappingOverload]  # list is invariant; the literal overloads narrow the str one
    @overload
    def events_of(self, type: Literal["model_call"]) -> list[ModelCallEvent]: ...
    @overload
    def events_of(self, type: Literal["tool_call"]) -> list[ToolCallEvent]: ...
    @overload
    def events_of(self, type: Literal["approval"]) -> list[ApprovalEvent]: ...
    @overload
    def events_of(self, type: Literal["skill_load"]) -> list[SkillLoadEvent]: ...
    @overload
    def events_of(self, type: Literal["skill_unload"]) -> list[SkillUnloadEvent]: ...
    @overload
    def events_of(self, type: Literal["context_assembly"]) -> list[ContextAssemblyEvent]: ...
    @overload
    def events_of(self, type: Literal["handoff"]) -> list[HandoffEvent]: ...
    @overload
    def events_of(self, type: Literal["message"]) -> list[MessageEvent]: ...
    @overload
    def events_of(self, type: str) -> list[Event]: ...
    def events_of(self, type: str) -> list[Any]:
        """Events of one ``type``, in order, typed by the event model for known types."""
        return [e for e in self.events if e.type == type]

    def summarize(self) -> TrajectorySummary:
        """Totals over this trajectory (see ``summarize``)."""
        from ._trajectory import summarize  # noqa: PLC0415 - _trajectory imports the generated models

        return summarize(cast("Any", self))
