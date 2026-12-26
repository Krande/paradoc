"""A `{{name}}` whose options hold a `${...}` without a value is left as written, and is reported."""

import pandas as pd
import pytest

from paradoc import OneDoc
from paradoc.db import PlotData, dataframe_to_table_data
from paradoc.exceptions import BuildFailed


def _build(tmp_path, text: str, fmt: str = "html") -> tuple[str, list]:
    main = tmp_path / "doc" / "00-main"
    main.mkdir(parents=True)
    (main / "main.md").write_text(text, encoding="utf-8")
    one = OneDoc(main.parent, work_dir=tmp_path / "work")
    one.variables.update(a="one", size=300, plain="Value")
    df = pd.DataFrame({"n": ["one", "two"]})
    one.db_manager.add_table(dataframe_to_table_data(key="load", df=df, caption="Load"))
    data = {"data": [{"type": "scatter", "x": [1], "y": [1]}], "layout": {}}
    one.db_manager.add_plot(PlotData(key="curve", plot_type="plotly", data=data, caption="Curve"))
    one._render_plots = lambda plots, batch=True: pytest.fail("a plot is rendered")
    errors = []
    try:
        one.compile("out", export_format=fmt, update_docx_with_com=False)
    except BuildFailed as exc:
        errors = exc.errors
    assert (one.dist_dir / f"out.{fmt}").is_file()
    return one.md_files_main[0].read_built_file(), errors


@pytest.mark.parametrize("fmt", ["html", "docx"])
@pytest.mark.parametrize(
    "written, name, reason",
    [
        ("{{__load__}}{tbl:filter:${ missing };index:no}", "${ missing }", "has this name"),
        ("{{__load__}}{tbl:filter:${ a( };index:no}", "${ a( }", "unclosed args list"),
        ("{{__load__}}{tbl:filter:^${missing}$;index:no}", "${missing}", "has this name"),
        ("{{__curve__}}{plt:width:${ missing }}", "${ missing }", "has this name"),
        ("{{__curve__}}{plt:width:${ a( }}", "${ a( }", "unclosed args list"),
        ("{{plain|${ missing }}}", "${ missing }", "has this name"),
        ("{{plain|${ a( }}}", "${ a( }", "unclosed args list"),
        ("{{__load__|${ a b }}}", "${ a b }", "unexpected trailing text"),
    ],
)
def test_it_is_left_as_written_and_reported(tmp_path, written, name, reason, fmt):
    built, (error,) = _build(tmp_path, f"# A\n\nText.\n\n{written}\n\nThen {{{{plain}}}}.\n", fmt)

    assert written in built and "Then Value." in built
    assert (error.kind, error.name) == ("reference", name)
    assert "00-main/main.md, line 5" in error.message and reason in error.message


@pytest.mark.parametrize("written", ["${ a }", "^${ a }$", "^${a}$"])
def test_options_with_a_value_work(tmp_path, written):
    built, errors = _build(tmp_path, f"# A\n\n{{{{__load__}}}}{{tbl:filter:{written};index:no}}\n")
    assert errors == []
    assert "| one |" in built and "two" not in built and "Table: Load {#tbl:load}" in built


def test_the_label_goes_to_the_table_that_is_printed(tmp_path):
    lost = "{{__load__}}{tbl:filter:${ missing }}"
    built, errors = _build(tmp_path, f"# A\n\n{lost}\n\n{{{{__load__}}}}\n\nSee [@tbl:load].\n")
    assert [e.name for e in errors] == ["${ missing }"]
    assert built.count("{#tbl:load}") == 1


def test_a_comment_is_not_run_either(tmp_path):
    written = "<!-- {{__load__}}{tbl:filter:${ a( };index:no} -->"
    built, errors = _build(tmp_path, f"# A\n\n{written}\n\nText.\n")
    assert errors == [] and written in built
