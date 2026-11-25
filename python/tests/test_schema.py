"""``viewportai.core.schema``: validators, parse, define_validator and source locations."""

from __future__ import annotations

from typing import Any

import pytest

from viewportai.core import Budget, SpecError, SpecIssue, ToolDescriptor, Trajectory
from viewportai.core.schema import (
    SCHEMAS,
    VALIDATORS,
    define_validator,
    finish,
    issue_message,
    parse,
    parse_issue_path,
    validate,
)
from viewportai.core.yaml import load_yaml


def test_parse_returns_models_where_core_has_them() -> None:
    t = parse("trajectory/v1", {"events": [{"type": "tool_call", "tool_name": "x"}]})
    assert isinstance(t, Trajectory)
    assert t.tool_calls()[0].tool_name == "x"
    assert isinstance(parse("budget/v1", {"tokens": 5}), Budget)
    assert isinstance(parse("tool/v1", {"name": "x", "input_schema": {}}), ToolDescriptor)
    assert parse("range/v1", {"min": 1}) == {"min": 1}
    assert parse("matcher/v1", {"gt": 1}) == {"gt": 1}


def test_parse_raises_with_every_issue() -> None:
    with pytest.raises(SpecError) as info:
        parse("budget/v1", {"tokns": 1, "cost_usd": -1})
    assert info.value.code == "core.spec_invalid"
    assert str(info.value) == (
        'budget/v1 is invalid (2 issues)\n  cost_usd: expected >= 0\n  tokns: unknown key. Did you mean "tokens"?'
    )
    with pytest.raises(SpecError) as info:
        parse("matcher/v1", {"gt": "x"}, file="policy.yaml")
    assert info.value.code == "core.matcher_invalid"
    assert info.value.issues[0].file == "policy.yaml"


def test_issues_are_located_through_a_yaml_source() -> None:
    text = "budget:\n  tokens: 10\n  tokns: 5\n  cost_usd: -1\n"
    doc = load_yaml(text, file="case.yaml")
    issues = validate("budget/v1", doc.value["budget"], at=("budget",), source=doc)
    assert [(i.path, i.file, i.line, i.column) for i in issues] == [
        ("budget.cost_usd", "case.yaml", 4, 13),
        ("budget.tokns", "case.yaml", 3, 3),  # unknown keys point at the key
    ]
    missing = validate("tool/v1", load_yaml("name: x\n").value, source=load_yaml("name: x\n", file="t.yaml"))
    assert [(i.path, i.line, i.column) for i in missing] == [("input_schema", 1, 1)]  # nearest located parent


def test_validator_objects() -> None:
    v = VALIDATORS["range/v1"]
    assert v.id == "range/v1"
    assert v.schema is SCHEMAS["range/v1"]
    assert v.is_valid(2)
    assert not v.is_valid({"min": 2, "max": 1})


def test_define_validator_for_a_package_schema() -> None:
    schema: dict[str, Any] = {
        "$id": "https://getviewport.com/schemas/evals/case/v1.json",
        "type": "object",
        "additionalProperties": False,
        "required": ["id"],
        "properties": {
            "id": {"type": "string", "minLength": 1},
            "runs": {"$ref": "https://getviewport.com/schemas/range/v1.json"},
            "budget": {"$ref": "https://getviewport.com/schemas/budget/v1.json"},
            "x": {"exclusiveMinimum": 0, "exclusiveMaximum": 5, "minItems": 2, "maxLength": 1},
        },
        "patternProperties": {"^x-": {}},
    }

    def refine(value: Any) -> list[SpecIssue]:
        return [SpecIssue(path="id", code="reserved", message="reserved id")] if value.get("id") == "all" else []

    v = define_validator(schema, refine=refine)
    assert v.id == "evals/case/v1"
    assert v.validate({"id": "a", "x-extra": 1}) == []
    assert [(i.path, i.code) for i in v.validate({"id": "all"})] == [("id", "reserved")]
    issues = v.validate({"idd": "a", "runs": -1, "budget": {"tokens": "x"}, "x": 5})
    assert [(i.path, i.code, i.message, i.suggestion) for i in issues] == [
        ("budget.tokens", "type", "expected number, got string", None),
        ("id", "required", "missing", None),
        ("idd", "unknown_key", "unknown key", "id"),
        ("runs", "minimum", "expected >= 0", None),
        ("x", "exclusive_maximum", "expected < 5", None),
    ]
    with pytest.raises(SpecError) as info:
        v.parse({}, file="refund.yaml")
    assert str(info.value) == "refund.yaml is invalid (1 issue)\n  refund.yaml id: missing"
    assert info.value.issues[0].file == "refund.yaml"


def test_define_validator_with_extra_registry_and_id() -> None:
    shared = {"$id": "https://example.com/defs.json", "$defs": {"name": {"type": "string", "pattern": "^[a-z]+$"}}}
    v = define_validator(
        {"properties": {"n": {"$ref": "https://example.com/defs.json#/$defs/name"}}}, id="mine", registry=[shared]
    )
    assert v.id == "mine"
    assert [(i.code, i.message) for i in v.validate({"n": "A"})] == [("pattern", "expected to match /^[a-z]+$/")]
    anonymous = define_validator({"title": "Thing", "type": "object"})
    assert anonymous.id == "Thing"


def test_message_table() -> None:
    assert issue_message("minItems", 1, []) == ("min_items", "expected at least 1 item")
    assert issue_message("minProperties", 2, {}) == ("min_properties", "expected at least 2 keys")
    assert issue_message("const", "x", "y") == ("const", 'expected "x"')
    assert issue_message("uniqueItems", True, [1, 1]) == ("unique_items", "failed uniqueItems")


def test_issue_paths_round_trip() -> None:
    assert parse_issue_path('a.b[0]["c d"].e') == ["a", "b", 0, "c d", "e"]
    assert parse_issue_path("") == []
    with pytest.raises(ValueError, match="invalid issue path"):
        parse_issue_path("a..b")


def test_finish_sorts_by_code_point_and_prefixes() -> None:
    issues = [SpecIssue("b", "x", "m"), SpecIssue("a", "y", "m"), SpecIssue("[0]", "z", "m")]
    assert [i.path for i in finish(issues, at=("root",), file="f")] == ["root.a", "root.b", "root[0]"]
