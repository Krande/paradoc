"""A label that is given more than once keeps the web bundle from being written: the error says where it is."""

import pandas as pd
import pytest

from paradoc import OneDoc
from paradoc.db import dataframe_to_table_data
from paradoc.exceptions import BuildFailed

ROWS = "\n\n| c |\n|---|\n| 1 |\n\n: Rows {#tbl:x}\n"
ONE_FILE = "the label tbl:x is given twice, in 00-main/a.md, lines 7, 13"
UNKNOWN = "the label tbl:x is given more than once"
ADVICE = "; give one of them another name"


def _doc(tmp_path, *texts: str) -> OneDoc:
    main = tmp_path / "doc" / "00-main"
    main.mkdir(parents=True)
    for name, text in zip("abc", texts):
        (main / f"{name}.md").write_text(text, encoding="utf-8")
    one = OneDoc(main.parent, work_dir=tmp_path / "work")
    one.variables["yes"] = True
    df = pd.DataFrame({"d": [1]})
    one.db_manager.add_table(dataframe_to_table_data(key="x", df=df, caption="Stored"))
    return one


def _static_error(one, tmp_path) -> str:
    with pytest.raises(BuildFailed) as info:
        one.export_static(tmp_path / "site", include_frontend=False)
    (error,) = info.value.errors
    return error.describe()


@pytest.mark.parametrize(
    "texts, message",
    [
        # The lines are those of the source file, also behind text that a condition takes out.
        (
            ["# A" + ROWS, "# B\n\n<!-- if yes -->\n<!-- endif -->" + ROWS],
            "the label tbl:x is given twice, in 00-main/a.md, line 7, and 00-main/b.md, line 10",
        ),
        (
            ["# A" + ROWS, "# B\n\n`{#tbl:x}` <!-- {#tbl:x} -->\n\n{#tbl:x-2}" + ROWS + "\n[@tbl:x]\n"],
            "the label tbl:x is given twice, in 00-main/a.md, line 7, and 00-main/b.md, line 11",
        ),
        (
            ["# A" + ROWS, "# B" + ROWS, "# C" + ROWS],
            "tbl:x is given 3 times, in 00-main/a.md, line 7, and 00-main/b.md",
        ),
        (["# A\n\n${ x }\n", "# B" + ROWS], UNKNOWN + ADVICE),
    ],
    ids=["conditions", "look-alikes", "three", "stored table"],
)
def test_the_docx_is_written_and_the_error_names_the_label(tmp_path, texts, message):
    one = _doc(tmp_path, *texts)

    with pytest.raises(BuildFailed) as info:
        one.compile("out", export_format="docx", update_docx_with_com=False)

    (error,) = info.value.errors
    assert error.describe().startswith("web bundle 'static': not written: the label tbl:x")
    assert message in error.message and error.message.endswith(ADVICE)
    assert "CallStack" not in str(info.value)
    assert (one.dist_dir / "out.docx").is_file()


@pytest.mark.parametrize(
    "texts, message",
    [
        (
            ["# A" + ROWS, "# B\n\nText.\n" + ROWS],
            "the label tbl:x is given twice, in 00-main/a.md, line 7, and 00-main/b.md, line 10",
        ),
        (["# A" + ROWS + ROWS[1:]], ONE_FILE),
        (["# A\n\n${ x }\n", "# B" + ROWS], UNKNOWN),
        (["# A" + ROWS + "\n${ x }\n"], UNKNOWN),
        (
            ["# A\n\n$$c$$ {#eq:x}\n", "# B\n\n$$d$$ {#eq:x}\n"],
            "the label eq:x is given twice, in 00-main/a.md, line 3, and 00-main/b.md, line 3",
        ),
    ],
    ids=["two files", "one file", "stored table", "stored table in one file", "equation"],
)
def test_export_static_names_the_label(tmp_path, texts, message):
    assert _static_error(_doc(tmp_path, *texts), tmp_path) == f"web bundle 'site': not written: {message}{ADVICE}"


def test_twice_in_one_file_is_an_error_of_the_docx_conversion_too(tmp_path):
    """Pandoc's own error, as in HTML; the build's list has the one that names the lines."""
    one = _doc(tmp_path, "# A" + ROWS + ROWS[1:])
    with pytest.raises(RuntimeError, match="Duplicate label"):
        one.compile("out", export_format="docx", update_docx_with_com=False)
    assert [e.describe() for e in one.build_errors] == [f"web bundle 'static': not written: {ONE_FILE}{ADVICE}"]


def test_the_log_keeps_the_error_of_pandoc(tmp_path, caplog):
    _static_error(_doc(tmp_path, "# A" + ROWS, "# B" + ROWS), tmp_path)
    assert "Duplicate label: tbl:x" in caplog.text and "CallStack" in caplog.text
