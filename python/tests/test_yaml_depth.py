"""256 levels never depend on Python's recursion limit: the YAML parser and converter nest on an explicit stack."""

from __future__ import annotations

import sys
import threading
from collections.abc import Callable

import pytest

from viewportai.core import SpecError
from viewportai.core.yaml import MAX_DEPTH, load_yaml


def block_maps(n: int) -> str:
    return "".join("  " * i + "a:\n" for i in range(n - 1)) + "  " * (n - 1) + "a: x\n"


def compact_seqs(n: int) -> str:
    return "- " * n + "x\n"


def flow(n: int) -> str:
    return "[" * n + "]" * n


SHAPES: dict[str, Callable[[int], str]] = {"block": block_maps, "compact": compact_seqs, "flow": flow}


@pytest.mark.parametrize("shape", list(SHAPES))
def test_the_cap_loads_and_one_more_is_refused(shape: str) -> None:
    load_yaml(SHAPES[shape](MAX_DEPTH))
    with pytest.raises(SpecError) as info:
        load_yaml(SHAPES[shape](MAX_DEPTH + 1))
    assert info.value.issues[0].code == "nesting_limit"


def test_the_cap_loads_from_a_stack_near_the_recursion_limit() -> None:
    limit = sys.getrecursionlimit()
    texts = [shape(MAX_DEPTH) for shape in SHAPES.values()]
    loaded: list[object] = []

    def deep(n: int) -> None:
        if n > 0:
            deep(n - 1)
            return
        loaded.extend(load_yaml(t).value for t in texts)

    deep(limit - 60)  # leave a few dozen frames: load_yaml must not need more
    assert len(loaded) == len(texts)
    assert sys.getrecursionlimit() == limit


def test_concurrent_loads_never_touch_the_recursion_limit() -> None:
    limit = sys.getrecursionlimit()
    texts = [shape(MAX_DEPTH) for shape in SHAPES.values()]
    stop = threading.Event()
    seen: set[int] = set()
    errors: list[BaseException] = []

    def watch() -> None:
        while not stop.is_set():
            seen.add(sys.getrecursionlimit())

    def work() -> None:
        try:
            for _ in range(5):
                for t in texts:
                    load_yaml(t)
        except BaseException as err:
            errors.append(err)

    watcher = threading.Thread(target=watch)
    watcher.start()
    workers = [threading.Thread(target=work) for _ in range(6)]
    for w in workers:
        w.start()
    for w in workers:
        w.join()
    stop.set()
    watcher.join()
    assert errors == []
    assert seen == {limit}


def test_long_keys_and_deep_nesting_cost_linear_time() -> None:
    import time

    long_key = '"' + "k " * 5000 + '":\n' + "- 1\n" * 20_000
    deep = "[" * 255 + "1," * 20_000 + "1" + "]" * 255
    for text in (long_key, deep):
        start = time.perf_counter()
        doc = load_yaml(text)
        assert time.perf_counter() - start < 5  # was quadratic: seconds per 50 KB, gigabytes of location strings
        assert doc.locate([]) is not None
