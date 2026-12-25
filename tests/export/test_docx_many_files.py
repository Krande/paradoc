"""A DOCX from many files: ids are numbered once, after the last file, and give the document that numbering after each file gave."""

from types import SimpleNamespace

import docx
import pytest

from paradoc.io.word import exporter
from paradoc.io.word.compose.composer import Composer
from paradoc.io.word.compose.utils import xpath


def _document(i: int):
    doc = docx.Document()
    doc.add_heading(f"Chapter {i}", 1)
    for j in range(2):
        p = doc.add_paragraph(f"Text {i}.{j}")
        start = docx.oxml.OxmlElement("w:bookmarkStart")
        start.set(docx.oxml.ns.qn("w:id"), str(j))
        start.set(docx.oxml.ns.qn("w:name"), f"b{i}_{j}")
        end = docx.oxml.OxmlElement("w:bookmarkEnd")
        end.set(docx.oxml.ns.qn("w:id"), str(j))
        p._p.insert(0, start)
        p._p.append(end)
    doc.add_table(2, 2, style="Table Grid" if i % 2 else "Light List")
    return doc


@pytest.mark.parametrize("n", [1, 5])
def test_ids_numbered_once_give_the_same_document(n):
    each, once = Composer(docx.Document()), Composer(docx.Document())
    for i in range(n):
        each.append(_document(i))
        once.append(_document(i), renumber=False)
    once.renumber_ids()

    assert once.doc.element.xml == each.doc.element.xml
    assert once.doc.styles.element.xml == each.doc.styles.element.xml
    ids = [b.get(docx.oxml.ns.qn("w:id")) for b in xpath(once.doc.element.body, ".//w:bookmarkStart")]
    assert len(ids) == 2 * n and len(set(ids)) == len(ids)
    assert {"TableGrid", "LightList"} & once._our_style_ids()


def test_every_file_is_converted_and_an_error_is_raised(monkeypatch, tmp_path):
    done = []

    def convert(source, *args, **kwargs):
        if "bad" in source:
            raise RuntimeError("pandoc failed")
        done.append(source)

    monkeypatch.setattr(exporter.pypandoc, "convert_file", convert)
    monkeypatch.setattr(exporter, "restore_pandoc_bookmark_names", lambda *args: None)

    def report(*names):
        files = [SimpleNamespace(build_file=tmp_path / n, new_file=tmp_path / n, read_built_file=str) for n in names]
        return SimpleNamespace(md_files_main=files[:-1], md_files_app=files[-1:], metadata_file="m.yaml")

    names = [f"{i}.md" for i in range(9)]
    exporter.WordExporter._convert_markdown_files_to_docx(None, report(*names))
    assert sorted(done) == sorted(str(tmp_path / n) for n in names)
    with pytest.raises(RuntimeError, match="pandoc failed"):
        exporter.WordExporter._convert_markdown_files_to_docx(None, report("a.md", "bad.md", "c.md"))
