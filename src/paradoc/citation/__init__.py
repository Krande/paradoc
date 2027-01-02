"""Shelf-citation pandoc filter.

Hosts the JSON-AST filter (:mod:`paradoc.citation.filter`) that
wraps `[@key, locator]` citations in `<a href>` links to a shelf
document. Loaded by HTMLExporter and the AST exporter via pandoc's
``--filter`` flag.

The contract: a citation resolves to a stable anchor in the cited
document, falling back to a text find when no anchor is available.
"""

from __future__ import annotations

import os
import pathlib

from .filter import BIBLIOGRAPHY_META_KEY, SHELF_BASE_URL_META_KEY

FILTER_PATH = pathlib.Path(__file__).resolve().parent / "filter.py"
"""Absolute path to the filter script. Passed to pandoc via --filter."""


def _normalize_bibliography(bibliography_file: os.PathLike[str] | str | None) -> str | None:
    """Return a non-empty path string for ``bibliography_file``, or ``None`` when disabled.

    Treats ``None``, empty/whitespace strings, and ``"."`` (what ``pathlib.Path("")``
    normalizes to) as disabled while preserving real directory paths for error reporting.
    """
    if bibliography_file is None:
        return None
    raw = os.fspath(bibliography_file)
    stripped = raw.strip()
    if not stripped or stripped == ".":
        return None
    return raw


def citation_filters(bibliography_file: os.PathLike[str] | str | None) -> list[str]:
    """Return the pandoc filter list for shelf citations, or ``[]`` when disabled."""
    if _normalize_bibliography(bibliography_file) is None:
        return []
    return [str(FILTER_PATH)]


def citation_args(
    bibliography_file: os.PathLike[str] | str | None,
    shelf_base_url: str | None = "",
) -> list[str]:
    """Return pandoc ``-M`` metadata flags for the shelf-citation filter.

    Returns ``[]`` when ``bibliography_file`` is ``None``/empty so the filter is not
    configured. When ``bibliography_file`` is set, passes both ``paradoc-bibliography``
    and ``paradoc-shelf-base-url`` (even when empty) so ambient environment variables
    cannot leak into the filter subprocess.
    """
    bib_path = _normalize_bibliography(bibliography_file)
    if bib_path is None:
        return []
    base_url = "" if shelf_base_url is None else str(shelf_base_url)
    return [
        "-M",
        f"{BIBLIOGRAPHY_META_KEY}={bib_path}",
        "-M",
        f"{SHELF_BASE_URL_META_KEY}={base_url}",
    ]


__all__ = [
    "BIBLIOGRAPHY_META_KEY",
    "FILTER_PATH",
    "SHELF_BASE_URL_META_KEY",
    "citation_args",
    "citation_filters",
]
