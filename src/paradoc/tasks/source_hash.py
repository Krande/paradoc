"""What a task's result depends on, as a hash: its source, the code it calls, the values it reads.

A stale result is worse than a slow build, so whatever cannot be hashed stably raises
`UnstableValueError`, and the cache layer then rebuilds the cell instead of reusing it.

What we hash:

- The source of the task's function, parsed to AST then `ast.dump()`-ed, so whitespace and comment
  changes are free. Its defaults, attributes and closure count too. It is proven to be the source of
  the code that runs (`running_source.py`): when the file changed since it was imported there is no
  hash but a `SourceChangedError`.
- Every global or closure name that source reads, looked up when the key is computed. Functions and
  classes are followed into their own source and names; `module.NAME` is followed to the value. Any
  other object counts by value: plain values and containers directly, everything else by the state
  it hands to `pickle` (`__reduce_ex__`), never by `repr`, which may hold a memory address.
  What a `__getstate__` leaves out is not seen.
  A dict counts in its order (a table built from it has that order), a set without one.
- For library code (the standard library, installed packages, paradoc itself): the source of the
  functions reached, with `module@version` for modules and what has no Python source, and only the
  *type* of the objects in library modules. Their bytecode counts beside the source, so a package
  updated under a running process gives a key of its own. The package a task is defined in is never
  library code.

What cannot be hashed, and so is never reused: objects that cannot be pickled (open files,
generators, connections) and functions without source. Locks count by type, loggers by name.

What the key does not see (`version_probe` and `@task(depends_on=[...])` are for these):

- Dynamic dispatch: `getattr(obj, name)()`, `globals()[k]()`.
- Names imported inside a function body, and attributes of parameters (`arg.method()`).
- The inside of a module that is passed on as an object; only `module.NAME` is followed.
- Values in library modules (`os.environ`, a library's settings), files, the clock.
- Constants that come out differently in the environment a subprocess executor runs the cell in:
  the key is computed in the controlling process.
"""

from __future__ import annotations

import array
import ast
import dataclasses
import enum
import functools
import hashlib
import inspect
import os
import symtable
import sys
import threading
import types
from contextlib import contextmanager
from copyreg import dispatch_table
from pathlib import Path
from typing import Any, Iterator, Optional

from .models import TaskFn
from .running_source import (
    Source,
    UnstableValueError,
    class_source,
    code_digest,
    function_source,
    module_name,
)

_MISSING = object()
_ATOMS = (type(None), type(Ellipsis), type(NotImplemented), bool, int, float, complex, str, bytes)
_LOCKS = (type(threading.Lock()), type(threading.RLock()))
_LRU_CACHE = type(functools.lru_cache(lambda: None))
_STDLIB = os.path.dirname(os.__file__) + os.sep
# From Python 3.14 on, the first call gives the module `ast` another global. Hashing library code that
# reaches `ast` would find it or not, depending on what ran before.
ast.unparse(ast.Constant(None))
_HEAP_TYPE = 1 << 9  # Py_TPFLAGS_HEAPTYPE: unset for the types built into the interpreter


def ast_source_hash(fn: Any, *, owner: Optional[TaskFn] = None) -> bytes:
    """Hash a callable's source and everything it reads (see the module docstring).

    `owner` is the task the hash is for, when `fn` is not that task itself: its package is hashed by
    value even when it is an installed one. Raises `UnstableValueError` when there is no stable hash.
    """
    hasher = _Hasher(_package_of(owner if owner is not None else fn))
    with _reading(None):
        hasher.reference(fn)
    return hasher.digest()


def arguments_hash(kwargs: dict[str, Any], owner: TaskFn) -> bytes:
    """Hash the arguments of a cell of `owner`, exactly as constants are hashed: a dict counts in its
    order. The names are sorted, as arguments are passed by name. Raises `UnstableValueError` as well."""
    hasher = _Hasher(_package_of(owner))
    for name, value in sorted(kwargs.items()):
        hasher.value(name)
        with _reading(f"argument {name}"):
            hasher.value(value)
    return hasher.digest()


def _package_of(task: Any) -> str:
    return module_name(task.fn).partition(".")[0] if isinstance(task, TaskFn) else ""


@contextmanager
def _reading(variable: Optional[str]) -> Iterator[None]:
    """Put the name being read in front of those an UnstableValueError already has."""
    try:
        yield
    except UnstableValueError as exc:
        exc.variable = " > ".join(name for name in (variable, exc.variable) if name) or None
        raise
    except RecursionError:
        raise UnstableValueError("nested too deeply", variable) from None


class _Hasher:
    def __init__(self, own_package: str) -> None:
        self._own_package = own_package
        self._sha = hashlib.sha256()
        # id -> (position, object). A second visit writes the position, so that which object is
        # meant still counts. Holding the object keeps its id from being given to another one.
        self._seen: dict[int, tuple[int, Any]] = {}
        self._methods: dict[int, tuple[int, Any]] = {}  # not in `_seen`: their names are still to be followed
        self._library_seen: dict[int, Any] = {}

    def digest(self) -> bytes:
        return self._sha.digest()

    def _add(self, tag: str, data: Any = b"") -> None:
        """Every entry carries its length, so that neighbours cannot run into each other."""
        raw = data if isinstance(data, bytes) else str(data).encode("utf-8", "surrogatepass")
        self._sha.update(f"{tag}:{len(raw)}:".encode() + raw)

    # ---------------- values ----------------

    def reference(self, obj: Any) -> None:
        """Hash what a name in user code stands for."""
        if isinstance(obj, TaskFn):
            obj = obj.fn
        label = self._library_label(obj)
        if label is not None and _is_python_callable(obj):
            self._add("library", label)
            self._library(obj)
        else:
            self.value(obj)

    def value(self, obj: Any) -> None:
        if isinstance(obj, TaskFn):
            obj = obj.fn
        kind = type(obj)
        if kind in _ATOMS:
            exact = {int: hex, float: float.hex, bytes: bytes}.get(kind, str)
            self._add(kind.__name__, exact(obj))
            return
        # Equal tuple constants may or may not be one object, so they are never a repeated visit; a
        # cycle through a tuple also passes through something that is.
        if kind not in (tuple, frozenset):
            if id(obj) in self._seen:
                self._add("seen", self._seen[id(obj)][0])
                return
            self._seen[id(obj)] = (len(self._seen), obj)

        label = self._library_label(obj)
        if label is not None:
            self._add("library", label)
        elif kind in (tuple, list):
            self._add(kind.__name__, len(obj))
            if len(obj) < 100 or not self._alike(obj):
                for item in obj:
                    self.value(item)
        elif kind in (dict, types.MappingProxyType):
            self._add(kind.__name__, len(obj))
            for key, item in obj.items():
                self.value(key)
                self.value(item)
        elif isinstance(obj, (set, frozenset)):
            self._set(obj)
        elif isinstance(obj, types.ModuleType):
            self._add("module", _module_fingerprint(obj))
        elif isinstance(obj, types.FunctionType):
            self._function(obj)
        elif isinstance(obj, types.MethodType):
            self._add("method")
            self.value(obj.__func__)
            self.value(obj.__self__)
        elif isinstance(obj, type):
            self._class(obj)
        elif kind is types.BuiltinFunctionType and isinstance(obj.__self__, (types.ModuleType, type(None))):
            self._add("builtin", f"{_module_fingerprint(obj)}.{obj.__qualname__}")
        elif kind is _LRU_CACHE:
            self._add("lru_cache")
            self.value(obj.__wrapped__)
        elif kind in _LOCKS:
            self._add("lock", kind.__name__)
        elif isinstance(obj, enum.Enum):
            self._add("enum", obj._name_)
            self.value(kind)
            self.value(obj._value_)
        else:
            self._object(obj)

    def _set(self, items: Any) -> None:
        """Iteration order follows the hash seed: hash each item from the same start, then sort."""
        outer = self._sha, self._seen
        digests = []
        for item in items:
            self._sha = hashlib.sha256()
            self._seen = outer[1] if type(item) in _ATOMS else dict(outer[1])
            self.value(item)
            digests.append(self._sha.digest())
        self._sha, self._seen = outer
        self._add("set", len(digests))
        for digest in sorted(digests):
            self._add("item", digest)
        self.value(type(items))
        self.value(getattr(items, "__dict__", None))

    def _alike(self, items: Any) -> bool:
        """Hash a long list of only floats, ints or strings in one go. False when it is something else."""
        kinds = set(map(type, items))
        if kinds == {float}:
            self._add("floats", array.array("d", items).tobytes())
        elif kinds == {int}:
            self._add("ints", ",".join(map(hex, items)))
        elif kinds == {str}:
            self._add("texts", ",".join(map(str, map(len, items))))
            self._add("text", "".join(items))
        else:
            return False
        return True

    def _object(self, obj: Any) -> None:
        """Any other instance: the state it gives to pickle, which refuses what has hidden state."""
        kind = type(obj)
        type_name = f"{module_name(kind)}.{kind.__qualname__}"
        try:
            reduce = dispatch_table.get(kind)
            state = reduce(obj) if reduce is not None else obj.__reduce_ex__(4)
            if not isinstance(state, str):
                # Items of list and dict subclasses come as iterators.
                state = (*state[:3], *(None if part is None else list(part) for part in state[3:5]), *state[5:])
        except RecursionError:
            raise
        except Exception as exc:  # noqa: BLE001 - the object's own code; whatever fails has no hash
            raise UnstableValueError(f"{type_name}: {exc}") from exc
        if isinstance(state, str) and module_name(kind) != "typing":
            # Pickled by name alone, which says nothing about its value. A TypeVar is its name.
            raise UnstableValueError(f"{type_name} has only a name")
        self._add("object", type_name)
        self.value(state)

    # ---------------- user code ----------------

    def _function(self, fn: types.FunctionType) -> None:
        if self._is_library(fn.__globals__.get("__name__") or ""):
            # Made by a library for the user's code (a decorator's wrapper): what it was given is in
            # its closure.
            self._add("library", f"{_module_fingerprint(fn)}.{fn.__code__.co_name}")
            self._library_source(fn.__code__)
            self._library(fn)
            for name, item in _closure(fn).items():
                with _reading(name):
                    self.value(item)
        else:
            source = function_source(fn.__code__, fn.__globals__)
            if source is None:
                raise UnstableValueError(f"no source for function {fn.__qualname__}")
            self._source(source, {**fn.__globals__, **_closure(fn)})
        self.value(fn.__defaults__)
        self.value(fn.__kwdefaults__)
        self.value(fn.__dict__)  # holds `__wrapped__` for a functools.wraps decorator

    def _class(self, cls: type) -> None:
        self._add("class", f"{module_name(cls)}.{cls.__qualname__}")
        if not cls.__flags__ & _HEAP_TYPE:
            return
        if self._is_library(module_name(cls)) and _safe_getsource(cls) is not None:
            self._library_source(cls)
            return
        source = class_source(cls)
        # The text is that of the file, and a class does not keep the code of its body. So what the
        # body made counts as well: the text of a new version never goes with the class of the old one.
        for part in (type(cls), *cls.__bases__):
            self._add("base", f"{module_name(part)}.{part.__qualname__}")
        for name, attr in vars(cls).items():
            for fn in _member_functions(attr):
                self._add("method", name)
                with _reading(f"{cls.__qualname__}.{name}"):
                    self._method(fn)
        if source is not None:
            scope = dict(getattr(sys.modules.get(module_name(cls)), "__dict__", {}))
            for attr in vars(cls).values():
                scope.update(_closure(getattr(attr, "__func__", attr)))
            self._source(source, scope)
        elif issubclass(cls, (enum.Enum, tuple)):
            self.value(cls.__bases__)  # Enum("Name", ...) / namedtuple(...): all in the attributes below
        else:
            raise UnstableValueError(f"no source for class {cls.__qualname__}")
        for name, attr in vars(cls).items():
            if isinstance(attr, type) and (module_name(attr), attr.__qualname__) == (
                module_name(cls),
                f"{cls.__qualname__}.{name}",
            ):
                with _reading(f"{cls.__qualname__}.{name}"):
                    self.value(attr)
            # Methods are done, descriptors are in the source.
            if name.startswith("__") or name == "_abc_impl" or callable(attr) or hasattr(type(attr), "__get__"):
                continue
            if name == "_value2member_map_":
                continue  # of an enum: its members, and each combination of flags once it was used
            self._add("attribute", name)
            with _reading(f"{cls.__qualname__}.{name}"):
                self.value(attr)
        fields = vars(cls).get("__dataclass_fields__")
        for field in fields.values() if isinstance(fields, dict) else ():
            if field.default_factory is not dataclasses.MISSING:  # a default is an attribute
                with _reading(f"{cls.__qualname__}.{field.name}"):
                    self.value(field.default_factory)

    def _method(self, fn: types.FunctionType) -> None:
        """Prove a method's code, and hash what it holds that its class's source shows only as text.

        The names it reads are followed with that source."""
        if id(fn) in self._methods:
            self._add("seen", self._methods[id(fn)][0])
            return
        self._methods[id(fn)] = (len(self._methods), fn)
        source = None
        if not self._is_library(fn.__globals__.get("__name__") or ""):
            source = function_source(fn.__code__, fn.__globals__)
        if source is None:  # by a library's decorator, or generated (`__init__` of a dataclass)
            self._add("code", code_digest(fn.__code__))
        else:
            self._add("source", source.dump)
            self.value(fn.__defaults__)
            self.value(fn.__kwdefaults__)
        for item in _closure(fn).values():
            if isinstance(item, types.FunctionType):
                self._method(item)
            elif type(item) in _ATOMS:
                self.value(item)
            else:
                self._add("closure", type(item).__qualname__)

    def _source(self, source: Source, scope: dict[str, Any]) -> None:
        self._add("source", source.dump)
        global_names = _global_names(source.text)
        done = set()
        for chain in _referenced_names(source.tree):
            if global_names is not None and chain[0] not in global_names:
                continue  # a local variable, whatever the module has under that name
            obj = scope.get(chain[0], _MISSING)
            used, in_library = 1, False
            while used < len(chain) and isinstance(obj, types.ModuleType):
                in_library = self._is_library(obj.__name__)
                obj = getattr(obj, chain[used], _MISSING)
                used += 1
            variable = ".".join(chain[:used])
            if variable in done:
                continue
            done.add(variable)
            self._add("name", variable)
            if obj is _MISSING:
                self._add("missing")  # a builtin, or defined later
            elif in_library:
                self._library(obj)
            else:
                with _reading(variable):
                    self.reference(obj)

    # ---------------- library code ----------------

    def _is_library(self, module_name: str) -> bool:
        top = module_name.partition(".")[0]
        if top == "paradoc":
            return True
        if top == self._own_package:
            return False
        file = getattr(sys.modules.get(module_name), "__file__", None)
        if not file:
            return top in sys.stdlib_module_names
        return file.startswith(_STDLIB) or not {"site-packages", "dist-packages"}.isdisjoint(Path(file).parts)

    def _library_label(self, obj: Any) -> Optional[str]:
        """Name and version of a callable that a library module itself offers under that name."""
        if not callable(obj):
            return None
        names = [n for n in (getattr(obj, a, None) for a in ("__qualname__", "__name__")) if isinstance(n, str)]
        owner = getattr(obj, "__self__", None)
        for offered_by in map(module_name, (obj, type(obj), type(owner))):
            if not self._is_library(offered_by):
                continue
            for module in (sys.modules.get(offered_by), sys.modules.get(offered_by.partition(".")[0])):
                for name in names:
                    found: Any = module
                    for part in name.split("."):
                        found = getattr(found, part, None)
                    # Bound methods (`random.randint`) are made anew at each access, but are equal.
                    if found is obj or (type(found) is type(obj) and owner is not None and found == obj):
                        return f"{_module_fingerprint(module)}.{name}"
        return None

    def _library_source(self, obj: Any) -> None:
        source = _safe_getsource(obj)
        self._add("source", source if source is not None else _module_fingerprint(obj))
        self._library_code(obj)

    def _library_code(self, obj: Any) -> None:
        """What runs, next to the text: the package may have been updated since it was imported.

        Then the two are of different versions, a pair that no other process has a key for."""
        members = vars(obj).values() if isinstance(obj, type) else (obj,)
        for fn in (fn for member in members for fn in _member_functions(member)):
            self._add("code", code_digest(fn.__code__))

    def _library(self, root: Any) -> None:
        """The source of the library functions reached from `root`; other objects by type or version."""
        queue = [root]
        for obj in queue:
            if obj is None or obj is _MISSING or inspect.isbuiltin(obj):
                continue
            if not _is_python_callable(obj):
                self._add("library", _module_fingerprint(obj))
                continue
            if id(obj) in self._library_seen:
                continue
            self._library_seen[id(obj)] = obj
            self._library_code(obj)
            source = _safe_getsource(obj)
            if source is None:
                self._add("library", _module_fingerprint(obj))
                continue
            try:
                tree = ast.parse(source)
            except SyntaxError:
                self._add("source", source)
                continue
            self._add("source", ast.dump(tree, annotate_fields=False))
            queue.extend(_resolve_library_name(obj, chain) for chain in _referenced_names(tree))


def _closure(fn: Any) -> dict[str, Any]:
    if not isinstance(fn, types.FunctionType):
        return {}
    cells = {}
    for name, cell in zip(fn.__code__.co_freevars, fn.__closure__ or ()):
        try:
            cells[name] = cell.cell_contents
        except ValueError:  # not assigned yet
            cells[name] = _MISSING
    return cells


def _member_functions(attr: Any) -> list[types.FunctionType]:
    """The Python functions a function, method or attribute of a class calls directly."""
    if isinstance(attr, property):
        parts = (attr.fget, attr.fset, attr.fdel)
    elif isinstance(attr, functools.cached_property):
        parts = (attr.func,)
    else:
        parts = (getattr(attr, "__func__", attr),)  # of a classmethod, staticmethod or bound method
    return [part for part in parts if isinstance(part, types.FunctionType)]


def _global_names(source: str) -> Optional[set[str]]:
    """The names `source` reads from outside itself, or None when that cannot be told."""
    try:
        tables = [symtable.symtable(source, "<task>", "exec")]
    except SyntaxError:  # `nonlocal` without its enclosing function
        return None
    names = set()
    for table in tables:
        tables.extend(table.get_children())
        in_function = table.get_type() == "function"
        names.update(
            s.get_name() for s in table.get_symbols() if s.is_global() or not in_function and s.is_referenced()
        )
    return names


def _safe_getsource(obj: Any) -> Optional[str]:
    try:
        return inspect.getsource(obj)
    except (OSError, TypeError):
        return None


def _referenced_names(tree: ast.AST) -> list[tuple[str, ...]]:
    """Collect every name reference as a tuple of attribute path.

    `helper_fn()` yields `("helper_fn",)`. `mod.sub.fn()` yields
    `("mod", "sub", "fn")`. We collect both `Name` and `Attribute` nodes
    so the resolver can walk module dotted paths.
    """
    chains: list[tuple[str, ...]] = []

    class _Visitor(ast.NodeVisitor):
        def visit_Name(self, node: ast.Name) -> None:
            chains.append((node.id,))
            self.generic_visit(node)

        def visit_Attribute(self, node: ast.Attribute) -> None:
            chain = _attribute_chain(node)
            if chain is not None:
                chains.append(chain)
            self.generic_visit(node)

    _Visitor().visit(tree)
    return chains


def _attribute_chain(node: ast.Attribute) -> Optional[tuple[str, ...]]:
    """`a.b.c` -> ("a", "b", "c"). Returns None for non-name bases (eg call results)."""
    parts: list[str] = [node.attr]
    cur: ast.AST = node.value
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    if isinstance(cur, ast.Name):
        parts.append(cur.id)
        return tuple(reversed(parts))
    return None


def _resolve_library_name(fn: Any, chain: tuple[str, ...]) -> Any:
    """Walk a name chain through closure / fn.__globals__ -> attributes. None when it leads nowhere."""
    closure = _closure(fn)
    # A class may have a slot or property of that name, and then a descriptor is found.
    scope = getattr(fn, "__globals__", None)
    obj = closure[chain[0]] if chain[0] in closure else scope.get(chain[0]) if isinstance(scope, dict) else None
    for part in chain[1:]:
        if obj is None or obj is _MISSING:
            return None
        obj = getattr(obj, part, None)
    return obj


def _is_python_callable(obj: Any) -> bool:
    """True if `obj` may have Python source we can hash."""
    return inspect.isfunction(obj) or inspect.ismethod(obj) or inspect.isclass(obj)


def _module_fingerprint(obj: Any) -> str:
    """`<module>@<version>` of a module or of the module `obj` comes from.

    Falls back to the type's qualified name for an object without a module. That says nothing about
    its value, so it is only used for objects in library modules. `repr(obj)` is no alternative: it
    may hold a memory address, and the key would differ in every process."""
    mod = inspect.getmodule(obj)
    if mod is not None:
        version = getattr(mod, "__version__", None)
        if version:
            return f"{mod.__name__}@{version}"
        return mod.__name__
    tp = type(obj)
    return f"<instance:{module_name(tp)}.{tp.__qualname__}>"
