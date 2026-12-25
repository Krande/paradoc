"""Parts of paradoc on their own: the database, tables in Word, start-up."""

import subprocess
import sys

import numpy as np
import pandas as pd


def test_database_200_tables(measure, tmp_path):
    from paradoc.db import DbManager, dataframe_to_table_data

    g = np.random.default_rng(1)
    frames = [pd.DataFrame(g.normal(size=(20, 5)), columns=list("abcde")) for _ in range(200)]
    count = iter(range(1000))

    def write_and_read(db):
        for i, df in enumerate(frames):
            db.add_table(dataframe_to_table_data(key=f"t{i}", df=df, caption=f"Table {i}"))
        return [db.get_table(f"t{i}") for i in range(200)]

    tables = measure(write_and_read, lambda: DbManager(tmp_path / f"{next(count)}.db"))
    assert len(tables) == 200 and tables[199].caption == "Table 199"


def test_format_word_table_200_rows(measure):
    from docx import Document

    from paradoc.common import MY_DOCX_TMPL, TableFormat
    from paradoc.io.word.models import apply_table_format

    def setup():
        table = Document(str(MY_DOCX_TMPL)).add_table(200, 5)
        for row in table.rows:
            for cell in row.cells:
                cell.paragraphs[0].add_run("1.234")
        return table

    def run(table):
        apply_table_format(table, TableFormat())
        return table

    table = measure(run, setup)
    assert (
        table.cell(0, 0).paragraphs[0].runs[0].font.bold and table.cell(199, 4).paragraphs[0].runs[0].font.bold is False
    )


def test_import_paradoc(measure):
    code = "import paradoc; from paradoc import OneDoc; print(OneDoc.__name__)"
    out = measure(lambda _: subprocess.run([sys.executable, "-c", code], capture_output=True))
    assert out.stdout.strip() == b"OneDoc"
