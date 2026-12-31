"""`paradoc build <doc_id>` — run a document's task DAG.

Wires phases 1-5 together (decorator, registry, runner, cache, pixi
executor, paradoc.toml schema) behind a single CLI command. The full
`OneDoc.compile()` pipeline plugs in later via the filter integration
phase — for now `paradoc build` exercises the task tree and reports
what ran; the markdown resolver still uses the legacy compile path.

Usage:

    paradoc build verification
    paradoc build verification --profile smoke
    paradoc build verification --inspect          # list cells, don't run
    paradoc build verification --no-cache
    paradoc build verification --cache-dir /tmp/cache

Convention: `<doc_id>` resolves to `./<doc_id>/` containing
`paradoc.toml` and `tasks.py`. Pass an absolute or relative path
instead of a bare id for non-conventional layouts.
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path
from typing import List, Optional

import typer

from .cache import TaskCache
from .config import build_executor_from_config, load_task_config
from .discovery import discover_tasks
from .filter_binding import bind_filter_handles
from .registry import TaskRegistry, reset_default_registry
from .runner import Runner

app = typer.Typer(add_completion=False, help="Run a document's task DAG.")

logger = logging.getLogger(__name__)


@app.command()
def build(
    doc_id: str = typer.Argument(..., help="Document directory or id (eg 'verification')."),
    profile: str = typer.Option("default", "--profile", "-p", help="Build profile from paradoc.toml."),
    no_cache: bool = typer.Option(False, "--no-cache", help="Disable the on-disk cache for this run."),
    cache_dir: Optional[Path] = typer.Option(
        None,
        "--cache-dir",
        help="Cache directory (default: <doc_dir>/.paradoc-cache).",
    ),
    inspect: bool = typer.Option(
        False,
        "--inspect",
        help="Print task DAG + cell counts without executing.",
    ),
    verbose: bool = typer.Option(False, "--verbose", "-v"),
    bind_filters: bool = typer.Option(
        False,
        "--bind-filters",
        help="(legacy) With --no-compile: also discover and bind the filters after running the task DAG. "
        "Has no effect otherwise, because a normal build (compiling) binds the filters itself.",
    ),
    no_compile: bool = typer.Option(
        False,
        "--no-compile",
        help="Skip OneDoc.compile(); just run the task DAG. "
        "Useful for quick `--inspect` follow-ups or when the doc has "
        "no markdown yet.",
    ),
    output_name: Optional[str] = typer.Option(
        None,
        "--name",
        help="Output file stem. Defaults to the doc directory name.",
    ),
    work_dir: Optional[Path] = typer.Option(
        None,
        "--work-dir",
        help="OneDoc work directory. Defaults to temp/<doc>.",
    ),
    auto_open: bool = typer.Option(False, "--auto-open", help="Open the compiled document when the build is done."),
) -> None:
    """Execute the task DAG for `<doc_id>` and compile the document."""
    _configure_logging(verbose)

    doc_root = _resolve_doc_root(doc_id)
    config = load_task_config(doc_root / "paradoc.toml", profile=profile)
    typer.echo(f"doc_root: {doc_root}")
    typer.echo(f"profile:  {profile}")
    if config.pixi_toml is not None:
        typer.echo(f"pixi:     {config.pixi_toml}")
    typer.echo(f"envs:     {config.envs or '(none — in-process only)'}")

    # @task decoration writes to the module-level default registry as a
    # side effect. A second `paradoc build` invocation (eg the test
    # suite, or a long-running paradoc-serve process) would re-import
    # the doc's tasks.py and collide with stale entries. Clearing first
    # makes the CLI invocation idempotent.
    reset_default_registry()

    registry = TaskRegistry()
    discover_tasks(doc_root=doc_root, registry=registry, explicit_modules=config.task_modules)
    if not registry.all_tasks():
        typer.secho(
            f"no tasks discovered. expected `{doc_root / 'tasks.py'}` or "
            f"`[tasks] modules = [...]` in paradoc.toml.",
            fg=typer.colors.YELLOW,
        )
        raise typer.Exit(code=1)

    cache: Optional[TaskCache] = None
    if not no_cache:
        cache_dir_resolved = cache_dir or (doc_root / ".paradoc-cache")
        cache = TaskCache(cache_dir_resolved)
        typer.echo(f"cache:    {cache_dir_resolved}")

    executor = build_executor_from_config(config)
    runner = Runner(
        registry,
        executor=executor,
        cache=cache,
        fanout_overrides=config.fanout_overrides,
    )

    try:
        runner.expand()
        _print_dag(runner)

        if inspect:
            typer.secho("(--inspect: skipping execution)", fg=typer.colors.CYAN)
            return

        if no_compile:
            # Run without compile to keep the legacy --no-compile path
            # working (used by tests scaffolding tasks-only docs).
            results = runner.run()
            _print_run_summary(runner, results)
            if bind_filters:
                _bind_filters(doc_root, runner, config.filter_modules)
            return

        # Full path: delegate to the orchestrator, which threads
        # source_dir / filter discovery / multi-output compile (incl.
        # `"static"`) end-to-end. The orchestrator constructs its own
        # runner from the same registry+cache+executor we have here;
        # the redundant DAG-expand is cheap (it's the actual cell
        # execution that's costly, and the cache short-circuits that).
        runner.shutdown()
        from .orchestrator import build_document

        typer.echo("delegating to build_document for compile...")
        from paradoc.exceptions import BuildFailed

        try:
            new_runner, one = build_document(
                doc_root,
                profile=profile,
                output_name=output_name,
                no_cache=no_cache,
                cache_dir=cache_dir,
                work_dir=work_dir,
                auto_open=auto_open,
            )
        except BuildFailed as exc:
            typer.secho(f"compile: output written, but {exc}", fg=typer.colors.RED, err=True)
            raise typer.Exit(code=1)
        typer.echo(
            f"runner: {new_runner.cache_hits} cache hit"
            f"{'s' if new_runner.cache_hits != 1 else ''}, "
            f"{new_runner.cache_misses} miss"
            f"{'es' if new_runner.cache_misses != 1 else ''}"
        )
        if one is not None:
            typer.secho("compile: done", fg=typer.colors.GREEN)
        new_runner.shutdown()
        return
    finally:
        try:
            runner.shutdown()
        except Exception:  # noqa: BLE001
            pass


def _compile_with_runner(  # kept for any external imports that referenced it
    doc_root: Path,
    runner: Runner,
    *,
    output_name: Optional[str],
    work_dir: Optional[Path],
    auto_open: bool,
    outputs: list,
) -> None:
    """Deprecated thin shim; the CLI now delegates to build_document.

    Kept callable so anything that imported it from this module doesn't
    immediately break. Just calls one.compile() per requested format,
    same as before.
    """
    try:
        from paradoc.document import OneDoc
    except ImportError as exc:
        typer.secho(
            f"compile skipped — paradoc.document not importable: {exc}",
            fg=typer.colors.YELLOW,
        )
        return

    name = output_name or doc_root.name
    typer.echo(f"compile:  {name}  formats={outputs or '(default)'}")
    one = OneDoc(source_dir=doc_root, work_dir=work_dir, runner=runner)

    formats: list = list(outputs) if outputs else [None]
    for fmt in formats:
        compile_kwargs: dict = {"auto_open": auto_open}
        if fmt is not None:
            compile_kwargs["export_format"] = fmt
        one.compile(name, **compile_kwargs)
    typer.secho("compile: done", fg=typer.colors.GREEN)


def _bind_filters(doc_root: Path, runner: Runner, modules: Optional[list[str]] = None) -> None:
    """Discover this doc's filters (`modules`, or else its filters.py) and bind TaskHandles to the runner.

    Imported lazily so the build command stays usable when paradoc.filters
    pulls in heavy dependencies that aren't needed for a pure task run.
    """
    from paradoc.filters import FilterRegistry, discover_filters

    filter_registry = FilterRegistry()
    discover_filters(doc_root=doc_root, registry=filter_registry, explicit_modules=modules)
    if not filter_registry.known_names():
        typer.secho("no filters discovered; nothing to bind.", fg=typer.colors.YELLOW)
        return

    bound = bind_filter_handles(filter_registry, runner)
    typer.echo(f"bound {bound} TaskHandle{'s' if bound != 1 else ''} to runner")


def _resolve_doc_root(doc_id: str) -> Path:
    candidate = Path(doc_id)
    if not candidate.is_absolute():
        candidate = Path.cwd() / candidate
    candidate = candidate.resolve()
    if not candidate.is_dir():
        typer.secho(f"document directory not found: {candidate}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=2)
    return candidate


def _configure_logging(verbose: bool) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(level=level, format="%(levelname)s %(name)s: %(message)s", stream=sys.stderr)


def _print_dag(runner: Runner) -> None:
    """One line per task with cell count. Indented by depth."""
    by_parent: dict[Optional[str], list[str]] = {}
    for task in runner.registry.all_tasks():
        parent = runner.registry.resolve_parent(task)
        by_parent.setdefault(parent.qualname if parent else None, []).append(task.qualname)

    typer.echo("\ntask DAG:")
    _print_dag_recurse(runner, by_parent, None, depth=0)


def _print_dag_recurse(
    runner: Runner,
    by_parent: dict[Optional[str], list[str]],
    parent_qn: Optional[str],
    *,
    depth: int,
) -> None:
    for qn in sorted(by_parent.get(parent_qn, [])):
        cell_count = len(runner.cells_for(qn))
        prefix = "  " * depth + ("└─ " if depth > 0 else "")
        typer.echo(f"  {prefix}{qn}  ({cell_count} cell{'s' if cell_count != 1 else ''})")
        _print_dag_recurse(runner, by_parent, qn, depth=depth + 1)


def _print_run_summary(runner: Runner, results: dict) -> None:
    total_cells = sum(len(v) for v in results.values())
    typer.echo("")
    typer.secho(
        f"ran {total_cells} cell{'s' if total_cells != 1 else ''} across "
        f"{len(results)} task{'s' if len(results) != 1 else ''}",
        fg=typer.colors.GREEN,
    )
    if runner.cache is not None:
        typer.echo(
            f"cache: {runner.cache_hits} hit{'s' if runner.cache_hits != 1 else ''}, "
            f"{runner.cache_misses} miss{'es' if runner.cache_misses != 1 else ''}"
        )


@app.command("dev")
def dev(
    doc_id: str = typer.Argument(..., help="Document directory or id (eg 'verification')."),
    profile: str = typer.Option("default", "--profile", "-p"),
    port: int = typer.Option(8765, "--port", help="HTTP port for the static bundle."),
    ws_port: Optional[int] = typer.Option(
        None,
        "--ws-port",
        help="WebSocket port for reload signals. Default: --port + 1 (or OS-assigned if busy).",
    ),
    host: str = typer.Option(
        "localhost",
        "--host",
        help="Name or address to listen on. The default is this computer only; any other one, such as 0.0.0.0 for "
        "all its addresses, lets everyone on the network read the built document and its folder.",
    ),
    work_dir: Optional[Path] = typer.Option(None, "--work-dir"),
    no_cache: bool = typer.Option(False, "--no-cache"),
    debounce_ms: int = typer.Option(300, "--debounce-ms", help="Coalesce filesystem events within this window."),
    also: Optional[List[str]] = typer.Option(
        None,
        "--also",
        help="Build this format too after each change: docx, pdf, odt or html; can be given more than once. Without it only the web page is "
        "built, whatever the outputs of the profile are.",
    ),
    verbose: bool = typer.Option(False, "--verbose", "-v"),
) -> None:
    """Build, serve, watch, and live-reload `<doc_id>` on file changes.

    Watches tasks.py, filters.py, paradoc.toml, and the source
    directory. On change, runs an incremental rebuild through
    paradoc.tasks (the task cache makes unchanged cells skip
    re-execution) and tells the browser to reload via WebSocket.

    Builds only the web page it shows. The other outputs of the profile,
    such as DOCX or PDF, are left out: --also docx builds that one too,
    and `paradoc build` builds them all.

    Stops on Ctrl-C.
    """
    import asyncio

    from paradoc.common import (
        ExportFormats,  # loads pandas, which the other commands do without
    )

    from .dev import serve_and_watch

    formats = [fmt.value for fmt in ExportFormats]
    for fmt in also or ():
        if fmt not in formats:
            raise typer.BadParameter(f"{fmt!r} is not one of {', '.join(formats)}.", param_hint="--also")

    _configure_logging(verbose)

    doc_root = _resolve_doc_root(doc_id)

    try:
        asyncio.run(
            serve_and_watch(
                doc_root,
                port=port,
                ws_port=ws_port,
                host=host,
                profile=profile,
                no_cache=no_cache,
                work_dir=work_dir,
                debounce_ms=debounce_ms,
                also=also or (),
            )
        )
    except KeyboardInterrupt:
        typer.secho("\nstopped.", fg=typer.colors.CYAN)


if __name__ == "__main__":  # pragma: no cover
    app()
