"""Runner — walks a TaskRegistry, expands fanout, executes via Executor.

The Runner is the single piece of orchestration code in paradoc.tasks. It:

1. Topologically orders the registered tasks by parent reference.
2. Expands each task's fanout matrix into Cells (one per parent x fanout
   combination, with `skip_if` rejections dropped).
3. Submits each cell to the configured Executor and awaits the result,
   threading the parent cell's result into the child call.
4. Stores results keyed by Cell identity so downstream tasks +
   TaskHandle.cells() lookups can read them.

With a TaskCache, a cell whose key is known is not run: `cache.py` and
`source_hash.py` say what the key covers. Keys are computed here, in the
controlling process, whichever executor runs the cell. Subprocess isolation
is the executor's part, not the runner's.

Filter-side wiring (`Filter.task = TaskHandle(...)`) reads from the
runner via `runner.cells_for(task, **filter_coords)`. There's no
module-level singleton runner — multiple concurrent builds each
construct their own. The filter resolver will be passed the active
runner when the integration lands.
"""

from __future__ import annotations

import hashlib
import logging
import os
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Optional, Union

from .cache import (
    CacheKey,
    TaskCache,
    compute_cache_key,
    task_source_hash,
    warn_missing,
)
from .cells import Cell, expand_fanout
from .config import merge_fanout
from .context import BuildContext, ctx_param_name
from .environments import Environment, UnknownEnvironmentError
from .executors import Executor, HybridExecutor, InProcessExecutor, environment_of
from .models import TaskFn
from .modules import read_module
from .output_files import Content, content_hash, is_kept, overlapping, read_content
from .registry import TaskRegistry
from .running_source import UnstableValueError

logger = logging.getLogger(__name__)


def _name(cell: Cell) -> str:
    """A cell in a message, however long its arguments are."""
    try:
        return f"{cell!r:.200}"
    except Exception:  # noqa: BLE001 - arguments that contain themselves, or fail to print
        return cell.task_qualname


class Runner:
    """Walks a TaskRegistry, expands cells, drives the Executor."""

    def __init__(
        self,
        registry: TaskRegistry,
        executor: Optional[Executor] = None,
        cache: Optional[TaskCache] = None,
        fanout_overrides: Optional[dict[str, dict[str, list[Any]]]] = None,
        doc_root: Optional[Path] = None,
        context: Optional[BuildContext] = None,
    ) -> None:
        self.registry = registry
        self.executor = executor if executor is not None else InProcessExecutor()
        self.cache = cache
        # doc_root is the base for resolving relative paths in
        # `@task(outputs=...)` declarations. The orchestrator passes
        # this through; standalone Runner usage defaults to CWD.
        self.doc_root = Path(doc_root).resolve() if doc_root is not None else None
        # BuildContext is injected into tasks whose signature declares
        # a `ctx: BuildContext` parameter. Explicit context wins; else
        # synthesize one from doc_root + cache so simple uses work.
        if context is not None:
            self.context: Optional[BuildContext] = context
        elif self.doc_root is not None:
            self.context = BuildContext(
                doc_root=self.doc_root,
                cache_dir=(cache.cache_dir if cache is not None else None),
            )
        else:
            self.context = None
        # task qualname (or bare name) -> { axis: [values] }
        # Per-axis replacement, not merge — see config.merge_fanout.
        self.fanout_overrides: dict[str, dict[str, list[Any]]] = fanout_overrides or {}
        # qualname -> list[Cell]
        self._cells_by_task: dict[str, list[Cell]] = {}
        # id(Cell) -> result
        self._results: dict[int, Any] = {}
        # id(Cell) -> CacheKey (populated lazily, top-down, only if cache set)
        self._cache_keys: dict[int, CacheKey] = {}
        # id(TaskFn) -> source hash, None if it has none (memo, reused across all cells of a task)
        self._ast_hash_memo: dict[int, Optional[bytes]] = {}
        # What the cache already warned about in this build
        self._warned: set[str] = set()
        # id(Cell) -> what it runs in: None is this process
        self._environments: dict[int, Union[Environment, UnknownEnvironmentError, None]] = {}
        # id(Cell) -> declared output -> what the cell left there, or what was there on a cache hit
        self._left: dict[int, dict[Path, Content]] = {}
        # Cells whose result, as it is in this build, is in the cache
        self._stored: set[int] = set()
        # id(Cell) -> declared output -> keys of the cells that wrote it together
        self._shared: dict[int, dict[Path, list[str]]] = {}
        # Cells that ran side by side: which of them wrote what is not known
        self._ran_together: set[int] = set()
        # qualname -> Optional[str] (memoized ctx-parameter discovery)
        self._ctx_param_memo: dict[str, Optional[str]] = {}
        self._expanded = False
        self._ran = False
        # Counters for observability of cache hit-rate.
        self.cache_hits = 0
        self.cache_misses = 0

    # ---------------- expansion ----------------

    def expand(self) -> None:
        """Build the cell DAG without running anything.

        Safe to call separately from `run()` for tooling that wants to
        introspect the matrix (eg `paradoc inspect-cells`). Idempotent.
        """
        if self._expanded:
            return
        self.registry.validate()
        for task in self._topo_sorted():
            if task.consumes is not None:
                upstream_task = self.registry.resolve_consumes(task)
                upstream_cells = list(self._cells_by_task.get(upstream_task.qualname, []))
                self._cells_by_task[task.qualname] = self._aggregator_cells_for_task(task, upstream_cells)
            else:
                parent_task = self.registry.resolve_parent(task)
                parent_cells: list[Optional[Cell]]
                if parent_task is None:
                    parent_cells = []
                else:
                    parent_cells = list(self._cells_by_task.get(parent_task.qualname, []))
                self._cells_by_task[task.qualname] = self._cells_for_task(task, parent_cells)
        self._expanded = True

    def _cells_for_task(self, task: TaskFn, parent_cells: list[Optional[Cell]]) -> list[Cell]:
        """Inline cell-building with profile fanout overrides applied.

        We don't reuse `cells.cells_for(...)` here because the override
        layer is per-runner state; the module-level helper stays
        runner-agnostic for direct use.
        """
        if not parent_cells:
            parent_cells = [None]

        override = self.fanout_overrides.get(task.qualname) or self.fanout_overrides.get(task.name)
        resolved = merge_fanout(task.fanout, override)

        cells: list[Cell] = []
        for parent in parent_cells:
            for kwargs in expand_fanout(resolved):
                candidate = Cell(task=task, kwargs=kwargs, parent=parent)
                if task.skip_if is not None and task.skip_if(**candidate.full_kwargs):
                    continue
                cells.append(candidate)
        return cells

    def _aggregator_cells_for_task(self, task: TaskFn, upstream_cells: list[Cell]) -> list[Cell]:
        """Build the single cell for an aggregator task.

        `consumes` and `fanout` are mutually exclusive in v0 (validated at
        decoration time), so an aggregator always produces exactly one
        cell. skip_if is honored too — when the upstream task produced
        zero cells, the aggregator can opt out cleanly via
        `skip_if=lambda upstream: not upstream` if that's the right
        semantic for its body.
        """
        candidate = Cell(task=task, kwargs={}, upstream=list(upstream_cells))
        if task.skip_if is not None:
            # Aggregator skip predicates take the upstream list, not kwargs.
            try:
                should_skip = task.skip_if(upstream_cells)
            except TypeError:
                # Fall back to no-args predicate for symmetry with regular
                # tasks that use skip_if=lambda **kw: ...
                should_skip = task.skip_if(**candidate.full_kwargs)
            if should_skip:
                return []
        return [candidate]

    def cells_for(self, task: TaskFn | str, **filter_coords: Any) -> list[Cell]:
        """Return cells of `task` whose kwargs match all `filter_coords`.

        `task` accepts either the TaskFn itself, its qualname, or its
        bare name (decouples filters from specific module paths). Filter
        coords with no match yield an empty list; the filter resolver
        treats that as "no cell selected" and may either error or render
        a placeholder per author preference.
        """
        if not self._expanded:
            self.expand()
        if isinstance(task, TaskFn):
            qualname = task.qualname
        elif task in self._cells_by_task:
            qualname = task
        else:
            qualname = self._resolve_bare_name(task)
        cells = self._cells_by_task.get(qualname, [])
        if not filter_coords:
            return list(cells)
        return [c for c in cells if all(c.kwargs.get(k) == v for k, v in filter_coords.items())]

    def _resolve_outputs(self, cell: Cell, parent_result: Any) -> list[Path]:
        """Resolve `task.outputs` to a list of concrete Paths.

        Static list: paths used as-is (after Path-wrapping). Callable:
        invoked with the same first positional arg the task body would
        receive (parent_result or the filtered upstream list) plus
        `**cell.kwargs`. Returns absolute paths anchored at
        `self.doc_root` when set, else at CWD.
        """
        outputs = cell.task.outputs
        if outputs is None:
            return []

        if isinstance(outputs, (list, tuple)):
            raw = outputs
        elif callable(outputs):
            if cell.upstream:
                # parent_result is the filtered upstream list for aggregators
                raw = outputs(parent_result, **cell.kwargs)
            elif cell.parent is not None:
                raw = outputs(parent_result, **cell.kwargs)
            else:
                raw = outputs(**cell.kwargs)
        else:
            raise TypeError(
                f"@task(outputs=...) on {cell.task.qualname!r} must be a "
                f"list or callable, got {type(outputs).__name__}"
            )

        resolved: list[Path] = []
        for p in raw:
            path = Path(p)
            if not path.is_absolute() and self.doc_root is not None:
                path = self.doc_root / path
            resolved.append(Path(os.path.abspath(path)))
        return resolved

    def declared_outputs(self) -> set[Path]:
        """The files and folders the tasks declare with `outputs`, without those that cannot be told: a callable
        may need the result of a cell that failed."""
        found: set[Path] = set()
        for cell in (cell for cells in self._cells_by_task.values() for cell in cells):
            try:
                found.update(self._resolve_outputs(cell, self._parent_result_for(cell)))
            except Exception as exc:  # noqa: BLE001 - the task's own code
                logger.debug(f"{_name(cell)}: its outputs cannot be told ({exc!r})")
        return found

    def _output_label(self, path: Path) -> str:
        """A declared output in the stored metadata: the document's folder may be moved."""
        if self.doc_root is not None and path.is_relative_to(self.doc_root):
            return path.relative_to(self.doc_root).as_posix()
        return str(path)

    def _changed_output(self, cell: Cell, paths: list[Path], known: dict[Path, Optional[Content]]) -> Optional[str]:
        """Which declared output is not as the stored result needs it, and why. None when all are.

        `known` keeps what was read, as cells may share a folder."""
        meta = self.cache.meta(self._cache_keys[id(cell)])
        hashes, shared = meta.get("outputs") or {}, meta.get("outputs_shared_with") or {}
        labels = {self._output_label(path): path for path in paths}
        siblings = [self._cache_keys[id(c)].hex for c in self._cells_by_task[cell.task.qualname]]
        for label, path in labels.items():
            if path not in known:
                known[path] = read_content(path)
            content, writers = known[path], shared.get(label)
            if not path.exists():
                return f"{path} is missing"
            if content is None:
                return f"{path} cannot be read"
            if label not in hashes:
                return f"{path} has no hash stored with the result"
            if hashes[label] != content_hash(content):
                return f"{path} is not as the cell left it"
            if writers and [key for key in siblings if key in writers] != writers:
                return f"{path} was written by other cells as well"
        for label in hashes.keys() - labels.keys():  # `outputs` may list what it finds
            return f"{label} is missing"
        self._left[id(cell)] = {path: known[path] for path in labels.values()}
        self._shared[id(cell)] = {path: shared[label] for label, path in labels.items() if label in shared}
        return None

    def _read_outputs(self, cell: Cell) -> None:
        """Note what a cell that just ran left in its declared outputs."""
        self._shared[id(cell)] = {}
        self._left[id(cell)] = {}
        try:
            paths = self._resolve_outputs(cell, self._parent_result_for(cell))
        except Exception as exc:  # noqa: BLE001 - the task's own code; its result is there already
            logger.warning(f"{_name(cell)}: its outputs cannot be told ({exc!r}); the next build runs it again")
            return
        for path in paths:
            content = read_content(path)
            if content is not None:
                self._left[id(cell)][path] = content

    def _settle_outputs(self, cells: list[Cell], ran: set[int]) -> list[Cell]:
        """Store what the cells of one task left in the outputs they share.

        Returns the cells to run again instead, when one that ran changed what a cache hit relies on."""
        left = {id(cell): self._left.get(id(cell), {}) for cell in cells}
        common = overlapping(path for paths in left.values() for path in paths)
        if not common:
            return []
        now = {path: read_content(path) for path in common}
        involved = [cell for cell in cells if common & left[id(cell)].keys()]
        for cell in involved:
            for path, content in left[id(cell)].items():
                if id(cell) not in ran and path in common and not is_kept(content, now[path]):
                    logger.info(
                        f"{path}: overwritten by a cell that ran; the cells of {cell.task.name} that share it run again"
                    )
                    return involved
        for cell in involved:
            for path in common & left[id(cell)].keys():
                if now[path] is None:
                    continue
                if id(cell) in ran and (id(cell) in self._ran_together or not is_kept(left[id(cell)][path], now[path])):
                    self._shared[id(cell)][path] = [
                        self._cache_keys[id(other)].hex
                        for other in involved
                        if any(path == p or path in p.parents or p in path.parents for p in left[id(other)])
                    ]
                self._left[id(cell)][path] = now[path]
            self._store_outputs(cell)
        return []

    def _settle_folders(self) -> None:
        """At the end of a run: files that other tasks added to a declared folder are no change of it."""
        left = [(cell, self._left.get(id(cell), {})) for cells in self._cells_by_task.values() for cell in cells]
        now = {path: read_content(path) for path in overlapping(path for _, paths in left for path in paths)}
        for cell, paths in left:
            changed = {path for path in paths if path in now and paths[path] != now[path]}
            added = {path for path in changed if is_kept(paths[path], now[path])}
            for path in changed - added:
                logger.info(f"{path}: another task changed it after {_name(cell)}, which runs again in the next build")
            if added:
                paths.update((path, now[path]) for path in added)
                self._store_outputs(cell)

    def _store_outputs(self, cell: Cell) -> None:
        if id(cell) not in self._stored:
            return  # an earlier result may be there, which these files do not belong to
        key = self._cache_keys[id(cell)]
        hashes = self._output_hashes(cell)
        shared = {self._output_label(path): keys for path, keys in self._shared[id(cell)].items()}
        meta = self.cache.meta(key)
        if (meta.get("outputs"), meta.get("outputs_shared_with")) == (hashes, shared):
            return
        try:
            self.cache.set_outputs(key, hashes, shared)
        except OSError as exc:
            logger.warning(f"{_name(cell)}: the hashes of its outputs cannot be stored ({exc}); the next build runs it")

    def _output_hashes(self, cell: Cell) -> dict[str, str]:
        return {self._output_label(path): content_hash(content) for path, content in self._left[id(cell)].items()}

    def _extra_kwargs_for(self, cell: Cell) -> dict[str, Any]:
        """Resolve injectable kwargs for a cell.

        Currently the only injectable is `BuildContext`: if the task body
        declares a parameter annotated `BuildContext`, the runner's
        context is passed under that name. Discovery is memoized per
        task qualname since `inspect.signature` is not free."""
        if self.context is None:
            return {}
        qn = cell.task.qualname
        if qn not in self._ctx_param_memo:
            self._ctx_param_memo[qn] = ctx_param_name(cell.task.fn)
        name = self._ctx_param_memo[qn]
        if name is None:
            return {}
        return {name: self.context}

    def _resolve_bare_name(self, name: str) -> str:
        """Map a bare task name to its qualname. Returns `name` unchanged
        if no match — caller gets an empty cells list, which is the right
        shape for downstream filter rendering."""
        for t in self.registry.all_tasks():
            if t.name == name:
                return t.qualname
        return name

    # ---------------- execution ----------------

    def run(self) -> dict[str, list[Any]]:
        """Execute every cell in topological order. Returns qualname -> results.

        If a TaskCache is wired, each cell's result is keyed via
        `compute_cache_key` (source of the task and the code it calls, the
        values that code reads, kwargs, parent_key, version_probe). Cache hits short-circuit the
        executor entirely; misses run normally and write back.
        """
        self.expand()
        try:
            self._run_tasks()
        finally:
            if self.cache is not None:
                self._settle_folders()
        self._ran = True
        return {qn: [self._results[id(c)] for c in cells] for qn, cells in self._cells_by_task.items()}

    def _run_tasks(self) -> None:
        for task in self._topo_sorted():
            # Cache first, for every cell of the task; what is left runs -- one after another, or
            # side by side when the task allows it (`@task(concurrency=...)`). Its cells depend only
            # on earlier tasks, so the order they finish in does not matter; results are recorded
            # and cached in cell order either way.
            cells = self._cells_by_task[task.qualname]
            if self.cache is None:
                self._execute(task, [(cell, self._parent_result_for(cell)) for cell in cells], self._record)
                continue
            self._compute_keys(cells)
            contents: dict[Path, Optional[Content]] = {}
            pending: list[tuple[Cell, Any]] = []
            for cell in cells:
                parent_result = self._parent_result_for(cell)
                if not self._from_cache(cell, parent_result, contents):
                    pending.append((cell, parent_result))
            again = self._execute_and_settle(task, pending)
            if again:
                for cell in again:
                    if id(cell) not in {id(c) for c, _ in pending}:
                        self.cache_hits -= 1
                        self.cache_misses += 1
                self._execute_and_settle(task, [(cell, self._parent_result_for(cell)) for cell in again])

    def _execute_and_settle(self, task: TaskFn, pending: list[tuple[Cell, Any]]) -> list[Cell]:
        """Run the cells. Returns those of the task that have to run after all, as an output they share changed."""
        if not pending:
            return []
        again: list[Cell] = []
        try:
            self._execute(task, pending, self._record)
        finally:  # what finished before a failure is kept
            again = self._settle_outputs(self._cells_by_task[task.qualname], {id(cell) for cell, _ in pending})
        return again

    def _compute_keys(self, cells: list[Cell]) -> None:
        environments: dict[str, Environment] = {}
        for cell in cells:
            try:
                environment = environment_of(self.executor, cell, environments)
            except UnknownEnvironmentError as exc:
                environment = exc
            self._environments[id(cell)] = environment
            parent_key = self._cache_keys.get(id(cell.parent)) if cell.parent is not None else None
            upstream_keys = [self._cache_keys[id(uc)] for uc in cell.upstream if id(uc) in self._cache_keys]
            self._cache_keys[id(cell)] = compute_cache_key(
                cell.task,
                cell.kwargs,
                parent_key=parent_key,
                upstream_keys=upstream_keys or None,
                ast_hash_memo=self._ast_hash_memo,
                warned=self._warned,
                environment=environment,
            )

    def _parent_result_for(self, cell: Cell) -> Any:
        """The body's first-positional input:
        - aggregator: list of upstream results, Nones filtered out
        - regular task with a parent: single result (or None)
        - root task: None
        """
        if cell.upstream:
            upstream_results = [self._results[id(uc)] for uc in cell.upstream if id(uc) in self._results]
            return [r for r in upstream_results if r is not None]
        return self._results.get(id(cell.parent)) if cell.parent is not None else None

    def _from_cache(self, cell: Cell, parent_result: Any, contents: dict[Path, Optional[Content]]) -> bool:
        """On a cache hit, record the cell's result and return True."""
        key = self._cache_keys[id(cell)]
        serializer = cell.task.serializer  # None => cache default
        if not self.cache.has(key, serializer=serializer):
            self.cache_misses += 1
            logger.debug(f"cache miss {key!r}")
            return False
        # Pre-flight: if the task declared file outputs, verify that each still is what the cell left
        # on disk. Another build may have written them since; re-execute to regenerate.
        paths = self._resolve_outputs(cell, parent_result)
        changed = self._changed_output(cell, paths, contents) if paths else None
        if changed is not None:
            self.cache_misses += 1
            logger.info(f"{_name(cell)}: its output {changed}; the cell runs again")
            return False
        try:
            result = self.cache.get(key, serializer=serializer)
        except Exception as exc:  # noqa: BLE001 - a cut file, a class that is gone: whatever the format raises
            self.cache_misses += 1
            logger.warning(f"{_name(cell)}: its stored result cannot be read ({exc!r}); the cell runs again")
            return False
        self._results[id(cell)] = result
        self._stored.add(id(cell))
        self.cache_hits += 1
        logger.debug(f"cache hit  {key!r}")
        return True

    def _cache_put(self, cell: Cell, result: Any) -> None:
        self._stored.discard(id(cell))
        if not self._cache_keys[id(cell)].cacheable:
            return  # nothing would ever find it again
        if not self._ran_the_hashed_code(cell.task):
            logger.warning(f"{_name(cell)}: its source changed while it ran; the result is not cached")
            return
        if not self._ran_in_the_hashed_environment(cell):
            logger.warning(f"{_name(cell)}: its environment changed while it ran; the result is not cached")
            return
        unseen = self._unseen_module(cell)
        if unseen is not None:
            warn_missing(cell.task, unseen, self._warned)
            return
        parent_key = self._cache_keys.get(id(cell.parent)) if cell.parent is not None else None
        version_probe_val: Optional[str] = None
        if cell.task.version_probe is not None:
            try:
                version_probe_val = str(cell.task.version_probe(cell.kwargs))
            except Exception:  # noqa: BLE001
                version_probe_val = None
        try:
            self.cache.put(
                self._cache_keys[id(cell)],
                result,
                kwargs=cell.kwargs,
                parent_key=parent_key,
                version_probe=version_probe_val,
                serializer=cell.task.serializer,
                outputs=self._output_hashes(cell) if cell.task.outputs is not None else None,
            )
            self._stored.add(id(cell))
        except OSError as exc:
            logger.warning(
                f"{_name(cell)}: the result cannot be stored ({exc}); this build uses it, the next runs again"
            )

    def _ran_the_hashed_code(self, task: TaskFn) -> bool:
        """False when a cell may have run other code than its key is of.

        In this process the code is loaded before the key is computed, but for what the task's functions
        import themselves. Another process imports the files when it runs the cell, which can be long after."""
        known = self._ast_hash_memo[id(task)]
        try:
            if self._runs_in_process(task):
                files = getattr(known, "files", {})
                return all(hashlib.sha256(read_module(file).data).digest() == data for file, data in files.items())
            return task_source_hash(task) == known
        except UnstableValueError:
            return False

    def _runs_in_process(self, task: TaskFn) -> bool:
        return isinstance(self.executor, InProcessExecutor) or (
            isinstance(self.executor, HybridExecutor) and task.env is None
        )

    def _ran_in_the_hashed_environment(self, cell: Cell) -> bool:
        """False when the files that define the environment changed: pixi updates its lock file by itself."""
        known = self._environments[id(cell)]
        if known is None:
            return True
        try:
            return environment_of(self.executor, cell, {}).digest == known.digest
        except UnknownEnvironmentError:
            return False

    def _unseen_module(self, cell: Cell) -> Optional[str]:
        """A module the cell may have used that was not found when its key was computed.

        For an environment the key says so already. In this process an import of it fails, unless the task
        first changed where modules are looked up: then it is loaded now."""
        if self._environments[id(cell)] is not None or cell.task.version_probe is not None:
            return None
        missing = sorted(getattr(self._ast_hash_memo[id(cell.task)], "missing", ()))
        if self._runs_in_process(cell.task):
            missing = [name for name in missing if name in sys.modules]
        return missing[0] if missing else None

    def _run_cell(self, cell: Cell, parent_result: Any) -> Any:
        extra_kwargs = self._extra_kwargs_for(cell)
        return self.executor.submit(cell, parent_result, extra_kwargs or None).result()

    def _record(self, cell: Cell, result: Any) -> None:
        self._results[id(cell)] = result
        if self.cache is not None:
            if cell.task.outputs is not None:
                self._read_outputs(cell)
            self._cache_put(cell, result)

    def _execute(self, task: TaskFn, pending: list[tuple[Cell, Any]], record) -> None:
        """Run the cells that missed the cache, handing each result to ``record``.

        One after another unless the task declares `concurrency` (and `PARADOC_MAX_PARALLEL` is not
        1): then every cell gets a worker thread, and a semaphore per value of the task's `key`
        kwarg holds each value to its limit -- e.g. two Abaqus runs at once, whatever the others do.
        Results are recorded in cell order, on this thread. Every cell runs to the end even when
        one fails; the successes are recorded (and cached) and the first failure in cell order is
        raised -- as the sequential path records each result before it runs the next cell.
        """
        spec = task.concurrency
        max_parallel = os.environ.get("PARADOC_MAX_PARALLEL", "").strip()
        if spec is None or len(pending) < 2 or max_parallel == "1":
            for cell, parent_result in pending:
                record(cell, self._run_cell(cell, parent_result))
            return

        key = spec.get("key")
        limits = spec.get("limits") or {}
        default = int(spec.get("default", 1))
        semaphores: dict[Any, threading.Semaphore] = {}
        for cell, _ in pending:
            value = cell.kwargs.get(key) if key else None
            if value not in semaphores:
                semaphores[value] = threading.Semaphore(int(limits.get(value, default)))
        overall = threading.Semaphore(int(max_parallel)) if max_parallel.isdigit() else None

        def run_limited(cell: Cell, parent_result: Any) -> Any:
            with semaphores[cell.kwargs.get(key) if key else None]:
                if overall is None:
                    return self._run_cell(cell, parent_result)
                with overall:
                    return self._run_cell(cell, parent_result)

        logger.info(
            f"{task.name}: running {len(pending)} cells concurrently "
            f"(per {key or 'task'}: {dict(limits) or {}} default {default})"
        )
        with ThreadPoolExecutor(max_workers=len(pending), thread_name_prefix=f"paradoc-{task.name}") as pool:
            futures = [pool.submit(run_limited, cell, parent_result) for cell, parent_result in pending]
            outcomes = []
            for future in futures:
                try:
                    outcomes.append((True, future.result()))
                except BaseException as exc:  # noqa: BLE001 - re-raised below, after the others finish
                    outcomes.append((False, exc))
        self._ran_together.update(id(cell) for cell, _ in pending)
        first_failure: Optional[BaseException] = None
        for (cell, _), (ok, value) in zip(pending, outcomes):
            if ok:
                record(cell, value)
            elif first_failure is None:
                first_failure = value
        if first_failure is not None:
            raise first_failure

    def result_for(self, cell: Cell) -> Any:
        """Look up a previously-computed result. Raises if cell wasn't run."""
        key = id(cell)
        if key not in self._results:
            raise KeyError(f"no result recorded for {cell!r}; did you call run()?")
        return self._results[key]

    def shutdown(self) -> None:
        """Release executor resources."""
        self.executor.shutdown()

    # ---------------- helpers ----------------

    def _topo_sorted(self) -> list[TaskFn]:
        """Tasks ordered so every upstream dep appears earlier in the list.

        Upstream = `parent` OR `consumes` (whichever the task declared;
        they're mutually exclusive).
        """
        tasks = self.registry.all_tasks()
        # Build adjacency: child -> upstream qualname (parent or consumes).
        parent_of: dict[str, Optional[str]] = {}
        for t in tasks:
            p = self.registry.resolve_dependency(t)
            parent_of[t.qualname] = p.qualname if p else None

        # Kahn's algorithm: roots first, then anyone whose parent is
        # already resolved.
        resolved: list[TaskFn] = []
        remaining = dict(parent_of)
        by_qn: dict[str, TaskFn] = {t.qualname: t for t in tasks}
        ready = [qn for qn, p in remaining.items() if p is None]
        # Stable order: sort the initial roots and each batch of newly-ready
        # tasks by qualname so the same registry produces the same plan.
        ready.sort()
        while ready:
            cur = ready.pop(0)
            resolved.append(by_qn[cur])
            del remaining[cur]
            newly_ready = sorted(qn for qn, p in remaining.items() if p == cur)
            ready.extend(newly_ready)
            for qn in newly_ready:
                remaining[qn] = None  # mark "no remaining parent dep" so we don't re-list it
        if remaining:
            # validate() catches cycles, so this should be unreachable; defensive.
            raise RuntimeError(f"topological sort stalled, unresolved: {sorted(remaining)!r}")
        return resolved
