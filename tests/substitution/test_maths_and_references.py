"""The `$` of a formula and that of a `${ name }`: which is which in HTML and DOCX, and what is broken."""

import logging
import re
import zipfile

import pandas as pd
import pytest
from exported_content import of_kind, read_docx, read_html
from lxml import etree, html

from paradoc import OneDoc
from paradoc.db import dataframe_to_table_data
from paradoc.exceptions import BuildFailed
from paradoc.filters import Filter, FilterRegistry, attr, lint_unresolved_substitutions

VALUES = {"a": 5, "b": 6, "x": 7}
W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
M = "{http://schemas.openxmlformats.org/officeDocument/2006/math}"

both_formats = pytest.mark.parametrize("fmt", ["html", "docx"])
with_and_without = pytest.mark.parametrize("values", [VALUES, {}], ids=["known", "unknown"])


def _doc(tmp_path, text: str, values: dict) -> OneDoc:
    main = tmp_path / "doc" / "00-main"
    main.mkdir(parents=True)
    (main / "a.md").write_text(text, encoding="utf-8")
    one = OneDoc(main.parent, work_dir=tmp_path / "work")
    one.variables.update(values)
    return one


def _read_html(path) -> list[str]:
    root = html.fromstring(path.read_bytes().decode("utf-8"))
    for source in root.xpath("//math//annotation"):
        source.drop_tree()  # the formula's TeX, which newer pandoc versions add and a browser does not show
    out = []
    for block in root.iter("p", "h1", "h2", "td", "th", "pre", "caption"):
        # Plain HTML or MathML: that is up to pandoc's version, as neither is asked for.
        for maths in block.xpath(".//span[contains(@class, 'math')] | .//math"):
            formula = re.sub(r"\s", "", maths.text_content())
            tail = maths.tail
            maths.clear()
            maths.tag = "span"  # read, also for a block within this one
            maths.text, maths.tail = f"<{formula}>", tail
        out.append(block.text_content())
    return out


def _read_docx(path) -> list[str]:
    root = etree.fromstring(zipfile.ZipFile(path).read("word/document.xml"))
    out = []
    for block in root.iter(f"{W}p"):
        parts = []
        for node in block.iter(f"{W}t", f"{M}oMath"):
            if node.tag == f"{W}t":
                parts.append(node.text or "")
            else:
                parts.append("<" + re.sub(r"[\s\u200b]", "", "".join(t.text for t in node.iter(f"{M}t"))) + ">")
        if len(parts) > 1 and parts[-1] == "\u200b" and parts[-2].endswith(">"):
            parts.pop()  # newer pandoc versions put it behind a formula that ends its paragraph
        out.append("".join(parts))
    return out


def _squeezed(text: str) -> str:
    return re.sub(r"\s", "", text)


def _left(texts: list[str]) -> str:
    """The text from "Left" to "right.", without its spaces: a formula has others in each format.

    Word has display maths in a paragraph of its own.
    """
    return re.search(r"Left.*?right\.", _squeezed("".join(texts)))[0]


def _build(one, fmt) -> tuple[list[str], list]:
    """The texts of the output, formulas as `<...>`, and the errors of the build."""
    errors = []
    try:
        one.compile("out", export_format=fmt, update_docx_with_com=False)
    except BuildFailed as exc:
        errors = exc.errors
    read = {"html": _read_html, "docx": _read_docx}[fmt]
    return [" ".join(t.split()) for t in read(one.dist_dir / f"out.{fmt}")], errors


@with_and_without
@both_formats
@pytest.mark.parametrize(
    "written, shown",
    [
        ("${}^{14}C$", "<14C>"),
        ("${x+1}$", "<x+1>"),
        (r"${\mathrm{d}}x$", "<dx>"),
        ("${{x}}$", "<x>"),
        ("${{x}} + 1$", "<x+1>"),
        ("${ x+1 }$", "<x+1>"),
        ("${a}$", "<a>"),
        ("${a}^2$", "<a2>"),
        ("${a}_1$", "<a1>"),
        ("$${}^{14}C$$", "<14C>"),
        ("$${{x}}$$", "<x>"),
        ("$${{x}} = {{a}}$$", "<x=5>"),
        ("$${a}$$", "<a>"),
        ("$${a:.1f}$$", "<a:.1f>"),
        ("${a:zz}$", "<a:zz>"),
        ("$${a}\n= {b}\n+ c$$", "<a=b+c>"),
        ("$z$, ${a}$", "<z>, <a>"),
        ("$z$${a}$", "<z><a>"),
        ("5$ and ${a}$", "5$ and <a>"),
        ("$5 and ${{x}}$", "$5 and <x>"),
        (r"$$\text{if ${a}$}$$", "<ifa>"),
    ],
)
def test_maths_that_starts_with_a_brace_is_maths(tmp_path, written, shown, fmt, values):
    one = _doc(tmp_path, f"# H\n\nLeft {written} right.\n", values)
    texts, errors = _build(one, fmt)
    if not values:
        shown = shown.replace("5>", "a>")  # an unknown `{{a}}` in maths is LaTeX
    assert _left(texts) == _squeezed(f"Left {shown} right.")
    assert errors == []


@both_formats
def test_roman_type_at_the_start_of_maths(tmp_path, fmt):
    """Pandoc shows the TeX of this one, which its converter does not know."""
    one = _doc(tmp_path, "# H\n\nLeft ${\\rm d}x$ right.\n", VALUES)
    assert _build(one, fmt)[1] == []
    assert r"${\rm d}x$" in one.md_files_main[0].read_built_file()


@both_formats
@pytest.mark.parametrize(
    "written, shown",
    [
        ("$m = ${ a }$", "<m=5>"),
        ("$m = ${a}$", "<m=5>"),
        ("$m=${a}$", "<m=5>"),
        ("$x=${a}/${b}$", "<x=5/6>"),
        ("$$ m = ${ a } $$", "<m=5>"),
        ("${ a } kg costs 3$", "5 kg costs 3$"),
        ("${a} kg costs 3$", "5 kg costs 3$"),
        ("${ a }$", "5$"),
        ("${a}/${b}", "5/6"),
        ("(${a}-${b})", "(5-6)"),
        ("$${ a }", "$5"),
        ("$${ a } to $${ b }", "$5 to $6"),
        ("${a} + b$", "5 + b$"),
        ("$m={{x}}$", "<m=7>"),
        ("{{x}}$", "7$"),
        ("\\\\${ a }", "\\5"),
    ],
)
def test_a_reference_stays_a_reference(tmp_path, written, shown, fmt):
    texts, errors = _build(_doc(tmp_path, f"# H\n\nLeft {written} right.\n", VALUES), fmt)
    assert errors == []
    assert _left(texts) == _squeezed(f"Left {shown} right.")


@both_formats
def test_maths_ends_with_its_list_item_or_table_cell(tmp_path, fmt):
    text = "# H\n\n- ${a}^2 more\n- 3$\n- 4 $5\n- ${a}$\n\n| c | d |\n|---|---|\n| $5 | ${a}$ |\n| ${a}_1 | 3$ |\n"
    texts, errors = _build(_doc(tmp_path, text, VALUES), fmt)
    assert errors == []
    shown = [t for t in map(str.strip, texts) if t]
    cells = shown.index("$5")
    assert shown[cells : cells + 4] == ["$5", "<a>", "5_1", "3$"]
    if fmt == "docx":  # the reader of HTML has no list items
        assert shown[cells - 6 : cells - 2] == ["5^2 more", "3$", "4 $5", "<a>"]


class _Numbers(Filter):
    @attr
    def x(self) -> float:
        return 2.5

    @attr
    def scaled(self, by: int = 1) -> float:
        return 2.5 * by


@both_formats
@pytest.mark.parametrize(
    "written, shown",
    [
        ("${a:.1f}$", "5.0$"),
        ("${a:.1f}^2 and 3$", "5.0^2 and 3$"),
        ("${f.x}$", "2.5$"),
        ("${f.x:.2f}$", "2.50$"),
        ("${f.scaled(by=2)}$", "5.0$"),
        ("$5 and ${a:.1f}$", "<5and5.0>"),
    ],
)
def test_more_than_a_bare_name_is_a_reference(tmp_path, caplog, written, shown, fmt):
    one = _doc(tmp_path, f"# H\n\nLeft {written} right.\n", VALUES)
    one.add_filter(_Numbers(name="f"))
    with caplog.at_level(logging.WARNING):
        texts, errors = _build(one, fmt)
    assert errors == []
    assert _left(texts) == _squeezed(f"Left {shown} right.")
    assert "could be the start of a formula" not in caplog.text


@both_formats
@pytest.mark.parametrize("written", ["${f.x}$", "${c:.1f}$", "${c(width=3)}^2 and 3$"])
def test_more_than_a_bare_name_is_reported_if_unknown(tmp_path, written, fmt):
    _, (error,) = _build(_doc(tmp_path, f"# H\n\nLeft {written} right.\n", VALUES), fmt)
    assert (error.kind, error.name) == ("reference", written[: written.index("}") + 1])
    assert "00-main/a.md, line 3" in error.message


@both_formats
@pytest.mark.parametrize("written", ["$m = ${c}$", "$m=${c}$", "$m = ${ c }$"])
def test_an_unknown_reference_in_a_formula_is_reported(tmp_path, written, fmt):
    _, errors = _build(_doc(tmp_path, f"# H\n\nLeft {written} right.\n", VALUES), fmt)
    assert [e.name for e in errors] == [written[written.index("${") : -1]]


@both_formats
@with_and_without
def test_an_amount_in_a_table_cell_opens_no_maths_for_the_next(tmp_path, fmt, values):
    text = "# H\n\n|c|d|\n|--|--|\n|$5| ${a}$|\n|$5|${a}$|\n"
    one = _doc(tmp_path, text, values)
    texts, errors = _build(one, fmt)
    assert errors == []
    cells = texts[texts.index("$5") :]
    assert cells[:2] == ["$5", "<a>"] and "5" not in cells
    assert "|$5|${a}$|" in one.md_files_main[0].read_built_file()


@both_formats
@pytest.mark.parametrize("formula, shown", [("c = 1", "c=1"), ("{a} = 1", "a=1")])
def test_a_label_directly_behind_display_maths(tmp_path, formula, shown, fmt):
    text = f"# H\n\n$${formula}$${{#eq:1}}\n\nLeft [@eq:1] right.\n\n$$x$$ {{#eq:2}}\n\nSee [@eq:2].\n"
    one = _doc(tmp_path, text, VALUES)
    assert _build(one, fmt)[1] == []
    blocks = {"html": read_html, "docx": read_docx}[fmt](one.dist_dir / f"out.{fmt}")
    assert of_kind(blocks, "equation") == [("equation", shown, "1.1"), ("equation", "x", "1.2")]
    left, see = [text.lower() for _, text in of_kind(blocks, "text")]
    assert (left, see) == ("left eq. 1.1 right.", "see eq. 1.2.")


@both_formats
def test_a_brace_behind_display_maths_is_text(tmp_path, fmt):
    texts, errors = _build(_doc(tmp_path, "# H\n\nLeft $$c = 1$${b} right.\n", VALUES), fmt)
    assert errors == []
    assert _left(texts) == "Left<c=1>{b}right."


@both_formats
def test_three_prices(tmp_path, fmt):
    texts, errors = _build(_doc(tmp_path, "# H\n\nLeft $${ a }, $${ b } or $${ x } right.\n", VALUES), fmt)
    assert errors == []
    assert _left(texts) == "Left$5,$6or$7right."


@pytest.mark.parametrize(
    "written, warned",
    [
        ("${a} + b$", True),
        ("${a} kg costs 3$", True),
        ("$5 and ${a}$", True),
        ("${ a } + b$", False),
        ("${a}/${b}", False),
        ("$m = ${a}$", False),
        ("${c} + b$", False),
        ("$5 and the set ${c}$", False),
    ],
)
def test_one_warning_for_what_could_be_either(tmp_path, caplog, written, warned):
    one = _doc(tmp_path, f"# H\n\nText.\n\nLeft {written} right.\n", VALUES)
    with caplog.at_level(logging.WARNING):
        _, errors = _build(one, "html")
    messages = [r.getMessage() for r in caplog.records if "could be the start of a formula" in r.getMessage()]
    assert errors == []
    assert len(messages) == warned
    for message in messages:
        assert "00-main/a.md, line 5" in message and "${ a }" in message and "${{a}}" in message


@with_and_without
@both_formats
@pytest.mark.parametrize(
    "written, shown",
    [
        ("${}", "${}"),
        ("${ }", "${ }"),
        ("${}/${ }", "${}/${ }"),
        (r"\${ a }", "${ a }"),
        (r"\${}", "${}"),
        (r"\${a}", "${a}"),
        (r"\${a}$", "${a}$"),
        ("${ today. {b", "${ today. {b"),
    ],
)
def test_text_that_names_nothing_is_printed_as_written(tmp_path, written, shown, fmt, values):
    texts, errors = _build(_doc(tmp_path, f"# H\n\nLeft {written} right.\n", values), fmt)
    assert errors == []
    assert f"Left {shown} right." in texts


@both_formats
def test_a_brace_that_closes_in_a_later_paragraph(tmp_path, fmt):
    text = "# H\n\nLeft ${ today.\n\n${ a } and ${a\n\n| c |\n|---|\n| 1 |\n\n: Rows {#tbl:x}\n"
    texts, errors = _build(_doc(tmp_path, text, VALUES), fmt)
    assert errors == []
    assert "Left ${ today." in texts and "5 and ${a" in texts


@both_formats
@pytest.mark.parametrize(
    "written, reason",
    [
        ("${ a( }", "unclosed args list"),
        ("${ a:zz }", "unsupported format spec"),
        ("${ a b }", "unexpected trailing text"),
        ('${ a*b* "c" }', "unexpected trailing text"),
        ("${ 1a }", "could not parse"),
    ],
)
def test_a_broken_reference_is_shown_and_reported(tmp_path, written, reason, fmt):
    text = f"# H\n\nBefore ${{ b }}.\n\nLeft {written} right ${{ a }}, {{{{b}}}}.\n"
    texts, (error,) = _build(_doc(tmp_path, text, VALUES), fmt)
    assert "Before 6." in texts and f"Left {written} right 5, 6." in texts
    assert (error.kind, error.name) == ("reference", written)
    assert "00-main/a.md, line 5" in error.message and reason in error.message


@both_formats
def test_every_broken_reference_is_named_with_the_line_of_the_source(tmp_path, fmt):
    text = """# H ${ b }

<!-- if a -->
Kept (${ a( }-${ b( }) and $${ a( }/$${ b }.
<!-- else -->
${ dropped( }

<!-- endif -->

<!-- paradoc:figure
no such block
-->

| c | d |
|---|---|
| ${ c d } | ${ a } |

The value ${ rows } <!-- ${ hidden( } --> `${ code( }`

${ known.count } and ${ unknown }
over ${ unknown }.
"""
    one = _doc(tmp_path, text, {**VALUES, "rows": "one\n\ntwo\n\nthree"})
    texts, errors = _build(one, fmt)
    found = {e.name: re.search(r"lines? ([\d, ]+):", e.message)[1] for e in errors if e.kind == "reference"}
    assert found == {
        "${ a( }": "4",
        "${ b( }": "4",
        "${ c d }": "16",
        "${ known.count }": "20",
        "${ unknown }": "20, 21",
    }
    assert "Kept (${ a( }-${ b( }) and $${ a( }/$6." in texts
    assert "${ c d }" in texts and "5" in texts


def test_a_broken_reference_in_a_formula_is_reported(tmp_path):
    _, errors = _build(_doc(tmp_path, "# H\n\nLeft $m = ${ a( } + ${ b }$ right.\n", VALUES), "html")
    assert [e.name for e in errors] == ["${ a( }"]


@both_formats
def test_code_comments_and_raw_tex_are_as_before(tmp_path, fmt):
    text = (
        "# H\n\n`${}` and `${ a( }` <!-- $ ${} ${ a( } --> \\textbf{${x+1}$ ${{x}}$ ${c}$} ${ a }.\n\n"
        "```\n${a}$ ${} ${ a( }\n```\n\n\\begin{equation}\n${x+1}$\n\\end{equation}\n\nLast ${a}$ $.\n"
    )
    one = _doc(tmp_path, text, VALUES)
    texts, errors = _build(one, fmt)
    assert errors == []
    joined = " ".join(texts)
    assert "${} and ${ a( }" in joined and "5." in joined and "${a}$ ${} ${ a( }" in joined
    assert "Last <a> $." in texts
    assert "${x+1}$ ${{x}}$ ${c}$" in one.md_files_main[0].read_built_file()


class _Source(Filter):
    @attr
    def text(self) -> str:
        return "{{x}} ${ a( } ${b}$"


@both_formats
def test_a_later_pass_does_not_look_at_what_an_earlier_one_left(tmp_path, fmt):
    """Maths stays maths and a value stays a value: in headings, table cells, captions, and late values too."""
    text = """# Set ${{x}}$ of ${ v }

Then ${{x}}$, {{x}}, ${ v }, ${{b}} + {{x}}$ and ${ source.text }.

| c | d | e |
|---|---|---|
| $5 | ${{x}}$ | {{x}} |

: Rows ${{x}}$ {{x}} {#tbl:x}

${ stored }
"""
    one = _doc(tmp_path, text, {**VALUES, "v": "{{a}}"})
    one.add_filter(_Source(name="source"))
    df = pd.DataFrame({"f": ["${ a( } {{x}}"]})
    one.db_manager.add_table(dataframe_to_table_data(key="stored", df=df, caption="Stored"))
    texts, errors = _build(one, fmt)
    assert errors == []
    joined = " ".join(texts)
    assert "Set <x> of {{a}}" in joined
    assert "Then <x>, 7, {{a}}, <b+7> and {{x}} ${ a( } <b>." in joined
    assert "$5" in texts and "<x>" in texts and "7" in texts
    assert "Rows <x> 7" in joined and "${ a( } {{x}}" in texts


def test_the_linter_agrees(tmp_path):
    path = tmp_path / "a.md"
    path.write_text("The set ${a}$, ${}^{14}C$, ${}, \\${ a }, ${ b } and ${ c( }.", encoding="utf-8")
    issues = lint_unresolved_substitutions(md_files=[path], registry=FilterRegistry())
    assert [i.sub.raw for i in issues] == ["${ b }", "${ c( }"]
