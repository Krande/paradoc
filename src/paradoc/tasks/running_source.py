"""The source of the code that runs, proven against its file as it is now.

A module stays loaded when its file is edited, so the text in the file need not be that of the code in
memory. The file is compiled again and has to hold the code object that runs (line numbers aside);
otherwise `SourceChangedError` is raised. No modification times: a file can change within the
resolution of the clock, or get its old time back.

Bytecode does not show everything: a decorator, an annotation or the body of a class can change without
it. So the text of a function or class is also compared with the one it had when this process first
asked for it. What changed between the import and that first time is left to the caller, who hashes the
living values (defaults, closures, annotations, all that a class holds) next to the text.
"""

from __future__ import annotations

import ast
import dis
import hashlib
import importlib.machinery
import importlib.util
import inspect
import linecache
import sys
import types
import weakref
from typing import Any, Iterator, NamedTuple, Optional

_WITHOUT_SOURCE = (*importlib.machinery.EXTENSION_SUFFIXES, *importlib.machinery.BYTECODE_SUFFIXES)
_FUTURE_FLAGS = 0x1FF0000  # CO_FUTURE_*: what `from __future__ import ...` sets on a code object


class UnstableValueError(ValueError):
    """Something a task reads has no stable hash. `variable` is the path of names to it."""

    def __init__(self, reason: str, variable: Optional[str] = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.variable = variable

    def __str__(self) -> str:
        return f"{self.variable or 'the task'} cannot be hashed ({self.reason})"


class SourceChangedError(UnstableValueError):
    """The code that runs is not the code in its file."""

    def __init__(self, module: str, file: str) -> None:
        super().__init__(f"module {module} is not the one in {file} any more")
        self.module = module
        self.file = file


class Source(NamedTuple):
    text: str
    """Parses by itself; `if 1:` stands in front of what was indented."""
    tree: ast.AST
    dump: str
    """The tree as text: free of comments, whitespace and line numbers."""


def function_source(code: types.CodeType, module_globals: dict[str, Any]) -> Optional[Source]:
    """The source of a function's code object. None when there is none (made by `exec`)."""
    return _source(code, code.co_filename, module_globals, lambda file: file.function_text(code))


def module_name(obj: Any) -> str:
    """Name of the module of a class or function. Empty when a class has a property of that name."""
    name = getattr(obj, "__module__", None)
    return name if isinstance(name, str) else ""


def class_source(cls: type) -> Optional[Source]:
    """The source of a class. None when its module has no class statement of that name.

    A class does not keep the code of its body: its methods are for the caller to check."""
    module_globals = getattr(sys.modules.get(module_name(cls)), "__dict__", {})
    filename = module_globals.get("__file__")
    if not isinstance(filename, str) or filename.endswith(_WITHOUT_SOURCE):
        return None
    return _source(cls, filename, module_globals, lambda file: file.class_text(cls.__qualname__))


def code_digest(code: types.CodeType) -> bytes:
    """A hash of what a code object does, the same in every process of one Python version."""
    return hashlib.sha256(repr(_shape(code)).encode("utf-8", "surrogatepass")).digest()


# id(code object or class) -> (reference to it, file it was last found in, source, dump when first seen)
_known: dict[int, tuple[weakref.ref, "_File", Optional[Source], Optional[str]]] = {}
_files: dict[tuple, "_File"] = {}


def _source(obj: Any, filename: str, module_globals: dict[str, Any], find: Any) -> Optional[Source]:
    file = _load(filename, module_globals, obj)
    if file is None:
        return None
    ref, known_file, source, first_dump = _known.get(id(obj), (None, None, None, None))
    if ref is None or ref() is not obj:
        ref, known_file, first_dump = None, None, None
    if known_file is not file:
        text = find(file)
        source = None if text is None else _parsed(text)
        if first_dump is None and source is not None:
            first_dump = source.dump
        if ref is None:
            ref = weakref.ref(obj, lambda _, key=id(obj): _known.pop(key, None))
        _known[id(obj)] = (ref, file, source, first_dump)
    if first_dump is not None and (source is None or source.dump != first_dump):
        raise SourceChangedError(file.module, filename)
    return source


def _parsed(text: str) -> Source:
    tree = ast.parse(text)
    return Source(text, tree, ast.dump(tree, annotate_fields=False))


def _load(filename: str, module_globals: dict[str, Any], obj: Any) -> Optional["_File"]:
    """Read the file now, and compile it unless that text already is."""
    module = str(module_globals.get("__name__") or filename)
    on_disk = True
    try:
        with open(filename, "rb") as stream:
            data = stream.read()
    except (OSError, ValueError):
        # In a zip file, or a notebook cell: those are never edited in place.
        on_disk = False
        linecache.checkcache(filename)
        data = "".join(linecache.getlines(filename, module_globals)).encode("utf-8", "surrogatepass")
        if not data:
            return None
    loader = module_globals.get("__loader__") if module_globals.get("__file__") == filename else None
    # A notebook applies the __future__ imports of one cell to the later ones.
    flags = 0
    if not on_disk:
        flags = ast.PyCF_ALLOW_TOP_LEVEL_AWAIT | getattr(obj, "co_flags", 0) & _FUTURE_FLAGS
    key = (filename, module, type(loader), flags)
    file = _files.get(key)
    if file is None or file.data != data:
        try:
            file = _File(filename, module, data, loader, flags)
        except Exception:  # noqa: BLE001 - a syntax error, or whatever the module's own loader raises
            if on_disk:
                raise SourceChangedError(module, filename) from None  # it did compile when it was imported
            return None
        _files[key] = file
    return file


class _File:
    """One version of a file: its text, its code objects and where its functions and classes are."""

    def __init__(self, filename: str, module: str, data: bytes, loader: Any, flags: int) -> None:
        self.filename = filename
        self.module = module
        self.data = data
        text = importlib.util.decode_source(data)
        self._lines = text.split("\n")
        self._codes: dict[str, list[types.CodeType]] = {}
        self._functions: dict[tuple[str, int], ast.AST] = {}
        self._lambdas: dict[int, list[ast.Lambda]] = {}
        self._classes: dict[str, list[ast.ClassDef]] = {}
        self._index(ast.parse(text), "")
        for code in _nested_codes(_compile(filename, data, text, loader, flags)):
            self._codes.setdefault(code.co_name, []).append(code)

    def _index(self, node: ast.AST, prefix: str) -> None:
        for child in ast.iter_child_nodes(node):
            inner = prefix
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                first = min([child.lineno, *(decorator.lineno for decorator in child.decorator_list)])
                self._functions[child.name, first] = child
                inner = f"{prefix}{child.name}.<locals>."
            elif isinstance(child, ast.ClassDef):
                self._classes.setdefault(prefix + child.name, []).append(child)
                inner = f"{prefix}{child.name}."
            elif isinstance(child, ast.Lambda):
                self._lambdas.setdefault(child.lineno, []).append(child)
            self._index(child, inner)

    def function_text(self, code: types.CodeType) -> Optional[str]:
        shape = _shape(code)
        lines = {c.co_firstlineno for c in self._codes.get(code.co_name, ()) if _shape(c) == shape}
        if not lines:
            raise SourceChangedError(self.module, self.filename)
        if code.co_firstlineno in lines:
            lines = {code.co_firstlineno}
        if code.co_name == "<lambda>":
            # Those that start on the same line cannot be told apart, so all of them count.
            found = {ast.unparse(node) for line in lines for node in self._lambdas.get(line, ())}
            return "\n".join(sorted(found)) or None
        nodes = [self._functions.get((code.co_name, line)) for line in sorted(lines)]
        return None if None in nodes else self._texts(nodes)

    def class_text(self, qualname: str) -> Optional[str]:
        # Two classes of one name (in an `if` and its `else`) cannot be told apart either.
        return self._texts(self._classes.get(qualname, []))

    def _texts(self, nodes: list) -> Optional[str]:
        return "\n".join(self._text(node) for node in nodes) or None

    def _text(self, node: Any) -> str:
        first = min([node.lineno, *(decorator.lineno for decorator in node.decorator_list)])
        text = "\n".join(self._lines[first - 1 : node.end_lineno])
        if text[:1].isspace():
            text = "if 1:\n" + text  # a method or nested function
        try:
            ast.parse(text)
        except SyntaxError:  # shares a line with something else
            text = ast.unparse(node)
        return text


def _compile(filename: str, data: bytes, text: str, loader: Any, flags: int) -> types.CodeType:
    """Compile as the import did: some loaders change the code on the way."""
    rewrite = sys.modules.get("_pytest.assertion.rewrite")
    if rewrite is not None and isinstance(loader, rewrite.AssertionRewritingHook):
        tree = ast.parse(data, filename=filename)
        rewrite.rewrite_asserts(tree, data, filename, loader.config)
        return compile(tree, filename, "exec", dont_inherit=True)
    if hasattr(loader, "source_to_code"):
        return loader.source_to_code(data, filename)
    return compile(text, filename, "exec", flags=flags, dont_inherit=True)


def _nested_codes(code: types.CodeType) -> Iterator[types.CodeType]:
    for const in code.co_consts:
        if isinstance(const, types.CodeType):
            yield const
            yield from _nested_codes(const)


def _shape(code: types.CodeType) -> tuple:
    """Everything in a code object but its file and its line numbers."""
    return (
        getattr(code, "co_qualname", code.co_name),  # from Python 3.11
        (code.co_argcount, code.co_posonlyargcount, code.co_kwonlyargcount),
        code.co_flags & ~inspect.CO_ITERABLE_COROUTINE,  # set later, by `types.coroutine`
        getattr(code, "co_exceptiontable", b""),
        (code.co_names, code.co_varnames, code.co_freevars, code.co_cellvars),
        _class_body(code) or (code.co_code, tuple(_const(const) for const in code.co_consts)),
    )


def _class_body(code: types.CodeType) -> Optional[tuple]:
    """The instructions of a class body from Python 3.13 on, without the line number it stores.

    That number is a constant or part of an instruction, and moves the other constants. None for
    any other code."""
    if "__firstlineno__" not in code.co_names:
        return None
    steps = [(step.opname, _const(step.argval)) for step in dis.get_instructions(code)]
    stored = ("STORE_NAME", _const("__firstlineno__"))
    if stored not in steps:
        return None
    at = steps.index(stored)  # the first one is the compiler's
    return tuple(steps[: at - 1] + steps[at:])


def _const(const: Any) -> tuple:
    """With its type, as 1, 1.0 and True are equal."""
    if isinstance(const, types.CodeType):
        return ("code", _shape(const))
    if isinstance(const, tuple):
        return ("tuple", tuple(_const(item) for item in const))
    if isinstance(const, frozenset):
        return ("frozenset", tuple(sorted(repr(_const(item)) for item in const)))
    return (type(const).__name__, hex(const) if type(const) is int else repr(const))
