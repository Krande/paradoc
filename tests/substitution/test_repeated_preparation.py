"""What a document builds to does not depend on what was built from the same OneDoc before."""

import re
import zipfile

import pandas as pd
import pytest
from PIL import Image

from paradoc import OneDoc
from paradoc.common import Table
from paradoc.db import dataframe_to_plot_data, dataframe_to_table_data
from paradoc.exceptions import BuildFailed

# The second use of the database table `load` is labelled `load_1`.
REUSED = '${ load }\n\n${ load(sort_by="b") }\n'
CASES = {
    "variable": (f"# A\n\n{REUSED}\nValue ${{ load_1 }}.\n", "Value 42.", 2),
    # Without its caption, or its label would clash with the reused table's in a single build already.
    "table": (f"# A\n\n{{{{__load_1__|nocaption}}}}\n\n{REUSED}", "own cell", 2),
    "unresolved": (f"# A\n\n{REUSED}\nValue ${{ load_1 }}.\n", "Value ${ load_1 }.", 2),
}


def _write(tmp_path, text: str):
    main = tmp_path / "doc" / "00-main"
    main.mkdir(parents=True)
    (main / "main.md").write_text(text, encoding="utf-8")
    return main.parent


def _with_load(src, work_dir) -> OneDoc:
    one = OneDoc(src, work_dir=work_dir)
    df = pd.DataFrame({"a": [1, 2], "b": [4, 3]})
    one.db_manager.add_table(dataframe_to_table_data(key="load", df=df, caption="Load"))
    return one


def _prepare(one) -> str:
    one._prep_compilation()
    one._perform_variable_substitution()
    return one.md_files_main[0].read_built_file()


def _build(one, fmt, tmp_path) -> str:
    """Export, and return the markdown the export was made from."""
    try:
        if fmt == "web":
            assert one.export_static(tmp_path / "site", include_frontend=False)
        else:
            one.compile("doc", export_format=fmt, update_docx_with_com=False)
    except BuildFailed as exc:  # the case whose reference is unresolved
        assert [e.name for e in exc.errors] == ["${ load_1 }"]
    return one.md_files_main[0].read_built_file()


@pytest.mark.parametrize("formats", [("web", "docx"), ("docx", "web")], ids="-then-".join)
@pytest.mark.parametrize("case", CASES)
def test_a_name_like_a_reused_tables_label_keeps_its_meaning(tmp_path, case, formats):
    text, expected, n_tables = CASES[case]
    one = _with_load(_write(tmp_path, text), tmp_path / "work")
    if case == "variable":
        one.variables["load_1"] = 42
    elif case == "table":
        one.add_table("load_1", pd.DataFrame({"z": ["own cell"]}), "Own table")

    for fmt in formats:
        built = _build(one, fmt, tmp_path)
        assert expected in built, fmt
        assert built.count("\nTable: ") == n_tables, fmt


def test_generated_tables_are_there_after_a_preparation_and_replaced_ones_come_back(tmp_path):
    one = _with_load(_write(tmp_path, f"# A\n\n{REUSED}"), tmp_path / "work")
    one.add_table("load_1", pd.DataFrame({"z": ["own cell"]}), "Own table")
    own = one.tables["load_1"]

    _prepare(one)
    assert [one.tables[k].caption for k in ("load", "load_1")] == ["Load", "Load"]  # read by the DOCX export

    (one.source_dir / "00-main" / "main.md").write_text("# A\n\nNo tables.\n", encoding="utf-8")
    _prepare(one)
    assert one.tables == {"load_1": own} and one.tables["load_1"] is own


def test_a_table_set_between_two_builds_stays(tmp_path):
    one = _with_load(_write(tmp_path, f"# A\n\n{REUSED}"), tmp_path / "work")
    _prepare(one)
    new = one.tables["load_1"] = Table("load_1", pd.DataFrame({"z": ["own cell"]}), "Own table")
    (one.source_dir / "00-main" / "main.md").write_text("# A\n\n${ load_1 }\n", encoding="utf-8")
    assert "own cell" in _prepare(one)
    assert one.tables == {"load_1": new}


def test_a_plot_of_an_earlier_build_does_not_stand_in_for_a_figure_with_its_caption(tmp_path, monkeypatch):
    """The DOCX export finds figures by caption: with the plot's entry left over, the reference to the
    figure pointed at a bookmark that is not in the document."""

    def write_images(fig, file, format, width, height):  # no browser needed
        for path, w, h in zip(file, width, height):
            Image.new("RGB", (w, h), "blue").save(path)

    monkeypatch.setattr("plotly.io.write_images", write_images)
    src = _write(
        tmp_path,
        "# A\n\n![Same caption](images/pic.png){#fig:pic}\n\nSee [@fig:pic].\n\n"
        "<!-- if extra -->\n${ wave }\n<!-- endif -->\n",
    )
    (src / "00-main" / "images").mkdir()
    Image.new("RGB", (4, 4), "red").save(src / "00-main" / "images" / "pic.png")
    one = OneDoc(src, work_dir=tmp_path / "work")
    df = pd.DataFrame({"a": [1, 2], "b": [1, 2]})
    one.db_manager.add_plot(dataframe_to_plot_data(key="wave", df=df, plot_type="line", caption="Same caption"))

    one.variables["extra"] = True
    assert "fig:wave" in _build(one, "web", tmp_path)
    one.variables["extra"] = False
    _build(one, "docx", tmp_path)

    assert one.figures["Same caption"].reference == "pic"
    with zipfile.ZipFile(one.dist_dir / "doc.docx") as z:
        xml = z.read("word/document.xml").decode("utf-8")
    referenced = re.findall(r"<w:instrText[^>]*>\s*REF (\S+)", xml)
    bookmarks = re.findall(r'<w:bookmarkStart[^>]*w:name="([^"]*)"', xml)
    assert referenced and set(referenced) <= set(bookmarks)
