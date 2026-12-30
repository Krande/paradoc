"""The pixi environment a cell runs in, as far as files tell what is in it."""

from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path
from typing import Any, NamedTuple, Optional

from .config import tomllib
from .modules import installed_packages
from .running_source import UnstableValueError


class UnknownEnvironmentError(UnstableValueError):
    """What a cell runs in cannot be told. `variable` says which environment."""


class Environment(NamedTuple):
    name: str
    digest: bytes
    """Of the name, the environment's part of `pixi.lock` and its part of the manifest.

    The whole lock file counts when its part cannot be told, and the whole manifest when there is no lock
    file. Not seen: variables from outside pixi, files that activation scripts read, what was installed by
    hand, and the content of packages that the lock file names by a path."""
    locked: frozenset[str]
    """Names of the packages that the lock file pins to one content."""
    folder: Path
    checked: dict[str, bool]
    """What `has_locked` found, for the cells of one task."""

    def has_locked(self, module: str) -> bool:
        """Whether `import module` surely gives a package that the lock file pins."""
        top = module.partition(".")[0]
        if top not in self.checked:
            self.checked[top] = self._is_locked(top)
        return self.checked[top]

    def _is_locked(self, top: str) -> bool:
        owners: set[str] = set()
        library = self.folder / "lib"
        folders = [name for name in os.listdir(library) if name.startswith("python3")] if library.is_dir() else []
        for site in (*(library / name / "site-packages" for name in folders), self.folder / "Lib" / "site-packages"):
            owners.update(name.rpartition("-")[0] for name in installed_packages(site).get(top, ()))
        # Not installed here, or without a list of its files: a package of the same name.
        return all(_normal(name) in self.locked for name in owners or {top})


# (manifest, name) -> content of the manifest and the lock file, and what was made of it
_known: dict[tuple[Path, str], tuple[bytes, Optional[bytes], Environment]] = {}


def pixi_environment(manifest: Path, name: str) -> Environment:
    """Raises `UnknownEnvironmentError` when a file that defines the environment cannot be read."""
    try:
        definition = manifest.read_bytes()
        try:
            lock = (manifest.parent / "pixi.lock").read_bytes()
        except FileNotFoundError:
            lock = None
    except OSError as exc:
        raise UnknownEnvironmentError(str(exc), f"environment {name}") from exc
    known = _known.get((manifest, name))
    if known is not None and known[:2] == (definition, lock):
        return known[2]._replace(checked={})
    locked: frozenset[str] = frozenset()
    if lock is None:
        parts = [b"no lock file", definition]
    else:
        part = _lock_part(lock.decode("utf-8", "replace").replace("\r\n", "\n"), name)
        # The manifest as well: pixi first updates a lock file that no longer fits it.
        parts = [lock, _manifest_part(definition, name)]
        if part is not None:
            parts[0], locked = part[0].encode(), part[1]
    digest = hashlib.sha256()
    for item in (name.encode(), *parts):
        digest.update(b"%d:" % len(item) + item)
    environment = Environment(name, digest.digest(), locked, manifest.parent / ".pixi" / "envs" / name, {})
    _known[manifest, name] = (definition, lock, environment)
    return environment


def _normal(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _lock_part(text: str, name: str) -> Optional[tuple[str, frozenset[str]]]:
    """The environment's own lines with the entries of its packages, and the names of those that are pinned.

    None when that cannot be told: another version of the format, or anything that is not as expected."""
    environments, _, packages = text.partition("\npackages:\n")
    found = re.findall(rf"^  {re.escape(name)}:\n((?:    .*\n)+)", environments + "\n", re.M)
    if not re.match(r"version: [67]\n", text) or not packages or len(found) != 1:
        return None
    entries: dict[str, str] = {}
    for entry in re.split(r"^- ", packages, flags=re.M)[1:]:
        location = entry.partition("\n")[0]
        entries[location] = entries.get(location, "") + entry
    parts, locked = [found[0]], set()
    for location in dict.fromkeys(re.findall(r"^ +- ((?:conda|pypi): .*)$", found[0], re.M)):
        entry = entries.get(location)
        if entry is None:
            return None
        parts.append(entry)
        if "://" in location and re.search(r"^  sha256: ", entry, re.M):
            if location.startswith("conda: "):
                locked.add(location.rpartition("/")[2].rsplit("-", 2)[0])
            locked.update(re.findall(r"^  name: (\S+)", entry, re.M))
            locked.update(re.findall(r"^  - pkg:pypi/([^?@\s]+)", entry, re.M))
    return "".join(parts), frozenset(map(_normal, locked))


def _manifest_part(data: bytes, name: str) -> bytes:
    """What defines the environment in `pixi.toml` or `pyproject.toml`, without tasks and other environments."""
    try:
        document = tomllib.loads(data.decode("utf-8"))
        pixi: dict[str, Any] = document["tool"]["pixi"] if "tool" in document else document
        environment = pixi.get("environments", {}).get(name)
        features = environment.get("features", []) if isinstance(environment, dict) else environment or []
        part = {key: value for key, value in pixi.items() if key not in ("tasks", "environments", "feature")}
        for feature in features:
            table = pixi.get("feature", {}).get(feature, {})
            part[f"feature {feature}"] = {key: value for key, value in table.items() if key != "tasks"}
        part["environment"] = environment
        if pixi is not document:
            part["package"] = [document.get(key) for key in ("project", "build-system", "dependency-groups")]
        return json.dumps(part, sort_keys=True, default=str).encode()
    except (ValueError, KeyError, TypeError, AttributeError):
        return data
