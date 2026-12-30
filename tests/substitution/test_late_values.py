"""A value that is resolved late is a value like any other: its text is not searched, its labels are taken."""

import contextlib
import re

import pandas as pd
import pytest

from paradoc import OneDoc
from paradoc.db import dataframe_to_table_data
from paradoc.exceptions import BuildFailed
from paradoc.filters import Filter, attr


class _Store(Filter):
    """Stores a variable in the document when its value is asked for."""

    def __init__(self, one, name, value):
        super().__init__("store")
        self.one, self.key, self.value = one, name, value

    @attr
    def count(self) -> int:
        self.one.variables[self.key] = self.value
        return 3


def _prepare(tmp_path, text, late: dict, **variables) -> str:
    """The prepared markdown of a document with `text`, which calls `store.count` to store ``late``."""
    main = tmp_path / "doc" / "00-main"
    main.mkdir(parents=True)
    (main / "main.md").write_text(text, encoding="utf-8")
    one = OneDoc(main.parent, work_dir=tmp_path / "work")
    one.variables.update(variables)
    df = pd.DataFrame({"x": [1]})
    one.db_manager.add_table(dataframe_to_table_data(key="kept", df=df, caption="Kept"))
    ((name, value),) = late.items()
    one.add_filter(_Store(one, name, value))
    unknown = pytest.raises(BuildFailed, match="1 part.*\n.*nothing") if "nothing" in text else contextlib.nullcontext()
    with unknown:
        one.compile("out", export_format="html")
    return one.md_files_main[0].read_built_file()


LONG = "a_name_that_is_longer_than_the_value_that_it_stands_for"


@pytest.mark.parametrize("name", ["v", LONG], ids=["longer", "shorter"])
def test_values_of_both_passes_are_not_searched_for_references(tmp_path, name):
    line = "{{a}} ${ early } {{a}} ${ NAME } {{a}}{{b}} ${ nothing } {{b}} ${ early } {{a}}".replace("NAME", name)
    late = "<{{a}} ${ early } {{b}}>"
    text = f"# A\n\n{line}\n\n${{ kept }}\n\nCount ${{ store.count }}, {{{{b}}}}.\n"
    built = _prepare(tmp_path, text, {name: late}, a=1, b=2, early="[{{b}}]")
    assert f"1 [{{{{b}}}}] 1 {late} 12 ${{ nothing }} 2 [{{{{b}}}}] 1\n" in built
    assert "Table: Kept" in built and "Count 3, 2." in built


@pytest.mark.parametrize("name", ["v", LONG * 2], ids=["longer", "shorter"])
def test_a_repeated_table_leaves_the_label_that_a_late_value_brings(tmp_path, name):
    late = "| {{a}} |\n|---|\n| 1 |\n\nTable: Late {#tbl:kept_1}"
    text = f"# A\n\n${{ kept }}\n\n${{ {name} }}\n\n${{ kept }}\n\n{{{{a}}}} and ${{ store.count }}\n"
    built = _prepare(tmp_path, text, {name: late}, a=1)
    assert re.findall(r"#tbl:(\w+)", built) == ["kept", "kept_1", "kept_2"]
    assert "| {{a}} |" in built and "1 and 3" in built
