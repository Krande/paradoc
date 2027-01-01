"""Regression tests for DOCX equation numbering when pandoc-crossref emits chapter numbers."""

import docx
import pytest

from paradoc import OneDoc
from paradoc.io.word.models import DocXEquationRef

_M_NS = "http://schemas.openxmlformats.org/officeDocument/2006/math"


def _omath_text(paragraph) -> str:
    """Concatenated text of all m:t nodes inside m:oMath elements of a paragraph."""
    parts = []
    for math_elem in paragraph._p.findall(f".//{{{_M_NS}}}oMath"):
        for t in math_elem.findall(f".//{{{_M_NS}}}t"):
            if t.text:
                parts.append(t.text)
    return "".join(parts).strip()


def _equation_paragraphs(doc: docx.Document):
    return [p for p in doc.paragraphs if p._p.findall(f".//{{{_M_NS}}}oMath")]


@pytest.mark.parametrize(
    ("metadata", "expected_appendix_label"),
    [
        ("chapters: true\n", "(Eq. A.1)"),
        ("chapters: true\nsecLabels: alpha A\n", "(Eq. A.1)"),
        ('chapters: true\nchapDelim: "-"\n', "(Eq. A.1)"),
        ("chapters: true\nchaptersDepth: 2\n", "(Eq. A.1)"),
    ],
)
def test_docx_equation_number_not_duplicated_with_chapters(tmp_path, metadata, expected_appendix_label):
    """With chapters: true (and custom chapter labels/delimiters), DOCX prints each equation number once."""
    root = tmp_path / "doc"
    (root / "00-main").mkdir(parents=True)
    (root / "01-app").mkdir(parents=True)
    (root / "metadata.yaml").write_text(metadata, encoding="utf-8")
    (root / "00-main" / "01.md").write_text(
        "# Chapter One\n\n## Section\n\n$$E = m$$ {#eq:e1}\n\n$$f(x) = g(1.1)$$ {#eq:e2}\n",
        encoding="utf-8",
    )
    (root / "01-app" / "01.md").write_text(
        "# First Appendix\n\n## Sub\n\n$$a = b$$ {#eq:a1}\n",
        encoding="utf-8",
    )

    one = OneDoc(root, work_dir=tmp_path / "work")
    one.compile("out", export_format="docx", update_docx_with_com=False)

    doc = docx.Document(one.work_dir / "_dist" / "out.docx")
    eq_paras = _equation_paragraphs(doc)
    assert len(eq_paras) == 3

    assert _omath_text(eq_paras[0]) == "E=m"
    assert eq_paras[0].text.strip() == "(Eq. 1.1)"

    assert _omath_text(eq_paras[1]) == "f(x)=g(1.1)"
    assert eq_paras[1].text.strip() == "(Eq. 1.1)"

    assert _omath_text(eq_paras[2]) == "a=b"
    assert eq_paras[2].text.strip() == expected_appendix_label


@pytest.mark.parametrize("raw_number", ["(1)", "(1.1)", "(A.1)", "(1-1)", "(1.2.1)"])
def test_format_equation_strips_regular_run_chapter_number(raw_number):
    """Fallback removal of pandoc's equation number in a regular w:r handles chapter numbers."""
    doc = docx.Document()
    para = doc.add_paragraph()
    para.add_run(raw_number)

    ref = DocXEquationRef(semantic_id="e1", docx_equation=para)
    ref.format_equation(is_appendix=False, restart_caption_numbering=False)

    assert raw_number not in para.text
    assert para.text.strip() == "(Eq. 1.1)"
