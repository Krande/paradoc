"""What a task reads from module level is part of its cache key.

Both sides: a changed value rebuilds the cell, an unchanged one hits -- also in another process with
another hash seed. What cannot be hashed stably is rebuilt every time, never reused.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import types
from pathlib import Path

import pytest

import paradoc
from paradoc.tasks import Runner, TaskCache, TaskRegistry, reset_default_registry
from paradoc.tasks.discovery import discover_tasks
from paradoc.tasks.source_hash import _resolve_library_name


@pytest.fixture(autouse=True)
def _isolate(monkeypatch):
    # Sources are rewritten within a second, at the same size: a .pyc would be taken for current.
    monkeypatch.setattr(sys, "dont_write_bytecode", True)
    reset_default_registry()
    yield
    reset_default_registry()


def _build(root: Path, source: str, **files: str) -> Runner:
    """Load `source` as the tasks.py of `root` and run it against the cache kept there."""
    root.mkdir(exist_ok=True)
    for name, text in files.items():
        (root / f"{name}.py").write_text(text)
        sys.modules.pop(name, None)
    (root / "tasks.py").write_text("from paradoc.tasks import task\n" + source)
    reset_default_registry()
    registry = discover_tasks(doc_root=root, registry=TaskRegistry())
    runner = Runner(registry, cache=TaskCache(root / "cache"), doc_root=root)
    runner.run()
    return runner


def _counts(runner: Runner) -> tuple[int, int]:
    return runner.cache_hits, runner.cache_misses


READ_VALUE = "\n@task\ndef read():\n    return str(VALUE)\n"

CHANGES = {
    "int": ("VALUE = 210", "VALUE = 999"),
    "int_to_bool": ("VALUE = 1", "VALUE = True"),
    "float": ("VALUE = 0.1", "VALUE = 0.2"),
    "text": ("VALUE = 'a'", "VALUE = 'b'"),
    "bytes": ("VALUE = b'a'", "VALUE = b'b'"),
    "none": ("VALUE = None", "VALUE = 0"),
    "tuple": ("VALUE = (1, (2, 3))", "VALUE = ((1, 2), 3)"),
    "nested_dict": ("VALUE = {'a': {'b': [1, 2]}}", "VALUE = {'a': {'b': [1, 3]}}"),
    "dict_order": ("VALUE = {'a': 1, 'b': 2}", "VALUE = {'b': 2, 'a': 1}"),
    "set": ("VALUE = {'a', 'b'}", "VALUE = {'a', 'c'}"),
    "path": ("from pathlib import Path\nVALUE = Path('a')", "from pathlib import Path\nVALUE = Path('b')"),
    "enum": (
        "from enum import Enum\nVALUE = Enum('Kind', {'A': 1}).A",
        "from enum import Enum\nVALUE = Enum('Kind', {'A': 2}).A",
    ),
    "namedtuple": (
        "from collections import namedtuple\nVALUE = namedtuple('P', 'x y')(1, 2)",
        "from collections import namedtuple\nVALUE = namedtuple('P', 'x y')(1, 3)",
    ),
    "dataclass": (
        "from dataclasses import dataclass\n@dataclass\nclass P:\n    x: int\nVALUE = P(1)",
        "from dataclasses import dataclass\n@dataclass\nclass P:\n    x: int\nVALUE = P(2)",
    ),
    "instance": (
        "class P:\n    def __init__(self, x):\n        self.x = x\nVALUE = P(1).x, P(1)",
        "class P:\n    def __init__(self, x):\n        self.x = x\nVALUE = P(1).x, P(2)",
    ),
    "regex": ("import re\nVALUE = re.compile('a')", "import re\nVALUE = re.compile('b')"),
    "partial": (
        "from functools import partial\nVALUE = partial(max, 1)",
        "from functools import partial\nVALUE = partial(max, 2)",
    ),
    "bound_builtin": ("VALUE = {'a': 1}.get", "VALUE = {'a': 2}.get"),
    "numpy": ("import numpy as np\nVALUE = np.array([1.0, 2.0])", "import numpy as np\nVALUE = np.array([1.0, 3.0])"),
    "pandas": (
        "import pandas as pd\nVALUE = pd.DataFrame({'a': [1, 2], 'b': ['x', 'y']})",
        "import pandas as pd\nVALUE = pd.DataFrame({'a': [1, 2], 'b': ['x', 'z']})",
    ),
    "function_in_dict": ("VALUE = {'f': lambda: 1}", "VALUE = {'f': lambda: 2}"),
    "cycle": ("VALUE = [1]\nVALUE.append(VALUE)", "VALUE = [2]\nVALUE.append(VALUE)"),
}


@pytest.mark.parametrize("before, after", CHANGES.values(), ids=CHANGES.keys())
def test_changed_value_rebuilds_and_unchanged_value_hits(tmp_path, before, after):
    for module in ("numpy", "pandas"):
        if f"import {module}" in before:
            pytest.importorskip(module)
    assert _counts(_build(tmp_path / "doc", before + READ_VALUE)) == (0, 1)
    assert _counts(_build(tmp_path / "doc", before + READ_VALUE)) == (1, 0)
    assert _counts(_build(tmp_path / "doc", after + READ_VALUE)) == (0, 1)


def test_changed_constant_gives_the_new_result(tmp_path):
    source = "E = {value}\n@task\ndef read():\n    return E\n"
    _build(tmp_path / "doc", source.format(value=210))
    runner = _build(tmp_path / "doc", source.format(value=999))
    [cell] = runner.cells_for("read")
    assert runner.result_for(cell) == 999


# Each reads E = 1 / E = 2 by another way than a plain name in the task's body.
READERS = {
    "helper": "def h():\n    return E\n@task\ndef read():\n    return h()\n",
    "method": "class C:\n    def h(self):\n        return E\n@task\ndef read():\n    return C().h()\n",
    "classmethod": "class C:\n    @classmethod\n    def h(cls):\n        return E\n@task\ndef read():\n    return C.h()\n",
    "cached_helper": (
        "from functools import lru_cache\n@lru_cache\ndef h():\n    return E\n@task\ndef read():\n    return h()\n"
    ),
    "decorated_helper": (
        "from functools import wraps\n"
        "def deco(f):\n    @wraps(f)\n    def inner():\n        return f()\n    return inner\n"
        "@deco\ndef h():\n    return E\n@task\ndef read():\n    return h()\n"
    ),
    "closure": "def make(n):\n    def h():\n        return n\n    return h\nh = make(E)\n@task\ndef read():\n    return h()\n",
    "default": "def h(n=E):\n    return n\n@task\ndef read():\n    return h()\n",
    "lambda_over_lines": "h = dict(\n    f=lambda: 0\n    + E,\n)['f']\n@task\ndef read():\n    return h()\n",
    "depends_on": "def h():\n    return E\n@task(depends_on=[h])\ndef read():\n    return globals()['h']()\n",
    "class_attribute": "class C:\n    pass\nC.x = E\n@task\ndef read():\n    return C.x\n",
}


@pytest.mark.parametrize("reader", READERS.values(), ids=READERS.keys())
def test_value_reached_through_other_code(tmp_path, reader):
    assert _counts(_build(tmp_path / "doc", "E = 1\n" + reader)) == (0, 1)
    assert _counts(_build(tmp_path / "doc", "E = 1\n" + reader)) == (1, 0)
    runner = _build(tmp_path / "doc", "E = 2\n" + reader)
    assert _counts(runner) == (0, 1)
    assert runner.result_for(runner.cells_for("read")[0]) == 2


@pytest.mark.parametrize(
    "source",
    [
        "import cache_consts\n@task\ndef read():\n    return cache_consts.E\n",
        "import cache_consts as c\ndef h():\n    return c.E\n@task\ndef read():\n    return h()\n",
        "from cache_consts import E\n@task\ndef read():\n    return E\n",
    ],
)
def test_constant_of_another_module(tmp_path, monkeypatch, source):
    monkeypatch.syspath_prepend(str(tmp_path / "doc"))
    assert _counts(_build(tmp_path / "doc", source, cache_consts="E = 1\nUNUSED = 1\n")) == (0, 1)
    # The module as a whole is not hashed: only what is read from it counts.
    assert _counts(_build(tmp_path / "doc", source, cache_consts="E = 1\nUNUSED = 2\n")) == (1, 0)
    assert _counts(_build(tmp_path / "doc", source, cache_consts="E = 2\nUNUSED = 2\n")) == (0, 1)
    sys.modules.pop("cache_consts", None)


def test_task_defined_in_an_installed_package(tmp_path, monkeypatch):
    site = tmp_path / "site-packages"
    site.mkdir()
    monkeypatch.syspath_prepend(str(site))
    counts = []
    for value in (1, 1, 2):
        text = f"from paradoc.tasks import task\nE = {value}\n@task\ndef read():\n    return E\n"
        (site / "cache_installed.py").write_text(text)
        sys.modules.pop("cache_installed", None)
        reset_default_registry()
        registry = discover_tasks(doc_root=tmp_path, registry=TaskRegistry(), explicit_modules=["cache_installed"])
        runner = Runner(registry, cache=TaskCache(tmp_path / "cache"))
        runner.run()
        counts.append(_counts(runner))
    sys.modules.pop("cache_installed", None)
    assert counts == [(0, 1), (1, 0), (0, 1)]


def test_name_rebound_to_a_function_seen_before_rebuilds(tmp_path):
    source = (
        "def one():\n    return 1\ndef two():\n    return 2\n"
        "f, g, h = one, {g}, two\n@task\ndef read():\n    return f(), g(), h()\n"
    )
    _build(tmp_path / "doc", source.format(g="one"))
    assert _counts(_build(tmp_path / "doc", source.format(g="two"))) == (0, 1)


def test_local_name_does_not_read_the_global(tmp_path):
    source = "x = {value}\n@task\ndef read():\n    x = 5\n    return x\n"
    _build(tmp_path / "doc", source.format(value="1"))
    assert _counts(_build(tmp_path / "doc", source.format(value="(i for i in ())"))) == (1, 0)


HARMLESS = """
import logging, re, threading
from pathlib import Path
from typing import Optional, TypeVar
from paradoc.tasks import TaskHandle

T = TypeVar("T")
Number = Optional[float]
Pair = tuple[int, str]
LOG = logging.getLogger("x")
LOCK, RLOCK = threading.Lock(), threading.RLock()
PATTERN = re.compile("a+")
MISSING = object()
HANDLE = TaskHandle.unbound("other")
HERE = Path(__file__).parent

@task
def read(a: T = None, b: Number = None, c: Pair = None):
    with LOCK, RLOCK:
        LOG.info("%s %s %s", PATTERN, MISSING, HANDLE)
    return HERE.name
"""


def test_ordinary_module_level_objects_still_hit(tmp_path, caplog):
    with caplog.at_level(logging.WARNING, logger="paradoc"):
        _build(tmp_path / "doc", HARMLESS)
        assert _counts(_build(tmp_path / "doc", HARMLESS)) == (1, 0)
    assert caplog.records == []


UNSTABLE = """
ITEMS = {"rows": (i for i in range(3))}

@task(fanout={"n": [1, 2]})
def read(*, n):
    return len(ITEMS)

@task(parent=read)
def child(a):
    return a
"""


def test_value_that_cannot_be_hashed_is_never_reused(tmp_path, caplog):
    for _ in range(2):
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="paradoc"):
            assert _counts(_build(tmp_path / "doc", UNSTABLE)) == (0, 4)
        # One line for each task that reaches the value, not one for each cell.
        messages = [r.getMessage() for r in caplog.records]
        assert len([m for m in messages if ".read" in m.split(":")[0] and "ITEMS" in m]) == 1
        assert len(messages) <= 2
    # What can never be found again is not stored.
    assert list((tmp_path / "doc" / "cache").rglob("*.pkl")) == []


def test_failing_version_probe_is_a_miss(tmp_path, caplog):
    source = "def probe(kwargs):\n    raise OSError('x')\n@task(version_probe=probe)\ndef read():\n    return 1\n"
    for _ in range(2):
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="paradoc"):
            assert _counts(_build(tmp_path / "doc", source)) == (0, 1)
        assert "version_probe" in caplog.text


# ---------------- two processes ----------------

MANY_VALUES = """
import enum
from dataclasses import dataclass, field

import numpy as np
import pandas as pd

class Kind(enum.Enum):
    A = "a"
    B = "b"

@dataclass
class P:
    name: str
    tags: set = field(default_factory=set)

def h(x):
    return SETS, x

SETS = {"alpha", "beta", "gamma", ("delta", Kind.A), frozenset({"x", "y", "z"}), h}
VALUES = [None, 1.5, Kind.B, P("p", {"a", "b", "c", "d"}), np.arange(4.0), np.float64(2), pd.DataFrame({"s": ["x"]})]
E = 210

@task
def read():
    return h(E)[1], len(VALUES), np.interp(1, [0, 2], [0, 4]), pd.Series([1]).sum()
"""

RUN = """
import json, sys
from pathlib import Path
from paradoc.tasks import Runner, TaskCache, TaskRegistry
from paradoc.tasks.discovery import discover_tasks

root = Path(sys.argv[1])
runner = Runner(discover_tasks(doc_root=root, registry=TaskRegistry()), cache=TaskCache(root / "cache"))
[[result]] = runner.run().values()
print(json.dumps([runner.cache_hits, int(result[0])]))
"""


def _run_process(root: Path, source: str, seed: int) -> list[int]:
    root.mkdir(exist_ok=True)
    (root / "tasks.py").write_text("from paradoc.tasks import task\n" + source)
    env = {**os.environ, "PYTHONHASHSEED": str(seed), "PYTHONDONTWRITEBYTECODE": "1"}
    env["PYTHONPATH"] = str(Path(paradoc.__file__).parents[1])
    done = subprocess.run([sys.executable, "-c", RUN, str(root)], capture_output=True, text=True, env=env)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout.splitlines()[-1])


def test_key_is_stable_between_processes(tmp_path):
    pytest.importorskip("numpy")
    pytest.importorskip("pandas")
    assert _run_process(tmp_path / "doc", MANY_VALUES, seed=1) == [0, 210]
    assert _run_process(tmp_path / "doc", MANY_VALUES, seed=2) == [1, 210]
    assert _run_process(tmp_path / "doc", MANY_VALUES, seed=3) == [1, 210]
    changed = MANY_VALUES.replace("E = 210", "E = 999")
    assert _run_process(tmp_path / "doc", changed, seed=1) == [0, 999]


def test_function_taken_into_a_class_is_followed(tmp_path):
    source = (
        "K = {k}\ndef compute(self):\n    return K\nclass A:\n    f = compute\n"
        "@task\ndef read():\n    return A().f()\n"
    )
    _build(tmp_path / "doc", source.format(k=1))
    assert _counts(_build(tmp_path / "doc", source.format(k=1))) == (1, 0)
    assert _counts(_build(tmp_path / "doc", source.format(k=2))) == (0, 1)


def test_library_class_with_a_slot_named_like_a_function_attribute(tmp_path, monkeypatch):
    """The class then has a descriptor, not a dict, under `__globals__`."""
    site = tmp_path / "site-packages"
    site.mkdir()
    (site / "slotted_package.py").write_text(
        "LIMIT = 3\n"
        "class Reference:\n"
        "    __slots__ = ('__globals__', '__closure__', '__code__', '__func__', '__self__', '__wrapped__')\n"
        "    def limit(self):\n        return LIMIT\n"
        "def make():\n    return Reference().limit()\n"
    )
    monkeypatch.syspath_prepend(str(site))
    source = "import slotted_package\n@task\ndef read():\n    return slotted_package.make()\n"
    _build(tmp_path / "doc", source)
    assert _counts(_build(tmp_path / "doc", source)) == (1, 0)


def test_class_with_a_property_named_module(tmp_path, caplog):
    source = (
        "class A:\n    @property\n    def __module__(self):\n        return 'a'\n    def f(self):\n        return {x}\n"
        "@task\ndef read():\n    return A().f()\n"
    )
    # Its real module cannot be told, so neither can its source.
    with caplog.at_level(logging.WARNING, logger="paradoc"):
        for _ in range(2):
            assert _counts(_build(tmp_path / "doc", source.format(x=1))) == (0, 1)
    assert "no source for class A" in caplog.text


# -- Classes that are hard to walk ---------------------------------------------------------------------------------------------

SINGLETON = """
class Settings:
    _instances = {}
    limit = 1

    def __new__(cls):
        return cls._instances.setdefault(cls, super().__new__(cls))

Settings()

@task
def read():
    return Settings.limit
"""


def test_class_that_holds_an_instance_of_itself(tmp_path):
    """Hashing the instance pickles it, for which `copyreg` puts `__slotnames__` into the class being walked."""
    assert _counts(_build(tmp_path, SINGLETON)) == (0, 1)
    assert _counts(_build(tmp_path, SINGLETON)) == (1, 0)
    assert _counts(_build(tmp_path, SINGLETON.replace("limit = 1", "limit = 2"))) == (0, 1)


OWN_DEFAULT = """
class Node:
    def value(self, other=None):
        return {x}

Node.value.__defaults__ = (Node(),)

@task
def read():
    return Node().value()
"""


def test_method_with_an_instance_of_its_own_class_as_default(tmp_path):
    """The methods are walked before the attributes, and their defaults are pickled as well."""
    assert _counts(_build(tmp_path, OWN_DEFAULT.format(x=1))) == (0, 1)
    assert _counts(_build(tmp_path, OWN_DEFAULT.format(x=1))) == (1, 0)
    assert _counts(_build(tmp_path, OWN_DEFAULT.format(x=2))) == (0, 1)


def test_library_class_with_a_slot_named_globals():
    """The slot's descriptor is found where a function has its module's names."""

    class Frame:
        __slots__ = ("__globals__",)

    for cls in (Frame, types.FunctionType):
        assert _resolve_library_name(cls, ("helper", "attribute")) is None


SETS = """
import functools, json, textwrap

def shared(self):
    return textwrap.dedent("a") + json.dumps(1)

class A:
    f = shared

class B:
    f = shared

def one():
    return textwrap.dedent("a"), json.dumps(1)

def two():
    return textwrap.dedent("b"), json.dumps(1)

# The hash of a text depends on the seed, that of a class or function only on its address.
GROUPS = {("a", A), ("b", B)}, {("one", one), ("two", two)}, {("x", functools.partial(one)), ("y", two), ("z", A.f)}

@task
def read():
    return [len(group) for group in GROUPS], A().f(), one(), two()
"""


def test_set_whose_items_share_code_has_one_key_for_every_hash_seed(tmp_path):
    """The items are walked in another order in each process."""
    code = (
        "import sys; from pathlib import Path\n"
        "from paradoc.tasks import TaskRegistry, compute_cache_key\n"
        "from paradoc.tasks.discovery import discover_tasks\n"
        "[read] = discover_tasks(doc_root=Path(sys.argv[1]), registry=TaskRegistry()).all_tasks()\n"
        "print(compute_cache_key(read, {}).hex, compute_cache_key(read, {}).cacheable)\n"
    )
    (tmp_path / "tasks.py").write_text("from paradoc.tasks import task\n" + SETS)
    keys = set()
    for seed in range(8):
        env = {**os.environ, "PYTHONHASHSEED": str(seed), "PYTHONPATH": str(Path(paradoc.__file__).parents[1])}
        done = subprocess.run([sys.executable, "-c", code, str(tmp_path)], capture_output=True, text=True, env=env)
        assert done.returncode == 0, done.stderr
        keys.add(done.stdout)
    [key] = keys
    assert key.endswith("True\n")
