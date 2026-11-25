"""Twin of ts/test/store.test.ts: the store contract, the jsonl file rules, durable_trace / durable_step /
read_trajectory, and the stitch rules. The shared vectors run in test_conformance.py."""

from __future__ import annotations

import logging
import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from viewportai.core import ViewportError, emit, span, with_sink
from viewportai.core.store import (
    SeededIds,
    TrajectoryKey,
    TrajectoryStore,
    aread_trajectory,
    durable_step,
    durable_trace,
    jsonl,
    log_order,
    memory,
    read_trajectory,
    stitch,
    store_sink,
)
from viewportai.core.testing import FakeClock

FIXTURE = Path(__file__).parent / "fixtures" / "durable_workflow.py"
SRC = Path(__file__).resolve().parents[1] / "src"


def say(content: str) -> None:
    emit({"type": "message", "role": "assistant", "content": content})


def contents(events: Any) -> list[Any]:
    return [getattr(e, "content", None) or getattr(e, "tool_name", None) for e in events]


class AsyncStore:
    """Wraps a store so every method returns an awaitable, like a database client."""

    def __init__(self, inner: TrajectoryStore, fail: bool = False) -> None:
        self.inner = inner
        self.fail = fail

    async def append(self, key: Any, records: Any) -> None:
        if self.fail:
            raise OSError("db down")
        self.inner.append(key, records)

    async def read(self, key: Any, *, after: str | None = None) -> Any:
        return self.inner.read(key, after=after)

    async def list(self, **kw: Any) -> Any:
        return self.inner.list(**kw)

    async def delete(self, key: Any) -> None:
        self.inner.delete(key)


def seg(segment_id: str, started_at: str, **extra: Any) -> dict[str, Any]:
    return {
        "trajectory_id": "trj_1",
        "segment_id": segment_id,
        "seq": 0,
        "kind": "segment",
        "started_at": started_at,
        **extra,
    }


def ev(segment_id: str, seq: int, event_id: str) -> dict[str, Any]:
    return {
        "trajectory_id": "trj_1",
        "segment_id": segment_id,
        "seq": seq,
        "kind": "event",
        "event": {"type": "message", "id": event_id, "role": "assistant", "content": event_id},
    }


@pytest.fixture(params=["memory", "jsonl"])
def make_store(request: pytest.FixtureRequest, tmp_path: Path) -> Callable[[], TrajectoryStore]:
    return memory if request.param == "memory" else (lambda: jsonl(tmp_path / "s"))


def test_store_contract(make_store: Callable[[], TrajectoryStore]) -> None:
    store: Any = make_store()
    key: TrajectoryKey = {"tenant": "acme", "trajectory_id": "trj_1"}
    store.append(key, [seg("seg_b", "2026-01-01T00:00:01.000Z", tenant="acme"), ev("seg_b", 1, "evt_b")])
    store.append(
        key, [seg("seg_a", "2026-01-01T00:00:00.000Z", tenant="acme"), ev("seg_a", 1, "evt_a"), ev("seg_a", 1, "evt_a")]
    )
    records, cursor = store.read(key)
    assert [f"{r['segment_id']}:{r['seq']}" for r in records] == ["seg_a:0", "seg_a:1", "seg_b:0", "seg_b:1"]
    store.append(key, [ev("seg_b", 2, "evt_c")])
    nxt, _ = store.read(key, after=cursor)
    assert [f"{r['segment_id']}:{r['seq']}" for r in nxt] == ["seg_b:2"]
    assert [s["trajectory_id"] for s in store.list(tenant="acme")] == ["trj_1"]
    assert store.list(tenant="globex") == []
    assert store.list(tenant="acme", before="2026-01-01T00:00:00.000Z") == []
    assert len(store.list(limit=0)) == 0
    with pytest.raises(ViewportError) as info:
        store.append({"tenant": "globex", "trajectory_id": "trj_1"}, [seg("seg_x", "2026-01-01T00:00:02.000Z")])
    assert info.value.code == "core.tenant_mismatch"
    store.delete(key)
    assert store.read(key)[0] == []
    store.delete(key)


def test_list_orders_newest_first_and_skips_empty(make_store: Callable[[], TrajectoryStore]) -> None:
    store: Any = make_store()
    store.append({"trajectory_id": "trj_old"}, [{**seg("s1", "2026-01-01T00:00:00.000Z"), "trajectory_id": "trj_old"}])
    store.append({"trajectory_id": "trj_new"}, [{**seg("s2", "2026-02-01T00:00:00.000Z"), "trajectory_id": "trj_new"}])
    store.append({"trajectory_id": "trj_none"}, [])
    assert [s["trajectory_id"] for s in store.list()] == ["trj_new", "trj_old"]
    assert [s["trajectory_id"] for s in store.list(limit=1)] == ["trj_new"]
    assert store.list()[0]["status"] == "running"
    assert "tenant" not in store.list()[0]


def test_bad_cursor_is_refused(make_store: Callable[[], TrajectoryStore]) -> None:
    store: Any = make_store()
    for bad in ("{nope", "[1]"):
        with pytest.raises(ViewportError, match="cursor"):
            store.read({"trajectory_id": "trj_1"}, after=bad)


def test_cursor_is_compact_json_in_insertion_order() -> None:
    store = memory()
    key: TrajectoryKey = {"trajectory_id": "trj_1"}
    store.append(key, [seg("seg_b", "2026-01-01T00:00:01.000Z"), seg("seg_a", "2026-01-01T00:00:00.000Z")])
    assert store.read(key)[1] == '{"seg_a":0,"seg_b":0}'
    assert log_order([ev("zz", 0, "x"), seg("seg_a", "2026-01-01T00:00:00.000Z")])[0]["segment_id"] == "seg_a"


def test_jsonl_layout_and_record_text(tmp_path: Path) -> None:
    store = jsonl(tmp_path, fsync=True)
    record = {**seg("seg_a", "2026-01-01T00:00:00.000Z", tenant="acme"), "input": {"n": 2.0, "t": "é", "z": [1, None]}}
    store.append({"tenant": "acme", "trajectory_id": "trj_1"}, [record])
    text = (tmp_path / "acme" / "trj_1" / "seg_a.records.jsonl").read_text("utf-8")
    assert text == (
        '{"trajectory_id":"trj_1","segment_id":"seg_a","seq":0,"kind":"segment",'
        '"started_at":"2026-01-01T00:00:00.000Z","tenant":"acme","input":{"n":2,"t":"é","z":[1,null]}}\n'
    )
    other = jsonl(tmp_path)  # a new process: resumes from the file, never rewrites a written seq
    other.append({"tenant": "acme", "trajectory_id": "trj_1"}, [record])
    assert (tmp_path / "acme" / "trj_1" / "seg_a.records.jsonl").read_text("utf-8") == text
    assert (tmp_path / "acme" / "trj_1").is_dir()
    store.delete({"tenant": "acme", "trajectory_id": "trj_1"})
    store.append({"tenant": "acme", "trajectory_id": "trj_1"}, [record])  # after a delete the segment is writable again
    assert len(store.read({"tenant": "acme", "trajectory_id": "trj_1"})[0]) == 1
    assert store.list(tenant="acme")[0].get("tenant") == "acme"
    with pytest.raises(ViewportError, match="another tenant"):
        store.append({"tenant": "globex", "trajectory_id": "trj_1"}, [])


def test_jsonl_integer_like_keys_follow_javascript_order(tmp_path: Path) -> None:
    store = jsonl(tmp_path)
    key: TrajectoryKey = {"trajectory_id": "trj_1"}
    store.append(key, [{**seg("seg_a", "2026-01-01T00:00:00.000Z"), "input": {"b": 1, "2": 2, "1": 3}}])
    assert '"input":{"1":3,"2":2,"b":1}' in (tmp_path / "_" / "trj_1" / "seg_a.records.jsonl").read_text()
    assert store.list() == [] or store.list()[0]["trajectory_id"] == "trj_1"


def test_jsonl_ignores_a_torn_final_line_and_refuses_a_bad_line_elsewhere(tmp_path: Path) -> None:
    store = jsonl(tmp_path)
    key: TrajectoryKey = {"trajectory_id": "trj_1"}
    store.append(key, [seg("seg_a", "2026-01-01T00:00:00.000Z")])
    file = tmp_path / "_" / "trj_1" / "seg_a.records.jsonl"
    file.write_text(file.read_text() + '{"trajectory_id":"trj_1","seg', encoding="utf-8")
    assert len(store.read(key)[0]) == 1
    file.write_text("not json\n" + file.read_text(), encoding="utf-8")
    with pytest.raises(ViewportError, match="not a JSON record"):
        store.read(key)
    with pytest.raises(ViewportError) as info:
        jsonl(tmp_path).append({"trajectory_id": "../escape"}, [])
    assert info.value.code == "core.store_invalid"
    for bad in ("a/b", "", "x" * 201, "a\n", "."):
        with pytest.raises(ViewportError):
            jsonl(tmp_path).append({"trajectory_id": bad}, [])
    with pytest.raises(ViewportError):
        jsonl(tmp_path).list(tenant="bad/tenant")
    assert jsonl(tmp_path / "missing").list() == []
    assert jsonl(tmp_path / "missing").read(key)[0] == []


def test_jsonl_unserializable_record(tmp_path: Path) -> None:
    with pytest.raises(ViewportError, match="not JSON"):
        jsonl(tmp_path).append(
            {"trajectory_id": "trj_1"}, [{**seg("s", "2026-01-01T00:00:00.000Z"), "input": object()}]
        )


def test_seeded_ids_are_deterministic() -> None:
    assert SeededIds("a").next("evt") == SeededIds("a").next("evt")
    assert SeededIds("a").next("evt") != SeededIds("b").next("evt")


async def test_durable_trace_stitches_episodes_and_marks_interrupted_spans() -> None:
    store = memory()
    clock = FakeClock()
    opts: dict[str, Any] = {"store": store, "trajectory_id": "trj_1", "tenant": "acme", "clock": clock}
    async with durable_trace(**opts, episode_id="ep_1", input="book a cut") as t1:
        say("hi")
        clock.advance(1000)
        t1.output = "asked"
    # Episode 2 crashes mid-step: its tool span never finishes and its segment never ends.
    crashed = store_sink(store, trajectory_id="trj_1", episode_id="ep_2", tenant="acme", clock=clock)
    crashed.start({"type": "tool_call", "id": "evt_x", "tool_name": "charge", "started_at": "2026-01-01T00:00:01.000Z"})
    clock.advance(5000)
    async with durable_trace(**opts, episode_id="ep_2") as t2:
        async with durable_step("wf:charge"), span({"type": "tool_call", "tool_name": "charge"}):
            pass
        t2.output = "booked"
    t = read_trajectory(store, "trj_1", tenant="acme")
    assert t.input == "book a cut"
    assert t.output == "booked"
    assert t.tenant == "acme"
    assert t.id == "trj_1"
    attrs = t.attributes
    assert attrs is not None
    assert attrs["status"] == "completed"
    assert [(e["id"], e["status"], [s["status"] for s in e["segments"]]) for e in attrs["episodes"]] == [
        ("ep_1", "completed", ["ended"]),
        ("ep_2", "completed", ["interrupted", "ended"]),
    ]
    assert "recovery_of" in attrs["episodes"][1]["segments"][1]
    assert [(e.type, e.to_dict()["episode_id"], e.to_dict().get("error", {}).get("type")) for e in t.events] == [
        ("message", "ep_1", None),
        ("tool_call", "ep_2", None),
        ("tool_call", "ep_2", "core.interrupted"),
    ]
    assert t1.trajectory.id == "trj_1"


def test_sync_durable_trace_and_step_work_too() -> None:
    store = memory()
    with durable_trace(store=store, trajectory_id="trj_1", input="in") as t:
        with durable_step("wf:a"):
            say("one")
        t.output = None
    done = read_trajectory(store, "trj_1")
    assert done.to_dict()["output"] is None
    assert done.input == "in"
    assert contents(done.events) == ["one"]
    assert done.events[0].id == SeededIds("wf:a").next("evt")


def test_error_is_recorded_and_propagates() -> None:
    store = memory()

    def body() -> None:
        with durable_trace(store=store, trajectory_id="trj_1"):
            raise ValueError("boom")

    with pytest.raises(ValueError, match="boom"):
        body()
    t = read_trajectory(store, "trj_1")
    assert t.error is not None
    assert (t.error.type, t.error.message) == ("ValueError", "boom")
    assert (t.attributes or {})["status"] == "failed"


def test_exclusive_refuses_an_existing_trajectory() -> None:
    store = memory()
    with durable_trace(store=store, trajectory_id="trj_1"):
        pass
    with (
        pytest.raises(ViewportError, match="already has records") as info,
        durable_trace(store=store, trajectory_id="trj_1", exclusive=True),
    ):
        pass
    assert info.value.code == "core.trajectory_exists"
    with durable_trace(store=store, trajectory_id="trj_2", exclusive=True):
        pass


def test_a_durable_trace_is_entered_once() -> None:
    cm = durable_trace(store=memory(), trajectory_id="trj_1")
    with cm:
        pass
    with pytest.raises(RuntimeError, match="once"), cm:
        pass


def test_a_nested_trace_of_another_tenant_fails_to_open_and_its_segment_still_ends() -> None:
    inner_store = memory()

    def body() -> None:
        with (
            durable_trace(store=memory(), trajectory_id="trj_3", tenant="acme"),
            durable_trace(store=inner_store, trajectory_id="trj_4", tenant="globex"),
        ):
            pass

    with pytest.raises(ViewportError, match="tenant"):
        body()
    assert read_trajectory(inner_store, "trj_4", tenant="globex").error is not None


def test_read_trajectory_not_found() -> None:
    with pytest.raises(ViewportError) as info:
        read_trajectory(memory(), "trj_none")
    assert info.value.code == "core.trajectory_not_found"


def test_store_sink_never_writes_another_tenants_events(caplog: pytest.LogCaptureFixture) -> None:
    store = memory()
    sink = store_sink(store, trajectory_id="trj_1", tenant="acme", clock=FakeClock())
    with caplog.at_level(logging.ERROR, logger="viewportai.core"), with_sink(sink):
        emit({"type": "message", "role": "user", "content": "mine", "tenant": "acme"})
        emit({"type": "message", "role": "user", "content": "theirs", "tenant": "globex"})
    assert any("globex" in m for m in caplog.messages)
    records = store.read({"tenant": "acme", "trajectory_id": "trj_1"})[0]
    assert [r["event"]["content"] for r in records if r["kind"] == "event"] == ["mine"]
    assert [r["seq"] for r in records] == [0, 1]  # the refused event used no seq


def test_store_sink_stamps_started_at_and_episode_and_redacts() -> None:
    store = memory()
    clock = FakeClock()

    def redact(r: dict[str, Any]) -> dict[str, Any]:
        if r["kind"] == "event":
            r["event"]["content"] = "***"
        return r

    sink = store_sink(
        store, trajectory_id="trj_1", episode_id="ep_1", clock=clock, redact=redact, input={"q": 1}, attributes={"a": 1}
    )
    clock.advance(2500)
    with with_sink(sink):
        say("secret")
        emit({"type": "message", "role": "user", "content": "x", "started_at": "2026-01-01T00:00:00.000Z"})
    records = store.read({"trajectory_id": "trj_1"})[0]
    first, second = records[1]["event"], records[2]["event"]
    assert first["started_at"] == "2026-01-01T00:00:02.500Z"
    assert second["started_at"] == "2026-01-01T00:00:00.000Z"
    assert first["episode_id"] == "ep_1"
    assert first["content"] == "***"
    assert records[0]["input"] == {"q": 1}
    assert records[0]["attributes"] == {"a": 1}


async def test_async_store_end_to_end() -> None:
    inner = memory()
    store = AsyncStore(inner)
    async with durable_trace(store=store, trajectory_id="trj_1", exclusive=True, tenant="acme") as t:
        async with durable_step("wf:a"):
            say("one")
        t.output = "ok"
    got = await aread_trajectory(store, "trj_1", tenant="acme")
    assert got.output == "ok"
    assert contents(got.events) == ["one"]
    with pytest.raises(ViewportError, match="already has records"):
        async with durable_trace(store=store, trajectory_id="trj_1", tenant="acme", exclusive=True):
            pass
    with pytest.raises(ViewportError):
        await aread_trajectory(store, "nope")
    # no event loop is running in a plain function, so the sync helpers can wait for an async store
    assert await store.list()
    assert await store.list(tenant="acme")
    await store.delete({"tenant": "acme", "trajectory_id": "trj_1"})


def test_async_store_from_sync_code_without_a_loop() -> None:
    store = AsyncStore(memory())
    with durable_trace(store=store, trajectory_id="trj_1", exclusive=True) as t:
        with durable_step("wf:a"):
            say("one")
        t.output = "ok"
    assert read_trajectory(store, "trj_1").output == "ok"


async def test_sync_helpers_refuse_an_async_store_inside_a_running_loop() -> None:
    store = AsyncStore(memory())
    with pytest.raises(RuntimeError, match="async"):
        read_trajectory(store, "trj_1")
    with pytest.raises(RuntimeError, match="async"), durable_trace(store=store, trajectory_id="trj_1", exclusive=True):
        pass
    with pytest.raises(RuntimeError, match="async"), durable_trace(store=store, trajectory_id="trj_2"):
        pass


async def test_an_append_failure_surfaces_on_flush_and_close() -> None:
    store = AsyncStore(memory(), fail=True)
    sink = store_sink(store, trajectory_id="trj_1")
    with pytest.raises(OSError, match="db down"):
        await sink.flush()
    with pytest.raises(OSError, match="db down"):
        await sink.close(output="x", error=ValueError("e"))
    with pytest.raises(OSError, match="db down"):
        async with durable_trace(store=store, trajectory_id="trj_2"):
            pass
    sync_fail = store_sink(AsyncStore(memory(), fail=True), trajectory_id="trj_3")
    with pytest.raises(OSError, match="db down"):
        await sync_fail.flush()
    with pytest.raises(OSError, match="db down"):
        sync_fail.flush_sync()


def test_durable_step_flushes_other_sinks_and_ignores_plain_ones() -> None:
    flushed: list[int] = []

    class Buffered:
        def emit(self, event: object) -> None:
            pass

        def flush(self) -> None:
            flushed.append(1)

    with with_sink(Buffered()), with_sink(lambda e: None), durable_step("k"):
        pass
    assert flushed == [1]


async def test_durable_step_flushes_async_sinks() -> None:
    flushed: list[int] = []

    class Buffered:
        def emit(self, event: object) -> None:
            pass

        async def flush(self) -> None:
            flushed.append(1)

    async with with_sink(Buffered()), durable_step("k"):
        pass
    assert flushed == [1]


# ---------------------------------------------------------------- stitch rules


def test_stitch_conflict_keeps_both() -> None:
    base = {"trajectory_id": "t", "segment_id": "s"}
    t = stitch(
        [
            {**base, "seq": 0, "kind": "segment", "started_at": "2026-01-01T00:00:00.000Z"},
            {**base, "seq": 1, "kind": "event", "event": {"type": "tool_call", "id": "evt_1", "tool_name": "a"}},
            {
                **base,
                "seq": 2,
                "kind": "event",
                "event": {"type": "message", "id": "evt_1", "role": "user", "content": ""},
            },
            {**base, "seq": 3, "kind": "end", "ended_at": "2026-01-01T00:00:01.000Z"},
        ]
    )
    assert len(t.events) == 2
    assert (t.attributes or {})["diagnostics"] == [{"code": "core.id_conflict", "id": "evt_1"}]


def test_stitch_suspend_without_resume_and_waited_ms() -> None:
    base = {"trajectory_id": "t", "segment_id": "s"}
    opened = {**base, "seq": 0, "kind": "segment", "started_at": "2026-01-01T00:00:00.000Z"}
    suspend = {
        **base,
        "seq": 1,
        "kind": "event",
        "event": {"type": "suspend", "id": "e1", "wait_id": "apr_1", "started_at": "2026-01-01T00:00:00.000Z"},
    }
    assert (stitch([opened, suspend]).attributes or {})["status"] == "suspended"
    resume = {
        **base,
        "seq": 2,
        "kind": "event",
        "event": {"type": "resume", "id": "e2", "wait_id": "apr_1", "started_at": "2026-01-02T00:00:00.000Z"},
    }
    t = stitch([opened, suspend, resume])
    assert t.events[1].to_dict()["waited_ms"] == 86_400_000
    assert (t.attributes or {})["status"] == "running"


def test_stitch_does_not_modify_its_input_and_handles_odd_records() -> None:
    records = [
        seg("s", "2026-01-01T00:00:00.000Z", episode_id=None, tenant="acme", input=None, attributes={"k": 1}),
        {
            "trajectory_id": "trj_1",
            "segment_id": "s",
            "seq": 1,
            "kind": "start",
            "event": {"type": "tool_call", "id": "a", "tool_name": "t"},
        },
        ev("s", 2, "m"),
        {**ev("s", 3, "m"), "event": {"type": "message", "id": "m", "role": "assistant", "content": "again"}},
        {
            "trajectory_id": "trj_1",
            "segment_id": "s",
            "seq": 4,
            "kind": "end",
            "ended_at": "2026-01-01T00:00:03.000Z",
            "error": {"type": "X", "message": "m"},
        },
        {
            "trajectory_id": "trj_1",
            "segment_id": "orphan",
            "seq": 0,
            "kind": "event",
            "event": {"type": "message", "id": "o", "role": "user", "content": "o"},
        },
    ]
    before = repr(records)
    t = stitch(records)
    assert repr(records) == before
    assert t.input is None
    assert t.error is not None
    episode = next(e for e in (t.attributes or {})["episodes"] if e["id"] == "s")
    assert episode["segments"][0]["attributes"] == {"k": 1}
    msg = next(e for e in t.events if e.id == "m")
    assert msg.to_dict()["attributes"] == {"attempts": 2}
    assert contents(t.events) == ["again", "o", "t"]


# ---------------------------------------------------------------- crash and recovery across processes


def test_crash_mid_step_and_recovery_in_another_process(tmp_path: Path) -> None:
    store_dir = tmp_path / "store"
    checkpoints = tmp_path / "checkpoints.json"

    def run(extra: dict[str, str]) -> subprocess.CompletedProcess[str]:
        # A clean environment: the test runner's own variables (coverage, plugins) must not reach the child.
        env = {"PATH": os.environ.get("PATH", ""), "HOME": os.environ.get("HOME", ""), "PYTHONPATH": str(SRC), **extra}
        return subprocess.run(
            [sys.executable, str(FIXTURE), str(store_dir), str(checkpoints)],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    crashed = run({"CRASH_AT": "step2"})
    assert crashed.returncode == 9, crashed.stderr
    recovered = run({})
    assert recovered.returncode == 0, recovered.stderr
    assert len(list((store_dir / "acme" / "trj_booking_1").iterdir())) == 2
    t = read_trajectory(jsonl(store_dir), "trj_booking_1", tenant="acme")
    ids = [e.id for e in t.events]
    assert len(set(ids)) == len(ids)
    assert contents(t.events) == ["hello", "lookup", "step 2 working", "charge", "done"]
    assert t.output == "booked"
    assert (t.attributes or {})["status"] == "completed"
