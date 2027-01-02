"""High-level `build_document` — the single entry point for `paradoc build`.

Ties phases 1-7 together:

  load paradoc.toml ->
  discover tasks ->
  run the DAG (with cache + executor per config) ->
  hand the runner to OneDoc ->
  OneDoc.compile() — discovers filters.py, binds TaskHandles to the
    runner, renders markdown.

Users typically don't call this directly; `paradoc build <doc_id>`
delegates here. But it's importable for programmatic use (notebooks,
custom CI scripts) so the OneDoc layer is never strictly required at
the call site.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Iterable, Optional

from paradoc.exceptions import BuildFailed

from .cache import TaskCache
from .config import (
    StaticExportConfig,
    TaskConfig,
    build_executor_from_config,
    load_task_config,
)
from .context import BuildContext
from .discovery import discover_tasks
from .filter_binding import bind_filter_handles
from .outcomes import dispatch_outcomes
from .registry import TaskRegistry, reset_default_registry
from .runner import Runner

logger = logging.getLogger(__name__)


def _static_target(doc_root: Path, static_cfg: Optional[StaticExportConfig]) -> Path:
    cfg = static_cfg if static_cfg is not None else StaticExportConfig()
    return doc_root / cfg.target


def generated_dirs(doc_root: Path, config: TaskConfig, cache_dir: Optional[Path], export_format: Any = None) -> list:
    """The folders a build writes beside the work directory; they can lie in the document's folder."""
    folders = [cache_dir or doc_root / ".paradoc-cache"]
    if "static" in (config.outputs if export_format is None else [export_format]):
        folders.append(_static_target(doc_root, config.static))
    return folders


def _dispatch_static(
    one: Any,
    doc_root: Path,
    static_cfg: Optional[StaticExportConfig],
) -> None:
    """Dispatch `outputs = ["static"]` to `OneDoc.export_static(...)`.

    Falls back to defaults (`static_output/` under doc_root) when no
    `[build.<profile>.static]` table is present. Relative targets
    resolve against the doc_root.
    """
    cfg = static_cfg if static_cfg is not None else StaticExportConfig()
    target = _static_target(doc_root, cfg)
    logger.info(f"exporting static web bundle to {target}")
    one.export_static(
        target,
        header_links=cfg.header_links,
        embed_images=cfg.embed_images,
        include_frontend=cfg.include_frontend,
    )


def _deep_merge(base: dict, over: dict) -> dict:
    out = dict(base)
    for k, v in over.items():
        out[k] = _deep_merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


def build_document(
    doc_root: Path,
    *,
    profile: str = "default",
    output_name: Optional[str] = None,
    no_cache: bool = False,
    cache_dir: Optional[Path] = None,
    work_dir: Optional[Path] = None,
    auto_open: bool = False,
    export_format: Any = None,
    compile: bool = True,
    runner_hooks: Optional[dict] = None,
    pdf_overrides: Optional[dict] = None,
    fail_on_block_errors: bool = True,
    preview_dir: Optional[Path] = None,
    also: Iterable[Any] = (),
):
    """Run the task DAG and compile the document.

    Args
    ----
    doc_root : Path
        Directory containing `paradoc.toml`, `tasks.py`, `filters.py`,
        and the document's markdown.
    profile : str
        Build profile from `[build.<profile>]` in paradoc.toml.
    output_name : str | None
        Output file stem. Defaults to `doc_root.name`.
    no_cache : bool
        Skip the on-disk task cache entirely.
    cache_dir : Path | None
        Override the default cache location (`<doc_root>/.paradoc-cache`).
    work_dir : Path | None
        OneDoc work dir. Defaults to `temp/<doc_root.name>` per OneDoc.
    auto_open : bool
        Open the rendered document after compile.
    export_format : ExportFormats | str | None
        DOCX / PDF / etc. None defaults to OneDoc's default.
    compile : bool
        When False, skip OneDoc.compile() — just run + bind. Useful when
        the caller wants the Runner result for further processing.
    runner_hooks : dict | None
        Optional callbacks for testing or instrumentation. Currently
        only `"after_expand"`: `Callable[[Runner], None]`, called before
        execution starts.
    pdf_overrides : dict | None
        Values merged (recursively) over the profile's `[build.<profile>.pdf]` table, eg
        `{"document": {"revision": "B"}}` to print another revision without editing
        paradoc.toml.

    fail_on_block_errors : bool
        A figure source or plot that fails, a reference that resolves to nothing, a missing image or an
        incomplete web bundle does not stop the build. With True (the default) `BuildFailed` is raised once every
        output is written; pass False to get the result back anyway (the errors are on `OneDoc.build_errors`).
    preview_dir : Path | None
        Export the web page with its reader into this folder, whatever the profile's `outputs`, `target` and
        `include_frontend` say, and none of the profile's outputs.
    also : Iterable[ExportFormats | str]
        With `preview_dir`: the formats to build beside the web page.

    Returns
    -------
    tuple[Runner, OneDoc | None]
        The Runner (so callers can `runner.cells_for(...)` after the
        fact) and the OneDoc (None if `compile=False`).
    """
    doc_root = Path(doc_root).resolve()
    if not doc_root.is_dir():
        raise FileNotFoundError(f"document directory not found: {doc_root}")

    reset_default_registry()  # idempotent across repeated invocations

    config = load_task_config(doc_root / "paradoc.toml", profile=profile)
    if pdf_overrides:
        from paradoc.io.pdf.config import PdfExportConfig

        base = config.pdf.model_dump(exclude_unset=True) if config.pdf is not None else {}
        config.pdf = PdfExportConfig.model_validate(_deep_merge(base, pdf_overrides))
    own_folders = generated_dirs(doc_root, config, cache_dir, export_format)
    if preview_dir is not None:
        own_folders.append(Path(preview_dir))

    registry = TaskRegistry()
    discover_tasks(doc_root=doc_root, registry=registry, explicit_modules=config.task_modules)
    if not registry.all_tasks():
        raise RuntimeError(
            f"no tasks discovered under {doc_root}; expected `tasks.py` "
            f"or `[tasks] modules = [...]` in paradoc.toml."
        )

    cache: Optional[TaskCache] = None
    if not no_cache:
        cache = TaskCache(cache_dir or (doc_root / ".paradoc-cache"))

    executor = build_executor_from_config(config)
    # Compose the BuildContext from doc_root + cache + work_dir. OneDoc
    # resolves the default work_dir lazily inside its constructor; when
    # the caller passes an explicit one we surface it to tasks now.
    context = BuildContext(
        doc_root=doc_root,
        cache_dir=(cache.cache_dir if cache is not None else None),
        work_dir=(Path(work_dir).resolve() if work_dir is not None else None),
        assets_dir=(doc_root / "assets"),
    )
    runner = Runner(
        registry,
        executor=executor,
        cache=cache,
        fanout_overrides=config.fanout_overrides,
        doc_root=doc_root,
        context=context,
    )

    try:
        runner.expand()
        if runner_hooks and "after_expand" in runner_hooks:
            runner_hooks["after_expand"](runner)

        runner.run()

        if not compile:
            return runner, None

        # Lazy import — keep paradoc.tasks importable without pulling in
        # the heavy OneDoc compile path (pandoc, docx, db, ...).
        from paradoc.document import OneDoc
        from paradoc.filters import discover_filters

        # source_dir defaults to doc_root, but paradoc.toml can override
        # for layouts where markdown lives in a subdir (eg
        # `verification/report/`) while tasks.py / filters.py stay at
        # the doc root.
        source_dir = config.source_dir or doc_root

        one = OneDoc(
            source_dir=source_dir,
            work_dir=work_dir,
            runner=runner,
            doc_root=doc_root,
            chapter_numbering=config.chapter_numbering,
            generated_dirs=own_folders,
        )

        # Pre-register filters from doc_root (not source_dir) so the
        # convention `<doc_root>/filters.py` works even when markdown
        # lives elsewhere. Outcomes from tasks get dispatched here too
        # (FilterOutcome → registry.register) BEFORE binding, so
        # task-produced filters get their TaskHandles bound right
        # alongside file-declared ones. Setting `_filters_discovered=
        # True` short-circuits OneDoc's lazy lookup against
        # `source_dir/filters.py` which would otherwise re-fire and
        # either find nothing or collide on duplicate names.
        discover_filters(doc_root=doc_root, registry=one._filter_registry, explicit_modules=config.filter_modules)
        n_outcomes = dispatch_outcomes(runner, one)
        if n_outcomes:
            logger.info(f"registered {n_outcomes} task-produced outcome(s) on OneDoc")
        bind_filter_handles(one._filter_registry, runner)
        one._filters_discovered = True

        name = output_name or doc_root.name

        # Resolve output formats:
        # 1. Explicit `export_format=` from the caller wins.
        # 2. Else use `[build.<profile>] outputs = [...]` from paradoc.toml.
        # 3. Else SKIP `one.compile()` entirely.
        #
        # Rationale for (3): a doc that doesn't declare any outputs in
        # paradoc.toml typically only wants a static web bundle. The
        # legacy "default to DOCX" fallback was forcing a pandoc/docx
        # roundtrip for users who didn't want one — particularly nasty
        # for the verification report whose markdown trips the docx
        # reference helper.
        if export_format is not None:
            formats: list[Any] = [export_format]
        elif config.outputs:
            formats = list(config.outputs)
        else:
            formats = []

        static_cfg = config.static
        if preview_dir is not None:
            formats = [*also, "static"]
            shown = {"target": str(Path(preview_dir).resolve()), "include_frontend": True}
            static_cfg = (static_cfg or StaticExportConfig()).model_copy(update=shown)

        failed_blocks: list = []
        for fmt in formats:
            compile_kwargs: dict[str, Any] = {"auto_open": auto_open}
            if fmt is not None:
                compile_kwargs["export_format"] = fmt
            if str(getattr(fmt, "value", fmt)) == "pdf" and config.pdf is not None:
                compile_kwargs["pdf_config"] = config.pdf
            try:
                if fmt == "static":
                    _dispatch_static(one, doc_root, static_cfg)
                else:
                    one.compile(name, **compile_kwargs)
            except BuildFailed as exc:
                # Every output is still written (with visible placeholders); report the failure at the end.
                for err in exc.errors:
                    if err not in failed_blocks:
                        failed_blocks.append(err)

        if failed_blocks and fail_on_block_errors:
            raise BuildFailed(failed_blocks)

        return runner, one
    finally:
        # Caller may want to inspect runner.cells_for(...) post-build,
        # so we don't shut down the executor here. The CLI does it in
        # its `finally`.
        pass
