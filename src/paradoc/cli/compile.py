"""`paradoc paradoc paradoc <src_dir> <name>` — legacy single-shot compile.

The command is registered as `paradoc` inside the `paradoc` group of the top-level `paradoc` app, so
the real invocation repeats the name three times.

Pre-task-runner entry point. Most callers should switch to
`paradoc build <doc_id>` instead. Kept here in its own module so the
heavy `from paradoc import OneDoc` cost is deferred until this
command is actually invoked — `paradoc --help` should cost <50 ms
cold and shouldn't load pandoc/plotly/docx for everyone.
"""

from __future__ import annotations

import typer

app = typer.Typer(
    add_completion=False, help="Legacy compile command (pre-task-runner): `paradoc paradoc paradoc <src_dir> <name>`."
)


@app.command("paradoc")
def main(
    source_dir: str,
    report_name: str,
    auto_open: bool = typer.Option(False, help="Open the compiled document when done."),
    work_dir: str = typer.Option(
        "temp", help="Directory the build is written to; cleared of the previous build when that was of another source."
    ),
    export_format: str = typer.Option("docx", help="Output format: docx, pdf, html or odt."),
) -> None:
    """Compile a OneDoc bundle from a source directory (invoked as `paradoc paradoc paradoc ...`).

    Most callers should use `paradoc build <doc_id>` instead, which
    routes through the paradoc.tasks DAG (cache, fanout, profiles).
    """
    # Lazy imports — OneDoc pulls pandoc + docx + plotly + pandas, and
    # ExportFormats lives in paradoc.common which transitively does too.
    from paradoc import OneDoc
    from paradoc.common import ExportFormats

    fmt = ExportFormats(export_format) if isinstance(export_format, str) else export_format
    one = OneDoc(source_dir, work_dir=work_dir)
    from paradoc.exceptions import BuildFailed

    try:
        one.compile(report_name, auto_open=auto_open, export_format=fmt)
    except BuildFailed as exc:
        typer.secho(f"output written, but {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1)
