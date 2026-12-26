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

import logging
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Optional

from .cache import CacheKey, TaskCache, compute_cache_key, task_source_hash
from .cells import Cell, expand_fanout
from .config import merge_fanout
from .context import BuildContext, ctx_param_name
from .executors import Executor, HybridExecutor, InProcessExecutor
from .models import TaskFn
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
        `self.doc_root` when set, else as-is (Path.exists resolves
        against CWD).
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
            resolved.append(path)
        return resolved

    def _missing_outputs(self, cell: Cell, parent_result: Any) -> list[Path]:
        """Return the subset of declared outputs that don't exist on disk."""
        return [p for p in self._resolve_outputs(cell, parent_result) if not p.exists()]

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
        for task in self._topo_sorted():
            # Cache first, for every cell of the task; what is left runs -- one after another, or
            # side by side when the task allows it (`@task(concurrency=...)`). Its cells depend only
            # on earlier tasks, so the order they finish in does not matter; results are recorded
            # and cached in cell order either way.
            pending: list[tuple[Cell, Any]] = []
            for cell in self._cells_by_task[task.qualname]:
                parent_result = self._parent_result_for(cell)
                if self.cache is not None and self._from_cache(cell, parent_result):
                    continue
                pending.append((cell, parent_result))

            self._execute(task, pending, self._record)
        self._ran = True
        return {qn: [self._results[id(c)] for c in cells] for qn, cells in self._cells_by_task.items()}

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

    def _from_cache(self, cell: Cell, parent_result: Any) -> bool:
        """Compute the cell's cache key; on a hit, record its result and return True."""
        parent_key = self._cache_keys.get(id(cell.parent)) if cell.parent is not None else None
        upstream_keys = (
            [self._cache_keys[id(uc)] for uc in cell.upstream if id(uc) in self._cache_keys] if cell.upstream else None
        )
        key = compute_cache_key(
            cell.task,
            cell.kwargs,
            parent_key=parent_key,
            upstream_keys=upstream_keys,
            ast_hash_memo=self._ast_hash_memo,
            warned=self._warned,
        )
        self._cache_keys[id(cell)] = key
        serializer = cell.task.serializer  # None => cache default
        if not self.cache.has(key, serializer=serializer):
            self.cache_misses += 1
            logger.debug(f"cache miss {key!r}")
            return False
        # Pre-flight: if the task declared file outputs, verify they all exist on disk. A cache key
        # that matches data but points at deleted files is a stale-cache footgun; re-execute to
        # regenerate.
        missing = self._missing_outputs(cell, parent_result)
        if missing:
            self.cache_misses += 1
            logger.debug(f"cache miss (outputs missing) {key!r}: " f"{[str(p) for p in missing]}")
            return False
        try:
            result = self.cache.get(key, serializer=serializer)
        except Exception as exc:  # noqa: BLE001 - a cut file, a class that is gone: whatever the format raises
            self.cache_misses += 1
            logger.warning(f"{_name(cell)}: its stored result cannot be read ({exc!r}); the cell runs again")
            return False
        self._results[id(cell)] = result
        self.cache_hits += 1
        logger.debug(f"cache hit  {key!r}")
        return True

    def _cache_put(self, cell: Cell, result: Any) -> None:
        if not self._cache_keys[id(cell)].cacheable:
            return  # nothing would ever find it again
        if not self._ran_the_hashed_code(cell.task):
            logger.warning(f"{_name(cell)}: its source changed while it ran; the result is not cached")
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
            )
        except OSError as exc:
            logger.warning(
                f"{_name(cell)}: the result cannot be stored ({exc}); this build uses it, the next runs again"
            )

    def _ran_the_hashed_code(self, task: TaskFn) -> bool:
        """False when a cell may have run other code than its key is of.

        In this process the code is loaded before the key is computed. Another process imports the
        files when it runs the cell, which can be long after."""
        in_process = isinstance(self.executor, InProcessExecutor) or (
            isinstance(self.executor, HybridExecutor) and task.env is None
        )
        if in_process:
            return True
        try:
            return task_source_hash(task) == self._ast_hash_memo[id(task)]
        except UnstableValueError:
            return False

    def _run_cell(self, cell: Cell, parent_result: Any) -> Any:
        extra_kwargs = self._extra_kwargs_for(cell)
        return self.executor.submit(cell, parent_result, extra_kwargs or None).result()

    def _record(self, cell: Cell, result: Any) -> None:
        self._results[id(cell)] = result
        if self.cache is not None:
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
