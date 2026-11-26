"""Compare the two sides of the YAML differential harness. Usage: compare.py CORPUS.json TS.json PY.json.

Hard failures (exit 1):
- our TypeScript and Python results differ in any way (value, or issue code, line, column and message);
- a crash that is not a SpecError;
- we load a document both libraries refuse;
- we load a document both libraries load as the same tree, and our tree differs.
Reported for review: documents the libraries disagree on that we load, and documents we refuse with a syntax error
that both libraries load the same way (refusals by design, such as duplicate keys or tags, are counted apart).
"""

from __future__ import annotations

import json
import sys
from collections import Counter
from pathlib import Path

STRICT_CODES = {
    "duplicate_key",
    "merge_key",
    "unsupported_tag",
    "tag_mismatch",
    "unsafe_integer",
    "not_json",
    "size_limit",
    "nesting_limit",
    "alias_limit",
    "alias_recursive",
    "complex_key",
}


def pct(values: list[float], p: float) -> float:
    s = sorted(values)
    return s[min(len(s) - 1, int(p * len(s)))] if s else 0.0


def main() -> None:
    corpus = json.loads(Path(sys.argv[1]).read_text())["cases"]
    ts = json.loads(Path(sys.argv[2]).read_text())
    py = json.loads(Path(sys.argv[3]).read_text())
    hard: dict[str, list[str]] = {"ts_vs_py": [], "crash": [], "load_both_refuse": [], "tree_differs": []}
    soft: dict[str, list[str]] = {"libs_disagree_we_load": [], "we_refuse_libs_agree": []}
    by_design: Counter[str] = Counter()
    for text, t, p in zip(corpus, ts["results"], py["results"], strict=True):
        for r in (t["ours"], p["ours"], t["lib"], p["lib"]):
            if r.get("tree") == "":  # an empty document: no root, or an empty scalar (both are null)
                r["tree"] = None
        a, b = t["ours"], p["ours"]
        same = (a["ok"] and b["ok"] and a["value"] == b["value"] and a["tree"] == b["tree"]) or (
            not a["ok"] and not b["ok"] and a.get("issue") == b.get("issue") and "issue" in a
        )
        if not same:
            hard["ts_vs_py"].append(f"{text!r}\n    ts {a}\n    py {b}")
        if "crash" in a or "crash" in b:
            hard["crash"].append(f"{text!r} {a.get('crash')} {b.get('crash')}")
        lt, lp = t["lib"], p["lib"]
        if a["ok"]:
            if not lt["ok"] and not lp["ok"]:
                hard["load_both_refuse"].append(f"{text!r} -> {a['tree']!r}")
            elif lt["ok"] and lp["ok"] and lt["tree"] == lp["tree"] and lt["tree"] != a["tree"]:
                hard["tree_differs"].append(f"{text!r}\n    ours {a['tree']!r}\n    libs {lt['tree']!r}")
            elif lt["ok"] != lp["ok"] or (lt["ok"] and lt["tree"] != lp["tree"]):
                side = (
                    "yaml"
                    if lt.get("tree") == a["tree"] and lt["ok"]
                    else "ruamel"
                    if lp["ok"] and lp.get("tree") == a["tree"]
                    else "neither"
                )
                soft["libs_disagree_we_load"].append(f"[ours matches {side}] {text!r}")
        elif lt["ok"] and lp["ok"] and lt["tree"] == lp["tree"]:
            code = a["issue"][0] if "issue" in a else "crash"
            if code in STRICT_CODES:
                by_design[code] += 1
            else:
                soft["we_refuse_libs_agree"].append(f"{text!r} -> {a.get('issue')}")
    n = len(corpus)
    loads = sum(1 for t in ts["results"] if t["ours"]["ok"])
    print(f"{n} documents, {loads} load, {n - loads} refused")
    for k, v in {**hard, **soft}.items():
        print(f"{k}: {len(v)}")
        for line in v[:8]:
            print("   ", line)
    print(f"refused by design while both libraries load: {dict(by_design)}")
    reasons = Counter(
        line.rsplit("'", 2)[-2] if line.endswith("']") else line[-60:] for line in soft["we_refuse_libs_agree"]
    )
    print("we refuse, libraries agree, by message:")
    for message, count in reasons.most_common():
        print(f"    {count:5d}  {message}")
    sides = Counter(line.split("]")[0] + "]" for line in soft["libs_disagree_we_load"])
    print(f"libraries disagree, we load: {dict(sides)}")
    for side, data in (("ts", ts), ("py", py)):
        rates = [c["ms"] / c["kb"] for c in data["perCase"]]
        big = ", ".join(f"{x['kb']:.0f} KB {x['ms']:.1f} ms" for x in data["timings"])
        spread = f"p50 {pct(rates, 0.5):.3f} p99 {pct(rates, 0.99):.3f} max {max(rates):.3f}"
        print(f"{side}: per case {spread} ms/KB; big: {big}")
    sys.exit(1 if any(hard.values()) else 0)


if __name__ == "__main__":
    main()
