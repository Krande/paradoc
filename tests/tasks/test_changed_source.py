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
print(json.dumps([results, runner.cache_hits], default=str))
"""


def _build_in_new_process(root: Path, **environment: str) -> tuple[list, int]:
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1", **environment}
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


CALL_F = "def number():\n    return A().f()\n"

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
    # What a class holds that is neither a plain function nor a plain value.
    "cached_method": (
        "import functools\nclass A:\n    @functools.lru_cache\n    def f(self):\n        return {}\n" + CALL_F,
        "1",
        "2",
    ),
    "cache_that_minds_types": (
        "import functools\n@functools.lru_cache(typed={})\ndef same(x, y):\n    return x\n"
        "def number():\n    same.cache_clear()\n    return same(1, 1), same(1.0, 1)\n",
        "False",
        "True",
    ),
    "partialmethod": (
        "import functools\nclass A:\n    def g(self, x):\n        return x\n    f = functools.partialmethod(g, {})\n"
        + CALL_F,
        "1",
        "2",
    ),
    "partial_attribute": (
        "import functools\ndef g(x):\n    return x\nclass A:\n    f = functools.partial(g, {})\n"
        "def number():\n    return A.f()\n",
        "1",
        "2",
    ),
    "singledispatchmethod": (
        "import functools\nclass A:\n    @functools.singledispatchmethod\n    def g(self, x):\n        return 0\n"
        "    @g.register\n    def _(self, x: int):\n        return {}\n    def f(self):\n        return self.g(5)\n"
        + CALL_F,
        "1",
        "2",
    ),
    "singledispatch": (
        "import functools\n@functools.singledispatch\ndef g(x):\n    return 0\n"
        "@g.register\ndef _(x: {}):\n    return 1\ndef number():\n    return g(5)\n",
        "int",
        "str",
    ),
    "own_descriptor": (
        "class D:\n    def __init__(self, f):\n        self.f = f\n    def __get__(self, obj, cls):\n"
        "        return lambda: self.f(obj)\nclass A:\n    @D\n    def f(self):\n        return {}\n" + CALL_F,
        "1",
        "2",
    ),
    "own_descriptor_with_a_value": (
        "class D:\n    def __init__(self, x):\n        self.x = x\n    def __get__(self, obj, cls):\n"
        "        return self.x\nclass A:\n    x = D({})\ndef number():\n    return A().x\n",
        "1",
        "2",
    ),
    "own_property_class": (
        "class P(property):\n    def __init__(self, f, n=0):\n        super().__init__(f)\n        self.n = n\n"
        "    def __get__(self, obj, cls=None):\n        return self.n\n"
        "class A:\n    x = P(len, {})\ndef number():\n    return A().x\n",
        "1",
        "2",
    ),
    "callable_attribute": (
        "class C:\n    def __init__(self, x):\n        self.x = x\n    def __call__(self):\n        return self.x\n"
        "class A:\n    f = C({})\n" + CALL_F,
        "1",
        "2",
    ),
    "library_function_as_attribute": (
        "import operator\nclass A:\n    f = staticmethod(operator.{})\ndef number():\n    return A.f(3, 2)\n",
        "add",
        "mul",
    ),
    "cached_classmethod": (
        "import functools\nclass A:\n    @classmethod\n    @functools.lru_cache\n    def f(cls):\n"
        "        return {}\n" + CALL_F,
        "1",
        "2",
    ),
    "cached_staticmethod": (
        "import functools\nclass A:\n    @staticmethod\n    @functools.lru_cache\n    def f():\n"
        "        return {}\n" + CALL_F,
        "1",
        "2",
    ),
    "property_of_a_partial": (
        "import functools\ndef g(x, self):\n    return x\nclass A:\n    x = property(functools.partial(g, {}))\n"
        "def number():\n    return A().x\n",
        "1",
        "2",
    ),
    "cached_property_of_a_cached_function": (
        "import functools\nclass A:\n    @functools.cached_property\n    @functools.lru_cache\n    def x(self):\n"
        "        return {}\ndef number():\n    return A().x\n",
        "1",
        "2",
    ),
    "attribute_of_a_method": (
        "def tag(n):\n    def wrap(f):\n        f.n = n\n        return f\n    return wrap\n"
        "class A:\n    @tag({})\n    def f(self):\n        return A.f.n\n" + CALL_F,
        "1",
        "2",
    ),
    "name_set_by_a_decorator": (
        "def named(n):\n    def wrap(f):\n        f.__name__ = n\n        return f\n    return wrap\n"
        "@named('{}')\ndef g():\n    pass\ndef number():\n    return g.__name__\n",
        "a",
        "b",
    ),
    "docstring_of_a_class": ("class A:\n    '{}'\ndef number():\n    return A.__doc__\n", "a", "b"),
    "slots": (
        "class A:\n    __slots__ = ('a', {})\ndef number():\n    return A.__slots__\n",
        "'b'",
        "'c'",
    ),
    "class_keyword": (
        "class B:\n    def __init_subclass__(cls, n):\n        cls.n = n\nclass A(B, n={}):\n    pass\n"
        "def number():\n    return A.n\n",
        "1",
        "2",
    ),
    "class_keyword_kept_by_the_base": (
        "class B:\n    kept = []\n    def __init_subclass__(cls, n):\n        cls.kept.append(n)\n"
        "class A(B, n={}):\n    pass\ndef number():\n    return A.kept\n",
        "1",
        "2",
    ),
    "metaclass_keyword": (
        "class M(type):\n    def __new__(m, name, bases, body, n):\n        return type.__new__(m, name, bases, body)\n"
        "    def __init__(cls, name, bases, body, n):\n        type(cls).n = n\n"
        "class A(metaclass=M, n={}):\n    pass\ndef number():\n    return type(A).n\n",
        "1",
        "2",
    ),
    "base_made_by_a_function": (
        "def base(n):\n    class B:\n        x = n\n    return B\nclass A(base({})):\n    pass\n"
        "def number():\n    return A.x\n",
        "1",
        "2",
    ),
    "enum_member_with_more": (
        "import enum\nclass A(enum.Enum):\n    def __new__(cls, value, more):\n        self = object.__new__(cls)\n"
        "        self._value_ = value\n        self._more = more\n        return self\n    X = 1, {}\n"
        "def number():\n    return A.X._more\n",
        "1",
        "2",
    ),
    "namedtuple_default": (
        "import typing\nclass P(typing.NamedTuple):\n    x: int = {}\ndef number():\n    return P().x\n",
        "1",
        "2",
    ),
    "dataclass_metadata": (
        "import dataclasses\n@dataclasses.dataclass\nclass P:\n"
        "    x: int = dataclasses.field(default=1, metadata=dict(n={}))\n"
        "def number():\n    return dataclasses.fields(P)[0].metadata['n']\n",
        "1",
        "2",
    ),
    # What a wrapper holds.
    "closure_of_a_method": (
        "def with_items(items):\n    def wrap(f):\n        def call(self):\n            return items[0] + f(self)\n"
        "        return call\n    return wrap\nclass A:\n    @with_items([{}])\n    def f(self):\n        return 10\n"
        + CALL_F,
        "1",
        "2",
    ),
    "closure_of_a_method_with_super": (
        "def with_items(items):\n    def wrap(f):\n        def call(self):\n            return items[0] + f(self)\n"
        "        return call\n    return wrap\nclass B:\n    def f(self):\n        return 10\n"
        "class A(B):\n    @with_items(dict([(0, {})]))\n    def f(self):\n        return super().f()\n" + CALL_F,
        "1",
        "2",
    ),
    "lambdas_on_one_line": (
        "f, g = {}\ndef number():\n    return f()\n",
        "lambda: 1, lambda: 2",
        "lambda: 2, lambda: 1",
    ),
    # Annotations.
    "annotation": (
        "def convert(x: {}):\n    return convert.__annotations__['x'](x)\nnumber = lambda: convert(1)\n",
        "int",
        "float",
    ),
    "return_annotation": ("def f() -> {}:\n    pass\ndef number():\n    return f.__annotations__\n", "'a'", "'b'"),
    "annotation_as_text": (
        "from __future__ import annotations\ndef f(x: {}):\n    pass\ndef number():\n    return f.__annotations__\n",
        "int",
        "str",
    ),
    "annotation_of_a_method": (
        "class A:\n    def f(self, x: {} = 1):\n        return A.f.__annotations__['x'](x)\n" + CALL_F,
        "int",
        "float",
    ),
    "annotation_of_a_class": (
        "class A:\n    x: {}\ndef number():\n    return A.__annotations__['x'](1)\n",
        "int",
        "float",
    ),
    "annotation_of_a_dataclass": (
        "import dataclasses\n@dataclasses.dataclass\nclass P:\n    x: {}\n"
        "def number():\n    return dataclasses.fields(P)[0].type(1)\n",
        "int",
        "float",
    ),
    "annotation_with_metadata": (
        "import typing\ndef f(x: typing.Annotated[int, {}]):\n    pass\n"
        "def number():\n    return typing.get_type_hints(f, include_extras=True)['x'].__metadata__\n",
        "1",
        "2",
    ),
    "supertype_of_a_new_type": (
        "import typing\nT = typing.NewType('T', {})\ndef number():\n    return T.__supertype__(1)\n",
        "int",
        "float",
    ),
    "bound_of_a_type_variable": (
        "import typing\nT = typing.TypeVar('T', bound={})\ndef number():\n    return T.__bound__(1)\n",
        "int",
        "float",
    ),
}
if sys.version_info >= (3, 12):
    EDITS["type_parameter"] = (
        "def f[T: {}]():\n    pass\ndef number():\n    return f.__type_params__[0].__bound__(1)\n",
        "int",
        "float",
    )
    EDITS["type_parameter_of_a_class"] = (
        "class A[T: {}]:\n    pass\ndef number():\n    return A.__type_params__[0].__bound__(1)\n",
        "int",
        "float",
    )
    EDITS["type_alias"] = ("type T = {}\ndef number():\n    return T.__value__(1)\n", "int", "float")


# Edits of what `number` reads but does not itself hold: the process still has the key of the old value.
OF_A_VALUE = {
    "bound_of_a_type_variable",
    "lambdas_on_one_line",
    "supertype_of_a_new_type",
    "type_alias",
}


@pytest.mark.parametrize("built_before", [True, False], ids=["second_build", "first_build"])
@pytest.mark.parametrize("edit", EDITS)
def test_every_kind_of_edit(tmp_path, edit, built_before):
    """Edited between two builds, or between the import of the helper and the first build."""
    template, before, after = EDITS[edit]
    _write(tmp_path, template.replace("{}", before))
    old = importlib.import_module("changing_helper").number()
    if built_before:
        assert _build(tmp_path) == ([old], 0)
    _write(tmp_path, template.replace("{}", after))
    assert _build(tmp_path) == ([old], 1 if built_before and edit in OF_A_VALUE else 0)

    _forget_helper()
    new = importlib.import_module("changing_helper").number()
    assert repr(new) != repr(old)
    result, hits = _build(tmp_path)
    assert (repr(result[0]), hits) == (repr(new), 0)


@pytest.mark.parametrize("edit", EDITS)
def test_unchanged_code_hits_in_every_build(tmp_path, edit, caplog):
    template, before, _ = EDITS[edit]
    _write(tmp_path, template.replace("{}", before))
    with caplog.at_level(logging.WARNING, logger="paradoc"):
        assert _build(tmp_path)[1] == 0
        assert _build(tmp_path)[1] == 1
        _forget_helper()
        assert _build(tmp_path)[1] == 1
    assert caplog.records == []


ORDINARY = '''
import abc, collections, contextlib, enum, functools, operator, typing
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

@functools.singledispatch
def show(x):
    return str(x)

@show.register
def _(x: int):
    return x

class Tools:
    add = functools.partialmethod(lambda self, x, y: x + y, 1)
    lower = str.lower
    first = operator.itemgetter(0)
    kinds = frozenset({Kind, Size, Point})

    @functools.singledispatchmethod
    def show(self, x):
        return "any"

    @show.register(int)
    def _(self, x):
        return "int"

    @classmethod
    @functools.lru_cache
    def one(cls):
        return 1

async def later():
    return [i async for i in ()]

pick = {"a": lambda x: x + 1, "b": lambda x: x + 2}

def number(x: "int" = 1, *args, flag: bool = False, **kwargs) -> int:
    """Docs."""
    assert x, "never"
    try:
        with contextlib.suppress(KeyError):
            return [Kind.A.label(), Size.S | Size.L, Pair(1).total(), Point(1, 2).x, Row().size, Row.make(),
                    cached(3), show(4), Tools().add(2), Tools().show(1), Tools.one(), pick["a"](1), later.__name__, Row.__name__]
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
    for seed in ("1", "2"):
        assert _build_in_new_process(tmp_path, PYTHONHASHSEED=seed) == (first, 1)


ANNOTATED = """
import collections.abc, dataclasses, enum, functools, typing
import numpy as np
import numpy.typing as npt
import pandas as pd


T = typing.TypeVar("T")
UserId = typing.NewType("UserId", int)

class Kind(enum.Enum):
    A = 1

class Shape(typing.Protocol):
    def area(self) -> float: ...

class Options(typing.TypedDict, total=False):
    n: int

@dataclasses.dataclass
class Row:
    frame: pd.DataFrame
    values: "np.ndarray | None" = None
    more: typing.Optional["Row"] = None
    kind: Kind = Kind.A
    tags: frozenset = frozenset({"x", "y", "z"})
    count: typing.ClassVar[int] = 0

    @functools.lru_cache
    def total(self, by: typing.Literal["a", "b"] = "a") -> npt.NDArray[np.float64]:
        return 1

    def __hash__(self):
        return 1

    @property
    def size(self) -> tuple[int, ...]:
        return 1, 2

class Box(typing.Generic[T]):
    item: T
    def get(self: "Box[T]") -> T: ...

def show(
    a: pd.DataFrame,
    b: npt.NDArray[np.float64],
    c: typing.Union[int, None, "Undefined"],
    d: collections.abc.Callable[[int], str],
    e: typing.Callable[..., typing.Any],
    f: "Undefined",
    g: Options,
    h: Shape,
    i: UserId,
    j: type[Kind],
    k: typing.Annotated[int, "unit", {"a", "b", "c"}],
    l: int | str | None,
    m: Box[int],
    *args: np.float64,
    **kwargs: typing.Sequence["Row"],
) -> typing.Iterator[T]:
    return 7

@functools.singledispatch
def kind_of(x: object) -> str:
    return "object"

@kind_of.register
def _(x: int) -> str:
    return "int"

def number():
    kind_of(1), kind_of("a")
    Row(pd.DataFrame()).total()
    return show(*range(13)), Box().get(), Options(n=1), Shape.__name__
"""


@pytest.mark.parametrize("typed", ["", "from __future__ import annotations"], ids=["values", "text"])
def test_annotated_code_hits_in_every_build(tmp_path, typed, caplog):
    pytest.importorskip("numpy")
    pytest.importorskip("pandas")
    # A __future__ import comes first.
    _write(tmp_path, typed + ANNOTATED)
    with caplog.at_level(logging.WARNING, logger="paradoc"):
        assert _build(tmp_path)[1] == 0
        assert _build(tmp_path)[1] == 1
    assert caplog.records == []
    for seed in ("1", "2"):
        assert _build_in_new_process(tmp_path, PYTHONHASHSEED=seed)[1] == 1


@pytest.mark.skipif(sys.version_info < (3, 14), reason="annotations are evaluated when they are read from 3.14 on")
def test_annotation_that_cannot_be_evaluated(tmp_path, caplog):
    source = (
        "import dataclasses, typing\nif typing.TYPE_CHECKING:\n    from somewhere import Missing\n"
        "class A:\n    x: Missing\n    def f(self, y: Missing) -> {t}:\n        return 1\n"
        "@dataclasses.dataclass\nclass P:\n    x: Missing\n    y: typing.Optional[Missing] = None\n"
        "def number(x: Missing = 1, y: {t} = 2):\n    return A().f(1), P(1).x\n"
    )
    _write(tmp_path, source.format(t="int"))
    with caplog.at_level(logging.WARNING, logger="paradoc"):
        assert _build(tmp_path)[1] == 0
        assert _build(tmp_path)[1] == 1
        assert _build_in_new_process(tmp_path)[1] == 1
    assert caplog.records == []
    # An edit is seen all the same.
    _write(tmp_path, source.format(t="str"))
    assert _build(tmp_path)[1] == 0
    _forget_helper()
    assert _build(tmp_path)[1] == 0


MODEL = """
from typing import Annotated, Optional
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

class Model(BaseModel):
    model_config = ConfigDict(frozen=True)
    x: int = {x}
    y: Annotated[list, Field(min_length=0)] = Field(default_factory=lambda: [{y}])
    z: Optional["Model"] = Field(None, description="{z}")
    _hidden: int = 3

    @field_validator("x", mode="{mode}")
    @classmethod
    def check(cls, x):
        return x

    @model_validator(mode="after")
    def whole(self):
        return self

def number():
    model = Model()
    return model.x, model.y, Model.model_fields["z"].description, str(Model.__pydantic_decorators__.field_validators)[-9:]
"""


def test_pydantic_model(tmp_path, caplog):
    pytest.importorskip("pydantic")
    first = {"x": 1, "y": 1, "z": "a", "mode": "after"}
    _write(tmp_path, MODEL.format(**first))
    with caplog.at_level(logging.WARNING, logger="paradoc"):
        assert _build(tmp_path)[1] == 0
        assert _build(tmp_path)[1] == 1
        assert _build_in_new_process(tmp_path)[1] == 1
    assert caplog.records == []
    for change in ({"x": 2}, {"y": 2}, {"z": "b"}, {"mode": "before"}):
        _forget_helper()
        _write(tmp_path, MODEL.format(**first))
        importlib.import_module("changing_helper")
        _write(tmp_path, MODEL.format(**{**first, **change}))
        assert _build(tmp_path)[1] == 0
        _forget_helper()
        assert _build(tmp_path)[1] == 0, change


def test_what_a_class_holds_and_cannot_be_hashed_is_not_cached(tmp_path, caplog):
    source = (
        "import weakref\nclass D:\n    def __init__(self, f):\n        self.f, self.known = f, weakref.WeakKeyDictionary()\n"
        "    def __get__(self, obj, cls):\n        return lambda: self.f(obj)\n"
        "class A:\n    @D\n    def f(self):\n        return 1\n" + CALL_F
    )
    _write(tmp_path, source)
    with caplog.at_level(logging.WARNING, logger="paradoc"):
        assert _build(tmp_path) == ([1], 0)
        assert _build(tmp_path) == ([1], 0)
    assert "A.f" in caplog.text and "cannot be hashed" in caplog.text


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


INSIDE = """
from paradoc.tasks import task

@task
def read():
    EDIT
    from changing_helper import number
    return number()
"""


def test_edited_module_that_was_imported_inside_the_function(tmp_path, caplog):
    tasks = INSIDE.replace("EDIT", "pass")
    _write(tmp_path, "def number():\n    return 111\n", tasks)
    assert _build(tmp_path) == ([111], 0)
    assert _build(tmp_path) == ([111], 1)  # it is loaded now, and still the same
    _write(tmp_path, "def number():\n    return 222222\n", tasks)
    with caplog.at_level(logging.WARNING, logger="paradoc"):
        assert _build(tmp_path) == ([111], 0)
    [warning] = _changed_warnings(caplog)
    assert "changing_helper" in warning
    assert _build_in_new_process(tmp_path) == ([222222], 0)


def test_module_edited_before_the_function_imports_it(tmp_path, caplog):
    """The key is of the file as it was; the body imports what is there when it runs."""
    edit = "if edit:\n        from pathlib import Path\n        Path(edit).write_text('def number(): return 222222')"
    tasks = INSIDE.replace("EDIT", edit).replace("read()", "read(edit=None)")
    _write(tmp_path, "def number():\n    return 111\n", tasks)
    edited = {"read": {"edit": [str(tmp_path / "changing_helper.py")]}}
    with caplog.at_level(logging.WARNING, logger="paradoc"):
        assert _build(tmp_path, fanout_overrides=edited) == ([222222], 0)
    assert "changed while it ran" in caplog.text
    assert not list((tmp_path / "cache").rglob("*.pkl"))


@pytest.mark.parametrize(
    "statement, missing",
    [
        ("import changing_folder.inner.leaf as m", ""),  # folders without an `__init__.py`
        ("from changing_folder.inner import leaf as m", ""),
        ("import changing_folder.inner.nothing as m", "changing_folder.inner.nothing"),
        ("from . import something", "."),
        ("import importlib.metadata, json.decoder", ""),
    ],
)
def test_modules_that_are_not_found_are_named(tmp_path, statement, missing):
    (tmp_path / "changing_folder" / "inner").mkdir(parents=True)
    (tmp_path / "changing_folder" / "inner" / "leaf.py").write_text(
        "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    import only_for_type_checkers\n"
    )
    _write(tmp_path, "", TASKS)
    (tmp_path / "tasks.py").write_text(f"def f():\n    {statement}\n")
    namespace: dict = {"__name__": "tasks_of_a_test"}
    exec(compile((tmp_path / "tasks.py").read_text(), str(tmp_path / "tasks.py"), "exec", dont_inherit=True), namespace)
    assert ast_source_hash(namespace["f"]).missing == ({missing} if missing else set())
    assert "changing_folder.inner.leaf" not in sys.modules
