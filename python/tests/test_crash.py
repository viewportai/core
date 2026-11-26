"""Core's own crash scenarios (spec/conformance/crash/store.yaml) through the shared harness; twin of crash.test.ts."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import pytest

from viewportai.core import ToolCallEvent
from viewportai.core.store import StoreSink, TrajectoryStore, jsonl, memory, read_trajectory, store_sink
from viewportai.core.testing import FakeClock, run_crash_scenarios
from viewportai.core.yaml import load_yaml

ROOT = Path(__file__).resolve().parents[2] / "spec" / "conformance" / "crash"


class _Process:
    sink: StoreSink | None = None


class StoreAdapter:
    """The store is the durable state; sinks live and die with their process."""

    def __init__(self, make: Callable[[], TrajectoryStore] = memory) -> None:
        self._make = make
        self.store: TrajectoryStore = make()
        self.clock = FakeClock()

    def reset(self) -> None:
        self.store = self._make()
        self.clock = FakeClock()

    def process(self, name: str) -> _Process:
        return _Process()

    @staticmethod
    def _tool(s: Mapping[str, Any]) -> ToolCallEvent:
        data: dict[str, Any] = {"id": s["id"], "tool_name": s["tool"]}
        if "error" in s:
            data["error"] = {"type": s["error"], "message": "failed"}
        return ToolCallEvent.model_validate(data)

    async def _open(self, p: _Process, s: Mapping[str, Any]) -> object:
        read: Any = self.store.read({"trajectory_id": "trj_1"})
        records: list[dict[str, Any]] = read[0]
        ordinal = sum(1 for r in records if r["kind"] == "segment")
        p.sink = store_sink(
            self.store, trajectory_id="trj_1", episode_id=s["episode"], clock=self.clock, ordinal=ordinal
        )
        self.clock.advance(1)
        return {"segment_id": p.sink.segment_id}

    def _start(self, p: _Process, s: Mapping[str, Any]) -> None:
        assert p.sink is not None
        p.sink.start(self._tool(s))

    def _event(self, p: _Process, s: Mapping[str, Any]) -> None:
        assert p.sink is not None
        p.sink.emit(self._tool(s))
        self.clock.advance(1)

    def _wait(self, kind: str) -> Any:
        def op(p: _Process, s: Mapping[str, Any]) -> None:
            assert p.sink is not None
            p.sink.emit({"type": kind, "id": s["id"], "wait_id": s["wait"]})  # type: ignore[arg-type]

        return op

    async def _end(self, p: _Process, s: Mapping[str, Any]) -> None:
        assert p.sink is not None
        if "output" in s:
            await p.sink.close(output=s["output"])
        else:
            await p.sink.close()

    def _advance(self, p: _Process, s: Mapping[str, Any]) -> None:
        self.clock.advance(s["ms"])

    @property
    def ops(self) -> Mapping[str, Any]:
        return {
            "open": self._open,
            "start": self._start,
            "event": self._event,
            "suspend": self._wait("suspend"),
            "resume": self._wait("resume"),
            "end": self._end,
            "advance": self._advance,
        }

    def final(self) -> object:
        return json.loads(json.dumps(read_trajectory(self.store, "trj_1").to_dict()))


def _cases() -> list[Any]:
    doc = load_yaml((ROOT / "store.yaml").read_text("utf-8")).value
    return [pytest.param(c, id=c["name"]) for c in doc["cases"]]


@pytest.mark.parametrize("case", _cases())
async def test_store_crash_scenario(case: dict[str, Any]) -> None:
    (result,) = await run_crash_scenarios({"cases": [case]}, StoreAdapter())
    assert result.failures == ()


@pytest.mark.parametrize("case", _cases())
async def test_store_crash_scenario_on_jsonl_files(case: dict[str, Any], tmp_path: Path) -> None:
    runs = 0

    def fresh() -> TrajectoryStore:
        nonlocal runs
        runs += 1
        return jsonl(tmp_path / f"run{runs}")  # every reset is a new, empty directory

    (result,) = await run_crash_scenarios({"cases": [case]}, StoreAdapter(fresh))
    assert result.failures == ()


async def test_harness_reports_unknown_ops_errors_and_mismatches() -> None:
    class Boom(Exception):
        code = "x.code"

    class Adapter:
        def reset(self) -> None: ...
        def process(self, name: str) -> object:
            return object()

        @property
        def ops(self) -> Mapping[str, Any]:
            def boom(p: object, s: object) -> object:
                raise Boom

            def one(p: object, s: object) -> object:
                return 1

            return {"boom": boom, "one": one}

        def final(self) -> object:
            return {"n": 2}

    results = await run_crash_scenarios(
        {
            "cases": [
                {"name": "unknown", "steps": [{"do": "nope"}]},
                {"name": "throws", "steps": [{"do": "boom", "expect": {"error": "x.code"}}]},
                {"name": "throws unexpectedly", "steps": [{"do": "boom"}]},
                {"name": "mismatch", "steps": [{"do": "one", "expect": 2}], "expect": {"n": 1}},
            ]
        },
        Adapter(),
    )
    assert [(r.name, r.passed, len(r.failures)) for r in results] == [
        ("unknown", False, 1),
        ("throws", True, 0),
        ("throws unexpectedly", False, 1),
        ("mismatch", False, 2),
    ]
