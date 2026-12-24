"""The sample documents carry the same content into every export format."""

import functools
import re

import pytest
from exported_content import (
    READERS,
    digest,
    export,
    of_kind,
    printed_pieces,
    same_picture,
    squeezed,
    unprinted,
)

from paradoc import OneDoc

CUBE = "doc1/00-main/images/cube.png"

#: What each document's markdown says, in the blocks of ``exported_content``. In doc1 a doubled
#: backslash makes "\\toc" and "\\appendix" plain text, so its last heading is not an appendix.
#: CUBE stands for the digest of that picture.
CONTENT = {
    "doc1": [
        ("text", r"\toc"),
        ("heading", 1, "1", "A title"),
        ("text", "Some intro text."),
        ("text", "Another text with a reference mid text here"),
        ("figure", "Figure 1.1: A figure of a box!", CUBE),
        ("heading", 2, "1.1", "A subtitle"),
        ("text", "here is a reference to the figure Figure 1.1"),
        ("text", r"\appendix"),
        ("heading", 1, "2", "Is this an appendix"),
        ("text", "Some intro text"),
        ("figure", "Figure 2.1: Another figure of a box!", CUBE),
        ("text", "here is a reference to the figure Figure 2.1"),
        ("footnote", "This is a footmark"),
    ],
    "doc2": [
        ("heading", 1, "1", "Heading Main"),
        ("text", "Some text in the main part of the document"),
        ("heading", 2, "1.1", "Heading Subheader"),
        ("text", "Some more text located in a subsection in the main document"),
        ("heading", 1, "Appendix A", "Appendix Main"),
        ("text", "Here is additional info"),
        ("heading", 2, "A.1", "Appendix Subheading"),
        ("text", "Text under subheading"),
    ],
}
DOCS = list(CONTENT)
STRUCTURED = ["html", "docx", "odt"]  # the formats that keep headings, tables and figures apart

ignores_chap_delim = pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="only pandoc-crossref reads chapDelim; the numbers made by Word fields and LaTeX always have a '.'",
)
# Not strict: remove this mark when the numbering is fixed.
appendix_subheading_restarts = pytest.mark.xfail(
    strict=False,
    raises=AssertionError,
    reason="the composer restarts the numbering at the first 'Appendix X.1' paragraph and sets it to list level 0, "
    "so it is numbered 'Appendix A' instead of 'A.1'",
)


@pytest.fixture(scope="module")
def exported(files_dir, tmp_path_factory):
    """The content of a document in a format, from one export for all tests here."""

    @functools.cache
    def content(doc_name, export_format):
        one = OneDoc(files_dir / doc_name, work_dir=tmp_path_factory.mktemp(f"{doc_name}-{export_format}"))
        return READERS[export_format](export(one, doc_name, export_format))

    return content


def _comparable(blocks):
    """The blocks without heading numbers and with "Figure 1-1" as "Figure 1.1": the numbers have
    tests of their own."""

    def same_delimiter(value):
        return re.sub(r"(Figure \d+)-(\d+)", r"\1.\2", value) if isinstance(value, str) else value

    return [(b[0], b[1], b[3]) if b[0] == "heading" else tuple(map(same_delimiter, b)) for b in blocks]


def _assert_printed(pdf, blocks):
    text = pdf.text
    for _, footnote in of_kind(blocks, "footnote"):
        missing, text = unprinted(text, [footnote])
        assert not missing
    missing, left = unprinted(text, printed_pieces(blocks))
    assert not missing, pdf.text
    assert re.fullmatch(r"\d*", left), left  # page numbers and footnote marks


@pytest.mark.parametrize("export_format", STRUCTURED)
@pytest.mark.parametrize("doc_name", DOCS)
def test_content(files_dir, exported, doc_name, export_format):
    cube = digest((files_dir / CUBE).read_bytes())
    expected = [tuple(cube if value == CUBE else value for value in b) for b in CONTENT[doc_name]]
    assert _comparable(exported(doc_name, export_format)) == _comparable(expected)


@pytest.mark.parametrize("doc_name", DOCS)
def test_pdf_content(files_dir, exported, doc_name):
    pdf = exported(doc_name, "pdf")
    _assert_printed(pdf, CONTENT[doc_name])
    assert len(pdf.pictures) == len(of_kind(CONTENT[doc_name], "figure"))
    assert all(same_picture(picture, files_dir / CUBE) for picture in pdf.pictures)


@pytest.mark.parametrize("export_format", ["docx", "odt", "pdf"])
@pytest.mark.parametrize("doc_name", DOCS)
def test_same_content_as_html(exported, doc_name, export_format):
    html, other = exported(doc_name, "html"), exported(doc_name, export_format)
    if export_format == "pdf":
        numbered = [tuple(re.sub(r"(Figure \d+)-", r"\1.", v) if isinstance(v, str) else v for v in b) for b in html]
        _assert_printed(other, numbered)
        assert len(other.pictures) == len(of_kind(html, "figure"))
    else:
        assert _comparable(other) == _comparable(html)


def _numbers(blocks, appendix_subheadings: bool):
    return [b[2:] for b in of_kind(blocks, "heading") if (b[3] == "Appendix Subheading") == appendix_subheadings]


@pytest.mark.parametrize("export_format", STRUCTURED)
@pytest.mark.parametrize("doc_name", DOCS)
def test_heading_numbers(exported, doc_name, export_format):
    assert _numbers(exported(doc_name, export_format), False) == _numbers(CONTENT[doc_name], False)


@pytest.mark.parametrize("export_format", ["html", "odt", pytest.param("docx", marks=appendix_subheading_restarts)])
def test_appendix_subheading_number(exported, export_format):
    assert _numbers(exported("doc2", export_format), True) == [("A.1", "Appendix Subheading")]


@pytest.mark.parametrize(
    "export_format",
    [
        "html",
        "odt",
        pytest.param("docx", marks=ignores_chap_delim),
        pytest.param("pdf", marks=ignores_chap_delim),
    ],
)
def test_figure_numbers_have_the_delimiter_of_the_metadata(exported, export_format):
    """doc1 sets ``chapDelim: "-"``."""
    content = exported("doc1", export_format)
    text = content.text if export_format == "pdf" else squeezed(" ".join(printed_pieces(content)))
    # Each number twice: in the caption and in the reference.
    assert sorted(re.findall(r"Figure\d\D\d", text)) == ["Figure1-1"] * 2 + ["Figure2-1"] * 2
