"""A reference that nothing resolves fails the build, once its output is written; look-alikes do not."""

import re

import pandas as pd
import pytest

from paradoc import OneDoc
from paradoc.db import dataframe_to_table_data
from paradoc.exceptions import BuildFailed


def _doc(tmp_path, text: str) -> OneDoc:
    main = tmp_path / "doc" / "00-main"
    main.mkdir(parents=True)
    (main / "main.md").write_text(text, encoding="utf-8")
    one = OneDoc(main.parent, work_dir=tmp_path / "work")
    one.variables["known"] = 42
    return one


def _errors(one, fmt="html") -> list:
    """The errors of a build; its output must be there all the same."""
    errors = []
    try:
        one.compile("out", export_format=fmt, update_docx_with_com=False)
    except BuildFailed as exc:
        errors = exc.errors
    assert (one.dist_dir / f"out.{fmt}").is_file()
    assert errors == one.build_errors
    return errors


@pytest.mark.parametrize("fmt", ["html", "docx"])
@pytest.mark.parametrize(
    "written, why",
    [
        ("${ nme }", "no table, plot, equation or variable has this name"),
        ("${ src.value }", "no filter is named 'src'"),
        ('${ nme(sort_by="a_b") }', "no table, plot, equation or variable has this name"),
        ("${ known:x }", "x"),
        ("{{nme}}", "write it as ${ nme }"),
        ("{{__my_table__}}", "write it as ${ my_table }"),
        ("{{__my_table__|nocaption}}", "write it as ${ my_table }"),
    ],
)
def test_an_unresolved_reference_fails_the_build(tmp_path, written, why, fmt):
    one = _doc(tmp_path, f"# A\n\nText {written} here, and {written}\nagain.\n")

    (error,) = _errors(one, fmt)

    assert (error.kind, error.name) == ("reference", written)
    assert "00-main/main.md" in error.message and why in error.message
    assert "\n" not in error.describe()
    assert written in one.md_files_main[0].read_built_file()  # still visible


@pytest.mark.parametrize(
    "text",
    [
        "# Part ${ nme }",
        "| a | b |\n|---|---|\n| 1 | ${ nme } |",
        "*Emphasised ${ nme } text*",
        "[link](${nme})",
        "[^1]\n\n[^1]: A note with ${ nme }.",
        '<a href="${nme}">x</a>',
        "Costs 5$ and ${ nme } or 6$ more.",
        "`code` ${ nme } `code`",
    ],
)
def test_it_is_found_wherever_the_text_shows_it(tmp_path, text):
    (error,) = _errors(_doc(tmp_path, f"# A\n\n{text}\n"))
    assert re.sub(r"\s", "", error.name) == "${nme}"


def test_references_that_look_like_a_formula_together_are_listed(tmp_path):
    names = [e.name for e in _errors(_doc(tmp_path, "# A\n\nThe ratio ${first}/${second} here.\n"))]
    assert names == ["${first}", "${second}"]


def test_every_name_on_a_line_is_listed(tmp_path):
    names = [e.name for e in _errors(_doc(tmp_path, "# A\n\nFrom {{first}} to {{second}}.\n"))]
    assert names == ["{{first}}", "{{second}}"]


@pytest.mark.parametrize(
    "text",
    [
        r"Inline $\frac{{a}}{{b}} + {{x}}$ math.",
        "$$\n{{x}} = \\frac{{a}}{{b}}\n$$ {#eq:one}",
        "The value ${x}$ and ${x}_1 + {y}$.",
        "$${x} = {{y}}$$",
        "\\begin{equation}\n{{x}} = \\frac{{a}}{{b}}\n\\end{equation}",
        r"Raw \textbf{{bold}} TeX.",
        "The sets {{1, 2}, {3}} and {{1, 2}} and {{}}.",
        "Code `${ nme }` and `{{nme}}`.",
        "``Longer ${ nme } with ` in it``",
        "A code span `over two\nlines {{nme}} long`.",
        "```\n${ nme }\n{{nme}}\n```",
        "- item\n\n  ```\n  ${ nme }\n  {{nme}}\n  ```",
        "Text:\n\n    ${ nme }\n    {{nme}}",
        "<code>{{nme}} ${ nme }</code>",
        "<pre>\n{{nme}} ${ nme }\n</pre>",
        "Text <!-- ${ nme } {{nme}} --> here.",
        "[//]: # (${ nme } {{nme}})",
        r"Set \${nme} and \{{nme}}.",
        "<!-- if known -->\nKept.\n<!-- else -->\n${ nme } {{nme}}\n<!-- endif -->",
        "${ known } and {{known}}",
    ],
)
def test_text_that_is_no_reference_does_not_fail(tmp_path, text):
    errors = _errors(_doc(tmp_path, f"# A\n\n{text}\n\nThis one is: ${{ lost }}.\n"))
    assert [e.name for e in errors] == ["${ lost }"]


@pytest.mark.parametrize(
    "markup",
    [
        "<!-- wrap in <code> -->",
        "Text <!-- wrap in <code> --> here.",
        "Text <!-- a\n<pre> --> here.",
        "<div>\n<!-- <code> -->\n</div>",
        '<script>\nvar a = "<code>";\n</script>',
        "<style>\n/* <pre> */\n</style>",
        "<textarea>\n<code>\n</textarea>",
        '<?php echo "<code>" ?>',
        'Text <a title="<code>">link</a> here.',
        "<pre>\nx <!-- <code> --> y\n</pre>",
        "Text <code>x <!-- <code> --> y</code> here.",
    ],
)
def test_the_name_of_a_code_tag_in_other_markup_opens_no_code(tmp_path, markup):
    errors = _errors(_doc(tmp_path, f"# A\n\n{markup}\n\n${{ missing }} and {{{{also_missing}}}}\n"))
    assert [e.name for e in errors] == ["${ missing }", "{{also_missing}}"]


@pytest.mark.parametrize(
    "markup",
    [
        "Text <code>x <!-- </code> --> ${ nme }</code>",
        "<pre>\nx <!-- </pre> --> ${ nme }\n</pre>",
        '<code title="</code>">${ nme }</code>',
    ],
)
def test_a_code_tag_in_a_comment_closes_no_code(tmp_path, markup):
    assert _errors(_doc(tmp_path, f"# A\n\n{markup}\n")) == []


def test_a_name_in_math_and_in_the_text_is_reported_for_the_text(tmp_path):
    (error,) = _errors(_doc(tmp_path, "# A\n\n$\\frac{{a}}{2}$ and\n{{a}}.\n"))
    assert error.name == "{{a}}"


def test_text_of_a_value_is_no_reference(tmp_path):
    one = _doc(tmp_path, "# A\n\n${ rows }\n\n${ known }\n\n${ lost }\n")
    one.variables["known"] = "${ shown }"
    df = pd.DataFrame({"a": ["${ cell }"]})
    one.db_manager.add_table(dataframe_to_table_data(key="rows", df=df, caption="Rows"))
    assert [e.name for e in _errors(one)] == ["${ lost }"]


def test_errors_are_those_of_the_last_build(tmp_path):
    one = _doc(tmp_path, "# A\n\n${ nme }\n")
    errors = one.build_errors
    assert len(_errors(one)) == 1
    assert len(_errors(one, "docx")) == 1

    one.variables["nme"] = "found"
    assert _errors(one) == []
    assert one.build_errors is errors
