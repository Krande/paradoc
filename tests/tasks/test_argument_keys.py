"""The arguments of a cell in its cache key: other values give another key, equal ones the same."""

from __future__ import annotations

import dataclasses
import datetime
import enum
import logging
import os
import subprocess
import sys
from collections import OrderedDict
from decimal import Decimal
from pathlib import Path

import pytest

import paradoc
from paradoc.tasks import (
    Runner,
    TaskCache,
    TaskRegistry,
    compute_cache_key,
    reset_default_registry,
    task,
)


@pytest.fixture(autouse=True)
def _isolate():
    reset_default_registry()
    yield
    reset_default_registry()


@pytest.fixture
def key():
    @task
    def read(*, x):
        return x

    return lambda value: compute_cache_key(read, {"x": value})


DIFFERENT = {
    "int_text": (1, "1"),
    "int_bool": (1, True),
    "int_float": (1, 1.0),
    "zero_sign": (0.0, -0.0),
    "none_text": (None, "None"),
    "list_tuple": ([1, 2], (1, 2)),
    "nesting": ([[1], 2], [[1, 2]]),
    "dict_keys": ({1: "a"}, {"1": "a"}),
    "dict_order": ({"a": 1, "b": 2}, {"b": 2, "a": 1}),
    "nested_dict_order": ([{"a": 1, "b": 2}], [{"b": 2, "a": 1}]),
    "dict_values": ({"a": 1, "b": 2}, {"a": 2, "b": 1}),
    "path_text": (Path("a"), "a"),
    "set_list": ({1}, [1]),
    "ordered_dict": (OrderedDict(a=1, b=2), OrderedDict(b=2, a=1)),
    "floats": ([1.0, 2.0], [1.0, 3.0]),
    "float_list_tuple": ([1.0, 2.0], (1.0, 2.0)),
    "floats_ints": ([1.0, 2.0], [1, 2]),
    "ints": ([1, 23], [12, 3]),
    "ints_bools": ([1, 0], [True, False]),
    "texts": (["a", "bc"], ["ab", "c"]),
    "texts_with_separators": (["1:a,1:b"], ["a", "b"]),
    "long_floats": ([0.5] * 200, [0.5] * 199 + [0.25]),
    "long_ints": ([1] * 200, [1] * 199 + [10**5000]),
    "long_ints_bools": ([1] * 200, [1] * 199 + [True]),
    "long_texts": (["a"] * 200, ["a"] * 198 + ["aa", ""]),
    "long_list_tuple": ([0.5] * 200, (0.5,) * 200),
    "empty": ([], ()),
    "decimal_scale": (Decimal("1.0"), Decimal("1.00")),
}


@pytest.mark.parametrize("name", DIFFERENT)
def test_different_arguments_have_different_keys(key, name):
    first, second = DIFFERENT[name]
    assert key(first).cacheable and key(second).cacheable
    assert key(first).digest != key(second).digest
    assert key(first).digest == key(first).digest


def test_order_of_a_dict_counts_and_that_of_the_arguments_does_not(tmp_path):
    @task(fanout={"cols": [{"a": 1, "b": 2}, {"b": 2, "a": 1}, {"a": 1, "b": 2}]})
    def names(*, cols):
        return list(cols)

    registry = TaskRegistry()
    registry.register(names)
    for hits in (0, 3):
        runner = Runner(registry, cache=TaskCache(tmp_path))
        assert list(runner.run().values()) == [[["a", "b"], ["b", "a"], ["a", "b"]]]
        assert runner.cache_hits == hits
    first, second = compute_cache_key(names, {"x": 1, "y": 2}), compute_cache_key(names, {"y": 2, "x": 1})
    assert first.digest == second.digest


def _read_rows():
    return 1


def test_long_arrays_that_differ_in_one_value(tmp_path):
    np = pytest.importorskip("numpy")
    first, second = np.zeros(5000), np.zeros(5000)
    second[2500] = 1.0

    @task(fanout={"values": [first, second, first.copy(), first.astype("f4"), first.reshape(50, 100)]})
    def total(*, values):
        return str(values.dtype), values.shape, float(values.sum())

    registry = TaskRegistry()
    registry.register(total)
    runner = Runner(registry, cache=TaskCache(tmp_path))
    [results] = runner.run().values()
    assert [r[2] for r in results] == [0.0, 1.0, 0.0, 0.0, 0.0]
    assert results[3][0] == "float32" and results[4][1] == (50, 100)
    assert len({k.digest for k in runner._cache_keys.values()}) == 4


def test_argument_without_a_stable_hash_is_never_reused(tmp_path, caplog):
    @task(fanout={"rows": [{"a": (i for i in range(3))}], "n": [1, 2, 3]})
    def read(*, rows, n):
        return n

    registry = TaskRegistry()
    registry.register(read)
    for _ in range(2):
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="paradoc"):
            runner = Runner(registry, cache=TaskCache(tmp_path))
            assert list(runner.run().values()) == [[1, 2, 3]]
        assert runner.cache_hits == 0
        [record] = caplog.records  # not one for each cell
        assert ".read: " in record.getMessage() and "argument rows" in record.getMessage()
    assert list(tmp_path.rglob("*.pkl")) == []


def test_argument_that_contains_itself(tmp_path):
    loop: list = [1]
    loop.append(loop)

    @task(fanout={"x": [loop]})
    def read(*, x):
        return len(x)

    registry = TaskRegistry()
    registry.register(read)
    for hits in (0, 1):
        runner = Runner(registry, cache=TaskCache(tmp_path))
        assert list(runner.run().values()) == [[2]]
        assert runner.cache_hits == hits


class Kind(enum.Enum):
    A = "a"


class Flags(enum.IntFlag):
    S = 1
    L = 2


@dataclasses.dataclass(frozen=True)
class Row:
    name: str
    tags: frozenset = frozenset({"x", "y", "z"})
    more: dict = dataclasses.field(default_factory=dict)


def ordinary_values() -> list:
    np = pytest.importorskip("numpy")
    pd = pytest.importorskip("pandas")
    frame = pd.DataFrame({"n": [1, 2], "s": ["x", None], "t": pd.to_datetime(["2020-01-01", "2021-01-01"])})
    return [
        Path("a/b"),
        Kind.A,
        Flags.S | Flags.L,
        Row("r", more={"b": 1, "a": [1.5]}),
        np.float64(1.5),
        np.int32(3),
        np.arange(6.0).reshape(2, 3),
        np.arange(6.0).reshape(2, 3).T,
        np.array(["a", None], dtype=object),
        frame,
        frame.set_index("n")["s"],
        datetime.datetime(2020, 1, 2, tzinfo=datetime.timezone.utc),
        {"x", "y", ("z", 1)},
        range(3),
        slice(1, 2),
        len,
        ordinary_values,
        lambda x: x + 1,
    ]


def test_ordinary_arguments_are_cached_across_processes():
    source = (
        "import sys; sys.path.insert(0, sys.argv[1])\n"
        "import test_argument_keys as t\n"
        "read = t.task(t._read_rows)\n"
        "keys = [t.compute_cache_key(read, {'x': v}) for v in t.ordinary_values()]\n"
        "print([k.hex if k.cacheable else None for k in keys])\n"
    )
    outputs = set()
    for seed in ("1", "2"):
        env = {**os.environ, "PYTHONHASHSEED": seed, "PYTHONPATH": str(Path(paradoc.__file__).parents[1])}
        done = subprocess.run(
            [sys.executable, "-c", source, str(Path(__file__).parent)], capture_output=True, text=True, env=env
        )
        assert done.returncode == 0, done.stderr
        outputs.add(done.stdout)
    [output] = outputs
    assert "None" not in output and len(set(output.split(","))) == len(ordinary_values())
