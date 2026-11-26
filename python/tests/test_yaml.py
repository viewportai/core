"""``viewportai.core.yaml``. Cross-language behavior is pinned by spec/conformance/yaml."""

from __future__ import annotations

import pytest

from viewportai.core import SpecError
from viewportai.core.yaml import MAX_ALIAS_NODES, SourcePosition, YamlDocument, load_yaml


def test_loads_a_case_file_with_locations() -> None:
    doc = load_yaml("id: refund\nexpect:\n  tools: [lookup, issue_refund]\n", file="evals/refund.yaml")
    assert isinstance(doc, YamlDocument)
    assert doc.value == {"id": "refund", "expect": {"tools": ["lookup", "issue_refund"]}}
    assert doc.file == "evals/refund.yaml"
    assert doc.locate(["expect", "tools", 1]) == SourcePosition(3, 19)
    assert doc.locate(("expect",), "key") == SourcePosition(2, 1)
    assert doc.locate(["nope"]) is None


def test_errors_carry_file_line_and_column() -> None:
    with pytest.raises(SpecError) as info:
        load_yaml("a: 1\na: 2\n", file="x.yaml")
    err = info.value
    assert err.code == "core.yaml_invalid"
    assert str(err) == 'x.yaml is invalid (1 issue)\n  x.yaml:2:1 a: duplicate key "a" (first at line 1)'


def test_syntax_errors_are_spec_errors() -> None:
    with pytest.raises(SpecError) as info:
        load_yaml("a: [1, 2\n")
    assert info.value.issues[0].code == "yaml_syntax"
    assert (info.value.issues[0].line, info.value.issues[0].column) == (1, 4)  # where the [ opens


def test_alias_expansion_is_capped() -> None:
    lines = ["a: &a [x, x, x, x, x, x, x, x, x, x]"]
    for i in range(1, 6):
        prev = chr(ord("a") + i - 1)
        name = chr(ord("a") + i)
        lines.append(f"{name}: &{name} [" + ", ".join([f"*{prev}"] * 10) + "]")
    with pytest.raises(SpecError) as info:
        load_yaml("\n".join(lines) + "\n")
    assert info.value.issues[0].code == "alias_limit"
    assert str(MAX_ALIAS_NODES) in info.value.issues[0].message


def test_aliases_are_copies() -> None:
    doc = load_yaml("a: &x {k: [1]}\nb: *x\n")
    assert doc.value["a"] == doc.value["b"]
    assert doc.value["a"] is not doc.value["b"]


def test_never_constructs_python_objects() -> None:
    with pytest.raises(SpecError) as info:
        load_yaml("!!python/object/apply:os.system ['echo hi']\n")
    assert info.value.issues[0].code == "unsupported_tag"


def test_bom_is_ignored() -> None:
    assert load_yaml("\ufeffa: 1\n").value == {"a": 1}
