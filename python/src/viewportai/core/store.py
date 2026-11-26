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
import logging
import math
import os
import re
import shutil
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Final, Literal, NotRequired, Protocol, Required, TypedDict, cast

from ._errors import ViewportError
from ._generated import ErrorInfo, Event, Trajectory
from ._json import MAX_SAFE_INTEGER, MISSING, format_number, parse_json, quote, stable_json, to_json_value
from ._recorder import Trace, trace
from ._sink import coerce_event, current_scope, with_ids, with_sink
from ._time import SYSTEM_CLOCK, Clock, IdGenerator, UlidIds, iso_timestamp, round_ms
from ._trajectory import TRAJECTORY_SCHEMA_URL, to_error_info

if TYPE_CHECKING:
    from types import TracebackType

    from ._sink import InScope

__all__ = [
    "SEGMENT_ATTRIBUTES",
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

SEGMENT_ATTRIBUTES: Final = MappingProxyType(
    {
        "host_name": "host.name",
        "process_pid": "process.pid",
        "workflow_id": "viewport.durable.workflow_id",
        "step_id": "viewport.durable.step_id",
        "recovery": "viewport.durable.recovery",
    }
)
"""Pinned attribute keys for where an episode ran, identical in TypeScript (``SEGMENT_ATTRIBUTES``), so stored runs,
daemon sessions and eval runs read the same in every viewer. ``durable_trace`` sets ``recovery`` (true on a segment that
re-executes an episode already recorded); hosts and runtime adapters set the others on ``attributes``."""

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
        text = _dumps([self._seed, prefix, n])  # JSON.stringify: a lone surrogate is escaped in lowercase hex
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


# Strict RFC 3339 with an offset (what core writes); anything else is treated as having no time, in both languages.
_RFC3339: Final = re.compile(
    r"(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})(?:\.\d{1,9})?(?:Z|[+-](\d{2}):(\d{2}))", re.ASCII
)


def _ms_or_none(iso: object) -> float | None:
    """``msOf``: the time of an RFC 3339 timestamp in milliseconds, or ``None`` when it does not parse."""
    m = _RFC3339.fullmatch(iso) if isinstance(iso, str) else None
    if m is None:
        return None
    y, mo, d, h, mi, se, oh, om = (int(x) if x is not None else 0 for x in m.groups())
    # A real calendar instant only: no Feb 30, no hour 24, no year 0, no leap seconds (both languages agree).
    leap = y % 4 == 0 and (y % 100 != 0 or y % 400 == 0)
    days = (31, 29 if leap else 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31)[mo - 1] if 1 <= mo <= 12 else 0
    if y < 1 or not 1 <= d <= days or h > 23 or mi > 59 or se > 59 or oh > 23 or om > 59:
        return None
    n = _ms(iso)
    return n if math.isfinite(n) else None


_FAR: Final = float(2**53 - 1)


def log_order(records: Sequence[TrajectoryRecord]) -> _Records:
    """Log order: segments by ``ordinal`` (how many segments the log held when each opened, so a recovery sorts after
    the execution it recovers even when its clock is behind), then ``started_at`` as a time, then id; records by
    ``seq``. Every store returns this order."""
    opened: dict[str, tuple[float, float]] = {}
    for r in records:
        if r["kind"] == "segment":
            ordinal = r.get("ordinal")
            at = _ms_or_none(r.get("started_at"))
            opened[r["segment_id"]] = (float(0 if ordinal is None else ordinal), 0.0 if at is None else at)

    def key(r: TrajectoryRecord) -> tuple[float, float, bytes, float]:
        ordinal, at = opened.get(r["segment_id"], (_FAR, _FAR))
        return ordinal, at, _u16(r["segment_id"]), r["seq"]

    return sorted(records, key=key)


def _cursor_of(records: Sequence[TrajectoryRecord], start: Mapping[str, int] | None = None) -> str:
    c: dict[str, int] = dict(start or {})
    for r in records:
        c[r["segment_id"]] = max(c.get(r["segment_id"], -1), r["seq"])
    return _dumps(c)


def _is_integer(n: object) -> bool:
    """``Number.isInteger`` of a parsed JSON value."""
    if isinstance(n, bool):
        return False
    if isinstance(n, int):
        try:
            return math.isfinite(float(n))
        except OverflowError:
            return False
    return isinstance(n, float) and math.isfinite(n) and n.is_integer()


def _parse_cursor(after: str | None) -> dict[str, int]:
    if after is None:
        return {}
    ok, value = parse_json(after)
    if not ok or not isinstance(value, dict) or not all(_is_integer(n) for n in cast("dict[str, Any]", value).values()):
        raise ViewportError("core.store_invalid", "not a cursor from this store")
    return cast("dict[str, int]", value)


def _after_cursor(records: _Records, after: Mapping[str, int]) -> _Records:
    return [r for r in records if r["seq"] > after.get(r["segment_id"], -1)]


def _tenant_of(key: Mapping[str, Any]) -> str | None:
    return cast("str | None", key.get("tenant"))


_ABSENT: Final = object()


def _check_key(key: TrajectoryKey, records: Sequence[TrajectoryRecord] = ()) -> None:
    """Reject an empty tenant or trajectory id, and records of another trajectory or of a segment whose tenant differs
    from the key's (``core.tenant_mismatch``)."""
    tenant = _tenant_of(key)
    if tenant == "":
        raise ViewportError("core.store_invalid", "tenant must be a non-empty string or absent")
    trajectory_id = cast("object", key.get("trajectory_id"))
    if not isinstance(trajectory_id, str) or trajectory_id == "":
        raise ViewportError("core.store_invalid", "trajectory_id must be a non-empty string")
    want = _ABSENT if tenant is None else tenant
    for r in records:
        if r.get("trajectory_id") != trajectory_id or (r.get("kind") == "segment" and r.get("tenant", _ABSENT) != want):
            raise ViewportError(
                "core.tenant_mismatch",
                f"a record of another trajectory or tenant cannot be appended to {trajectory_id}",
            )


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
    """Newest ``last_at`` first, then trajectory id; both compared by UTF-16 code units, like JavaScript."""
    kept = [s for s in out if before is None or _lt(s["last_at"], before)]
    kept.sort(key=lambda s: _u16(s["trajectory_id"]))
    kept.sort(key=lambda s: _u16(s["last_at"]), reverse=True)  # reverse keeps equal elements in their order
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
        # Keyed by (tenant or None, trajectory_id): no tenant and every tenant name stay distinct.
        self._data: dict[tuple[str | None, str], _Entry] = {}

    @staticmethod
    def _id(key: TrajectoryKey) -> tuple[str | None, str]:
        return _tenant_of(key), key["trajectory_id"]

    def append(self, key: TrajectoryKey, records: Sequence[TrajectoryRecord]) -> None:
        _check_key(key, records)
        k = self._id(key)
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
        _check_key(key)
        entry = self._data.get(self._id(key))
        records = log_order(copy.deepcopy(entry.records) if entry else [])
        cursor = _parse_cursor(after)
        return _after_cursor(records, cursor), _cursor_of(records, cursor)

    def list(self, *, tenant: str | None = None, before: str | None = None, limit: int | None = None) -> _Stored:
        out = [
            _summary(e.key, log_order(e.records))
            for e in self._data.values()
            if e.records and (tenant is None or _tenant_of(e.key) == tenant)
        ]
        return _filtered(out, before, limit)

    def delete(self, key: TrajectoryKey) -> None:
        _check_key(key)
        self._data.pop(self._id(key), None)


def memory() -> MemoryStore:
    """An in-memory ``TrajectoryStore``."""
    return MemoryStore()


# ---------------------------------------------------------------- jsonl

_SUFFIX: Final = ".records.jsonl"
_HEX: Final = re.compile(r"(?:[0-9a-f]{2})+")


def _hex_name(s: object, what: str) -> str:
    """File-name-safe on every filesystem, including case-insensitive ones: lowercase hex of the UTF-8 bytes."""
    try:
        raw = s.encode("utf-8") if isinstance(s, str) and s != "" else None
    except UnicodeEncodeError:  # a lone surrogate
        raw = None
    if raw is None:
        raise ViewportError("core.store_invalid", f"{what} must be a non-empty, well-formed string")
    if len(raw) > 100:
        raise ViewportError("core.store_invalid", f"{what} is longer than 100 bytes")
    return raw.hex()


def _unhex(h: str) -> str:
    return bytes.fromhex(h).decode("utf-8", errors="replace")  # keeps a leading BOM, like ignoreBOM: true


def _ours(name: str) -> bool:
    """A name this store wrote: lowercase hex of well-formed UTF-8 (so ``ff`` and its U+FFFD twin never both list)."""
    if _HEX.fullmatch(name) is None or len(name) > 200:
        return False
    text = bytes.fromhex(name).decode("utf-8", errors="replace")
    return text.encode("utf-8").hex() == name


_MAX_RECORD_DEPTH: Final = 256
"""Records nested deeper than this are skipped in both languages (each parser's own limit differs)."""


def _finite_numbers(root: object) -> bool:
    """Finite numbers only and bounded nesting, checked without recursion. An integer that rounds past the largest
    double is Infinity in JavaScript, so it is skipped here too (``float`` rounds the same way and overflows)."""
    stack: list[tuple[object, int]] = [(root, 0)]
    while stack:
        v, depth = stack.pop()
        if isinstance(v, bool):
            continue
        if isinstance(v, int):
            try:
                float(v)
            except OverflowError:
                return False
        elif isinstance(v, float):
            if not math.isfinite(v):
                return False
        elif isinstance(v, (list, dict)):
            if depth >= _MAX_RECORD_DEPTH:
                return False
            items = cast("list[object]", v) if isinstance(v, list) else list(cast("dict[str, object]", v).values())
            stack.extend((x, depth + 1) for x in items)
    return True


def _well_formed(r: dict[str, Any]) -> bool:
    """The fields stitching reads, with the right types; anything else is skipped identically in both languages
    (TypeScript ``wellFormed``)."""
    kind = r["kind"]

    def opt(d: Mapping[str, Any], *names: str) -> bool:
        return all(n not in d or isinstance(d[n], str) for n in names)

    if kind == "segment":
        return isinstance(r.get("started_at"), str) and opt(r, "episode_id", "tenant") and _finite_numbers(r)
    if kind == "end":
        return isinstance(r.get("ended_at"), str) and _finite_numbers(r)
    if kind not in ("start", "event"):
        return False
    e = r.get("event")
    return (
        isinstance(e, dict)
        and isinstance(cast("dict[str, Any]", e).get("type"), str)
        and opt(cast("dict[str, Any]", e), "id", "started_at", "episode_id", "wait_id", "tool_name", "call_id")
        and _finite_numbers(r)
    )


class JsonlStore:
    """Append-only JSONL files: ``<dir>/<tenant>/<trajectory>/<segment>.records.jsonl``, each name the lowercase hex
    of its id (tenant directories ``t<hex>``, ``_`` for none), so ids that differ only in case or contain any character
    stay apart on every filesystem. One file per segment, so every file has exactly one writer and recovery never
    interleaves with a slow old process. A line that does not parse (a torn write) is skipped; a write always starts
    on a new line and is retried until every byte is written. ``fsync=True`` syncs every record. Create it with
    ``jsonl(dir)``."""

    def __init__(self, dir: str | os.PathLike[str], *, fsync: bool = False) -> None:
        self._dir = os.fspath(dir)
        self._fsync = fsync
        self._files: dict[str, tuple[int, bool]] = {}  # file -> (last seq, ends with a newline)

    @staticmethod
    def _tenant_name(tenant: str | None) -> str:
        return "_" if tenant is None else "t" + _hex_name(tenant, "tenant")

    def _traj_dir(self, k: TrajectoryKey) -> str:
        return os.path.join(self._dir, self._tenant_name(_tenant_of(k)), _hex_name(k["trajectory_id"], "trajectory id"))

    @staticmethod
    def _text(file: str) -> str:
        with open(file, encoding="utf-8", errors="replace", newline="") as fh:
            return fh.read()

    @staticmethod
    def _parse_lines(text: str) -> _Records:
        out: _Records = []
        seen: set[tuple[str, int]] = set()
        for line in text.split("\n"):
            if line == "":
                continue
            ok, value = parse_json(line)
            # A line that does not parse is a torn write (a crash or full disk mid-record): never committed. Only a
            # record this store wrote counts; a duplicate (segment_id, seq), e.g. from a write retried after a failed
            # fsync, is read once.
            if not ok or not isinstance(value, dict):
                continue
            r = cast("dict[str, Any]", value)
            seg, seq = r.get("segment_id"), _safe_seq(r.get("seq"))
            if (
                isinstance(r.get("kind"), str)
                and isinstance(seg, str)
                and seq is not None
                and _well_formed(r)
                and (seg, seq) not in seen
            ):
                r["seq"] = seq
                seen.add((seg, seq))
                out.append(r)
        return out

    def _read_all(self, k: TrajectoryKey) -> _Records:
        d = self._traj_dir(k)
        if not os.path.isdir(d):
            return []
        return log_order(
            [
                r
                for f in os.listdir(d)
                if f.endswith(_SUFFIX) and not os.path.isdir(os.path.join(d, f))
                for r in self._parse_lines(self._text(os.path.join(d, f)))
            ]
        )

    def _write_all(self, fd: int, text: str) -> None:
        data = memoryview(text.encode("utf-8"))
        offset = 0
        while offset < len(data):
            offset += os.write(fd, data[offset:])  # a write may take fewer bytes than asked

    def append(self, key: TrajectoryKey, records: Sequence[TrajectoryRecord]) -> None:
        _check_key(key, records)
        d = self._traj_dir(key)
        if not os.path.isdir(d):
            # The same trajectory id under another tenant is refused.
            own = self._tenant_name(_tenant_of(key))
            traj = _hex_name(key["trajectory_id"], "trajectory id")
            if os.path.isdir(self._dir):
                for t in os.listdir(self._dir):
                    if t != own and os.path.isdir(os.path.join(self._dir, t, traj)):
                        raise _mismatch(key["trajectory_id"])
            os.makedirs(d, exist_ok=True)
        for r in records:
            file = os.path.join(d, _hex_name(r["segment_id"], "segment id") + _SUFFIX)
            state = self._files.get(file)
            if state is None:
                text = self._text(file) if os.path.exists(file) else ""
                last = max([-1, *(x["seq"] for x in self._parse_lines(text))])
                state = self._files[file] = (last, text == "" or text.endswith("\n"))
            last, newline = state
            if r["seq"] <= last:
                continue  # at-least-once: already written
            fd = os.open(file, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o666)
            try:
                self._write_all(fd, ("" if newline else "\n") + _dumps(r) + "\n")
                if self._fsync:
                    os.fsync(fd)
            except BaseException:
                self._files[file] = (last, False)  # the write may have left torn bytes: the next one starts a new line
                raise
            finally:
                os.close(fd)
            self._files[file] = (r["seq"], True)

    def read(self, key: TrajectoryKey, *, after: str | None = None) -> tuple[_Records, str]:
        _check_key(key)
        records = self._read_all(key)
        cursor = _parse_cursor(after)
        return _after_cursor(records, cursor), _cursor_of(records, cursor)

    def list(self, *, tenant: str | None = None, before: str | None = None, limit: int | None = None) -> _Stored:
        if not os.path.isdir(self._dir):
            return []
        tenants = [self._tenant_name(tenant)] if tenant is not None else sorted(os.listdir(self._dir))
        out: _Stored = []
        for t in tenants:
            td = os.path.join(self._dir, t)
            if not os.path.isdir(td) or not (t == "_" or (t.startswith("t") and _ours(t[1:]))):
                continue
            for name in sorted(os.listdir(td)):
                if not _ours(name) or not os.path.isdir(os.path.join(td, name)):
                    continue
                key = cast(
                    "TrajectoryKey",
                    {"trajectory_id": _unhex(name)}
                    if t == "_"
                    else {"tenant": _unhex(t[1:]), "trajectory_id": _unhex(name)},
                )
                records = self._read_all(key)
                if records:
                    out.append(_summary(key, records))
        return _filtered(out, before, limit)

    def delete(self, key: TrajectoryKey) -> None:
        _check_key(key)
        d = self._traj_dir(key)
        for file in [f for f in self._files if os.path.dirname(f) == d]:
            del self._files[file]
        shutil.rmtree(d, ignore_errors=True)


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
    """A Sink that writes one segment of a trajectory to a store. Create it with ``store_sink``.

    Writes are in order: a sync store writes through; an async store's appends are chained one after another, and after
    the first failure nothing more is written (a log with a hole is worse than a short one) and ``flush`` raises it."""

    __slots__ = (
        "_attributes",
        "_chain",
        "_clock",
        "_episode_id",
        "_failure",
        "_key",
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
        ordinal: int | None = None,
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
        _check_key(self._key)
        self.segment_id: str = UlidIds(clock=self._clock).next("seg")
        self._seq = 0
        self._chain: Awaitable[None] | None = None
        self._failure: Exception | None = None
        segment: TrajectoryRecord = {**self._base(), "kind": "segment", "started_at": iso_timestamp(self._clock.now())}
        if ordinal is not None:
            segment["ordinal"] = ordinal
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

    def _fail(self, err: Exception) -> None:
        if self._failure is None:
            self._failure = err

    @staticmethod
    def _schedule(work: Awaitable[None]) -> Awaitable[None]:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return work  # no loop yet: it runs when flushed
        return asyncio.ensure_future(work)  # in flight now, like a started promise

    async def _first(self, done: Awaitable[None]) -> None:
        try:
            await done
        except Exception as err:
            self._fail(err)

    async def _then(self, prev: Awaitable[None], stored: TrajectoryRecord) -> None:
        await prev
        if self._failure is not None:
            return
        try:
            done = self._store.append(self._key, [stored])
            if inspect.isawaitable(done):
                await done
        except Exception as err:
            self._fail(err)

    def _write(self, record: TrajectoryRecord) -> None:
        if self._failure is not None:
            return
        stored = self._redact(record) if self._redact is not None else record
        if self._chain is None:
            try:
                done = self._store.append(self._key, [stored])
            except Exception as err:
                self._fail(err)
                return
            if inspect.isawaitable(done):
                self._chain = self._schedule(self._first(done))
            return
        self._chain = self._schedule(self._then(self._chain, stored))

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
        chain = self._chain
        if chain is not None:
            if not isinstance(chain, asyncio.Future):
                chain = self._chain = asyncio.ensure_future(chain)  # a chain that was waiting for a loop
            await chain
        if self._failure is not None:
            raise self._failure

    def flush_sync(self) -> None:
        chain = self._chain
        if chain is not None and not (isinstance(chain, asyncio.Future) and chain.done()):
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
    ordinal: int | None = None,
) -> StoreSink:
    """Open a segment of ``trajectory_id`` in ``store`` and return the sink that records into it. ``redact`` runs on
    every record before it is written (FOUNDATIONS 8.3): drop or mask personal data there. ``ordinal`` is how many
    segments the trajectory already had when this one opened; it orders recoveries despite clock skew."""
    return StoreSink(
        store,
        trajectory_id=trajectory_id,
        episode_id=episode_id,
        tenant=tenant,
        input=input,
        attributes=attributes,
        redact=redact,
        clock=clock,
        ordinal=ordinal,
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

    def _open(self, read: tuple[_Records, str]) -> Trace:
        records = read[0]
        if self._exclusive and records:
            raise ViewportError(
                "core.trajectory_exists", f"trajectory {self._args['trajectory_id']} already has records"
            )
        if self._trace is not None:
            raise RuntimeError("a durable_trace can be entered once; create a new one per with block")
        a = self._args
        recovery = any(r["kind"] == "segment" and r.get("episode_id") == a["episode_id"] for r in records)
        given: Mapping[str, Any] | None = a["attributes"]
        attributes = {**(given or {}), SEGMENT_ATTRIBUTES["recovery"]: True} if recovery else given
        sink = store_sink(
            a["store"],
            trajectory_id=a["trajectory_id"],
            episode_id=a["episode_id"],
            tenant=a["tenant"],
            input=a["input"],
            attributes=attributes,
            redact=a["redact"],
            clock=a["clock"],
            ordinal=sum(1 for r in records if r["kind"] == "segment"),
        )
        ids = a["ids"] or SeededIds(_dumps([a["tenant"], a["trajectory_id"], a["episode_id"]]))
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
        return self._open(_settle_sync(self._args["store"].read(self._key())))

    def __exit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> Literal[False]:
        self._close(exc_type, exc, tb).flush_sync()
        return False

    async def __aenter__(self) -> Trace:
        return self._open(await _settle(self._args["store"].read(self._key())))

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
    unchanged. ``episode_id`` is required: every execution of the same episode (first run and recoveries) passes the
    same id, and different episodes different ids; it seeds the body's ids, so two episodes can never reuse each
    other's (``core.store_invalid`` without it). ``exclusive`` raises ``core.trajectory_exists`` when the trajectory
    already has records (the default appends, a recovery). Ids default to
    ``SeededIds(json([tenant, trajectory_id, episode_id]))``, so the (deterministic) body emits the same ids on
    recovery."""
    if not isinstance(episode_id, str) or episode_id == "":
        raise ViewportError(
            "core.store_invalid", "durable_trace needs an episode_id (the same for every execution of one episode)"
        )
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
        self._scope = with_ids(SeededIds(_dumps([current_scope().tenant, self._key])))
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
    """Run one durable step: ids seeded by the scope's tenant and ``key`` (the host's execution identity, e.g.
    ``f"{workflow_id}:{step_id}"``), so a re-executed step emits the same ids and two tenants never share them, and
    every store sink in scope flushed when the block ends, so the step's records are durable before the runtime
    checkpoints it. Use it as ``with`` or ``async with``."""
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
    return _stripped(a) == _stripped(b)


def _stripped(e: Mapping[str, Any]) -> str:
    return stable_json({k: v for k, v in e.items() if k not in ("started_at", "latency_ms", "episode_id")})


def _hk(v: object) -> str:
    """A dictionary key for an id or wait id of any JSON type (``1`` and ``true`` stay distinct, as in JavaScript)."""
    return stable_json(v)


@dataclass(slots=True)
class _Seg:
    id: str
    episode: str
    started_at: str = ""
    ended_at: str | None = None
    first: float | None = None
    last: float | None = None
    last_at: str = ""
    end: TrajectoryRecord | None = None
    open: TrajectoryRecord | None = None

    def touch(self, iso: object) -> None:
        t = _ms_or_none(iso)
        if t is None:
            return
        if self.first is None or t < self.first:
            self.first = t
        if self.last is None or t > self.last:
            self.last = t
            self.last_at = cast("str", iso)


@dataclass(slots=True)
class _Placed:
    event: dict[str, Any]
    order: int
    seg: _Seg
    attempts: int = 1


def _safe_seq(value: object) -> int | None:
    """``seq`` as a safe integer (abs <= 2**53 - 1), or None. Like JS ``JSON.parse``, ``3.0`` and ``4e0`` are the
    integer 3 and 4; a bool is not a number."""
    if isinstance(value, bool):
        return None
    if isinstance(value, float):
        if not math.isfinite(value) or not value.is_integer():
            return None
        value = int(value)
    if isinstance(value, int) and abs(value) <= MAX_SAFE_INTEGER:
        return value
    return None


def stitch(records: Sequence[TrajectoryRecord]) -> Trajectory:
    """Stitch records into one trajectory (any order; they are put in log order first). Pure and O(n log n); the rules
    are DESIGN.md's and the vectors in spec/conformance/stitch/ pin them in both languages. Records are never
    modified."""
    return Trajectory.model_validate(_stitch_dict(records))


def _stitch_dict(input_records: Sequence[TrajectoryRecord]) -> dict[str, Any]:
    if len(input_records) == 0:
        raise ViewportError("core.trajectory_not_found", "no records to stitch")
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
            s.touch(r["started_at"])
        elif r["kind"] == "end":
            s.end = r
            s.ended_at = r["ended_at"]
            s.touch(r["ended_at"])
        else:
            s.touch(r["event"].get("started_at"))
    ordered = list(segs.values())
    # A segment without its opening record (a failed first write) starts at its earliest timestamp.
    for s in ordered:
        if s.started_at == "":
            if s.first is not None:
                s.started_at = iso_timestamp(s.first)
            else:
                s.started_at = next((x.started_at for x in ordered if x.started_at != ""), "1970-01-01T00:00:00.000Z")
    # Log order (ordinal first) decides the newest segment of each episode, never the wall clock.
    newest: dict[str, _Seg] = {}
    for s in ordered:
        newest[s.episode] = s

    def live(s: _Seg) -> bool:
        return newest[s.episode] is s and s.end is None

    # Keyed by (id, type, tool, call): a retry of the same operation replaces its earlier finish, a different event that
    # reuses the id is its own entry (reported once), and every lookup is O(1).
    def op_key(e: Mapping[str, Any]) -> str:
        return stable_json([e.get("id"), e.get("type"), e.get("tool_name"), e.get("call_id")])

    finished: dict[str, _Placed] = {}
    ops_per_id: dict[str, int] = {}
    extra: list[_Placed] = []
    started: dict[str, dict[str, _Placed]] = {}  # open spans per id, keyed by operation, in start order
    diagnostics: list[dict[str, Any]] = []
    for order, r in enumerate(records):
        if r["kind"] not in ("start", "event"):
            continue
        seg = segs[r["segment_id"]]
        e: dict[str, Any] = {**r["event"], "episode_id": _nn(r["event"].get("episode_id"), seg.episode)}
        eid = e.get("id", _MISS)
        if eid is _MISS:
            if r["kind"] == "event":
                extra.append(_Placed(e, order, seg))
            continue
        id_key = _hk(eid)
        key = op_key(e)
        # Every open span is kept. A finish closes the open start of its own operation, or else the earliest open start
        # of its id (``set()`` may have added call_id or changed fields first). A replayed start of an operation that
        # already finished is not a new span; a start that reuses a finished id for another operation is reported.
        open_spans = started.get(id_key)
        if r["kind"] == "start":
            if key in finished or (open_spans is not None and key in open_spans):
                continue
            # Another span already finished or still open on this id: a reused id, reported once per start.
            if id_key in ops_per_id or open_spans:
                diagnostics.append({"code": "core.id_conflict", "id": eid})
            if open_spans is None:
                open_spans = started[id_key] = {}
            open_spans[key] = _Placed(e, order, seg)
            continue
        if open_spans:
            # Close the open span of this operation; else the one of the same type and tool (``set()`` added a
            # call_id); else the earliest open one (``set()`` changed more).
            close: str | None = key if key in open_spans else None
            if close is None:
                for k2, p in open_spans.items():
                    if p.event.get("type", _MISS) == e.get("type", _MISS) and p.event.get("tool_name", _MISS) == e.get(
                        "tool_name", _MISS
                    ):
                        close = k2
                        break
            del open_spans[close if close is not None else next(iter(open_spans))]
        prev = finished.get(key)
        if prev is None:
            ops = ops_per_id.get(id_key, 0)
            if ops > 0:
                diagnostics.append({"code": "core.id_conflict", "id": eid})  # a different event reusing an id
            ops_per_id[id_key] = ops + 1
            finished[key] = _Placed(e, order, seg)
        elif not _replay(prev.event, e):
            # The same operation finished again with another outcome (a retry): the last wins at its own place,
            # counted, and named, so a step that forgot durable_step can never replace another step's event silently.
            # An identical re-run (a deterministic replay) keeps the first.
            finished[key] = _Placed(e, order, seg, prev.attempts + 1)
            diagnostics.append({"code": "core.id_replaced", "id": eid})
    placed = [*finished.values(), *extra]
    for p in (p for spans in started.values() for p in spans.values()):
        if live(p.seg):
            placed.append(p)
        else:
            error = {"type": "core.interrupted", "message": "the process stopped before this span finished"}
            placed.append(_Placed({**p.event, "error": error}, p.order, p.seg))
    placed.sort(key=lambda p: p.order)
    events = [
        {**p.event, "attributes": {**_nn(p.event.get("attributes"), {}), "attempts": p.attempts}}
        if p.attempts > 1
        else p.event
        for p in placed
    ]

    # Waits pair by wait_id in any order; a resume without waited_ms gets it from its suspend (never negative).
    suspends: dict[str, dict[str, Any]] = {}
    resumed: set[str] = set()
    for e in events:
        w = e.get("wait_id", _MISS)
        if w is _MISS:
            continue
        if e.get("type") == "suspend" and _hk(w) not in suspends:
            suspends[_hk(w)] = e
        if e.get("type") == "resume":
            resumed.add(_hk(w))
    for e in events:
        w = e.get("wait_id", _MISS)
        if e.get("type") != "resume" or w is _MISS or "waited_ms" in e:
            continue
        sus = suspends.get(_hk(w))
        start = _ms_or_none(sus.get("started_at")) if sus is not None else None
        end = _ms_or_none(e.get("started_at"))
        if start is not None and end is not None:
            e["waited_ms"] = round_ms(max(0.0, end - start))
    waiting = any(w not in resumed for w in suspends)

    first, last = ordered[0], ordered[-1]
    last_seg = first
    for s in ordered:
        if (-math.inf if s.last is None else s.last) > (-math.inf if last_seg.last is None else last_seg.last):
            last_seg = s
    last_at = last_seg.last_at or first.started_at

    def seg_status(s: _Seg) -> str:
        return "ended" if s.end else "open" if live(s) else "interrupted"

    def active_ms(s: _Seg) -> float:
        ended = _ms_or_none(s.ended_at)
        until = ended if ended is not None else (s.last if s.last is not None else 0.0)
        began = _ms_or_none(s.started_at)
        return max(0.0, until - (began if began is not None else 0.0))

    episodes: list[dict[str, Any]] = []
    by_episode: dict[str, dict[str, Any]] = {}
    for s in ordered:
        ep = by_episode.get(s.episode)
        if ep is None:
            ep = by_episode[s.episode] = {"id": s.episode, "started_at": s.started_at, "segments": []}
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
    if waiting:
        status = "suspended"
    elif last.end:
        status = "failed" if _truthy(last.end.get("error")) else "completed"
    else:
        status = "running" if live(last) else "interrupted"

    began = _ms_or_none(first.started_at)
    latest = _ms_or_none(last_at)
    t: dict[str, Any] = {
        "$schema": TRAJECTORY_SCHEMA_URL,
        "id": records[0]["trajectory_id"],
        "started_at": first.started_at,
        "latency_ms": round_ms(
            max(0.0, (latest if latest is not None else 0.0) - (began if began is not None else 0.0))
        ),
    }
    opener = next((s.open for s in ordered if s.open is not None and "tenant" in s.open), None)
    if opener is not None:
        t["tenant"] = opener["tenant"]
    if first.open is not None and "input" in first.open:
        t["input"] = first.open["input"]
    if last.end is not None:
        for k in ("output", "error"):
            if k in last.end:
                t[k] = last.end[k]
    t["attributes"] = {
        "status": status,
        "active_ms": round_ms(sum(active_ms(s) for s in ordered)),
        "last_at": last_at,
        "episodes": episodes,
        **({"diagnostics": diagnostics} if diagnostics else {}),
    }
    t["events"] = events
    return t
