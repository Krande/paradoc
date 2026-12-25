import functools
import re
import sys

import pytest
from exported_content import READERS, assert_printed, assert_same, export, of_kind

from paradoc import OneDoc
from paradoc.utils import make_df


def my_calc_example_1(a, b):
    """A calculation with doc stub"""
    V_x = a + 1 * (0.3 + a * b) ** 2
    return V_x


def my_calc_example_2(a, b):
    """
    A calculation with a longer doc stub
    """
    V_n = a + 1 * (0.16 + a * b) ** 2
    V_x = V_n * 0.98
    return V_x


CODE = '''def my_calc_example_1(a, b):
    """A calculation with doc stub"""
    V_x = a + 1 * (0.3 + a * b) ** 2
    return V_x'''

CONTENT = [
    ("heading", 1, "1", "A List of functions"),
    ("text", "Here are two basic function eq. 1.1 and eq. 1.2."),
    ("code", CODE),
    ("equation", "V_x=a+1(0.3+ab)^2", "1.1"),
    ("text", "And here is a small edit of that function"),
    ("equation", "V_n=a+1(0.16+ab)^2", ""),
    ("equation", "V_x=0.98V_n", "1.2"),
    ("heading", 1, "Appendix A", "Results in tabular form"),
    ("text", "Here are some tables created by running the equations in for loops"),
    ("heading", 2, "A.1", "Equation 1"),
    ("text", "The results from equation eq. 1.1 is presented in table Table A.1 below."),
    (
        "table",
        "Table A.1: Results from Equation my_equation",
        (("a", "b", "V_x"), ("0", "0", "0.09"), ("1", "1", "2.69"), ("2", "1", "7.29"), ("2", "2", "20.49")),
    ),
    ("heading", 2, "A.2", "Equation 2"),
    ("text", "The results from equation eq. 1.2 is presented in table Table A.2 below."),
    (
        "table",
        "Table A.2: Results from Equation my_equation_2",
        (
            ("a", "b", "V_x"),
            ("0", "0", "0.025088"),
            ("1", "1", "2.29869"),
            ("2", "1", "6.53229"),
            ("2", "2", "18.9195"),
        ),
    ),
]


@pytest.fixture(scope="module")
def exported(files_dir, tmp_path_factory):
    """The content of the document in a format, from one export for all tests here."""

    @functools.cache
    def content(export_format):
        inputs = [(0, 0), (1, 1), (2, 1), (2, 2)]
        df1 = make_df(inputs, ("a", "b", "V_x"), my_calc_example_1)
        df2 = make_df(inputs, ("a", "b", "V_x"), my_calc_example_2)

        one = OneDoc(files_dir / "doc_math", work_dir=tmp_path_factory.mktemp(f"doc_math-{export_format}"))

        one.add_equation("my_equation_1", my_calc_example_1, include_python_code=True)
        one.add_equation("my_equation_2", my_calc_example_2)

        one.add_table("results", df1, "Results from Equation my_equation")
        one.add_table("results_2", df2, "Results from Equation my_equation_2")

        return READERS[export_format](export(one, "MathDoc", export_format))

    return content


def _comparable(blocks):
    """The blocks without heading numbers, the numbers of referenced equations and empty lines in
    code, which have tests of their own. An unresolved reference reads "eq. ¿eq:key?"."""
    out = []
    for block in blocks:
        if block[0] == "heading":
            block = ("heading", block[1], block[3])
        elif block[0] == "text":
            block = ("text", re.sub(r"eq\. (\d+\.\d+|¿.*?\?)", "eq. #", block[1], flags=re.IGNORECASE))
        elif block[0] == "code":
            block = ("code", re.sub(r"\n+", "\n", block[1]))
        out.append(block)
    return out


@pytest.mark.parametrize("export_format", ["docx", "odt", "html"])
def test_math_content(exported, export_format):
    assert_same(_comparable(exported(export_format)), _comparable(CONTENT))


@pytest.mark.parametrize(
    "export_format",
    [
        "docx",
        "odt",
        pytest.param(
            "html",
            marks=pytest.mark.xfail(
                sys.platform == "win32",
                strict=True,
                raises=AssertionError,
                reason="pandoc's output has CRLF line ends on Windows, and writing it to a file in text mode makes "
                "them CR CR LF, which shows an empty line after every line of code",
            ),
        ),
    ],
)
def test_code_lines(exported, export_format):
    assert_same(of_kind(exported(export_format), "code"), [("code", CODE)])


def test_math_pdf(exported):
    assert_printed(exported("pdf").text, CONTENT)


def _sentences_with_equation_references(blocks, table: bool):
    # Word repeats the equation's own label, "Eq. 1.1"; the other formats write "eq. 1.1".
    texts = [text.replace("Eq.", "eq.") for _, text in of_kind(blocks, "text")]
    return [t for t in texts if "eq. " in t and ("Table" in t) == table]


@pytest.mark.parametrize("export_format", ["docx", "odt", "html"])
def test_equation_references_in_the_main_part(exported, export_format):
    expected = ["Here are two basic function eq. 1.1 and eq. 1.2."]
    assert_same(_sentences_with_equation_references(exported(export_format), table=False), expected)


@pytest.mark.parametrize(
    "export_format",
    [
        "odt",
        "html",
        pytest.param(
            "docx",
            marks=pytest.mark.xfail(
                strict=True,
                raises=AssertionError,
                reason="the appendix is converted apart from the main part, so pandoc-crossref does not know the "
                "equations there and prints '¿eq:my_equation_1?'",
            ),
        ),
    ],
)
def test_equation_references_from_the_appendix_to_the_main_part(exported, export_format):
    expected = [
        "The results from equation eq. 1.1 is presented in table Table A.1 below.",
        "The results from equation eq. 1.2 is presented in table Table A.2 below.",
    ]
    assert_same(_sentences_with_equation_references(exported(export_format), table=True), expected)


@pytest.mark.parametrize(
    "export_format",
    [
        "odt",
        "html",
        pytest.param(
            "docx",
            marks=pytest.mark.xfail(
                strict=False,  # remove this mark when the numbering is fixed
                raises=AssertionError,
                reason="the composer restarts the numbering at the first 'Appendix X.1' paragraph and sets it to "
                "list level 0, so the headings are numbered 'Appendix A' and 'A.1'",
            ),
        ),
    ],
)
def test_appendix_subheading_numbers(exported, export_format):
    headings = [b[2:] for b in of_kind(exported(export_format), "heading") if b[1] == 2]
    assert_same(headings, [("A.1", "Equation 1"), ("A.2", "Equation 2")])


@pytest.mark.parametrize("export_format", ["docx", "odt", "html"])
def test_top_level_heading_numbers(exported, export_format):
    headings = [b[2:] for b in of_kind(exported(export_format), "heading") if b[1] == 1]
    assert_same(headings, [("1", "A List of functions"), ("Appendix A", "Results in tabular form")])
