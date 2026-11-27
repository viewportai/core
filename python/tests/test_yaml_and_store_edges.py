"""Twin of the YAML and store edge-case tests in ts/test/regressions.test.ts: BOM after the start, final
newline, compact nesting, raw parser exceptions, malformed jsonl records and open spans per operation."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from viewportai.core import SpecError
from viewportai.core.store import jsonl, stitch
from viewportai.core.yaml import MAX_DEPTH, load_yaml


def _issue(text: str) -> Any:
    with pytest.raises(SpecError) as info:
        load_yaml(text)
    assert info.value.code == "core.yaml_invalid"
    return info.value.issues[0]


def test_bom_is_allowed_only_at_the_start() -> None:
    assert load_yaml("\ufeffa: 1\n").value == {"a": 1}
    i = _issue("a: 1\n\ufeffb: 2\n")
    assert (i.code, i.line, i.column) == ("yaml_syntax", 2, 1)
    assert "byte order mark" in i.message
    assert _issue("a: \ufeff1\n").column == 4


def test_a_missing_final_newline_is_added() -> None:
    assert load_yaml("a: |\n  x").value == {"a": "x\n"}
    assert load_yaml("a: |-\n  x").value == {"a": "x"}
    assert load_yaml("").value is None
    issue = _issue("a: [1,\n  2")
    assert (issue.line, issue.column, issue.message) == (1, 4, "unclosed [; add the matching ]")


def test_compact_block_nesting_is_capped() -> None:
    assert load_yaml("- " * 10 + "x\n").value is not None
    i = _issue("a:\n" + "- " * (MAX_DEPTH + 1) + "x\n")
    assert (i.code, i.line, i.column) == ("nesting_limit", 2, 2 * MAX_DEPTH - 1)  # at the dash past the cap
    assert _issue("  " + "- " * (MAX_DEPTH + 1) + "x").code == "nesting_limit"


@pytest.mark.parametrize(
    ("text", "column"),
    [("%YAML 1.3\n---\na: 1\n", 1), ("%YAML 1.0\n---\na: 1\n", 1), ('"\\U00110000"', 2), ('"\\UFFFFFFFF"', 2)],
)
def test_parser_errors_are_spec_errors(text: str, column: int) -> None:
    i = _issue(text)
    assert (i.code, i.line, i.column) == ("yaml_syntax", 1, column)
    assert i.message != ""
    assert "\n" not in i.message


def _hex(s: str) -> str:
    return s.encode().hex()


def _read(tmp_path: Path, lines: list[str]) -> list[dict[str, Any]]:
    d = tmp_path / "_" / _hex("trj_1")
    d.mkdir(parents=True)
    (d / f"{_hex('seg_a')}.records.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return [dict(r) for r in jsonl(tmp_path).read({"trajectory_id": "trj_1"})[0]]


def _rec(seq: int, kind: str, **rest: Any) -> str:
    return json.dumps({"trajectory_id": "trj_1", "segment_id": "seg_a", "seq": seq, "kind": kind, **rest})


def test_malformed_records_are_skipped(tmp_path: Path) -> None:
    ok = {"type": "tool_call", "id": "e1"}
    lines = [
        _rec(0, "segment", started_at="2026-01-01T00:00:00.000Z"),
        _rec(1, "segment"),  # no started_at
        _rec(2, "segment", started_at="2026-01-01T00:00:00.000Z", tenant=5),
        _rec(3, "segment", started_at="2026-01-01T00:00:00.000Z", episode_id=None),
        _rec(4, "end"),
        _rec(5, "end", ended_at=1),
        _rec(6, "event", event={"id": "e1"}),  # no type
        _rec(7, "event", event={"type": "x", "id": 3}),
        _rec(8, "event", event={"type": "x", "call_id": None}),
        _rec(9, "start", event=[]),
        _rec(10, "event", event={**ok, "n": 1}),
        _rec(11, "event", event={"type": "x", "id": "e2", "n": "1" + "0" * 400}),  # Infinity in JSON.parse
        _rec(12, "event", event={"type": "x", "id": "e3", "n": [1e999]}).replace("Infinity", "1e999"),
        _rec(13, "event", event={"type": "x", "id": "e4", "n": 1.5}),
        _rec(14, "other"),
    ]
    lines[11] = lines[11].replace('"1' + "0" * 400 + '"', "1" + "0" * 400)
    got = _read(tmp_path, lines)
    assert [r["seq"] for r in got] == [0, 10, 13]


def test_deep_or_oversized_records_are_skipped_and_listing_still_works(tmp_path: Path) -> None:
    def deep(n: int) -> str:
        return "[" * n + "]" * n

    def line(seq: int, payload: str) -> str:
        return (
            f'{{"trajectory_id":"trj_1","segment_id":"seg_a","seq":{seq},"kind":"event",'
            f'"event":{{"type":"x","id":"e{seq}","n":{payload}}}}}'
        )

    lines = [
        _rec(0, "segment", started_at="2026-01-01T00:00:00.000Z"),
        line(1, deep(254)),
        line(2, deep(255)),
        line(3, deep(600)),
        line(4, "1" + "0" * 308),
        line(5, "1" + "0" * 309),
    ]
    assert [r["seq"] for r in _read(tmp_path, lines)] == [0, 1, 4]
    assert [s["trajectory_id"] for s in jsonl(tmp_path).list()] == ["trj_1"]


def _ev(kind: str, i: str, **rest: Any) -> dict[str, Any]:
    return {"event": {"id": i, "type": "tool_call", **rest}, "kind": kind}


def _rows(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    segs = [
        {"trajectory_id": "t", "segment_id": "s", "seq": 0, "kind": "segment", "started_at": "2026-01-01T00:00:00.000Z"}
    ]
    body = [{"trajectory_id": "t", "segment_id": "s", "seq": n + 1, **r} for n, r in enumerate(records)]
    end = {"trajectory_id": "t", "segment_id": "s", "seq": 99, "kind": "end", "ended_at": "2026-01-01T00:00:01.000Z"}
    return [*segs, *body, end]  # type: ignore[list-item]


def test_finish_closes_the_matching_operation_then_same_tool_then_earliest() -> None:
    recs = _rows(
        [
            _ev("start", "a", tool_name="x"),
            _ev("start", "a", tool_name="y", call_id="c"),
            _ev("event", "a", tool_name="y", call_id="c2"),  # same type and tool: closes the y span
        ]
    )
    out = stitch(recs)  # type: ignore[arg-type]
    events = [e.model_dump(exclude_none=True) for e in out.events]
    assert [e.get("tool_name") for e in events] == ["x", "y"]
    assert [bool(e.get("error")) for e in events] == [True, False]  # x stays open, then is interrupted
    assert (out.attributes or {})["diagnostics"] == [{"code": "core.id_conflict", "id": "a"}]
