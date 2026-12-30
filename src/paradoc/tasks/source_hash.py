"""What a task's result depends on, as a hash: its source, the code it calls, the values it reads.

A stale result is worse than a slow build, so whatever cannot be hashed stably raises
`UnstableValueError`, and the cache layer then rebuilds the cell instead of reusing it.

What we hash:

- The source of the task's function, parsed to AST then `ast.dump()`-ed, so whitespace and comment
  changes are free. It is proven to be the source of the code that runs (`running_source.py`): when the
  file changed since it was imported there is no hash but a `SourceChangedError`.
- What that text shows but the code does not, as it lives in memory: defaults, closure, annotations,
  type parameters, name, docstring and attributes of a function; metaclass, bases, annotations and all
  attributes of a class, whatever they are (`_MADE_FOR_...` lists the exceptions). The text may be newer
  than the import, so nothing in it is taken for granted.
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
- Modules imported inside a function, also in `try` and `if`, found without importing them
  (`modules.py`): the whole file of a module of the user, with what it imports in turn, and name and
  version of an installed package. One that was loaded before a key was made of its file is followed name by
  name instead, like an import at the top. Those not found are in `SourceHash.missing`.

What cannot be hashed, and so is never reused: objects that cannot be pickled (open files,
generators, connections), classes without source, and functions without source that read a module of the
user or import something; other generated functions count by their code. Locks count by type, loggers by
name.

What the key does not see (`version_probe` and `@task(depends_on=[...])` are for these):

- Dynamic dispatch: `getattr(obj, name)()`, `globals()[k]()`, `importlib.import_module(name)`.
- Attributes of parameters (`arg.method()`).
- What a function changes in `sys.path` before it imports: modules are looked up as the building process
  would.
- The inside of a module that is passed on as an object; only `module.NAME` is followed.
- Values in library modules (`os.environ`, a library's settings, what a decorator registers there),
  files, the clock.
- Annotations that cannot be evaluated (names only type checkers have, from Python 3.14 on): their code
  counts, not what the names stand for.
- Constants that come out differently in the environment a subprocess executor runs the cell in:
  the key is computed in the controlling process.
"""

from __future__ import annotations

import array
import ast
import dis
import enum
import functools
import hashlib
import importlib.util
import inspect
import os
import symtable
import sys
import threading
import types
import typing
from contextlib import contextmanager
from copyreg import dispatch_table
from pathlib import Path
from typing import Any, Iterator, Optional

from .models import TaskFn
from .modules import (
    SITE_FOLDERS,
    counts_by_file,
    find_module,
    import_statements,
    package_version,
    read_module,
    remember,
)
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
if sys.version_info >= (3, 13):
    _ATOMS += (type(typing.NoDefault),)
_LOCKS = (type(threading.Lock()), type(threading.RLock()))
_LRU_CACHE = type(functools.lru_cache(lambda: None))
_STDLIB = os.path.dirname(os.__file__) + os.sep
# From Python 3.14 on, the first call gives the module `ast` another global. Hashing library code that
# reaches `ast` would find it or not, depending on what ran before.
ast.unparse(ast.Constant(None))
# In the dict of a class, but made by the interpreter or a library out of what is hashed anyway.
_MADE_FOR_A_CLASS = {
    "__module__",  # part of the name
    "__dict__",
    "__weakref__",
    "_abc_impl",  # caches of isinstance()
    "__slotnames__",  # added by `copyreg` when an instance is pickled
    "__firstlineno__",  # a line number
    "__classdictcell__",
    "__static_attributes__",  # the names methods assign to: in their code
    # Handled by `_annotations`
    "__annotations__",
    "__annotate__",
    "__annotate_func__",
    "__annotations_cache__",
    "__conditional_annotations__",
}
# Lookup tables of its members. Those of flags grow when a combination is used.
_MADE_FOR_AN_ENUM = {"_value2member_map_", "_hashable_values_", "_unhashable_values_", "_unhashable_values_map_"}
# Built from the fields, the decorators and the configuration, which are there as well. They hold addresses.
_MADE_FOR_A_PYDANTIC_MODEL = {
    "__pydantic_complete__",
    "__pydantic_core_schema__",
    "__pydantic_serializer__",
    "__pydantic_setattr_handlers__",
    "__pydantic_validator__",
    "__signature__",
}
# In its objects: an address, and what is filled in when a default is first used.
_NOT_OF_A_PYDANTIC_VALUE = {"cls_ref", "_default_factory_takes_validated_data"}
# `lru_cache`, `staticmethod` and the like copy these from the function they hold.
_COPIED_BY_A_WRAPPER = {*functools.WRAPPER_ASSIGNMENTS, "__annotations__", "__annotate__", "__wrapped__"}
# What the objects of `typing` that are pickled by name alone were made with.
_TYPING_PARTS = (
    "__bound__",
    "__constraints__",
    "__default__",
    "__covariant__",
    "__contravariant__",
    "__infer_variance__",
    "__supertype__",
    "__type_params__",
    "__value__",
)
_HEAP_TYPE = 1 << 9  # Py_TPFLAGS_HEAPTYPE: unset for the types built into the interpreter


class SourceHash(bytes):
    """A hash, with what it says nothing about."""

    missing: frozenset[str] = frozenset()
    """Modules imported inside a function that this process does not find."""
    files: dict[str, bytes] = {}
    """File -> content of the modules that are only imported when the function runs."""


def ast_source_hash(fn: Any, *, owner: Optional[TaskFn] = None) -> SourceHash:
    """Hash a callable's source and everything it reads (see the module docstring).

    `owner` is the task the hash is for, when `fn` is not that task itself: its package is hashed by
    value even when it is an installed one. Raises `UnstableValueError` when there is no stable hash.
    """
    hasher = _Hasher(_package_of(owner if owner is not None else fn))
    with _reading(None):
        hasher.reference(fn)
    return hasher.digest()


def arguments_hash(kwargs: dict[str, Any], owner: TaskFn) -> SourceHash:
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
        self._library_seen: dict[int, Any] = {}
        self._imported: set[str] = set()
        self._missing: set[str] = set()
        self._files: dict[str, bytes] = {}

    def digest(self) -> SourceHash:
        digest = SourceHash(self._sha.digest())
        digest.missing, digest.files = frozenset(self._missing), self._files
        return digest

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
        elif issubclass(kind, type):  # not `isinstance`, which on Python 3.10 is true for `list[int]`
            self._class(obj)
        elif kind is types.BuiltinFunctionType and isinstance(obj.__self__, (types.ModuleType, type(None))):
            self._add("builtin", f"{_module_fingerprint(obj)}.{obj.__qualname__}")
        elif kind is _LRU_CACHE:
            self._add("lru_cache")
            self.value(obj.cache_parameters())
            self.value(obj.__wrapped__)
            self._own_attributes(obj, _COPIED_BY_A_WRAPPER | {"cache_parameters"})
        elif isinstance(obj, (staticmethod, classmethod)):
            self._add("wrapper", _type_name(kind))
            self.value(obj.__func__)
            self._own_attributes(obj, _COPIED_BY_A_WRAPPER)
        elif isinstance(obj, property):
            self._add("property")
            for part in (obj.fget, obj.fset, obj.fdel, obj.__doc__):
                self.value(part)
            if kind is not property:
                self.value(kind)
                self._own_attributes(obj, {"__doc__"})
        elif kind in _LOCKS:
            self._add("lock", kind.__name__)
        elif isinstance(obj, enum.Enum):
            self._add("enum", obj._name_)
            self.value(kind)
            self.value(obj._value_)
            # What its `__new__` or `__init__` added. Names like `_x_` are of the enum itself.
            made = {name for name in vars(obj) if name[:1] == name[-1:] == "_"}
            self._own_attributes(obj, made | {name for name in vars(obj) if _is_cached_property(kind, name)})
        else:
            self._object(obj)

    def _own_attributes(self, obj: Any, without: set[str]) -> None:
        """The attributes in the dict of an object, other than those named."""
        self.value({name: item for name, item in getattr(obj, "__dict__", {}).items() if name not in without})

    def _set(self, items: Any) -> None:
        """Iteration order follows the hash seed: hash each item from the same start, then sort."""
        outer = self._sha, self._seen, self._library_seen, self._imported
        digests = []
        for item in items:
            self._sha = hashlib.sha256()
            if type(item) not in _ATOMS:
                self._seen, self._library_seen, self._imported = dict(outer[1]), dict(outer[2]), set(outer[3])
            self.value(item)
            digests.append(self._sha.digest())
        self._sha, self._seen, self._library_seen, self._imported = outer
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
        type_name = _type_name(kind)
        if type_name in ("typing.ForwardRef", "annotationlib.ForwardRef"):
            self._add("object", type_name)  # the rest of it changes when it is evaluated
            self.value(obj.__forward_arg__)
            return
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
        self._add("object", type_name)
        if isinstance(state, str) and module_name(kind) == "typing":
            for name in _TYPING_PARTS:
                with _reading(f"{state}.{name}"):
                    self.value(_evaluated(obj, name))
        elif isinstance(state, str):
            # Pickled by name alone, which says nothing about its value, unless a library defines it.
            module = sys.modules.get(module_name(kind))
            if not self._is_library(module_name(kind)) or getattr(module, state, None) is not obj:
                raise UnstableValueError(f"{type_name} has only a name")
            self._add("library", _module_fingerprint(module))
        elif type_name.startswith("pydantic."):
            state = [_without(part, _NOT_OF_A_PYDANTIC_VALUE) for part in state]
        self.value(state)

    # ---------------- user code ----------------

    def _function(self, fn: types.FunctionType) -> None:
        """Everything in it that its text or its code may not show, whatever made it."""
        without: set[str] = set()
        if self._is_library(fn.__globals__.get("__name__") or ""):
            # Made by a library for the user's code (a decorator's wrapper): what it was given is in
            # its closure.
            self._add("library", f"{_module_fingerprint(fn)}.{fn.__code__.co_name}")
            self._library_source(fn.__code__)
            self._library(fn)
            if fn.__globals__ is functools.__dict__ and hasattr(fn, "registry") and hasattr(fn, "dispatch"):
                # Of `singledispatch`: the closure also holds which types it was called with.
                self.value(fn.registry)
                without = {"registry", "dispatch", "register", "_clear_cache", "__wrapped__"}
        else:
            source = function_source(fn.__code__, fn.__globals__)
            if source is not None:
                self._source(source, {**fn.__globals__, **_closure(fn)})
            else:
                self._generated(fn)
        self._add("code", code_digest(fn.__code__))
        if not without:
            for name, item in _closure(fn).items():
                if name != "__classdict__":  # the namespace of the class, which has the function itself
                    with _reading(name):
                        self.value(item)
        # A decorator can set any of these.
        for item in (fn.__name__, fn.__qualname__, fn.__doc__, fn.__defaults__, fn.__kwdefaults__):
            self.value(item)
        self._annotations(fn)
        self.value(getattr(fn, "__type_params__", ()))
        self._own_attributes(fn, without)  # holds `__wrapped__` for a functools.wraps decorator

    def _generated(self, fn: types.FunctionType) -> None:
        """What a function without source reads, as the `__init__` of a dataclass: its code counts anyway."""
        if _operands(fn.__code__, "IMPORT_NAME"):
            raise UnstableValueError(f"no source for function {fn.__qualname__}, which imports a module")
        for name in sorted(_operands(fn.__code__, "LOAD_GLOBAL", "LOAD_NAME")):
            item = fn.__globals__.get(name, _MISSING)
            if isinstance(item, types.ModuleType) and not self._is_library(item.__name__):
                raise UnstableValueError(f"no source for function {fn.__qualname__}")  # it may read any value there
            self._add("name", name)
            if item is not _MISSING:
                with _reading(name):
                    self.reference(item)

    def _annotations(self, obj: Any) -> None:
        """The annotations of a function or class.

        From Python 3.14 on they are evaluated when read, which fails for a name that only type checkers
        have. The code that evaluates them counts then."""
        annotate = getattr(obj, "__annotate__", None)
        if isinstance(annotate, types.FunctionType):
            self._add("annotate", code_digest(annotate.__code__))
        if isinstance(obj, type) and sys.version_info < (3, 14):
            found = vars(obj).get("__annotations__")  # reading the attribute would make one, or find a base's
        else:
            found = _evaluated(obj, "__annotations__")
        with _reading("__annotations__"):
            self.value(found)

    def _class(self, cls: type) -> None:
        self._add("class", _type_name(cls))
        if not cls.__flags__ & _HEAP_TYPE:
            return
        if self._is_library(module_name(cls)) and _safe_getsource(cls) is not None:
            self._library_source(cls)
            return
        source = class_source(cls)
        if source is None and not issubclass(cls, (enum.Enum, tuple)):  # Enum("Name", ...), namedtuple(...)
            raise UnstableValueError(f"no source for class {cls.__qualname__}")
        # The text is that of the file, and a class does not keep the code of its body. So all that the
        # body, the decorators and the metaclass made counts by value: the text of a new version never
        # goes with the class of the old one.
        with _reading(cls.__qualname__):
            self._annotations(cls)
            for part in (type(cls), *cls.__bases__):
                self.value(part)
        made = set(_MADE_FOR_A_CLASS)
        if issubclass(cls, enum.Enum):
            made |= _MADE_FOR_AN_ENUM
        if module_name(type(cls)).partition(".")[0] == "pydantic":
            made |= _MADE_FOR_A_PYDANTIC_MODEL
        if "__dataclass_fields__" in vars(cls) and str(cls.__doc__).startswith(f"{cls.__name__}("):
            made.add("__doc__")  # the signature: a set among the defaults has another order in each process
        # A copy: hashing an instance of the class may add to it (`copyreg` keeps `__slotnames__` there).
        for name, attr in list(vars(cls).items()):
            if name in made or isinstance(attr, (types.MemberDescriptorType, types.GetSetDescriptorType)):
                continue  # the descriptors are of `__slots__`, which is an attribute itself
            self._add("attribute", name)
            with _reading(f"{cls.__qualname__}.{name}"):
                self.value(attr)
        if source is not None:
            scope = dict(getattr(sys.modules.get(module_name(cls)), "__dict__", {}))
            for attr in vars(cls).values():
                scope.update(_closure(getattr(attr, "__func__", attr)))
            self._source(source, scope)

    def _source(self, source: Source, scope: dict[str, Any]) -> None:
        self._add("source", source.dump)
        package = scope.get("__package__")
        if package is None:
            name = str(scope.get("__name__") or "")
            package = name if "__path__" in scope else name.rpartition(".")[0]
        self._imports(source.tree, import_statements(source.tree), package)
        global_names = _global_names(source.text)
        # The others are local variables, whatever the module has under that name.
        chains = [c for c in _referenced_names(source.tree) if global_names is None or c[0] in global_names]
        self._names(chains, scope)

    def _names(self, chains: list[tuple[str, ...]], scope: dict[str, Any]) -> None:
        done = set()
        for chain in chains:
            obj = scope.get(chain[0], _MISSING)
            used, in_library = 1, False
            while used < len(chain) and isinstance(obj, types.ModuleType):
                in_library = self._is_library(obj.__name__)
                inner = f"{obj.__name__}.{chain[used]}"
                if not in_library and counts_by_file(inner):
                    self._module(inner)  # as before it was loaded
                    obj = _MISSING
                else:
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

    # ---------------- imports inside functions ----------------

    def _imports(self, tree: ast.AST, statements: list[ast.AST], package: str) -> None:
        """Follow the imports in a function, or in a file that is not loaded, wherever they stand in it."""
        bound: list[tuple[str, Any]] = []
        for node in statements:
            if isinstance(node, ast.Import):
                for alias in node.names:
                    module, top = self._module(alias.name), alias.name.partition(".")[0]
                    if alias.asname is None and top != alias.name and top not in self._missing:
                        module = self._module(top)  # that is what the name stands for
                    bound.append((alias.asname or top, module))
                continue
            name = "." * node.level + (node.module or "")
            if node.level:
                try:
                    name = importlib.util.resolve_name(name, package)
                except (ImportError, ValueError):
                    self._not_found(name)
                    continue
            module = self._module(name)
            if module is not None and node.names[0].name == "*":  # in an imported file
                bound += [(key, item) for key, item in list(vars(module).items()) if not key.startswith("__")]
                continue
            for alias in node.names:
                inner = f"{name}.{alias.name}"
                item = None if module is None else getattr(module, alias.name, None)
                if name not in self._missing and not self._is_library(name) and alias.name != "*":
                    # A module in the package, else something its file defines.
                    if isinstance(item, types.ModuleType) and item.__name__ != inner:
                        pass
                    elif item is None or isinstance(item, types.ModuleType):
                        item = self._module(inner) if find_module(inner) is not None else None
                bound.append((alias.asname or alias.name, item))
        chains = _referenced_names(tree) if any(item is not None for _, item in bound) else []
        for name, item in bound:
            if item is not None:
                self._names([(name,), *(chain for chain in chains if chain[0] == name)], {name: item})

    def _module(self, name: str) -> Any:
        """Hash the module that an import names, and the packages it is in, by their files.

        Returns it instead when it is to be followed by name: a module of the user that was loaded before."""
        module = None
        parts = name.split(".")
        for end in range(1, len(parts) + 1):
            part = ".".join(parts[:end])
            module = sys.modules.get(part)
            if module is not None and not counts_by_file(part) and not self._is_library(part):
                continue
            module = None
            found = find_module(part)
            if found is None:
                self._not_found(part)
                break
            if self._is_library(part, found.place):
                if part not in self._imported:
                    self._imported.add(part)
                    paradoc = part == "paradoc"
                    version = _module_fingerprint(sys.modules[part]) if paradoc else package_version(part, found)
                    remember(part, version.encode(), found.place or part)
                    self._add("package", version)
                break  # with all that is in it
            if part not in self._imported:
                self._imported.add(part)
                self._add("module", part)
                if found.file is not None:
                    self._file(part, found.file, part if found.folders is not None else part.rpartition(".")[0])
        return module

    def _file(self, name: str, file: str, package: str) -> None:
        with _reading(f"module {name}"):
            content = read_module(file)
        remember(name, content.digest, file)
        self._files[file] = hashlib.sha256(content.data).digest()
        self._add("file", content.digest)
        if content.tree is not None:
            self._imports(content.tree, content.imports, package)

    def _not_found(self, name: str) -> None:
        self._missing.add(name)
        self._add("not found", name)

    # ---------------- library code ----------------

    def _is_library(self, module_name: str, file: Optional[str] = None) -> bool:
        top = module_name.partition(".")[0]
        if top == "paradoc":
            return True
        if top == self._own_package:
            return False
        file = file or getattr(sys.modules.get(module_name), "__file__", None)
        if not file:
            return top in sys.stdlib_module_names
        return file.startswith(_STDLIB) or not SITE_FOLDERS.isdisjoint(Path(file).parts)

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
    """The Python functions in a function, method or attribute of a class, under any wrappers."""
    found, parts = [], [attr]
    while parts and len(found) < 100:  # an object may wrap itself
        part = parts.pop()
        if isinstance(part, types.FunctionType):
            found.append(part)
        elif isinstance(part, property):
            parts += (part.fget, part.fset, part.fdel)
        elif isinstance(part, (staticmethod, classmethod, types.MethodType)):
            parts.append(part.__func__)
        elif isinstance(part, (functools.cached_property, functools.partial, functools.partialmethod)):
            parts.append(part.func)
        elif type(part) is _LRU_CACHE:
            parts.append(part.__wrapped__)
    return found


def _type_name(kind: type) -> str:
    return f"{module_name(kind)}.{kind.__qualname__}"


def _without(state: Any, names: set[str]) -> Any:
    """A part of the pickled state of an object, without these attributes."""
    if type(state) is tuple:  # with __slots__ it is a pair: the __dict__ and the slots
        return tuple(_without(part, names) for part in state)
    return {k: v for k, v in state.items() if k not in names} if type(state) is dict else state


def _is_cached_property(kind: type, name: str) -> bool:
    return isinstance(inspect.getattr_static(kind, name, None), functools.cached_property)


def _evaluated(obj: Any, name: str) -> Any:
    """An attribute that is evaluated when it is read. A mark when it has none or a name in it is unknown."""
    try:
        return getattr(obj, name, None)
    except Exception as exc:  # noqa: BLE001 - whatever the code of the annotation raises
        return f"<{type(exc).__name__}>"


def _operands(code: types.CodeType, *instructions: str) -> set[str]:
    names = {step.argval for step in dis.get_instructions(code) if step.opname in instructions}
    for const in code.co_consts:
        if isinstance(const, types.CodeType):
            names |= _operands(const, *instructions)
    return names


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
    # A class may have a slot of that name (`types.FunctionType` has), and then a descriptor is found.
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
