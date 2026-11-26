"""Python side of the YAML differential harness: our loader and parser, and ruamel.yaml as an oracle.

Usage: uv run --project python python -I run.py CORPUS.json OUT.json. Writes the same record per case as run.mjs.
"""

from __future__ import annotations

import contextlib
import io
import json
import sys
import time
import warnings
from pathlib import Path
from typing import Any, cast

from ruamel.yaml import YAML

from viewportai.core import SpecError
from viewportai.core._yaml_parse import YNode, parse_yaml
from viewportai.core.yaml import load_yaml


def normalize(t: str) -> str:
    t = t.removeprefix("\ufeff").replace("\r\n", "\n")
    return t if t == "" or t.endswith("\n") else t + "\n"


def tree(root: YNode | None) -> Any:  # noqa: ANN401 - JSON
    """Our node tree with aliases expanded and every scalar as its string: what the libraries' string schemas give."""

    def walk(n: YNode) -> Any:  # noqa: ANN401 - JSON
        if n.kind == "alias":
            return walk(cast("YNode", n.target))  # the node the parser bound it to, in document order
        if n.kind == "scalar":
            return n.value
        if n.kind == "seq":
            return [walk(x) for x in n.items]
        out: dict[str, Any] = {}
        for i in range(0, len(n.items), 2):
            k = n.items[i]
            out[k.value] = walk(n.items[i + 1])
        return out

    return None if root is None else walk(root)


def plain(v: Any) -> Any:  # noqa: ANN401 - JSON
    if isinstance(v, dict):
        return {str(k): plain(x) for k, x in v.items()}  # pyright: ignore[reportUnknownVariableType]
    if isinstance(v, list):
        return [plain(x) for x in v]  # pyright: ignore[reportUnknownVariableType]
    return v


def oracle(text: str) -> dict[str, Any]:
    try:
        y = YAML(typ="base", pure=True)
        tree = plain(y.load(io.StringIO(text)))  # a recursive alias recurses forever here: a refusal
        json.dumps(tree)
        return {"ok": True, "tree": tree}
    except Exception:
        return {"ok": False}


def main() -> None:
    warnings.simplefilter("ignore")  # ruamel warns on reused anchors, which YAML allows
    corpus = json.loads(Path(sys.argv[1]).read_text())
    results: list[dict[str, Any]] = []
    for text in corpus["cases"]:
        try:
            value = load_yaml(text).value
            ours: dict[str, Any] = {"ok": True, "value": value, "tree": tree(parse_yaml(normalize(text)))}
        except SpecError as e:
            i = e.issues[0]
            ours = {"ok": False, "issue": [i.code, i.line, i.column, i.message]}
        except Exception as e:
            ours = {"ok": False, "crash": repr(e)}
        results.append({"ours": ours, "lib": oracle(text)})
    timings = []
    for text in corpus["big"]:
        runs = []
        for _ in range(3):
            s = time.perf_counter()
            load_yaml(text)
            runs.append((time.perf_counter() - s) * 1000)
        timings.append({"kb": len(text) / 1024, "ms": min(runs)})
    per_case = []
    for text in corpus["cases"]:
        s = time.perf_counter()
        with contextlib.suppress(SpecError):
            load_yaml(text)
        per_case.append({"kb": max(len(text), 1) / 1024, "ms": (time.perf_counter() - s) * 1000})
    Path(sys.argv[2]).write_text(json.dumps({"results": results, "timings": timings, "perCase": per_case}))
    print(f"py: {len(results)} cases")


if __name__ == "__main__":
    main()
