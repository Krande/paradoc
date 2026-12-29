"""`paradoc record-glb`: record which source a ready-made ``.glb`` was made from."""

from __future__ import annotations

from pathlib import Path

import typer


def record_glb(
    sources: list[Path] = typer.Argument(..., help="STEP or IFC files, each with a .glb of the same name beside it."),
) -> None:
    """Record that the .glb (and .png) beside each source show it as it is now, for builds to check."""
    from paradoc.figure_sources.model_record import write_model_record

    for source in sources:
        try:
            record = write_model_record(source)
        except (OSError, ValueError) as exc:
            typer.echo(f"No record written for {source}: {exc}", err=True)
            raise typer.Exit(1)
        # To stderr, which prints any file name; stdout fails on letters that its encoding doesn't have.
        typer.echo(f"wrote {record}", err=True)
