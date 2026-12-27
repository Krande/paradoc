"""On-disk cache + cache key construction for paradoc.tasks.

Layout:

    <cache_dir>/
      <task_qualname>/
        <hex_key>.pkl     # pickled cell result
        <hex_key>.meta    # JSON sidecar (kwargs, version_probe, parent_key)

The hex_key is sha256(qualname + ast_source_hash + arguments_hash +
version_probe + parent_key + depends_on_hashes). `ast_source_hash` covers
the code a task runs and the values that code reads; `source_hash.py`
says exactly what.

A stale result is worse than a slow build: when a value has no stable hash
or a version_probe raises, the cell gets a key that is used once
(`CacheKey.cacheable` is False). It is rebuilt every time, and so is every
cell downstream of it.

Why parent_key recursively: a cell's identity isn't just "this task with
these kwargs"; it's "this task with these kwargs, fed the result of *that
specific* upstream cell." If `design` changes, every downstream `mesh`
and `analyze` cell must invalidate. Folding the parent's cache key into
the child's hash propagates invalidation through the DAG for free.

What's deliberately deferred (per Q4 hard cuts):

- Eviction. Users run `rm -rf .paradoc-cache` to reset.
- Cross-machine cache sharing. Local only; the directory is .gitignore'd.
- Result-schema versioning. If a result class drops a field, the
  pickled object may deserialize wrong. Mitigation is a follow-up.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from .models import TaskFn
from .running_source import SourceChangedError, UnstableValueError
from .serializers import PickleSerializer, Serializer, atomic_write
from .source_hash import arguments_hash, ast_source_hash

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class CacheKey:
    """Hashable record of everything that contributes to a cell's identity.

    Frozen so callers can stick keys in sets / use as dict keys when
    inspecting the cache state.
    """

    qualname: str
    digest: bytes
    cacheable: bool = True
    """False when the inputs could not all be hashed: the digest is random and never found again."""

    @property
    def hex(self) -> str:
        return self.digest.hex()

    def __repr__(self) -> str:
        return f"CacheKey({self.qualname} {self.hex[:12]}...)"


def compute_cache_key(
    task: TaskFn,
    kwargs: dict[str, Any],
    *,
    parent_key: Optional[CacheKey] = None,
    upstream_keys: Optional[list[CacheKey]] = None,
    ast_hash_memo: Optional[dict[int, Optional[bytes]]] = None,
    warned: Optional[set[str]] = None,
) -> CacheKey:
    """Construct a stable cache key for a single cell.

    `parent_key` applies to regular (1:1 / 1:N) tasks: the parent cell's
    own cache key folds in so a parent change invalidates the child.

    `upstream_keys` applies to aggregator (`consumes=`) tasks: the list
    of every upstream cell's cache key folds in *sorted* so the order
    in which the runner iterated cells doesn't affect the digest. Any
    change to any upstream cell invalidates the aggregator.

    A cell has either `parent_key` or `upstream_keys`, never both —
    these are the two shapes of "upstream dependency" and `@task`
    validates that they're mutually exclusive at decoration time.

    `ast_hash_memo` is an optional dict the runner passes in to avoid
    re-hashing the same TaskFn and its `depends_on` across many fanout
    cells. The per-task cost dominates total cache-key construction. None
    in it means "cannot be hashed". `warned` holds what was already said in
    this build, so that a changed module is named once and not for each task.

    The key is not `cacheable` when the task reads or is given a value that
    cannot be hashed, when a file it runs code of changed since it was
    imported, when its version_probe raises, or when an upstream key is not.
    """
    h = hashlib.sha256()
    h.update(task.qualname.encode())

    warned = warned if warned is not None else set()
    memo = ast_hash_memo if ast_hash_memo is not None else {}
    cacheable = True
    if id(task) not in memo:
        try:
            memo[id(task)] = task_source_hash(task)
        except UnstableValueError as exc:
            _warn_unstable(task, exc, warned)
            memo[id(task)] = None
    source_hash = memo[id(task)]
    if source_hash is None:
        cacheable = False
    else:
        h.update(source_hash)

    try:
        h.update(arguments_hash(kwargs, task))
    except UnstableValueError as exc:
        _warn_unstable(task, exc, warned)
        cacheable = False

    if task.version_probe is not None:
        try:
            h.update(str(task.version_probe(kwargs)).encode())
        except Exception as exc:  # noqa: BLE001 — version probes shouldn't kill the build
            logger.warning(f"version_probe for {task.qualname} raised {exc!r}; the cell is rebuilt")
            cacheable = False

    if parent_key is not None:
        h.update(parent_key.digest)

    if upstream_keys:
        # Sort by digest so cell-iteration order doesn't affect the hash.
        for uk in sorted(upstream_keys, key=lambda k: k.digest):
            h.update(uk.digest)

    if not all(key.cacheable for key in (parent_key, *(upstream_keys or ())) if key is not None):
        cacheable = False
    if not cacheable:
        h.update(os.urandom(32))
    return CacheKey(qualname=task.qualname, digest=h.digest(), cacheable=cacheable)


def task_source_hash(task: TaskFn) -> bytes:
    """Hash of the code a task depends on. Raises UnstableValueError when it has none."""
    return b"".join(ast_source_hash(fn, owner=task) for fn in (task, *task.depends_on))


def _warn_unstable(task: TaskFn, exc: UnstableValueError, warned: set[str]) -> None:
    if isinstance(exc, SourceChangedError):
        about = exc.module
        message = (
            f"{exc.file} changed since module {exc.module} was imported from it, and this process still runs "
            f"the old code: start it again to use the new code. Until then the cells that use the module "
            f"(first seen in {task.qualname}) are rebuilt every time and not cached"
        )
    else:
        about = message = f"{task.qualname}: {exc}; its cells are rebuilt every time"
    if about not in warned:
        warned.add(about)
        logger.warning(message)


@dataclass
class CacheEntry:
    """In-memory representation of one cached cell result."""

    key: CacheKey
    result: Any
    meta: dict[str, Any] = field(default_factory=dict)


class TaskCache:
    """On-disk cache, keyed by `<qualname>/<hex_digest>.<serializer.ext>`.

    Per-cell I/O is delegated to a `Serializer` — by default a
    `PickleSerializer`. Tasks declaring `@task(serializer=...)` override
    per cell; the runner threads their serializer through `has` / `get`
    / `put` so each cell uses the right format.

    File-layout consequence: a task that switches serializers gets a
    fresh cache miss because the old extension's file doesn't match
    the new serializer's `.extension`. The orphaned old file remains
    on disk until manually cleared.
    """

    def __init__(self, cache_dir: Path, *, default_serializer: Optional[Serializer] = None) -> None:
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.default_serializer: Serializer = default_serializer or PickleSerializer()

    def _payload_path(self, key: CacheKey, serializer: Serializer) -> Path:
        return self.cache_dir / key.qualname / f"{key.hex}.{serializer.extension}"

    def _meta_path(self, key: CacheKey) -> Path:
        return self.cache_dir / key.qualname / f"{key.hex}.meta"

    def has(self, key: CacheKey, *, serializer: Optional[Serializer] = None) -> bool:
        s = serializer or self.default_serializer
        return self._payload_path(key, s).exists()

    def get(self, key: CacheKey, *, serializer: Optional[Serializer] = None) -> Any:
        """Load a cached result. Raises FileNotFoundError on miss."""
        s = serializer or self.default_serializer
        return s.load(self._payload_path(key, s))

    def put(
        self,
        key: CacheKey,
        result: Any,
        *,
        kwargs: Optional[dict[str, Any]] = None,
        parent_key: Optional[CacheKey] = None,
        version_probe: Optional[str] = None,
        serializer: Optional[Serializer] = None,
    ) -> None:
        """Write a result + sidecar metadata. Serializer handles atomicity.

        Raises OSError when the files cannot be written or replaced (on Windows
        also while another process reads them)."""
        s = serializer or self.default_serializer
        task_dir = self.cache_dir / key.qualname
        task_dir.mkdir(parents=True, exist_ok=True)

        s.dump(result, self._payload_path(key, s))

        meta_doc = {
            "qualname": key.qualname,
            "hex": key.hex,
            "kwargs": _meta_safe(kwargs or {}),
            "parent_hex": parent_key.hex if parent_key else None,
            "version_probe": version_probe,
            "serializer": type(s).__name__,
            "extension": s.extension,
            "timestamp": time.time(),
        }
        with atomic_write(self._meta_path(key)) as fh:
            fh.write(json.dumps(meta_doc, indent=2, default=str).encode())

    def clear(self) -> None:
        """Wipe the entire cache directory. Mostly for tests."""
        if not self.cache_dir.exists():
            return
        for child in self.cache_dir.rglob("*"):
            if child.is_file():
                child.unlink()
        for child in sorted(self.cache_dir.rglob("*"), reverse=True):
            if child.is_dir():
                child.rmdir()


def _meta_safe(d: dict[str, Any]) -> dict[str, Any]:
    """Coerce metadata to JSON-serializable form for the .meta sidecar."""
    out: dict[str, Any] = {}
    for k, v in d.items():
        try:
            json.dumps(v)
            out[k] = v
        except (TypeError, ValueError):  # ValueError: it contains itself
            out[k] = repr(v)
    return out
