"""Seeded corpus for the YAML differential harness: random token documents (LF, CRLF and BOM variants), mutations of
every conformance vector, and large documents for timing. Usage: gen.py OUT.json [SEED] [COUNT]."""

from __future__ import annotations

import json
import random
import sys
from pathlib import Path

TOKENS = [
    "a",
    "b",
    "k: ",
    "a: ",
    ": ",
    ":",
    "- ",
    "-",
    "[",
    "]",
    "{",
    "}",
    ", ",
    ",",
    "'",
    '"',
    "\n",
    "\n  ",
    "\n ",
    "\n   ",
    "\n    ",
    "\n- ",
    "\n  - ",
    "\n  a: ",
    " ",
    "  ",
    " #c",
    "#",
    "x",
    "1",
    "0x1",
    "1e3",
    "~",
    "null",
    "true",
    "&a ",
    "&a",
    "&ab",
    "*a",
    "*ab",
    "!!str ",
    "!!int ",
    "!x ",
    "!",
    "! ",
    "!a/b ",
    "| ",
    "|-",
    ">+",
    ">",
    "|2",
    "\\",
    '\\"',
    "''",
    '""',
    "--- ",
    "---",
    "...",
    ": |",
    "<<: ",
    "? ",
    "%",
    "\n\n",
    "  \n",
    "a:b",
    "x y",
    '"a"',
    "'a'",
    "  #x\n",
    "?x",
    "\\\n",
    ":[",
    ":{",
    '"a":',
    "!<",
    "<b>",
    "?#",
    ":#",
    ": -",
    ",?",
    "[?",
    "{?",
    "\\n",
    "\\u00e9",
    "\\x41",
    "é",
    "😀",
    "\u00a0",
]
MUTATIONS = ["", " ", "\n", "-", "?", ":", "#", "'", '"', "[", "]", "{", "}", ",", "&", "*", "!", "|", ">", "\\", "  "]


def random_doc(rng: random.Random) -> str:
    return "".join(rng.choice(TOKENS) for _ in range(rng.randint(2, 18))) + "\n"


def mutate(rng: random.Random, text: str) -> str:
    chars = list(text)
    for _ in range(rng.randint(1, 3)):
        i = rng.randrange(len(chars) + 1)
        op = rng.random()
        if op < 0.4 and chars:
            del chars[min(i, len(chars) - 1)]
        elif op < 0.7 and chars:
            chars[min(i, len(chars) - 1)] = rng.choice(MUTATIONS)
        else:
            chars.insert(i, rng.choice(MUTATIONS))
    return "".join(chars)


def big_doc(rng: random.Random, kb: int) -> str:
    lines: list[str] = ["cases:"]
    n = 0
    while sum(len(x) + 1 for x in lines) < kb * 1024:
        n += 1
        lines += [
            f"  - id: case_{n}",
            f'    prompt: "Refund order {n} for {rng.choice(["Ann", "Bo", "Cy"])}, then email them"',
            "    expect:",
            f"      tools: [{{name: issue_refund, args: {{amount: {rng.randint(1, 900)}.5}}}}]",
            "      message: |",
            "        Thanks, the refund is on its way.",
            f"        Reference: {n:08d}",
            "      deny: ['shell', \"rm -rf\"]  # never",
        ]
    return "\n".join(lines) + "\n"


def main() -> None:
    out = Path(sys.argv[1])
    seed = int(sys.argv[2]) if len(sys.argv) > 2 else 1
    count = int(sys.argv[3]) if len(sys.argv) > 3 else 50_000
    rng = random.Random(seed)  # noqa: S311 - a reproducible corpus, not a secret
    root = Path(__file__).resolve().parents[2] / "spec" / "conformance" / "yaml"
    vectors = [c["text"] for f in sorted(root.glob("*.json")) for c in json.loads(f.read_text())["cases"]]
    cases: set[str] = set(vectors)
    while len(cases) < count:
        r = rng.random()
        text = random_doc(rng) if r < 0.55 else mutate(rng, rng.choice(vectors))
        if rng.random() < 0.1:
            text = text.replace("\n", "\r\n")
        if rng.random() < 0.05:
            text = "\ufeff" + text
        cases.add(text)
    big = [big_doc(rng, kb) for kb in (1, 4, 16, 64, 256)]
    out.write_text(json.dumps({"cases": sorted(cases), "big": big}, ensure_ascii=False))
    print(f"{len(cases)} cases, {len(big)} big documents -> {out}")


if __name__ == "__main__":
    main()
