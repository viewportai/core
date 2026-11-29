"""Exact tool arguments (spec/conformance/tool-args/exact.json), shared with ts/test/tool-args.test.ts."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from viewportai.core import SpecError, Tool

_V: Any = json.loads(
    (Path(__file__).resolve().parents[2] / "spec" / "conformance" / "tool-args" / "exact.json").read_text()
)


@pytest.mark.parametrize("case", _V["cases"], ids=[c["name"] for c in _V["cases"]])
async def test_exact(case: dict[str, Any]) -> None:
    t = Tool(name="t", input_schema={"type": "object"}, execute=lambda args: args)
    if "issues" not in case:
        got = await t.execute(case["args"])
        want = case.get("returns", case["args"])
        assert json.dumps(got) == json.dumps(want)  # exact: 1 and 1.0, 0 and -0.0 print differently
        return
    with pytest.raises(SpecError) as err:
        await t.execute(case["args"])
    assert err.value.code == "core.tool_args_invalid"
    got = [{"path": i.path, "code": i.code, "message": i.message} for i in err.value.issues]
    assert got == case["issues"]
