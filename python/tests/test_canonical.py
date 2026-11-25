from __future__ import annotations

import hashlib
import math

import pytest

from viewportai.core._canonical import canonical_digest, canonical_json, jcs, jcs_digest
from viewportai.core._errors import ViewportError


def sha(text: str) -> str:
    return "sha256:" + hashlib.sha256(text.encode()).hexdigest()


class TestCanonicalJson:
    def test_sorts_keys_and_drops_whitespace(self) -> None:
        value = {"b": [1, True, None, "x"], "a": {"z_1": -3, "a": 0.0}}
        assert canonical_json(value) == '{"a":{"a":0,"z_1":-3},"b":[1,true,null,"x"]}'

    def test_integral_floats_are_integers_and_tuples_are_arrays(self) -> None:
        assert canonical_json((1.0, -0.0, 9007199254740991)) == "[1,0,9007199254740991]"

    def test_minimal_escaping(self) -> None:
        assert canonical_json({"s": 'a"\\\n\u0001é\U0001f600'}) == '{"s":"a\\"\\\\\\n\\u0001é\U0001f600"}'

    @pytest.mark.parametrize(
        ("value", "message"),
        [
            (1.5, "value: floats are not allowed in canonical JSON; use scaled integers (e.g. micro-USD)"),
            (math.nan, "value: floats are not allowed"),
            ({"a": [0, math.inf]}, "a[1]: floats are not allowed"),
            (9007199254740992, "value: integer outside +/-(2^53 - 1)"),
            (-1e300, "value: integer outside +/-(2^53 - 1)"),
            ({"a": {"B": 1}}, 'a: key "B" is not ASCII snake_case'),
            ({"1a": 1}, 'value: key "1a" is not ASCII snake_case'),
            ({"ok": {"x": "\ud800"}}, "ok.x: string contains a lone surrogate"),
            ({1: "a"}, "value: object keys must be strings, got int"),
            ({"a": {1, 2}}, "a: set is not allowed in canonical JSON"),
        ],
    )
    def test_rejects(self, value: object, message: str) -> None:
        with pytest.raises(ViewportError) as info:
            canonical_json(value)
        assert info.value.code == "core.canonical_json_invalid"
        assert info.value.message.startswith(message)
        assert info.value.details is not None
        assert "path" in info.value.details

    def test_booleans_are_not_numbers(self) -> None:
        assert canonical_json([True, False]) == "[true,false]"

    def test_digest_and_chain(self) -> None:
        first = canonical_digest({"n": 1})
        assert first == sha('{"n":1}')
        assert canonical_digest({"n": 2}, first) == sha('{"n":2}' + first)
        assert canonical_digest({"n": 2}, None) == canonical_digest({"n": 2}, "")


class TestJcs:
    def test_rfc8785_numbers(self) -> None:
        nums = [333333333.33333329, 1e30, 4.5, 2e-3, 0.000000000000000000000000001, -0.0, 1e21, 1e-7]
        assert jcs(nums) == "[333333333.3333333,1e+30,4.5,0.002,1e-27,0,1e+21,1e-7]"

    def test_utf16_key_order_puts_astral_before_high_bmp(self) -> None:
        value = {"ﬁ": 1, "\U0001f600": 2, "a": 3, "é": 4}
        assert jcs(value) == '{"a":3,"é":4,"\U0001f600":2,"ﬁ":1}'

    def test_any_keys_and_floats(self) -> None:
        assert jcs({"B": 1.5, "a b": [None, True]}) == '{"B":1.5,"a b":[null,true]}'

    def test_big_integers_print_as_doubles(self) -> None:
        assert jcs(2**64) == "18446744073709552000"

    @pytest.mark.parametrize(
        ("value", "message"),
        [
            (math.nan, "value: NaN is not JSON"),
            ({"a": [-math.inf]}, "a[0]: -Infinity is not JSON"),
            ("\udc00", "value: string contains a lone surrogate"),
            ({"\ud800": 1}, 'value: key "\\ud800" contains a lone surrogate'),
            ({2: 1}, "value: object keys must be strings, got int"),
            (b"x", "value: bytes is not JSON"),
            (10**400, "value: integer too large for a double"),
        ],
    )
    def test_rejects(self, value: object, message: str) -> None:
        with pytest.raises(ViewportError) as info:
            jcs(value)
        assert info.value.code == "core.jcs_invalid"
        assert info.value.message == message

    def test_digest(self) -> None:
        assert jcs_digest({"b": 1, "a": 2.5}) == sha('{"a":2.5,"b":1}')
