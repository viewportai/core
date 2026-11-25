"""Edges of the json_schema interpreter that the conformance vectors do not reach."""

from __future__ import annotations

from typing import Any

import pytest

from viewportai.core._jsonschema import CompiledJsonSchema, JsonSchemaError, SchemaProblem, compile_json_schema


def compiled(schema: Any) -> CompiledJsonSchema:
    c = compile_json_schema(schema)
    assert isinstance(c, CompiledJsonSchema), c
    return c


def errors(schema: Any, value: object) -> list[tuple[str, str]]:
    return [(e.path, e.keyword) for e in compiled(schema).validate(value)]


def test_problems_are_collected() -> None:
    problems = compile_json_schema(
        {"pattern": 1, "patternProperties": {"(": {}}, "anyOf": [], "$defs": [], "not": 3, "$ref": 5}
    )
    assert isinstance(problems, list)
    assert {p.path for p in problems} >= {"pattern", 'patternProperties["("]', "anyOf", '["$defs"]', "not", '["$ref"]'}
    assert all(isinstance(p, SchemaProblem) for p in problems)


def test_refs_resolve_pointers_into_arrays_and_escaped_names() -> None:
    schema: dict[str, Any] = {
        "$defs": {"a/b": {"type": "string"}, "wrap": {"anyOf": [{"type": "number"}]}},
        "properties": {
            "x": {"$ref": "#/$defs/a~1b"},
            "y": {"$ref": "#/$defs/wrap/anyOf/0"},
            "z": {"$ref": "#/%24defs/a~1b"},
        },
    }
    assert errors(schema, {"x": 1, "y": "s", "z": 2}) == [("x", "type"), ("y", "type"), ("z", "type")]
    for bad in (
        "#/$defs/wrap/anyOf/9",
        "#/$defs/wrap/anyOf/x",
        "#/$defs/a~1b/type/deeper",
        "other.json#/a",
        "#/%E0%A4%A",
    ):
        assert isinstance(compile_json_schema({"$ref": bad}), list), bad


def test_boolean_schemas_and_keywords_that_only_apply_to_their_type() -> None:
    assert errors(True, 1) == []
    assert errors(False, 1) == [("", "false")]
    assert errors({"minLength": 1, "minimum": 5, "minItems": 1, "required": ["a"]}, None) == []


def test_object_and_array_keywords() -> None:
    schema: dict[str, Any] = {
        "maxProperties": 1,
        "dependentSchemas": {"a": {"required": ["b"]}},
        "properties": {"a": {}},
        "additionalProperties": {"type": "string"},
    }
    assert errors(schema, {"a": 1, "c": 2}) == [("c", "type"), ("b", "required"), ("", "maxProperties")]
    assert errors({"maxItems": 1, "items": {"type": "number"}, "uniqueItems": True}, [1, 1]) == [
        ("", "maxItems"),
        ("", "uniqueItems"),
    ]
    assert errors({"maxLength": 1}, "ab") == [("", "maxLength")]
    assert errors({"anyOf": [{"type": "string"}]}, 1) == [("", "anyOf")]
    assert errors({"if": {"type": "string"}, "then": {"minLength": 2}}, "a") == [("", "minLength")]
    assert errors({"if": {"type": "string"}, "then": {"minLength": 2}}, 1) == []


def test_errors_are_values() -> None:
    e = compiled({"type": "string"}).validate(1)[0]
    assert e == JsonSchemaError("", "type", "expected string, got number")
    with pytest.raises(AttributeError):
        e.path = "x"  # type: ignore[misc]
