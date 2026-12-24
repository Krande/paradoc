"""References that pandoc wrote as plain text become fields; all other text stays as pandoc wrote it.

A document without reference links is searched for "Figure 1", "Table 2" and "Eq. 3" instead.
"""

import re

import pytest
from docx import Document
from docx.oxml.ns import qn

from paradoc import OneDoc

FIGURES = "![First](image.png){#fig:first}\n\n![Second](image.png){#fig:second}\n"


@pytest.fixture
def build(tmp_path, files_dir):
    """Export markdown to DOCX; returns pandoc's own file for it and the finished document."""

    def _build(text: str, link_references: bool = True, **kwargs):
        folder = tmp_path / "doc" / "00-main"
        folder.mkdir(parents=True)
        (folder / "image.png").write_bytes((files_dir / "doc_lorum/01-app/images/qc1.png").read_bytes())
        (folder / "content.md").write_text(f"# One\n\n{text}", encoding="utf-8")
        (tmp_path / "doc" / "metadata.yaml").write_text(
            f"linkReferences: {str(link_references).lower()}\nnameInLink: true\n"
            'figPrefix: "Figure"\ntblPrefix: "Table"\neqnPrefix: "Eq."\n',
            encoding="utf-8",
        )
        one = OneDoc(tmp_path / "doc", work_dir=tmp_path / "work", **kwargs)
        one.compile("doc", export_format="docx", update_docx_with_com=False)
        return Document(str(one.md_files_main[0].new_file)), Document(str(one.dist_dir / "doc.docx"))

    return _build


def _pieces(doc, start: str):
    """(text, bold, character style, link target) of each run in the paragraph beginning with ``start``."""
    paragraph = next(p for p in doc.paragraphs if p.text.startswith(start))
    pieces = []
    for item in paragraph.iter_inner_content():
        link = None if not hasattr(item, "runs") else item.address
        for run in getattr(item, "runs", [item]):
            if run.text:
                pieces.append((run.text, run.bold, run.style.name, link))
    return pieces


def _targets(doc, start: str):
    """The caption text each REF field in a paragraph points at."""
    captions = {}
    for p in doc.paragraphs:
        for bookmark in p._p.iter(qn("w:bookmarkStart")):
            captions[bookmark.get(qn("w:name"))] = p.text.rsplit(": ", 1)[-1]
    paragraph = next(p for p in doc.paragraphs if p.text.startswith(start))
    instructions = "".join(el.text for el in paragraph._p.iter(qn("w:instrText")))
    return [captions[name] for name in re.findall(r"REF (\S+)", instructions)]


@pytest.mark.parametrize(
    "text",
    ["`<!-- figure -->`", "figure 7", "table -- 7", "equation --x", "[figure 1](https://example.com/b)"],
    ids=["dashes-in-code", "no-such-figure", "dashes-after-table", "dashes-after-equation", "in-a-link"],
)
def test_text_that_is_no_reference_is_not_touched(build, text):
    paragraph = f"Start **bold** and `code` and [link](https://example.com/a) and {text} end.\n"
    items = f"{FIGURES}\n| a |\n|---|\n| 1 |\n\nTable: Values {{#tbl:values}}\n\n$$a = b$$ {{#eq:one}}\n"
    before, after = build(f"{paragraph}\n{items}")

    assert _pieces(after, "Start") == _pieces(before, "Start")
    assert _targets(after, "Start") == []


@pytest.mark.parametrize("chapter_numbering", [True, False], ids=["chapters", "running"])
def test_plain_text_reference_becomes_a_field_and_the_rest_keeps_its_formatting(build, chapter_numbering):
    paragraph = "Start **bold** [link](https://example.com/a), @fig:first, figure 7, `code` $x$ and @fig:second.\n"
    before, after = build(f"{paragraph}\n{FIGURES}", link_references=False, chapter_numbering=chapter_numbering)

    assert _targets(after, "Start") == ["First", "Second"]
    pieces = _pieces(after, "Start")
    kept = [p for p in _pieces(before, "Start") if p[1] or p[3] or p[2] != "Default Paragraph Font"]
    assert len(kept) == 3 and [p for p in pieces if p in kept] == kept
    text = "".join(p[0] for p in pieces)
    assert re.fullmatch(r"Start bold link, Figure 1.1, figure 7, code  and Figure 1.1\.", text), text
    # The formula is still between the code and the last reference.
    p = next(p for p in after.paragraphs if p.text.startswith("Start"))._p
    order = [el.tag.rsplit("}")[-1] if el.tag != qn("w:t") else el.text for el in p.iter(qn("w:t"), qn("m:oMath"))]
    assert order.index("code") < order.index("oMath") < len(order) - 1


def test_plain_text_references_to_a_table_and_an_equation(build):
    items = "| a |\n|---|\n| 1 |\n\nTable: Values {#tbl:values}\n\n$$a = b$$ {#eq:one}\n"
    _, after = build(f"Start @tbl:values and @eq:one.\n\n{items}", link_references=False)

    assert len(_targets(after, "Start")) == 2
    assert _targets(after, "Start")[0] == "Values"
    assert next(p.text for p in after.paragraphs if p.text.startswith("Start")).endswith(".")
