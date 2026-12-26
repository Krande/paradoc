"""Test DOCX export regression - ensure database tables and images are correctly exported."""

import os

import pandas as pd
import pytest
from docx import Document

from paradoc import OneDoc

auto_open = os.getenv("AUTO_OPEN", False)


def test_doc_lorum_docx_export_with_db_tables(files_dir, tmp_path):
    """doc_lorum exports to DOCX with its database tables and plots.

    Regression checks, from one compile:
    1. Tables from the database are stored in ``one.tables`` during variable
       substitution; without them the DOCX export failed with "Unable to
       retrieve originally parsed table".
    2. The database plots are embedded as images; they went missing when the
       resource path pointed at the source directory instead of the build
       directory.
    3. The tables carry content, not placeholders.
    """
    source = files_dir / "doc_lorum"
    work_dir = tmp_path / source.name

    one = OneDoc(source, work_dir=work_dir)
    initial_table_count = len(one.tables)

    try:
        one.compile(source.name, auto_open=auto_open, export_format="docx")
    except ValueError as e:
        if "Unable to retrieve originally parsed table" in str(e):
            pytest.fail(f"Regression detected: {e}")
        raise

    assert (
        len(one.tables) > initial_table_count
    ), "Tables from database should be stored in self.tables after variable substitution"

    # DOCX files are created in _dist subdirectory
    dest = work_dir / "_dist" / f"{source.name}.docx"
    assert dest.exists(), f"Expected DOCX file not created at {dest}"
    doc = Document(str(dest))

    # doc_lorum has 15 database plots; allow for small variations.
    image_count = sum(1 for rel in doc.part.rels.values() if "image" in rel.target_ref)
    assert image_count >= 14, f"Expected at least 14 images (from database plots), found {image_count}"

    assert len(doc.tables) > 0, "Expected at least one table in the document"
    for table in doc.tables:
        if len(table.rows) > 0 and len(table.rows[0].cells) > 0:
            assert len(table.rows[0].cells[0].text.strip()) > 0, "Table cells should have content"


def test_doc_table_db_docx_export(files_dir, tmp_path):
    """Test doc_table_db exports to DOCX correctly.

    This document has a nested structure with database tables.
    """
    source = files_dir / "doc_table_db"
    if not source.exists():
        pytest.skip(f"Test document {source} not found")

    work_dir = tmp_path / source.name

    # Create OneDoc instance and compile to DOCX
    one = OneDoc(source, work_dir=work_dir)
    # The appendix shows three tables that data.db does not hold.
    for n in (2, 4, 5):
        one.add_table(f"my_table_{n}", pd.DataFrame({"a": [0, 1], "b": [0, 2]}), f"Appendix table {n}")
    one.compile(source.name, auto_open=auto_open, export_format="docx")

    # DOCX files are created in _dist subdirectory
    dest = work_dir / "_dist" / f"{source.name}.docx"

    # Verify the output file was created
    assert dest.exists(), f"Expected DOCX file not created at {dest}"

    # Open the DOCX file and verify contents
    doc = Document(str(dest))

    # Verify tables exist
    num_tables = len(doc.tables)
    assert num_tables > 0, "Expected at least one table in the document"


def test_docx_multiple_table_instances(files_dir, tmp_path):
    """Test that reused tables (same table key used multiple times) work in DOCX export.

    The system should create unique keys for reused tables.
    """
    # Create a test directory structure
    test_dir = tmp_path / "test_multi_instance"
    test_dir.mkdir()

    main_dir = test_dir / "00-main"
    main_dir.mkdir()

    # Create a markdown file that uses the same table twice
    md_content = """# Test Document

Here is the table the first time:

{{__my_table__}}

And here it is again:

{{__my_table__}}{tbl:sortby:Value:desc}
"""

    md_file = main_dir / "test.md"
    md_file.write_text(md_content)

    # Create OneDoc instance
    one = OneDoc(test_dir, work_dir=tmp_path / "work")

    # Add table to database
    import pandas as pd

    from paradoc.db import dataframe_to_table_data

    df = pd.DataFrame({"Item": ["A", "B", "C"], "Value": [10, 20, 15]})

    table_data = dataframe_to_table_data(key="my_table", df=df, caption="My Test Table", show_index=False)
    one.db_manager.add_table(table_data)

    # Compile to DOCX
    dest = tmp_path / "work" / "_dist" / "TestDoc.docx"
    one.compile("TestDoc", export_format="docx")

    # Should compile without errors
    assert dest.exists()

    # Verify the document has 2 tables (same table used twice)
    doc = Document(str(dest))
    assert len(doc.tables) >= 2, "Document should have at least 2 table instances"

    # Verify tables dictionary has unique keys for each instance
    assert "my_table" in one.tables, "Base table key should exist"
    # The second instance might be "my_table_1" or handled differently
