"""``viewportai.core.store``: durable trajectories (FOUNDATIONS 12.1). One logical run, executed many times across
threads, processes and episodes, recorded as an append-only log of records and stitched into one trajectory with no
duplicates. Identical to TypeScript's ``@viewportai/core/store``; the stitching rules are pinned by
``spec/conformance/stitch/`` and documented in core DESIGN.md, "Durable trajectories and tenants".

Records are plain dicts (``trajectory-record/v1``). Store methods are synchronous here (``memory()``, ``jsonl()``), but
every helper also accepts a store whose methods return awaitables (checked with ``inspect.isawaitable``).
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import inspect
import json
import logging
import math
import os
import re
import shutil
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Final, Literal, NotRequired, Protocol, Required, TypedDict, cast

from ._errors import ViewportError
from ._generated import ErrorInfo, Event, Trajectory
from ._json import MISSING, format_number, parse_json, quote, stable_json, to_json_value
from ._recorder import Trace, trace
from ._sink import coerce_event, current_scope, with_ids, with_sink
from ._time import SYSTEM_CLOCK, Clock, IdGenerator, UlidIds, iso_timestamp, round_ms
from ._trajectory import TRAJECTORY_SCHEMA_URL, to_error_info

if TYPE_CHECKING:
    from types import TracebackType

    from ._sink import InScope

__all__ = [
    "JsonlStore",
    "MemoryStore",
    "SeededIds",
    "StoreSink",
    "StoredTrajectory",
    "TrajectoryKey",
    "TrajectoryRecord",
    "TrajectoryStore",
    "aread_trajectory",
    "durable_step",
    "durable_trace",
    "jsonl",
    "log_order",
    "memory",
    "read_trajectory",
    "stitch",
    "store_sink",
]

_LOG: Final = logging.getLogger("viewportai.core")

RunStatus = Literal["running", "suspended", "completed", "failed", "interrupted"]
TrajectoryRecord = dict[str, Any]
"""One line of the log: ``trajectory_id``, ``segment_id``, ``seq`` and a ``kind`` of ``segment``, ``start``, ``event``
or ``end`` with that kind's fields."""
_Records = list[TrajectoryRecord]  # an alias, because the `list` method of a store shadows the builtin in its body


class TrajectoryKey(TypedDict):
    """Where a trajectory lives: its id, qualified by tenant so two tenants never stitch together."""

    trajectory_id: Required[str]
    tenant: NotRequired[str | None]


class StoredTrajectory(TypedDict):
    """What ``list`` returns per trajectory."""

    trajectory_id: Required[str]
    tenant: NotRequired[str]
    started_at: Required[str]
    last_at: Required[str]
    status: Required[RunStatus]
    episode_count: Required[int]


_Stored = list[StoredTrajectory]


class TrajectoryStore(Protocol):
    """A place to keep trajectory records. Methods may be sync (memory, files) or return awaitables (databases)."""

    def append(self, key: TrajectoryKey, records: Sequence[TrajectoryRecord]) -> Awaitable[None] | None:
        """Idempotent per ``(segment_id, seq)``."""
        ...

    def read(
        self, key: TrajectoryKey, *, after: str | None = None
    ) -> tuple[_Records, str] | Awaitable[tuple[_Records, str]]:
        """Records in log order and a cursor; ``after`` is a cursor from an earlier read."""
        ...

    def list(
        self, *, tenant: str | None = None, before: str | None = None, limit: int | None = None
    ) -> _Stored | Awaitable[_Stored]: ...

    def delete(self, key: TrajectoryKey) -> Awaitable[None] | None: ...


# ---------------------------------------------------------------- ids

_CROCKFORD: Final = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"


class SeededIds:
    """Deterministic ids for durable runs (FOUNDATIONS 12.1): ``<prefix>_`` plus 26 Crockford characters of
    ``sha256(jcs([seed, prefix, n]))``, with a counter per prefix. Seed it with the host's execution identity
    (``f"{tenant}:{workflow_id}:{step_id}"``) through ``with_ids`` or ``durable_step``, and a step that re-executes
    emits the same ids, which recorders and ``read_trajectory`` dedupe. They look like ULIDs but do not sort by time.
    Identical in TypeScript (``SeededIds``); pinned by spec/conformance/semantics/seeded_ids.json."""

    __slots__ = ("_counters", "_seed")

    def __init__(self, seed: str) -> None:
        self._seed = seed
        self._counters: dict[str, int] = {}

    def next(self, prefix: str) -> str:
        n = self._counters.get(prefix, 0)
        self._counters[prefix] = n + 1
        text = json.dumps([self._seed, prefix, n], ensure_ascii=False, separators=(",", ":"))
        bits = int(hashlib.sha256(text.encode()).hexdigest()[:33], 16) >> 2  # 130 bits
        return prefix + "_" + "".join(_CROCKFORD[(bits >> shift) & 31] for shift in range(125, -1, -5))


# ---------------------------------------------------------------- JavaScript-compatible text

_U16: Final = "utf-16-be"


def _u16(s: str) -> bytes:
    """A sort key that orders strings by UTF-16 code units, the way JavaScript's ``<`` does."""
    return s.encode(_U16, "surrogatepass")


def _lt(a: str, b: str) -> bool:
    return _u16(a) < _u16(b)


def _is_index(k: str) -> bool:
    return k.isascii() and k.isdigit() and (k == "0" or k[0] != "0") and int(k) < 2**32 - 1


def _key_order(keys: Sequence[str]) -> list[str]:
    """Property order of a JavaScript object: integer-like keys ascending, then the rest in insertion order."""
    index = sorted((k for k in keys if _is_index(k)), key=int)
    return [*index, *(k for k in keys if not _is_index(k))]


def _dumps(v: object) -> str:
    """``JSON.stringify``: compact, insertion order (integer keys first), ECMAScript numbers, non-finite as null."""
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return "null" if isinstance(v, float) and not math.isfinite(v) else format_number(v)
    if isinstance(v, str):
        return quote(v)
    if isinstance(v, (list, tuple)):
        return "[" + ",".join(_dumps(x) for x in cast("Sequence[object]", v)) + "]"
    if isinstance(v, Mapping):
        m = cast("Mapping[str, object]", v)
        return "{" + ",".join(f"{quote(k)}:{_dumps(m[k])}" for k in _key_order(list(m))) + "}"
    raise ViewportError("core.json_invalid", f"a {type(v).__name__} is not JSON")


def _ms(iso: object) -> float:
    """``Date.parse`` for the timestamps core writes (NaN when it does not parse)."""
    try:
        dt = datetime.fromisoformat(cast("str", iso))
    except (ValueError, TypeError):
        return math.nan
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return float((dt - datetime(1970, 1, 1, tzinfo=UTC)) // timedelta(milliseconds=1))


def _truthy(v: object) -> bool:
    """JavaScript truthiness (``{}`` and ``[]`` are truthy)."""
    if v is None or v is False:
        return False
    if isinstance(v, (int, float)):
        return v != 0 and not (isinstance(v, float) and math.isnan(v))
    return v != "" if isinstance(v, str) else True


def _nn(v: Any, default: Any) -> Any:  # noqa: ANN401 - JSON values
    """``v ?? default``."""
    return default if v is None else v


# ---------------------------------------------------------------- ordering, shared by every store


def log_order(records: Sequence[TrajectoryRecord]) -> _Records:
    """Log order: segments by ``started_at`` (then id), records by ``seq``. Every store returns this order."""
    opened = {r["segment_id"]: r["started_at"] for r in records if r["kind"] == "segment"}

    def key(r: TrajectoryRecord) -> tuple[bytes, bytes, float]:
        return _u16(opened.get(r["segment_id"], "￿")), _u16(r["segment_id"]), r["seq"]

    return sorted(records, key=key)


def _cursor_of(records: Sequence[TrajectoryRecord], start: Mapping[str, int] | None = None) -> str:
    c: dict[str, int] = dict(start or {})
    for r in records:
        c[r["segment_id"]] = max(c.get(r["segment_id"], -1), r["seq"])
    return _dumps(c)


def _parse_cursor(after: str | None) -> dict[str, int]:
    if not after:
        return {}
    try:
        value = json.loads(after)
    except ValueError:
        raise ViewportError("core.store_invalid", "the cursor is not a cursor from this store") from None
    if not isinstance(value, dict):
        raise ViewportError("core.store_invalid", "the cursor is not a cursor from this store")
    return cast("dict[str, int]", value)


def _after_cursor(records: _Records, after: Mapping[str, int]) -> _Records:
    return [r for r in records if r["seq"] > after.get(r["segment_id"], -1)]


def _tenant_of(key: Mapping[str, Any]) -> str | None:
    return cast("str | None", key.get("tenant"))


def _key_text(k: TrajectoryKey) -> str:
    return f"{_tenant_of(k) or ''}\u0000{k['trajectory_id']}"


def _mismatch(trajectory_id: str) -> ViewportError:
    return ViewportError("core.tenant_mismatch", f"trajectory {trajectory_id} belongs to another tenant")


def _summary(key: TrajectoryKey, records: Sequence[TrajectoryRecord]) -> StoredTrajectory:
    t = _stitch_dict(records)
    attrs = t["attributes"]
    out = cast("StoredTrajectory", {})
    out["trajectory_id"] = key["trajectory_id"]
    tenant = _tenant_of(key)
    if tenant is not None:
        out["tenant"] = tenant
    out["started_at"] = t["started_at"]
    out["last_at"] = attrs["last_at"]
    out["status"] = attrs["status"]
    out["episode_count"] = len(attrs["episodes"])
    return out


def _filtered(out: _Stored, before: str | None, limit: int | None) -> _Stored:
    kept = [s for s in out if before is None or _lt(s["last_at"], before)]
    kept.sort(key=lambda s: _u16(s["last_at"]), reverse=True)
    return kept if limit is None else kept[:limit]


# ---------------------------------------------------------------- memory


def _new_seen() -> set[tuple[str, int]]:
    return set()


def _new_records() -> _Records:
    return []


@dataclass(slots=True)
class _Entry:
    key: TrajectoryKey
    records: _Records = field(default_factory=_new_records)
    seen: set[tuple[str, int]] = field(default_factory=_new_seen)


class MemoryStore:
    """An in-memory store, for tests and single-process tools. Create it with ``memory()``."""

    def __init__(self) -> None:
        self._data: dict[str, _Entry] = {}

    def append(self, key: TrajectoryKey, records: Sequence[TrajectoryRecord]) -> None:
        k = _key_text(key)
        entry = self._data.get(k)
        if entry is None:
            for other in self._data.values():
                if other.key["trajectory_id"] == key["trajectory_id"] and _tenant_of(other.key) != _tenant_of(key):
                    raise _mismatch(key["trajectory_id"])
            entry = _Entry(key=cast("TrajectoryKey", dict(key)))
            self._data[k] = entry
        for r in records:
            ident = (r["segment_id"], r["seq"])
            if ident in entry.seen:
                continue
            entry.seen.add(ident)
            entry.records.append(copy.deepcopy(r))

    def read(self, key: TrajectoryKey, *, after: str | None = None) -> tuple[_Records, str]:
        entry = self._data.get(_key_text(key))
        records = log_order(entry.records if entry else [])
        cursor = _parse_cursor(after)
        return copy.deepcopy(_after_cursor(records, cursor)), _cursor_of(records, cursor)

    def list(self, *, tenant: str | None = None, before: str | None = None, limit: int | None = None) -> _Stored:
        out = [
            _summary(e.key, log_order(e.records))
            for e in self._data.values()
            if (tenant is None or _tenant_of(e.key) == tenant) and e.records
        ]
        return _filtered(out, before, limit)

    def delete(self, key: TrajectoryKey) -> None:
        self._data.pop(_key_text(key), None)


def memory() -> MemoryStore:
    """An in-memory ``TrajectoryStore``."""
    return MemoryStore()


# ---------------------------------------------------------------- jsonl

_SAFE: Final = re.compile(r"[A-Za-z0-9_.:@-]{1,200}")
_SUFFIX: Final = ".records.jsonl"


def _part(s: str, what: str) -> str:
    if not _SAFE.fullmatch(s) or s in (".", ".."):
        raise ViewportError("core.store_invalid", f"{what} {json.dumps(s)} cannot be a file name")
    return s


class JsonlStore:
    """Append-only JSONL files: ``<dir>/<tenant or _>/<trajectory_id>/<segment_id>.records.jsonl``. One file per
    segment, so every file has exactly one writer and recovery never interleaves with a slow old process. A torn final
    line (a crash mid-write) is ignored; a bad line anywhere else raises. ``fsync=True`` syncs every record. Create it
    with ``jsonl(dir)``."""

    def __init__(self, dir: str | os.PathLike[str], *, fsync: bool = False) -> None:
        self._dir = os.fspath(dir)
        self._fsync = fsync
        self._last_seq: dict[str, int] = {}

    def _tenant_dir(self, tenant: str | None) -> str:
        return os.path.join(self._dir, "_" if tenant is None else _part(tenant, "tenant"))

    def _traj_dir(self, k: TrajectoryKey) -> str:
        return os.path.join(self._tenant_dir(_tenant_of(k)), _part(k["trajectory_id"], "trajectory id"))

    @staticmethod
    def _read_segment(file: str) -> _Records:
        with open(file, encoding="utf-8", errors="replace", newline="") as fh:
            lines = fh.read().split("\n")
        out: _Records = []
        for i, line in enumerate(lines):
            if line == "":
                continue
            ok, value = parse_json(line)
            if ok:
                out.append(cast("TrajectoryRecord", value))
            elif i != len(lines) - 1:  # the last line may be the torn end of a crashed writer
                raise ViewportError("core.store_invalid", f"{file}:{i + 1}: not a JSON record")
        return out

    def _read_all(self, k: TrajectoryKey) -> _Records:
        d = self._traj_dir(k)
        if not os.path.exists(d):
            return []
        return log_order(
            [r for f in os.listdir(d) if f.endswith(_SUFFIX) for r in self._read_segment(os.path.join(d, f))]
        )

    def append(self, key: TrajectoryKey, records: Sequence[TrajectoryRecord]) -> None:
        d = self._traj_dir(key)
        if not os.path.exists(d):
            # The same trajectory id under another tenant is refused.
            if os.path.exists(self._dir):
                mine = self._tenant_dir(_tenant_of(key))
                for t in os.listdir(self._dir):
                    other = os.path.join(self._dir, t)
                    if os.path.exists(os.path.join(other, key["trajectory_id"])) and other != mine:
                        raise _mismatch(key["trajectory_id"])
            os.makedirs(d, exist_ok=True)
        for r in records:
            file = os.path.join(d, _part(r["segment_id"], "segment id") + _SUFFIX)
            if file not in self._last_seq:
                self._last_seq[file] = (
                    max([-1, *(x["seq"] for x in self._read_segment(file))]) if os.path.exists(file) else -1
                )
            if r["seq"] <= self._last_seq[file]:
                continue  # at-least-once: already written
            data = (_dumps(r) + "\n").encode("utf-8")
            fd = os.open(file, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o666)
            try:
                os.write(fd, data)  # one write per record
                if self._fsync:
                    os.fsync(fd)
            finally:
                os.close(fd)
            self._last_seq[file] = r["seq"]

    def read(self, key: TrajectoryKey, *, after: str | None = None) -> tuple[_Records, str]:
        records = self._read_all(key)
        cursor = _parse_cursor(after)
        return _after_cursor(records, cursor), _cursor_of(records, cursor)

    def list(self, *, tenant: str | None = None, before: str | None = None, limit: int | None = None) -> _Stored:
        if not os.path.exists(self._dir):
            return []
        tenants = [_part(tenant, "tenant")] if tenant is not None else sorted(os.listdir(self._dir))
        out: _Stored = []
        for t in tenants:
            td = os.path.join(self._dir, t)
            if not os.path.exists(td):
                continue
            for tid in sorted(os.listdir(td)):
                key = cast("TrajectoryKey", {"trajectory_id": tid} if t == "_" else {"tenant": t, "trajectory_id": tid})
                records = self._read_all(key)
                if records:
                    out.append(_summary(key, records))
        return _filtered(out, before, limit)

    def delete(self, key: TrajectoryKey) -> None:
        d = self._traj_dir(key)
        shutil.rmtree(d, ignore_errors=True)
        for file in [f for f in self._last_seq if os.path.dirname(f) == d]:
            del self._last_seq[file]


def jsonl(dir: str | os.PathLike[str], *, fsync: bool = False) -> JsonlStore:
    """A ``TrajectoryStore`` of append-only JSONL files under ``dir``."""
    return JsonlStore(dir, fsync=fsync)


# ---------------------------------------------------------------- awaiting from sync and async code


async def _await(value: Awaitable[Any]) -> Any:  # noqa: ANN401 - whatever the store returns
    return await value


async def _settle(value: Any) -> Any:  # noqa: ANN401
    return await value if inspect.isawaitable(value) else value


def _settle_sync(value: Any) -> Any:  # noqa: ANN401
    """Resolve a store result from sync code: an awaitable runs to completion when no event loop is running here."""
    if not inspect.isawaitable(value):
        return value
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(_await(value))
    if inspect.iscoroutine(value):
        value.close()
    raise RuntimeError("this store is async: use `async with` / `await` inside a running event loop")


# ---------------------------------------------------------------- writing


def _error_dict(error: object) -> dict[str, Any]:
    if isinstance(error, ErrorInfo):
        return error.to_dict()
    if isinstance(error, Mapping):
        info = cast("Mapping[str, object]", error)
        if isinstance(info.get("type"), str) and isinstance(info.get("message"), str):
            return ErrorInfo.model_validate(info).to_dict()
        return to_error_info(info).to_dict()
    return to_error_info(error).to_dict()


class StoreSink:
    """A Sink that writes one segment of a trajectory to a store. Create it with ``store_sink``."""

    __slots__ = (
        "_attributes",
        "_clock",
        "_episode_id",
        "_failure",
        "_key",
        "_pending",
        "_redact",
        "_seq",
        "_store",
        "_tenant",
        "_trajectory_id",
        "segment_id",
    )

    def __init__(
        self,
        store: TrajectoryStore,
        *,
        trajectory_id: str,
        episode_id: str | None = None,
        tenant: str | None = None,
        input: object = MISSING,
        attributes: Mapping[str, Any] | None = None,
        redact: Callable[[TrajectoryRecord], TrajectoryRecord] | None = None,
        clock: Clock | None = None,
    ) -> None:
        self._store = store
        self._clock: Clock = clock if clock is not None else SYSTEM_CLOCK
        self._trajectory_id = trajectory_id
        self._episode_id = episode_id
        self._tenant = tenant
        self._redact = redact
        self._attributes = attributes
        self._key = cast(
            "TrajectoryKey", {"trajectory_id": trajectory_id, **({"tenant": tenant} if tenant is not None else {})}
        )
        self.segment_id: str = UlidIds(clock=self._clock).next("seg")
        self._seq = 0
        self._pending: list[Awaitable[None]] = []
        self._failure: BaseException | None = None
        segment: TrajectoryRecord = {**self._base(), "kind": "segment", "started_at": iso_timestamp(self._clock.now())}
        if episode_id is not None:
            segment["episode_id"] = episode_id
        if tenant is not None:
            segment["tenant"] = tenant
        if input is not MISSING:
            segment["input"] = to_json_value(input)
        if attributes is not None:
            segment["attributes"] = to_json_value(attributes)
        self._write(segment)

    def _base(self) -> dict[str, Any]:
        seq, self._seq = self._seq, self._seq + 1
        return {"trajectory_id": self._trajectory_id, "segment_id": self.segment_id, "seq": seq}

    def _write(self, record: TrajectoryRecord) -> None:
        stored = self._redact(record) if self._redact is not None else record
        done = self._store.append(self._key, [stored])
        if inspect.isawaitable(done):
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                self._pending.append(done)  # no loop yet: it runs when flushed
            else:
                self._pending.append(asyncio.ensure_future(done))  # in flight now, like a started promise

    def _record(self, kind: str, event: Event | Mapping[str, Any]) -> None:
        data = coerce_event(event).to_dict()
        tenant = data.get("tenant")
        if tenant is not None and tenant != self._tenant:
            # An event of another tenant never lands in this tenant's log (report it, do not write it).
            _LOG.error(
                "core.tenant_mismatch: event %s of tenant %s not written to %s",
                data.get("id", ""),
                tenant,
                self._tenant or "no tenant",
            )
            return
        if "started_at" not in data:
            # Emitted events carry no time; the log stamps when it recorded them, so waits and gaps can be measured.
            data["started_at"] = iso_timestamp(self._clock.now())
        if self._episode_id is not None:
            data["episode_id"] = self._episode_id
        self._write({**self._base(), "kind": kind, "event": data})

    def emit(self, event: Event | Mapping[str, Any], /) -> None:
        """Log one finished event."""
        self._record("event", event)

    def start(self, event: Event | Mapping[str, Any], /) -> None:
        """Log a span that just opened."""
        self._record("start", event)

    async def flush(self) -> None:
        """Resolves when every record so far is in the store (async stores); raises the first append failure."""
        while self._pending:
            try:
                await self._pending.pop(0)
            except Exception as err:
                if self._failure is None:
                    self._failure = err
        if self._failure is not None:
            raise self._failure

    def flush_sync(self) -> None:
        if self._pending:
            _settle_sync(self.flush())  # asyncio.run, or an error inside a running loop
        elif self._failure is not None:
            raise self._failure

    def write_end(self, output: object, error: object) -> None:
        end: TrajectoryRecord = {**self._base(), "kind": "end", "ended_at": iso_timestamp(self._clock.now())}
        if output is not MISSING:
            end["output"] = to_json_value(output)
        if error is not None:
            end["error"] = _error_dict(error)
        self._write(end)

    async def close(self, output: object = MISSING, error: object = None) -> None:
        """Write the segment's ``end`` record and flush."""
        self.write_end(output, error)
        await self.flush()


def store_sink(
    store: TrajectoryStore,
    *,
    trajectory_id: str,
    episode_id: str | None = None,
    tenant: str | None = None,
    input: object = MISSING,
    attributes: Mapping[str, Any] | None = None,
    redact: Callable[[TrajectoryRecord], TrajectoryRecord] | None = None,
    clock: Clock | None = None,
) -> StoreSink:
    """Open a segment of ``trajectory_id`` in ``store`` and return the sink that records into it. ``redact`` runs on
    every record before it is written (FOUNDATIONS 8.3): drop or mask personal data there."""
    return StoreSink(
        store,
        trajectory_id=trajectory_id,
        episode_id=episode_id,
        tenant=tenant,
        input=input,
        attributes=attributes,
        redact=redact,
        clock=clock,
    )


class DurableTrace:
    """The context manager behind ``durable_trace``: ``with`` or ``async with``; yields the inner ``Trace``."""

    __slots__ = ("_args", "_exclusive", "_scope", "_sink", "_trace")

    def __init__(self, args: dict[str, Any], exclusive: bool) -> None:
        self._args = args
        self._exclusive = exclusive
        self._sink: StoreSink | None = None
        self._scope: InScope | None = None
        self._trace: Trace | None = None

    def _key(self) -> TrajectoryKey:
        a = self._args
        return cast(
            "TrajectoryKey",
            {"trajectory_id": a["trajectory_id"], **({"tenant": a["tenant"]} if a["tenant"] is not None else {})},
        )

    def _refuse_existing(self, read: tuple[_Records, str]) -> None:
        if self._exclusive and read[0]:
            raise ViewportError(
                "core.trajectory_exists", f"trajectory {self._args['trajectory_id']} already has records"
            )

    def _open(self) -> Trace:
        if self._trace is not None:
            raise RuntimeError("a durable_trace can be entered once; create a new one per with block")
        a = self._args
        sink = store_sink(
            a["store"],
            trajectory_id=a["trajectory_id"],
            episode_id=a["episode_id"],
            tenant=a["tenant"],
            input=a["input"],
            attributes=a["attributes"],
            redact=a["redact"],
            clock=a["clock"],
        )
        ids = a["ids"] or SeededIds(f"{a['tenant'] or ''}:{a['trajectory_id']}:{a['episode_id'] or ''}")
        scope = with_sink(sink)
        scope.__enter__()
        inner = trace(
            input=a["input"],
            attributes=a["attributes"],
            clock=a["clock"],
            ids=ids,
            tenant=a["tenant"],
            id=a["trajectory_id"],
        )
        try:
            inner.__enter__()
        except BaseException as err:
            scope.__exit__()
            sink.write_end(MISSING, err)
            raise
        self._sink, self._scope, self._trace = sink, scope, inner
        return inner

    def _close(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> StoreSink:
        assert self._trace is not None  # noqa: S101
        assert self._scope is not None  # noqa: S101
        assert self._sink is not None  # noqa: S101
        self._trace.__exit__(exc_type, exc, tb)
        self._scope.__exit__()
        self._sink.write_end(self._trace.output, exc)
        return self._sink

    def __enter__(self) -> Trace:
        if self._exclusive:
            self._refuse_existing(_settle_sync(self._args["store"].read(self._key())))
        return self._open()

    def __exit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> Literal[False]:
        self._close(exc_type, exc, tb).flush_sync()
        return False

    async def __aenter__(self) -> Trace:
        if self._exclusive:
            self._refuse_existing(await _settle(self._args["store"].read(self._key())))
        return self._open()

    async def __aexit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> Literal[False]:
        await self._close(exc_type, exc, tb).flush()
        return False


def durable_trace(
    *,
    store: TrajectoryStore,
    trajectory_id: str,
    episode_id: str | None = None,
    tenant: str | None = None,
    input: object = MISSING,
    attributes: Mapping[str, Any] | None = None,
    exclusive: bool = False,
    ids: IdGenerator | None = None,
    clock: Clock | None = None,
    redact: Callable[[TrajectoryRecord], TrajectoryRecord] | None = None,
) -> DurableTrace:
    """Record one execution of a durable run as a segment of ``trajectory_id``. Open it inside the workflow body: the
    same code runs on first execution and on recovery. ``with`` and ``async with`` both work and yield this
    execution's ``Trace``; ``read_trajectory`` gives the whole run. Errors from the block are recorded and propagate
    unchanged. ``exclusive`` raises ``core.trajectory_exists`` when the trajectory already has records (the default
    appends, a recovery). Ids default to ``SeededIds(tenant:trajectory_id:episode_id)``, so the (deterministic) body
    emits the same ids on recovery."""
    return DurableTrace(
        {
            "store": store,
            "trajectory_id": trajectory_id,
            "episode_id": episode_id,
            "tenant": tenant,
            "input": input,
            "attributes": attributes,
            "ids": ids,
            "clock": clock,
            "redact": redact,
        },
        exclusive,
    )


class DurableStep:
    """The context manager behind ``durable_step``. Works as ``with`` and as ``async with``."""

    __slots__ = ("_key", "_scope")

    def __init__(self, key: str) -> None:
        self._key = key
        self._scope: InScope | None = None

    def __enter__(self) -> None:
        self._scope = with_ids(SeededIds(self._key))
        self._scope.__enter__()

    def __exit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> Literal[False]:
        if self._scope is not None:
            self._scope.__exit__()
            self._scope = None
        if exc is None:
            for owner, flush in _flushables():
                if isinstance(owner, StoreSink):
                    owner.flush_sync()
                else:
                    _settle_sync(flush())
        return False

    async def __aenter__(self) -> None:
        self.__enter__()

    async def __aexit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> Literal[False]:
        if self._scope is not None:
            self._scope.__exit__()
            self._scope = None
        if exc is None:
            for _, flush in _flushables():
                await _settle(flush())
        return False


def _flushables() -> list[tuple[object, Callable[[], object]]]:
    out: list[tuple[object, Callable[[], object]]] = []
    for target in current_scope().sinks:
        flush = getattr(target.owner, "flush", None)
        if callable(flush):
            out.append((target.owner, cast("Callable[[], object]", flush)))
    return out


def durable_step(key: str) -> DurableStep:
    """Run one durable step: ids seeded by ``key`` (the host's execution identity, e.g. ``f"{workflow_id}:{step_id}"``),
    so a re-executed step emits the same ids, and every store sink in scope flushed when the block ends, so the step's
    records are durable before the runtime checkpoints it. Use it as ``with`` or ``async with``."""
    return DurableStep(key)


# ---------------------------------------------------------------- reading


def _whole(read: tuple[_Records, str], trajectory_id: str) -> Trajectory:
    records = read[0]
    if not records:
        raise ViewportError("core.trajectory_not_found", f"no records for trajectory {trajectory_id}")
    return stitch(records)


def _read_key(trajectory_id: str, tenant: str | None) -> TrajectoryKey:
    return cast("TrajectoryKey", {"trajectory_id": trajectory_id, **({"tenant": tenant} if tenant is not None else {})})


def read_trajectory(store: TrajectoryStore, trajectory_id: str, *, tenant: str | None = None) -> Trajectory:
    """The whole run: every segment and episode stitched into one trajectory. Raises
    ``ViewportError("core.trajectory_not_found")``. For a store whose methods are async, use ``aread_trajectory``
    (this one only waits for an awaitable when no event loop is running)."""
    read = _settle_sync(cast("Any", store).read(_read_key(trajectory_id, tenant)))
    return _whole(read, trajectory_id)


async def aread_trajectory(store: TrajectoryStore, trajectory_id: str, *, tenant: str | None = None) -> Trajectory:
    """``read_trajectory`` for any store, sync or async."""
    read = await _settle(cast("Any", store).read(_read_key(trajectory_id, tenant)))
    return _whole(read, trajectory_id)


_MISS: Final = object()


def _replay(a: Mapping[str, Any], b: Mapping[str, Any]) -> bool:
    """The same event emitted again by a re-run (only timing differs): it keeps its first position."""

    def strip(e: Mapping[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in e.items() if k not in ("started_at", "latency_ms", "episode_id")}

    return stable_json(strip(a)) == stable_json(strip(b))


def _same_event(a: Mapping[str, Any], b: Mapping[str, Any]) -> bool:
    return all(a.get(k, _MISS) == b.get(k, _MISS) for k in ("type", "tool_name", "call_id"))


@dataclass(slots=True)
class _Seg:
    id: str
    episode: str
    started_at: str = ""
    ended_at: str | None = None
    last_at: str = ""
    end: TrajectoryRecord | None = None
    open: TrajectoryRecord | None = None


def stitch(records: Sequence[TrajectoryRecord]) -> Trajectory:
    """Stitch records into one trajectory (any order; they are put in log order first). Pure; the rules are DESIGN.md's
    and the vectors in spec/conformance/stitch/ pin them in both languages. Records are never modified."""
    return Trajectory.model_validate(_stitch_dict(records))


def _stitch_dict(input_records: Sequence[TrajectoryRecord]) -> dict[str, Any]:
    records = log_order(input_records)
    segs: dict[str, _Seg] = {}
    for r in records:
        s = segs.get(r["segment_id"])
        if s is None:
            s = segs[r["segment_id"]] = _Seg(id=r["segment_id"], episode=r["segment_id"])
        if r["kind"] == "segment":
            s.open = r
            s.started_at = r["started_at"]
            s.episode = _nn(r.get("episode_id"), r["segment_id"])
        if r["kind"] == "end":
            s.end = r
            s.ended_at = r["ended_at"]
        if r["kind"] == "segment":
            at = r["started_at"]
        elif r["kind"] == "end":
            at = r["ended_at"]
        else:
            at = _nn(r["event"].get("started_at"), "")
        if _lt(s.last_at, at):
            s.last_at = at
    # The newest segment of each episode decides whether an unfinished span is still open or was interrupted.
    newest: dict[str, _Seg] = {}
    for s in segs.values():
        n = newest.get(s.episode)
        if n is None or not _lt(s.started_at, n.started_at):
            newest[s.episode] = s

    def live(s: _Seg) -> bool:
        return newest[s.episode] is s and s.end is None

    events: list[dict[str, Any]] = []
    finished: dict[Any, int] = {}  # id -> index in events
    started: dict[Any, tuple[dict[str, Any], _Seg]] = {}
    attempts: dict[Any, int] = {}
    conflicts: list[Any] = []
    for r in records:
        if r["kind"] not in ("start", "event"):
            continue
        seg = segs[r["segment_id"]]
        e: dict[str, Any] = {**r["event"], "episode_id": _nn(r["event"].get("episode_id"), seg.episode)}
        eid = e.get("id")
        if r["kind"] == "start":
            if eid not in finished:
                started[eid] = (e, seg)
            continue
        started.pop(eid, None)
        i = finished.get(eid)
        if i is not None and not _same_event(events[i], e):
            conflicts.append(eid)
            events.append(e)
            finished[f"{eid}\u0000{len(conflicts)}"] = len(events) - 1
            continue
        if i is not None and _replay(events[i], e):
            continue  # a deterministic re-run: keep the first
        if i is not None:
            events.pop(i)
            for k, v in finished.items():
                if v > i:
                    finished[k] = v - 1
            attempts[eid] = attempts.get(eid, 1) + 1
        events.append(e)
        finished[eid] = len(events) - 1
    for eid, count in attempts.items():
        winner = events[finished[eid]]
        winner["attributes"] = {**_nn(winner.get("attributes"), {}), "attempts": count}
    for event, seg in started.values():
        events.append(
            event
            if live(seg)
            else {
                **event,
                "error": {"type": "core.interrupted", "message": "the process stopped before this span finished"},
            }
        )

    # Waits: a resume without waited_ms gets it from its suspend.
    suspended: dict[Any, str] = {}
    for e in events:
        w = e.get("wait_id", _MISS)
        if e.get("type") == "suspend" and w is not _MISS:
            suspended[w] = _nn(e.get("started_at"), "")
        if e.get("type") == "resume" and w is not _MISS:
            from_ = suspended.pop(w, None)
            if "waited_ms" not in e and from_ and e.get("started_at"):
                e["waited_ms"] = round_ms(_ms(e["started_at"]) - _ms(from_))

    ordered = sorted(segs.values(), key=lambda s: (_u16(s.started_at), _u16(s.id)))
    first, last = ordered[0], ordered[-1]
    last_at = ""
    for s in ordered:
        if _lt(last_at, s.last_at):
            last_at = s.last_at

    def seg_status(s: _Seg) -> str:
        return "ended" if s.end else "open" if live(s) else "interrupted"

    def active_ms(s: _Seg) -> float:
        return _ms(s.ended_at) - _ms(s.started_at) if s.ended_at else _ms(s.last_at) - _ms(s.started_at)

    episodes: list[dict[str, Any]] = []
    for s in ordered:
        ep: dict[str, Any] | None = next((x for x in episodes if x["id"] == s.episode), None)
        if ep is None:
            ep = {"id": s.episode, "started_at": s.started_at, "segments": []}
            episodes.append(ep)
        segments: list[dict[str, Any]] = ep["segments"]
        entry: dict[str, Any] = {"id": s.id, "started_at": s.started_at}
        if s.ended_at is not None:
            entry["ended_at"] = s.ended_at
        entry["status"] = seg_status(s)
        if segments:
            entry["recovery_of"] = segments[-1]["id"]
        if s.open is not None and "attributes" in s.open:
            entry["attributes"] = s.open["attributes"]
        segments.append(entry)
    for ep in episodes:
        ss = [segs[x["id"]] for x in ep["segments"]]
        tail = ss[-1]
        if tail.ended_at is not None:
            ep["ended_at"] = tail.ended_at
        ep["active_ms"] = round_ms(sum(active_ms(s) for s in ss))
        ep["status"] = (
            ("failed" if _truthy(tail.end.get("error")) else "completed")
            if tail.end
            else "running"
            if live(tail)
            else "interrupted"
        )
    status: RunStatus
    if suspended:
        status = "suspended"
    elif last.end:
        status = "failed" if _truthy(last.end.get("error")) else "completed"
    else:
        status = "running" if live(last) else "interrupted"

    t: dict[str, Any] = {
        "$schema": TRAJECTORY_SCHEMA_URL,
        "id": first.open["trajectory_id"] if first.open else records[0]["trajectory_id"],
        "started_at": first.started_at,
        "latency_ms": round_ms(_ms(last_at) - _ms(first.started_at)),
    }
    if first.open is not None:
        for k in ("tenant", "input"):
            if k in first.open:
                t[k] = first.open[k]
    if last.end is not None:
        for k in ("output", "error"):
            if k in last.end:
                t[k] = last.end[k]
    t["attributes"] = {
        "status": status,
        "active_ms": round_ms(sum(active_ms(s) for s in ordered)),
        "last_at": last_at,
        "episodes": episodes,
        **({"diagnostics": [{"code": "core.id_conflict", "id": c} for c in conflicts]} if conflicts else {}),
    }
    t["events"] = events
    return t
