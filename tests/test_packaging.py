"""MANIFEST.in lists only files that exist, and covers the package data the code reads at runtime."""

import fnmatch
import pathlib

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]


def _manifest_includes():
    if not (ROOT / "MANIFEST.in").is_file() or not (ROOT / "src" / "paradoc").is_dir():
        pytest.skip("needs the source checkout: MANIFEST.in and src/paradoc")
    for line in (ROOT / "MANIFEST.in").read_text().splitlines():
        line = line.strip()
        if line.startswith("include "):
            yield line.split(None, 1)[1]


def test_every_manifest_include_matches_a_tracked_file():
    for pattern in _manifest_includes():
        assert list(ROOT.glob(pattern)), f"MANIFEST.in includes {pattern!r}, which matches nothing"


def test_runtime_data_files_are_in_the_manifest():
    patterns = list(_manifest_includes())
    data = [
        *(ROOT / "src/paradoc/io/word/compose/templates").glob("*.xml"),
        *(ROOT / "src/paradoc/serve/migrations").glob("*.sql"),
        *(ROOT / "src/paradoc/io").glob("*.lua"),
        *(ROOT / "src/paradoc/numbering").glob("*.lua"),
    ]
    assert data
    for path in data:
        rel = path.relative_to(ROOT).as_posix()
        assert any(fnmatch.fnmatch(rel, p) for p in patterns), f"{rel} is not packaged"
