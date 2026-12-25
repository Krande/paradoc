"""A stored table or plot that is printed again gets a label of its own, whatever else the document prints."""

import re
import zipfile

import pandas as pd
import pytest

from paradoc import OneDoc
from paradoc.db import dataframe_to_plot_data, dataframe_to_table_data
from paradoc.filters import FigureView, Filter, attr
from paradoc.substitution.legacy import blank_unprinted, find_labels

Image = pytest.importorskip("PIL.Image")

WIDTHS = {"case": 10, "case_1": 20}  # of the plots' pictures, to tell them apart
BY_HAND = {
    "tbl": "| A |\n|---|\n| 1 |\n\nTable: By hand {#tbl:case_1}",
    "fig": "![By hand](images/own.png){#fig:case_1 width=50%}",
}


@pytest.fixture(autouse=True)
def no_browser(monkeypatch):
    def write_images(fig, file, format, width, height):
        for path, w, h in zip(file, width, height):
            Image.new("RGB", (w, h), "blue").save(path)

    monkeypatch.setattr("plotly.io.write_images", write_images)


@pytest.fixture(params=["tbl", "fig"])
def kind(request):
    return request.param


def _doc(tmp_path, kind, *files, stored=("case", "case_1")) -> OneDoc:
    main = tmp_path / "doc" / "00-main"
    (main / "images").mkdir(parents=True)
    Image.new("RGB", (5, 5), "red").save(main / "images" / "own.png")
    for i, text in enumerate(files):
        (main / f"{i}.md").write_text(f"# Chapter {i}\n\n{text}\n", encoding="utf-8")
    one = OneDoc(tmp_path / "doc", work_dir=tmp_path / "work")
    for key in stored:
        df = pd.DataFrame({"x": [1, 2], "of": [key, key]})
        caption = f"Stored {key}"
        if kind == "tbl":
            one.db_manager.add_table(dataframe_to_table_data(key=key, df=df, caption=caption))
        else:
            size = {"width": WIDTHS[key], "height": 10}
            one.db_manager.add_plot(
                dataframe_to_plot_data(key=key, df=df.assign(of=1), plot_type="line", caption=caption, **size)
            )
    return one


def _text(one) -> str:
    return "\n".join(md.read_built_file() for md in one.md_files_main)


def _prepare(one) -> list[str]:
    """The keys of the labels, in order."""
    one._prep_compilation()
    one._perform_variable_substitution()
    return re.findall(r"#(?:tbl|fig):([^\s}]+)", _text(one))


@pytest.mark.parametrize("fmt", ["html", "docx"])
@pytest.mark.parametrize("separator", ["\n\n", None], ids=["one-file", "two-files"])
@pytest.mark.parametrize(
    "keys, labels",
    [
        (["case", "case", "case_1"], ["case", "case_2", "case_1"]),
        (["case_1", "case", "case"], ["case_1", "case", "case_2"]),
        (["case", "case_1", "case", "case_1", "case"], ["case", "case_1", "case_2", "case_1_1", "case_3"]),
    ],
    ids=["after", "before", "mixed"],
)
def test_a_repeat_leaves_the_label_of_another_stored_key(tmp_path, monkeypatch, kind, fmt, separator, keys, labels):
    parts = [f"${{ {key} }}" for key in keys]
    parts[-1] += f"\n\nSee [@{kind}:case_1]."
    files = [separator.join(parts)] if separator else ["\n\n".join(parts[:2]), "\n\n".join(parts[2:])]
    one = _doc(tmp_path, kind, *files)

    prepared = []
    perform = one._perform_variable_substitution

    def spy(**kwargs):
        perform(**kwargs)
        prepared.append(_text(one))

    monkeypatch.setattr(one, "_perform_variable_substitution", spy)
    one.compile("doc", export_format=fmt, update_docx_with_com=False)

    assert len(prepared) > 1 and set(prepared) == {prepared[0]}  # a build prepares the document more than once
    assert re.findall(r"\{#(?:tbl|fig):(\w+)\}", prepared[0]) == labels
    for key, label in zip(keys, labels):
        if kind == "tbl":
            assert set(one.tables[label].df["of"]) == {key}
        else:
            assert f"![Stored {key}](images/{label}.png){{#fig:{label}}}" in prepared[0]
            with Image.open(one.build_dir / "00-main" / "images" / f"{label}.png") as picture:
                assert picture.width == WIDTHS[key]
    if kind == "fig":
        assert one.figures["Stored case"].reference == f"fig:{labels[len(keys) - 1 - keys[::-1].index('case')]}"
    if fmt == "docx":
        with zipfile.ZipFile(one.dist_dir / "doc.docx") as z:
            xml = z.read("word/document.xml").decode("utf-8")
        assert [len(re.findall(f">[^<]*Stored {key}<", xml)) for key in WIDTHS] == [keys.count(k) for k in WIDTHS]


@pytest.mark.parametrize("fmt", ["html", "docx"])
@pytest.mark.parametrize("before", [True, False], ids=["before", "after"])
def test_a_repeat_leaves_a_label_written_by_hand(tmp_path, kind, fmt, before):
    repeated = "${ case }\n\n${ case }"
    text = f"{BY_HAND[kind]}\n\n{repeated}" if before else f"{repeated}\n\n{BY_HAND[kind]}"
    one = _doc(tmp_path, kind, text, stored=["case"])
    one.compile("doc", export_format=fmt, update_docx_with_com=False)
    assert sorted(re.findall(r"#(?:tbl|fig):(\w+)", _text(one))) == ["case", "case_1", "case_2"]
    assert f"{{#{kind}:case_2}}" in _text(one)


@pytest.mark.parametrize("reference", ["${ block }", "{{block}}"])
def test_a_repeat_leaves_the_label_a_value_brings(tmp_path, kind, reference):
    one = _doc(tmp_path, kind, f"${{ case }}\n\n${{ case }}\n\n{reference}", stored=["case"])
    one.variables["block"] = BY_HAND[kind]
    assert _prepare(one) == ["case", "case_2", "case_1"]


def test_a_repeat_leaves_the_label_of_a_table_in_memory(tmp_path):
    one = _doc(tmp_path, "tbl", "${ case }\n\n${ case }\n\n{{case_1}}", stored=["case"])
    one.add_table("case_1", pd.DataFrame({"of": ["memory"]}), "In memory")
    assert _prepare(one) == ["case", "case_2", "case_1"]
    assert "memory" in _text(one)


def test_a_repeat_leaves_the_figure_id_of_a_filter(tmp_path):
    class Views(Filter):
        @attr
        def view(self):
            return FigureView(image_path="images/own.png", figure_id="fig:case_1", caption="From a filter")

    one = _doc(tmp_path, "fig", "${ case }\n\n${ case }\n\n${ views.view }", stored=["case"])
    one.add_filter(Views(name="views"))
    assert _prepare(one) == ["case", "case_2", "case_1"]


def test_a_repeat_leaves_the_label_of_a_figure_block(tmp_path, monkeypatch):
    one = _doc(tmp_path, "fig", "${ case }\n\n${ case }\n\nBLOCK", stored=["case"])
    block = "![Block](a.png){#fig:case_1 data-3d-key=case_1}"
    monkeypatch.setattr(one, "_preprocess_figure_sources", lambda text, mdf: text.replace("BLOCK", block))
    assert _prepare(one) == ["case", "case_2", "case_1"]


@pytest.mark.parametrize(
    "other",
    [
        "",
        "`{#KIND:case_1}`",
        "```\nTable: A {#KIND:case_1}\n```",
        "<!--\n\n![A](a.png){#KIND:case_1}\n\n-->",
        "[//]: # (![A](a.png){#KIND:case_1})",
        "<!-- ${ case_1 } -->",
        "![](images/own.png){#KIND:case_1}",
        "${ case_1(no_caption=True) }",
    ],
    ids=["stored-only", "code", "code-block", "comment", "comment-line", "commented-use", "bare-image", "no-caption"],
)
def test_a_label_that_is_not_printed_is_free(tmp_path, kind, other):
    """These documents build with `case_1` as the label of the repeat, which references may use."""
    one = _doc(tmp_path, kind, f"${{ case }}\n\n${{ case }}\n\n{other}".replace("KIND", kind))
    assert _prepare(one)[:2] == ["case", "case_1"]


@pytest.mark.parametrize("unlabelled", ["${ case(no_caption=True) }", "<!-- ${ case } -->"])
def test_a_repeat_without_a_label_counts_as_one_number(tmp_path, kind, unlabelled):
    """It has no label that could clash, and the label of the next repeat stays the one it always had."""
    one = _doc(tmp_path, kind, f"${{ case }}\n\n{unlabelled}\n\n${{ case_1 }}\n\n${{ case }}")
    assert _prepare(one)[-1] == "case_2"


def test_labels_are_found_in_every_form():
    text = "{#tbl:a} { #fig:b } {width=50% #fig:c} {#fig:d\nwidth=1} \\{#fig:e} @fig:f {#eq:g} ![](h.png){#fig:h}"
    assert find_labels(text) == {"tbl:a", "fig:b", "fig:c", "fig:d"}


def test_blanked_text_keeps_its_positions():
    text = "a `<!--` b <!-- ` --> c\n\n~~~\nd\n~~~\n\ne"
    blanked = blank_unprinted(text)
    assert len(blanked) == len(text)
    assert [(c, text.index(f"{c}")) for c in blanked.split()] == [(c, blanked.index(c)) for c in "abce"]
