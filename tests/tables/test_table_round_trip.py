"""A table stored in the database prints the bools and the row order of the frame it was made from."""

import pandas as pd
import pytest

from paradoc import OneDoc
from paradoc.db import (
    DbManager,
    TableCell,
    TableColumn,
    TableData,
    dataframe_to_table_data,
    table_data_to_dataframe,
)


def _printed(tmp_path, table: TableData, annotation: str = "") -> list[list[str]]:
    """The body rows, as lists of cell texts, of the markdown table that a build writes for ``table``."""
    main_dir = tmp_path / "doc" / "00-main"
    main_dir.mkdir(parents=True)
    (main_dir / "test.md").write_text(f"# Test\n\n{{{{__{table.key}__}}}}{annotation}\n")
    one = OneDoc(tmp_path / "doc", work_dir=tmp_path / "work")
    one.db_manager.add_table(table)
    one.compile("TestDoc", export_format="html")
    content = (tmp_path / "work" / "_build" / "00-main" / "test.md").read_text()
    lines = [line for line in content.splitlines() if line.startswith("|")]
    return [[cell.strip() for cell in line.strip("|").split("|")] for line in lines[1:]]


def _table(df: pd.DataFrame) -> TableData:
    return dataframe_to_table_data(key="t", df=df, caption="A table", show_index=False)


def _stored_bools(values: list) -> TableData:
    """A table whose bool column holds ``values`` as they are, whatever wrote them."""
    cells = []
    for i, value in enumerate(values):
        cells.append(TableCell(row_index=i, column_name="name", value=f"r{i}"))
        cells.append(TableCell(row_index=i, column_name="flag", value=value))
    columns = [TableColumn(name="name", data_type="string"), TableColumn(name="flag", data_type="bool")]
    return TableData(key="t", columns=columns, cells=cells, caption="A table", show_index_default=False)


def test_bools_print_as_given(tmp_path):
    df = pd.DataFrame({"name": ["a", "b"], "flag": [True, False]})
    assert _printed(tmp_path, _table(df)) == [["a", "True"], ["b", "False"]]


def test_an_empty_bool_cell_prints_empty(tmp_path):
    df = pd.DataFrame({"name": ["a", "b", "c"], "flag": pd.array([True, None, False], dtype="boolean")})
    assert _printed(tmp_path, _table(df)) == [["a", "True"], ["b", ""], ["c", "False"]]


def test_a_bool_column_with_an_empty_cell_can_be_sorted(tmp_path):
    df = pd.DataFrame({"name": ["a", "b", "c"], "flag": pd.array([True, None, False], dtype="boolean")})
    printed = _printed(tmp_path, _table(df), "{tbl:index:no;sortby:flag}")
    assert printed == [["c", "False"], ["a", "True"], ["b", ""]]


@pytest.mark.parametrize(
    "stored, expected",
    [
        (["True", "False"], [True, False]),
        (["1", "0"], [True, False]),
        ([1, 0], [True, False]),
        ([True, False], [True, False]),
        (["False", "", "True"], [False, None, True]),
        (["False", None, "True"], [False, None, True]),  # add_table stores None as the text "None"
    ],
)
def test_stored_bools_are_read_back(tmp_path, stored, expected):
    db = DbManager(tmp_path / "paradoc.sqlite")
    db.add_table(_stored_bools(stored))
    assert table_data_to_dataframe(db.get_table("t"))["flag"].tolist() == expected
    # and without the database in between, where the cells aren't text yet
    assert table_data_to_dataframe(_stored_bools(stored))["flag"].tolist() == expected


def test_a_bool_column_without_empty_cells_has_the_bool_dtype(tmp_path):
    assert table_data_to_dataframe(_stored_bools(["True", "False"]))["flag"].dtype == bool


@pytest.mark.parametrize(
    "index",
    [[1, 2, 0], [5, 9, 2], [0, 0, 1], [0.5, 0.25, 0.75], [2, 0.5, 1], ["z", "x", "y"], [-1, -2, -3]],
    ids=["sorted", "filtered", "duplicate", "float", "mixed", "text", "negative"],
)
def test_rows_print_in_the_order_of_the_frame(tmp_path, index):
    df = pd.DataFrame({"name": ["first", "second", "third"], "n": [10, 20, 30]}, index=index)
    assert _printed(tmp_path, _table(df)) == [["first", "10"], ["second", "20"], ["third", "30"]]


def test_a_frame_sorted_by_value_prints_sorted(tmp_path):
    df = pd.DataFrame({"name": ["a", "b", "c"], "n": [3, 1, 2]}).sort_values("n")
    assert _printed(tmp_path, _table(df)) == [["b", "1"], ["c", "2"], ["a", "3"]]
