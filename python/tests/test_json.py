"""JSON semantics specific to Python inputs. Cross-language behavior is pinned by spec/conformance/semantics."""

from __future__ import annotations

import math
from collections import OrderedDict

import pytest
from pydantic import BaseModel

from viewportai.core import (
    ViewportError,
    code_point_length,
    deep_equal,
    format_number,
    json_type,
    stable_json,
    to_json_value,
)
from viewportai.core._json import as_number, is_unsafe_integer, quote


def test_stable_json_sorts_keys_and_indents_with_lf() -> None:
    doc: dict[str, object] = {"b": [1, {}], "a": None, "c": []}
    assert stable_json(doc) == '{"a":null,"b":[1,{}],"c":[]}'
    assert stable_json({"b": 1, "a": [True, 1.5]}, indent=2) == '{\n  "a": [\n    true,\n    1.5\n  ],\n  "b": 1\n}'
    assert stable_json((1, 2)) == "[1,2]"
    ordered: OrderedDict[str, int] = OrderedDict([("z", 1), ("a", 2)])
    assert stable_json(ordered) == '{"a":2,"z":1}'


@pytest.mark.parametrize(
    ("value", "message"),
    [
        (math.nan, "value: NaN is not JSON"),
        ({"a": [math.inf]}, "a[0]: Infinity is not JSON"),
        ({1: "x"}, "value: object keys must be strings, got int"),
        ({"a": {1, 2}}, "a: a set is not JSON"),
    ],
)
def test_stable_json_rejects_what_json_cannot_hold(value: object, message: str) -> None:
    with pytest.raises(ViewportError) as info:
        stable_json(value)
    assert info.value.code == "core.json_invalid"
    assert str(info.value) == message


def test_format_number_matches_ecmascript() -> None:
    assert format_number(2**60) == "1152921504606847000"  # shortest round trip, as String(2 ** 60) in JS
    assert format_number(-1e-7) == "-1e-7"
    assert format_number(123e25) == "1.23e+27"
    with pytest.raises(TypeError):
        format_number(True)


def test_big_integers_compare_like_javascript_doubles() -> None:
    assert as_number(2**53 + 1) == float(2**53)
    assert is_unsafe_integer(2**53)
    assert not is_unsafe_integer(True)
    assert deep_equal(2**53, 2**53 + 1)


def test_json_types() -> None:
    values: list[object] = [None, True, 1, 1.5, "s", [], (), {}]
    assert [json_type(v) for v in values] == [
        "null",
        "boolean",
        "number",
        "number",
        "string",
        "array",
        "array",
        "object",
    ]
    assert json_type(object()) == "object"  # the Python type name for non-JSON values


def test_quote_matches_json_stringify() -> None:
    assert quote('a"b\\c\n\t\b\f\r\x01') == '"a\\"b\\\\c\\n\\t\\b\\f\\r\\u0001"'
    assert quote("\ud800") == '"\\ud800"'
    assert code_point_length("\U0001f600") == 1


def test_to_json_value_converts_models_mappings_and_tuples() -> None:
    class M(BaseModel):
        a: int
        b: int | None = None

    ordered: OrderedDict[str, int] = OrderedDict(x=1)
    assert to_json_value({"m": M(a=1), "t": (1, (2,)), "o": ordered}) == {
        "m": {"a": 1, "b": None},
        "t": [1, [2]],
        "o": {"x": 1},
    }
    assert to_json_value(M(a=1, b=None)) == {"a": 1, "b": None}


def test_user_models_keep_defaults_so_policies_see_them() -> None:
    class Transfer(BaseModel):
        amount: int
        reviewed: bool = False

    assert to_json_value(Transfer(amount=10)) == {"amount": 10, "reviewed": False}
    s = "x"
    assert to_json_value(s) is s


def test_deep_equal_edges() -> None:
    assert not deep_equal({"a": 1}, {"b": 1})
    assert not deep_equal([1], {"0": 1})
    assert not deep_equal(None, 0)
    assert deep_equal((1, 2), [1, 2])
    assert not deep_equal(object(), object())
