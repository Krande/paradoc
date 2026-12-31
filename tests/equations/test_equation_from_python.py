"""Equations built from Python functions read the AST and reject statements that cannot be printed."""

import re
import unicodedata
import zipfile
from xml.etree import ElementTree as ET

import pytest
from lxml import html

from paradoc import Equation, OneDoc


def _deflection_and_stress(M, W):
    deflection = M / W
    stress = M * W
    return deflection, stress


def _quoted_comments(a):
    b = a * 2  # "effective" width
    c = b + 1  # 5" clearance
    d = c * 3
    return d


# fmt: off
def _single_double_quoted_docstring(a, b):
    "Sum of two terms"
    total = a + b
    return total


def _single_apostrophe_docstring(a, b):
    'Difference of two terms'
    diff = a - b
    return diff


def _triple_single_quoted_docstring(a, b):
    '''
    Product of two terms, mentioning "quotes", def and return.
    '''
    prod = a * b
    return prod


def _multiline_and_annotated(a: float, b: "float") -> "float":
    first: float = (
        a
        + b
    )
    second = (
        first
        * 2
    )
    return second
# fmt: on


def _with_if(a, b):
    y = a + b
    if a > 0:
        y = a - b
    return y


def _with_loop(n):
    total = 0
    for i in range(n):
        total = total + i
    return total


def _with_aug_assign(a):
    y = a
    y += 1
    return y


def _with_chained_assign(a, b):
    x = y = a + b
    return x, y


def _with_tuple_unpack(a, b):
    x, y = a, b
    return x + y


def _with_unprintable_expr(items):
    first = items[0]
    return first


def _with_keyword_call(a, b):
    y = round(a + b, ndigits=2)
    return y


def _without_assignments(a, b):
    """Returns directly without an assignment."""
    return a + b


def test_variable_names_containing_def_or_return_are_printed():
    latex = Equation("beam", _deflection_and_stress).to_latex()
    assert latex == "$$deflection=\\frac{M}{W}$$\n$$stress=M W$$\n{#eq:beam}"


def test_quotes_in_comments_keep_the_line_and_following_lines():
    latex = Equation("clear", _quoted_comments).to_latex()
    assert latex == "$$b=2a$$\n$$c=b+1$$\n$$d=3c$$\n{#eq:clear}"


@pytest.mark.parametrize(
    ("func", "expected"),
    [
        (_single_double_quoted_docstring, "$$total=a+b$$\n{#eq:doc}"),
        (_single_apostrophe_docstring, "$$diff=a-b$$\n{#eq:doc}"),
        (_triple_single_quoted_docstring, "$$prod=a b$$\n{#eq:doc}"),
    ],
)
def test_docstrings_of_any_quote_style_are_skipped(func, expected):
    latex = Equation("doc", func).to_latex()
    assert latex == expected
    assert "\\texttt" not in latex


def test_multiline_and_annotated_assignments_are_printed():
    latex = Equation("multi", _multiline_and_annotated).to_latex()
    assert latex == "$$first=a+b$$\n$$second=2first$$\n{#eq:multi}"


@pytest.mark.parametrize(
    ("func", "line_offset"),
    [
        (_with_if, 2),
        (_with_loop, 2),
        (_with_aug_assign, 2),
        (_with_chained_assign, 1),
        (_with_tuple_unpack, 1),
        (_with_unprintable_expr, 1),
        (_with_keyword_call, 1),
        (_without_assignments, 0),
    ],
)
def test_unprintable_statements_raise_with_function_and_line(func, line_offset):
    expected_line = func.__code__.co_firstlineno + line_offset
    with pytest.raises(ValueError) as exc_info:
        Equation("bad", func).to_latex()
    msg = str(exc_info.value)
    assert func.__name__ in msg
    assert f"line {expected_line}" in msg


def test_non_def_callables_raise_with_name():
    fn = lambda a, b: a + b  # noqa: E731
    with pytest.raises(ValueError) as exc_info:
        Equation("lam", fn).to_latex()
    assert "<lambda>" in str(exc_info.value)

    with pytest.raises(ValueError) as exc_info_builtin:
        Equation("builtin", abs).to_latex()
    assert "abs" in str(exc_info_builtin.value)


def _docx_math_text(docx_path) -> str:
    ns = {"m": "http://schemas.openxmlformats.org/officeDocument/2006/math"}
    with zipfile.ZipFile(docx_path) as zf:
        root = ET.fromstring(zf.read("word/document.xml"))
    return "".join(t.text or "" for t in root.findall(".//m:t", ns))


def _html_visible_text(html_path) -> str:
    root = html.parse(str(html_path), html.HTMLParser(encoding="utf-8")).getroot()
    for source in root.xpath("//math//annotation"):
        source.drop_tree()
    content = root.xpath('//div[@class="content"]')[0]
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", content.text_content()))


def test_compile_exports_all_lines_and_rejects_conditional_equations(tmp_path):
    doc_dir = tmp_path / "doc"
    (doc_dir / "00-main").mkdir(parents=True)
    (doc_dir / "00-main" / "main.md").write_text(
        "# Calculations\n\n${ beam }\n\n${ clear }\n\n${ doc }\n",
        encoding="utf-8",
    )

    one = OneDoc(doc_dir, work_dir=tmp_path / "work")
    one.add_equation("beam", _deflection_and_stress)
    one.add_equation("clear", _quoted_comments)
    one.add_equation("doc", _triple_single_quoted_docstring)

    one.compile("out", export_format="html")
    html_raw = (one.dist_dir / "out.html").read_text(encoding="utf-8")
    html_visible = _html_visible_text(one.dist_dir / "out.html")
    for token in ("deflection", "stress", "b=2a", "c=b+1", "d=3c", "prod=ab"):
        assert token in html_visible
    assert "Productoftwoterms" not in html_visible
    assert "\\texttt" not in html_raw

    one.compile("out", export_format="docx", update_docx_with_com=False)
    math_text = _docx_math_text(one.dist_dir / "out.docx")
    for token in ("deflection", "stress", "b=2a", "c=b+1", "d=3c", "prod=ab"):
        assert token in math_text.replace(" ", "")

    bad_dir = tmp_path / "bad_doc"
    (bad_dir / "00-main").mkdir(parents=True)
    (bad_dir / "00-main" / "main.md").write_text("# Bad\n\n${ cond }\n", encoding="utf-8")
    bad = OneDoc(bad_dir, work_dir=tmp_path / "bad_work")
    bad.add_equation("cond", _with_if)
    expected_line = _with_if.__code__.co_firstlineno + 2
    with pytest.raises(ValueError) as exc_info:
        bad.compile("out", export_format="html")
    assert "_with_if" in str(exc_info.value)
    assert f"line {expected_line}" in str(exc_info.value)
