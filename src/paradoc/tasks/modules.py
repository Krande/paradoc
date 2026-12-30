"""The module an import inside a function names, found without importing it.

Importing runs code, and fails for a package that only the task's own environment has. So a file is
looked up the way Python's import does, read and parsed, and an installed package is known by its
name and version.
"""

from __future__ import annotations

import ast
import hashlib
import importlib.util
import os
import re
import sys
from pathlib import Path
from typing import NamedTuple, Optional

from .running_source import SourceChangedError, UnstableValueError

SITE_FOLDERS = {"site-packages", "dist-packages"}


class Found(NamedTuple):
    file: Optional[str]
    """None for what is built into the interpreter and for a folder without `__init__.py`."""
    folders: Optional[list[str]]
    """Where its submodules are. None when it is not a package."""

    @property
    def place(self) -> Optional[str]:
        return self.file or (os.path.join(self.folders[0], "") if self.folders else None)


def find_module(name: str) -> Optional[Found]:
    """Where `import name` would find it. None when this process does not find it."""
    if name in sys.modules:
        module = sys.modules[name]
        if module is None:  # an import of it is blocked
            return None
        path = getattr(module, "__path__", None)
        return Found(getattr(module, "__file__", None), None if path is None else list(path))
    parent = name.rpartition(".")[0]
    folders = None
    if parent:
        package = find_module(parent)
        if package is None or package.folders is None:
            return None
        folders = package.folders
    for finder in list(sys.meta_path):
        try:
            spec = finder.find_spec(name, folders)
            if spec is not None:
                inner = spec.submodule_search_locations
                return Found(spec.origin if spec.has_location else None, None if inner is None else list(inner))
        except Exception:  # noqa: BLE001 - a finder of a library; also Python's, for a namespace in an unloaded package
            continue
    # A folder without `__init__.py` in a package that is not loaded.
    inner = [os.path.join(folder, name.rpartition(".")[2]) for folder in folders or ()]
    inner = [folder for folder in inner if os.path.isdir(folder)]
    return Found(None, inner) if inner else None


class ModuleFile(NamedTuple):
    data: bytes
    digest: bytes
    """Of the syntax tree, so comments and whitespace are free; of the bytes when it is no Python source."""
    tree: Optional[ast.AST]
    imports: list[ast.AST]


_files: dict[str, ModuleFile] = {}


def read_module(file: str) -> ModuleFile:
    """The file as it is now, parsed unless that text already is."""
    try:
        data = Path(file).read_bytes()
    except OSError as exc:
        raise UnstableValueError(f"{file} cannot be read: {exc}") from exc
    known = _files.get(file)
    if known is None or known.data != data:
        tree, content = None, data
        if file.endswith((".py", ".pyw")):
            try:
                tree = ast.parse(importlib.util.decode_source(data))
                content = ast.dump(tree, annotate_fields=False).encode("utf-8", "surrogatepass")
            except (SyntaxError, ValueError):
                pass
        imports = [] if tree is None else import_statements(tree)
        known = _files[file] = ModuleFile(data, hashlib.sha256(content).digest(), tree, imports)
    return known


# Name -> what it was when a key was first made of it, before this process imported it.
_seen: dict[str, bytes] = {}


def counts_by_file(name: str) -> bool:
    return name in _seen


def remember(name: str, digest: bytes, file: str) -> None:
    """A module stays as it was imported: raise `SourceChangedError` when its file no longer is."""
    if name in sys.modules and _seen.get(name, digest) != digest:
        raise SourceChangedError(name, file)
    _seen[name] = digest


def import_statements(tree: ast.AST) -> list[ast.AST]:
    """Those in functions, `try` and `if` as well, in their order; not those for type checkers only."""
    found, todo = [], [tree]
    while todo:
        node = todo.pop()
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            found.append(node)
        elif isinstance(node, ast.If) and "TYPE_CHECKING" in (
            getattr(node.test, "id", None),
            getattr(node.test, "attr", None),
        ):
            todo.extend(reversed(node.orelse))
        else:
            todo.extend(reversed(list(ast.iter_child_nodes(node))))
    return found


# Folder of installed packages -> (what it held, name to import -> `package-version` of all that have it)
_installed: dict[str, tuple[frozenset[str], dict[str, list[str]]]] = {}


def installed_packages(site: Path) -> dict[str, list[str]]:
    """Name to import -> `package-version` of every package in the folder that has files under it."""
    try:
        records = frozenset(name for name in os.listdir(site) if name.endswith(".dist-info"))
    except OSError:
        return {}
    known, owners = _installed.get(str(site), (None, {}))
    if known != records:
        owners = {}
        for record in sorted(records):
            try:
                lines = (site / record / "RECORD").read_text("utf-8", "replace").splitlines()
            except OSError:
                continue
            for top in {re.split(r"[/.,]", line, maxsplit=1)[0] for line in lines}:
                owners.setdefault(top, []).append(record[: -len(".dist-info")])
        _installed[str(site)] = (records, owners)
    return owners


def package_version(name: str, found: Found) -> str:
    """What tells an installed or built-in top-level module from another version of it."""
    place = Path(found.place or "")
    site = next((folder for folder in place.parents if folder.name in SITE_FOLDERS), None)
    if site is None:
        return name  # of Python itself
    owners = installed_packages(site).get(name)
    if owners:
        return f"{name}@{','.join(owners)}"
    return f"{name}@{read_module(found.file).digest.hex()}" if found.file else name
