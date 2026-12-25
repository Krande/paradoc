"""The code that runs and the code in its file: when they differ, nothing is cached.

A module stays loaded when its file is edited, so a second build in one process runs the old code. Its
result must not get the key of the new code, which every later process would then find it under.
"""

from __future__ import annotations

import importlib
import json
import linecache
import logging
import os
import subprocess
import sys
from concurrent.futures import Future
from pathlib import Path

import pytest

import paradoc
from paradoc.tasks import (
    Runner,
    TaskCache,
    TaskRegistry,
    ast_source_hash,
    reset_default_registry,
)
from paradoc.tasks.discovery import discover_tasks
from paradoc.tasks.running_source import SourceChangedError, function_source

TASKS = """
from paradoc.tasks import task
import changing_helper as helper

@task
def read():
    return helper.number()
"""


@pytest.fixture(autouse=True)
def _isolate(monkeypatch, tmp_path):
    # Files are rewritten within a second, some at the same size: a .pyc would be taken for current.
    monkeypatch.setattr(sys, "dont_write_bytecode", True)
    monkeypatch.syspath_prepend(str(tmp_path))
    sys.modules.pop("changing_helper", None)
    reset_default_registry()
    yield
    sys.modules.pop("changing_helper", None)
    reset_default_registry()


def _write(root: Path, helper: str, tasks: str = TASKS) -> None:
    (root / "changing_helper.py").write_text(helper)
    (root / "tasks.py").write_text(tasks)


def _build(root: Path, **runner_kwargs) -> tuple[list, int]:
    """Another build in this process: the results, and the number of cells taken from the cache."""
    reset_default_registry()
    registry = discover_tasks(doc_root=root, registry=TaskRegistry())
    runner = Runner(registry, cache=TaskCache(root / "cache"), doc_root=root, **runner_kwargs)
    results = [result for cells in runner.run().values() for result in cells]
    return results, runner.cache_hits


def _forget_helper() -> None:
    """The next build imports the helper anew, as another process would."""
    sys.modules.pop("changing_helper", None)
    importlib.invalidate_caches()


RUN = """
import json, sys
from pathlib import Path
from paradoc.tasks import Runner, TaskCache, TaskRegistry
from paradoc.tasks.discovery import discover_tasks

root = Path(sys.argv[1])
runner = Runner(discover_tasks(doc_root=root, registry=TaskRegistry()), cache=TaskCache(root / "cache"))
results = [result for cells in runner.run().values() for result in cells]
print(json.dumps([results, runner.cache_hits]))
"""


def _build_in_new_process(root: Path) -> tuple[list, int]:
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    env["PYTHONPATH"] = os.pathsep.join((str(Path(paradoc.__file__).parents[1]), str(root)))
    done = subprocess.run([sys.executable, "-c", RUN, str(root)], capture_output=True, text=True, env=env)
    assert done.returncode == 0, done.stderr
    return tuple(json.loads(done.stdout.splitlines()[-1]))


def _changed_warnings(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if "was imported" in r.getMessage()]


def test_edited_helper_does_not_poison_the_cache(tmp_path, caplog):
    _write(tmp_path, "def number():\n    return 111\n")
    assert _build(tmp_path) == ([111], 0)

    _write(tmp_path, "def number():\n    return 222222\n")
    with caplog.at_level(logging.WARNING, logger="paradoc"):
        assert _build(tmp_path) == ([111], 0)  # the code that is loaded
    [warning] = _changed_warnings(caplog)
    assert "changing_helper" in warning and "start it again" in warning

    assert _build_in_new_process(tmp_path) == ([222222], 0)
    assert _build_in_new_process(tmp_path) == ([222222], 1)


def test_edit_that_keeps_size_and_time_is_seen(tmp_path):
    _write(tmp_path, "def number():\n    return 111\n")
    helper = tmp_path / "changing_helper.py"
    before = helper.stat()
    assert _build(tmp_path) == ([111], 0)

    helper.write_text("def number():\n    return 222\n")
    os.utime(helper, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert _build(tmp_path) == ([111], 0)

    _forget_helper()
    assert _build(tmp_path) == ([222], 0)


def test_file_that_is_put_back_hits_again(tmp_path):
    original = "def number():\n    return 111\n"
    _write(tmp_path, original)
    _build(tmp_path)
    _write(tmp_path, "def number(:\n")  # in the middle of an edit
    assert _build(tmp_path) == ([111], 0)
    _write(tmp_path, original)
    assert _build(tmp_path) == ([111], 1)


def test_comments_and_moved_lines_are_no_change(tmp_path, caplog):
    _write(tmp_path, "def number():\n    return 111\n")
    _build(tmp_path)
    _write(tmp_path, "OTHER = 5\n\n\ndef other():\n    return 1\n\n\ndef number():\n    # why\n    return 111\n")
    with caplog.at_level(logging.WARNING, logger="paradoc"):
        assert _build(tmp_path) == ([111], 1)
    assert caplog.records == []


MAKES_CLASS = "{above}def number():\n    class A:\n        x = {x}\n        y = 700\n    return A.x + A.y\n"


@pytest.mark.skipif(sys.version_info < (3, 13), reason="a class body stores its line number from 3.13 on")
@pytest.mark.parametrize("lines", [1, 4, 300, 698], ids=["small", "other_constant", "large", "large_other_constant"])
def test_moved_function_that_makes_a_class_is_no_change(tmp_path, caplog, lines):
    """The number may be equal to another constant of the body (6 or 700 here), and then shares it."""
    _write(tmp_path, MAKES_CLASS.format(above="", x=6))
    assert _build(tmp_path) == ([706], 0)
    _write(tmp_path, MAKES_CLASS.format(above="\n" * lines, x=6))
    with caplog.at_level(logging.WARNING, logger="paradoc"):
        assert _build(tmp_path) == ([706], 1)
    assert caplog.records == []
    _write(tmp_path, MAKES_CLASS.format(above="\n" * lines, x=2 + lines))  # the line of the class
    if lines != 4:
        assert _build(tmp_path) == ([706], 0)
        assert len(_changed_warnings(caplog)) == 1


def test_tasks_file_edited_at_the_same_size_runs_anew(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "dont_write_bytecode", False)
    (tmp_path / "tasks.py").write_text("from paradoc.tasks import task\n@task\ndef t():\n    return 111\n")
    stat = (tmp_path / "tasks.py").stat()
    assert _build(tmp_path) == ([111], 0)
    (tmp_path / "tasks.py").write_text("from paradoc.tasks import task\n@task\ndef t():\n    return 222\n")
    os.utime(tmp_path / "tasks.py", ns=(stat.st_atime_ns, stat.st_mtime_ns))
    assert _build(tmp_path) == ([222], 0)


# (before, after); `number()` returns another value for each
EDITS = {
    "default": ("def number(x={}):\n    return x\n", "1", "2"),
    "mutable_default": ("def number(x=[{}]):\n    return x\n", "1", "2"),
    "nested_function": ("def number():\n    def inner():\n        return {}\n    return inner()\n", "1", "2"),
    "lambda": ("number = lambda: {}\n", "1", "2"),
    "type_of_constant": ("def number():\n    return {}\n", "1", "True"),
    "decorator_argument": (
        "import functools\n"
        "def times(n):\n    def wrap(f):\n        @functools.wraps(f)\n        def call():\n            return n * f()\n"
        "        return call\n    return wrap\n@times({})\ndef number():\n    return 10\n",
        "1",
        "2",
    ),
    "decorated_body": (
        "import contextlib\n@contextlib.contextmanager\ndef made():\n    yield {}\n"
        "def number():\n    with made() as value:\n        return value\n",
        "1",
        "2",
    ),
    "method": ("class A:\n    def f(self):\n        return {}\ndef number():\n    return A().f()\n", "1", "2"),
    "method_default": (
        "class A:\n    def f(self, x={}):\n        return x\ndef number():\n    return A().f()\n",
        "1",
        "2",
    ),
    "added_method": (
        "class B:\n    def f(self):\n        return 1\nclass A(B):\n    y = 0\n{}\ndef number():\n    return A().f()\n",
        "",
        "    def f(self):\n        return 2\n",
    ),
    "base_class": (
        "class B:\n    x = 1\nclass C:\n    x = 2\nclass A({}):\n    pass\ndef number():\n    return A().x\n",
        "B",
        "C",
    ),
    "class_attribute": ("class A:\n    x = {}\ndef number():\n    return A.x\n", "1", "2"),
    "property": (
        "class A:\n    @property\n    def x(self):\n        return {}\ndef number():\n    return A().x\n",
        "1",
        "2",
    ),
    "classmethod": (
        "class A:\n    @classmethod\n    def x(cls):\n        return {}\ndef number():\n    return A.x()\n",
        "1",
        "2",
    ),
    "decorated_method": (
        "import functools\n"
        "def times(n):\n    def wrap(f):\n        @functools.wraps(f)\n        def call(self):\n            return n * f(self)\n"
        "        return call\n    return wrap\nclass A:\n    @times({})\n    def x(self):\n        return 10\n"
        "def number():\n    return A().x()\n",
        "1",
        "2",
    ),
    "nested_class": (
        "class A:\n    class B:\n        x = {}\ndef number():\n    return A.B.x\n",
        "1",
        "2",
    ),
    "dataclass_default": (
        "from dataclasses import dataclass\n@dataclass\nclass P:\n    x: int = {}\ndef number():\n    return P().x\n",
        "1",
        "2",
    ),
    "dataclass_factory": (
        "from dataclasses import dataclass, field\n@dataclass\nclass P:\n"
        "    x: list = field(default_factory=lambda: [{}])\ndef number():\n    return P().x\n",
        "1",
        "2",
    ),
    "dataclass_field_option": (
        "from dataclasses import dataclass, field\n@dataclass\nclass P:\n"
        "    x: int = field(default=1, repr={})\ndef number():\n    return repr(P())\n",
        "True",
        "False",
    ),
}


@pytest.mark.parametrize("built_before", [True, False], ids=["second_build", "first_build"])
@pytest.mark.parametrize("edit", EDITS)
def test_every_kind_of_edit(tmp_path, edit, built_before):
    """Edited between two builds, or between the import of the helper and the first build."""
    template, before, after = EDITS[edit]
    _write(tmp_path, template.format(before))
    old = importlib.import_module("changing_helper").number()
    if built_before:
        assert _build(tmp_path) == ([old], 0)
    _write(tmp_path, template.format(after))
    assert _build(tmp_path) == ([old], 0)

    _forget_helper()
    new = importlib.import_module("changing_helper").number()
    assert repr(new) != repr(old)
    result, hits = _build(tmp_path)
    assert (repr(result[0]), hits) == (repr(new), 0)


@pytest.mark.parametrize("edit", EDITS)
def test_unchanged_code_hits_in_every_build(tmp_path, edit, caplog):
    template, before, _ = EDITS[edit]
    _write(tmp_path, template.format(before))
    with caplog.at_level(logging.WARNING, logger="paradoc"):
        assert _build(tmp_path)[1] == 0
        assert _build(tmp_path)[1] == 1
        _forget_helper()
        assert _build(tmp_path)[1] == 1
    assert caplog.records == []


ORDINARY = '''
import abc, collections, contextlib, enum, functools, typing
from dataclasses import dataclass, field

class Kind(enum.Enum):
    A = 1
    def label(self):
        return self.name

class Size(enum.IntFlag):
    S = 1
    L = 2

class Pair(typing.NamedTuple):
    a: int
    b: int = 2
    def total(self):
        return self.a + self.b

Point = collections.namedtuple("Point", "x y")

class Base(abc.ABC):
    __slots__ = ("v",)
    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
    @abc.abstractmethod
    def f(self):
        """Docs."""

@dataclass(frozen=True, order=True)
class Row(Base):
    names: tuple = ("a",)
    data: dict = field(default_factory=dict)
    @functools.cached_property
    def size(self):
        return len(self.names)
    @staticmethod
    def make(*, n=3):
        return [i for i in range(n) if i in {1, 2, "x"}]
    @functools.lru_cache
    def f(self):
        return 1
    def g(self):
        return super().__eq__(self), __class__

@functools.lru_cache(maxsize=None)
def cached(x):
    return x

async def later():
    return [i async for i in ()]

pick = {"a": lambda x: x + 1, "b": lambda x: x + 2}

def number(x: "int" = 1, *args, flag: bool = False, **kwargs) -> int:
    """Docs."""
    assert x, "never"
    try:
        with contextlib.suppress(KeyError):
            return [Kind.A.label(), Size.S | Size.L, Pair(1).total(), Point(1, 2).x, Row().size, Row.make(),
                    cached(3), pick["a"](1), later.__name__, Row.__name__]
    finally:
        del kwargs
'''


def test_ordinary_code_hits_in_a_second_build_and_a_second_process(tmp_path, caplog):
    _write(tmp_path, ORDINARY)
    with caplog.at_level(logging.WARNING, logger="paradoc"):
        first, hits = _build(tmp_path)
        assert hits == 0
        assert _build(tmp_path) == (first, 1)
    assert caplog.records == []
    assert _build_in_new_process(tmp_path) == (first, 1)
    assert _build_in_new_process(tmp_path) == (first, 1)


def test_one_warning_for_each_module(tmp_path, caplog):
    tasks = TASKS + "\n@task(fanout={'n': [1, 2]})\ndef more(*, n):\n    return helper.number() + n\n"
    _write(tmp_path, "def number():\n    return 1\n", tasks)
    _build(tmp_path)
    _write(tmp_path, "def number():\n    return 2\n", tasks)
    with caplog.at_level(logging.WARNING, logger="paradoc"):
        assert _build(tmp_path)[1] == 0
    assert len(_changed_warnings(caplog)) == len(caplog.records) == 1


def test_function_with_a_rewritten_assert_is_proven():
    """pytest changes the bytecode of the test modules it loads."""

    def checked(x):
        assert x > 1, "small"
        return x

    assert "assert x > 1" in function_source(checked.__code__, checked.__globals__).text
    assert ast_source_hash(checked) == ast_source_hash(checked)


def test_functions_without_a_file():
    scope: dict = {"__name__": "made"}
    exec(compile("def made():\n    return 1\n", "<made>", "exec"), scope)
    assert function_source(scope["made"].__code__, scope) is None

    # A notebook keeps the text of its cells in linecache.
    text = "def cell(x: int):\n    return 1\nawait_ = 1\n"
    name = "<cell-1-0123456789ab>"
    linecache.cache[name] = (len(text), None, text.splitlines(keepends=True), name)
    try:
        exec(compile(text, name, "exec"), scope)
        assert "return 1" in function_source(scope["cell"].__code__, scope).text
        linecache.cache[name] = (len(text), None, ["def cell(x: int):\n", "    return 2\n"], name)
        with pytest.raises(SourceChangedError):
            function_source(scope["cell"].__code__, scope)
    finally:
        del linecache.cache[name]


def test_package_updated_under_a_running_process(tmp_path, monkeypatch):
    site = tmp_path / "site-packages"
    site.mkdir()
    monkeypatch.syspath_prepend(str(site))
    package = site / "updated_package.py"
    (tmp_path / "tasks.py").write_text(TASKS.replace("changing_helper", "updated_package"))
    package.write_text("def number():\n    return 111\n")
    importlib.import_module("updated_package")
    package.write_text("def number():\n    return 222222\n")
    try:
        assert _build(tmp_path) == ([111], 0)
        del sys.modules["updated_package"]
        assert _build(tmp_path) == ([222222], 0)
        assert _build(tmp_path) == ([222222], 1)
    finally:
        sys.modules.pop("updated_package", None)


def test_source_edited_while_another_process_runs_the_cell(tmp_path, caplog):
    """That process may import the new files, after the key was computed from the old ones."""

    class OtherProcess:
        def submit(self, cell, parent_result, extra_kwargs=None):
            _write(tmp_path, "def number():\n    return 222222\n")
            future: Future = Future()
            future.set_result(222222)
            return future

        def shutdown(self):
            pass

    _write(tmp_path, "def number():\n    return 111\n")
    with caplog.at_level(logging.WARNING, logger="paradoc"):
        assert _build(tmp_path, executor=OtherProcess()) == ([222222], 0)
    assert "changed while it ran" in caplog.text
    _write(tmp_path, "def number():\n    return 111\n")
    _forget_helper()
    assert _build(tmp_path) == ([111], 0)
