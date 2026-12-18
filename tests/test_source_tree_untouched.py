"""Compiling must not create or modify files in the source directory."""

import hashlib

import pandas as pd
import pytest

from paradoc import OneDoc
from paradoc.db import dataframe_to_table_data


def _snapshot(root):
    return {
        p.relative_to(root): hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(root.rglob("*")) if p.is_file()
    }


@pytest.mark.parametrize("fmt", ["html", "docx"])
def test_compile_leaves_the_source_directory_unchanged(tmp_path, fmt):
    src = tmp_path / "doc"
    (src / "00-main").mkdir(parents=True)
    (src / "00-main" / "t.md").write_text("# T\n\n{{__tbl__}}\n")
    before = _snapshot(src)

    one = OneDoc(src, work_dir=tmp_path / "work")
    one.db_manager.add_table(dataframe_to_table_data("tbl", pd.DataFrame({"a": [1, 2]}), "A table"))
    one.compile("D", export_format=fmt)

    assert _snapshot(src) == before
    assert (tmp_path / "work" / "data.db").is_file()
    assert (tmp_path / "work" / "_build" / "metadata.yaml").is_file()
    assert (tmp_path / "work" / "_build" / "style.css").is_file()


def test_html_uses_the_documents_own_style_and_metadata(tmp_path):
    src = tmp_path / "doc"
    (src / "00-main").mkdir(parents=True)
    (src / "00-main" / "t.md").write_text("# T\n")
    (src / "style.css").write_text("body { color: red; }")
    (src / "metadata.yaml").write_text("linkReferences: true\n")
    before = _snapshot(src)

    OneDoc(src, work_dir=tmp_path / "work").compile("D", export_format="html")

    assert _snapshot(src) == before
    assert (tmp_path / "work" / "_dist" / "style.css").read_text() == "body { color: red; }"


def test_a_database_in_the_source_directory_is_still_read(tmp_path):
    from paradoc.db import DbManager, dataframe_to_table_data

    src = tmp_path / "doc"
    (src / "00-main").mkdir(parents=True)
    (src / "00-main" / "t.md").write_text("# T\n\n{{__prebuilt__}}\n")
    db = DbManager(src / "data.db")
    db.add_table(dataframe_to_table_data("prebuilt", pd.DataFrame({"x": [1]}), "Prebuilt"))
    db.connection.close()
    before = _snapshot(src)

    one = OneDoc(src, work_dir=tmp_path / "work")
    one.compile("D", export_format="html")

    assert "Prebuilt" in (tmp_path / "work" / "_dist" / "D.html").read_text()
    assert _snapshot(src) == before
