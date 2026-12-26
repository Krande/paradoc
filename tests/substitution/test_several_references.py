"""Every `{{...}}` reference is replaced at its own position, and code stays as written."""

import logging
import re

import pandas as pd
import pytest

from paradoc import OneDoc
from paradoc.common import MarkDownFile
from paradoc.db import dataframe_to_plot_data, dataframe_to_table_data


def area(a, b):
    """Area"""
    A_x = a * b
    return A_x


def build(tmp_path, body, variables=None):
    """The prepared markdown of a document with `body`, and the document."""
    main = tmp_path / "doc" / "00-main"
    main.mkdir(parents=True)
    (main / "text.md").write_text(body, encoding="utf-8")
    one = OneDoc(tmp_path / "doc", work_dir=tmp_path / "work")
    one.variables.update({"a": 1, "b": 2, "c": 3} if variables is None else variables)
    one.add_equation("eq", area, custom_eq_str_compiler=lambda f: "$$A = a b$$ {#eq:eq}")
    one.add_table("mem", pd.DataFrame({"M": ["mem cell"]}), "In memory")
    df = pd.DataFrame({"N": ["x1", "y22", "z3"], "V": [1, 2, 3]})
    one.db_manager.add_table(dataframe_to_table_data(key="load", df=df, caption="Loads", show_index=False))
    for key in ("wave", "wind"):
        xy = pd.DataFrame({"x": [1, 2], "y": [1, 2]})
        plot = dataframe_to_plot_data(
            key=key, df=xy, plot_type="line", caption=key.title(), x_column="x", y_columns=["y"]
        )
        one.db_manager.add_plot(plot)
    one._prep_compilation()
    one._perform_variable_substitution()
    return (one.build_dir / "00-main" / "text.md").read_text(encoding="utf-8"), one


@pytest.fixture
def rendered(monkeypatch):
    """The sizes of the plots rendered: (in the batch, one by one). No picture is really made."""
    batched, single = [], []

    def fake_render(self, plots, batch=True):
        for plot_data, width, height, png, _ in plots:
            (batched if batch else single).append((plot_data.key, width, height))
            png.write_bytes(b"png")
            self._build_plots[self._plot_id(plot_data, width, height)] = png

    monkeypatch.setattr(OneDoc, "_render_plots", fake_render)
    return batched, single


@pytest.mark.parametrize(
    "body, expected",
    [
        ("{{a}} and {{b}}", "1 and 2"),
        ("{{a}}, {{__b__}}, {{c}}.", "1, 2, 3."),
        ("{{a}} and {{a}}", "1 and 1"),
        ("{{a}}{{b}}", "12"),
        ("${a} and {{b}}", "1 and 2"),
        ("{{a}} and ${ b }", "1 and 2"),
        ("{{a}} and {{unknown}} and {{b}}", "1 and {{unknown}} and 2"),
        ("$x_{{{a}}} + {{b}}$", "$x_{1} + 2$"),
    ],
)
def test_variables_on_one_line(tmp_path, body, expected):
    assert build(tmp_path, body)[0] == expected


def test_names_with_other_characters(tmp_path):
    variables = {"wind load": 1, "k-1.x": 2, "σ": 3}
    assert build(tmp_path, "{{wind load}} {{k-1.x}} {{σ}}", variables)[0] == "1 2 3"


@pytest.mark.parametrize(
    "code",
    [
        "`{{a}}`",
        "``{{a}} ` ``",
        "`x {{a}} {{b}}`",
        "```\n{{a}}\n```",
        "~~~~ text\n{{a}}\n~~~~",
        "- item\n\n  ```\n  {{a}}\n  ```",
    ],
)
def test_code_stays_as_written(tmp_path, code):
    assert build(tmp_path, f"{code}\n\n{{{{a}}}}\n\n{code}\n")[0] == f"{code}\n\n1\n\n{code}\n"


def test_code_span_and_reference_on_one_line(tmp_path):
    assert build(tmp_path, "`{{a}}` is {{a}}, not `{{a}}`")[0] == "`{{a}}` is 1, not `{{a}}`"


@pytest.mark.parametrize("code", ["`{{__load__}}`", "```\n{{__load__}}\n```"])
def test_table_is_not_put_in_the_code_before_it(tmp_path, code):
    text, _ = build(tmp_path, f"{code}\n\n{{{{__load__}}}}\n")
    assert text.startswith(f"{code}\n\n+---")
    assert text.count("{{__load__}}") == 1 and text.count("{#tbl:load}") == 1


@pytest.mark.parametrize("body, expected", [("{{a}} {{b}}", "{{b}} 2"), ("${a} {{b}}", "{{b}} 2"), ("${a}", "{{b}}")])
def test_an_inserted_value_is_not_searched(tmp_path, body, expected):
    assert build(tmp_path, body, {"a": "{{b}}", "b": 2})[0] == expected


def test_backticks_in_a_value_do_not_make_code_of_the_text_after_it(tmp_path):
    assert build(tmp_path, "${a} {{b}} `x`", {"a": "5`", "b": 2})[0] == "5` 2 `x`"


def test_a_value_can_be_part_of_a_reference(tmp_path):
    text, _ = build(tmp_path, "{{__load__}}{tbl:filter:${a};index:no}", {"a": "y"})
    assert "y22" in text and "x1" not in text and "{tbl:" not in text


@pytest.mark.parametrize(
    "text",
    [
        r"$\frac{{x}^{2}}{{y}_{1}}$",
        r"$\mathbf{{K}}_{{e}} = {{{u}}}$",
        r"\newcommand{\x}{{\bf #1}} {{}} }} {{",
        "}} a {{ b }",
        "{{a}",
        "{{a\n}}",
    ],
)
def test_other_double_braces_stay(tmp_path, text):
    assert build(tmp_path, text + "\n\n{{b}}")[0] == text + "\n\n2"


def test_unknown_name_is_logged(tmp_path, caplog):
    with caplog.at_level(logging.ERROR):
        text, _ = build(tmp_path, "{{a}} and {{nope}}")
    assert text == "1 and {{nope}}"
    assert [r.message for r in caplog.records if "has not been substituted" in r.message][0].startswith('key "nope" ')


def test_tables_on_one_line_keep_their_annotations_and_numbers(tmp_path):
    """The braces of a filter pattern belong to the annotation, and keys are numbered in the order of the text."""
    body = r"{{__load__}}{tbl:filter:^\w\d{2}$;index:no} {{__load__}}{tbl:nocaption} {{__load__}}{tbl:sortby:V:desc}"
    text, one = build(tmp_path, body)
    assert "{{" not in text and "{tbl:" not in text
    assert re.findall(r"\{#tbl:(\w+)\}", text) == ["load", "load_2"]
    assert [list(one.tables[k].df["V"]) for k in ("load", "load_1", "load_2")] == [[2], [1, 2, 3], [3, 2, 1]]


def test_mixed_references_on_one_line(tmp_path):
    text, _ = build(tmp_path, "{{a}} {{__eq__}} {{__mem__|nocaption}} {{__load__}}{tbl:index:no}")
    assert "{{" not in text and "{tbl:" not in text and "Table: In memory" not in text
    order = [text.index(part) for part in ("1 ", "$$A = a b$$", "mem cell", "x1", "Table: Loads {#tbl:load}")]
    assert order == sorted(order)


def test_plots_on_one_line_are_all_rendered_in_the_batch(tmp_path, rendered):
    text, _ = build(tmp_path, "{{__wave__}}{plt:width:300} {{__wind__}}{plt:height:200;nocaption} {{__wave__}}")
    assert re.findall(r"!\[(\w*)\]\((\S+)\)\{#(\S+)\}", text) == [
        ("Wave", "images/wave.png", "fig:wave"),
        ("", "images/wind.png", "fig:wind"),
        ("Wave", "images/wave_1.png", "fig:wave_1"),
    ]
    assert "{{" not in text and "{plt:" not in text
    assert rendered == ([("wave", 300, 600), ("wind", 800, 200), ("wave", 800, 600)], [])


def test_a_plot_only_shown_in_code_is_not_rendered(tmp_path, rendered):
    assert build(tmp_path, "`{{__wave__}}` {{a}}")[0] == "`{{__wave__}}` 1"
    assert rendered == ([], [])


def test_get_variables_finds_each_reference(tmp_path):
    path = tmp_path / "text.md"
    path.write_text("{{a}} and {{__b__|flag}}", encoding="utf-8")
    found = MarkDownFile(path=path, is_appendix=False, new_file=path, build_file=path).get_variables()
    assert [m.group(1) for m in found] == ["a", "__b__|flag"]
