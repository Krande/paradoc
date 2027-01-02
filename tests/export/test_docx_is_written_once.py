"""The request to update the fields on open is part of the one save, and nothing else in the file differs."""

import warnings
import zipfile

import pytest
from docx import Document
from docx.opc.package import OpcPackage
from docx.opc.packuri import PackURI
from docx.opc.part import Part
from docx.oxml.ns import qn
from PIL import Image

from paradoc import OneDoc
from paradoc.common import MY_DOCX_TMPL, MY_DOCX_TMPL_BLANK
from paradoc.io.word import exporter
from paradoc.io.word.compose.properties import CustomProperties
from paradoc.io.word.utils import request_field_update_on_open

TEXT = """# First

Text with a footnote.[^1] See [@fig:one] and [@tbl:one].

![A picture](one.png){#fig:one}

| A | B |
|---|---|
| 1 | 2 |

: A table {#tbl:one}

$$a = b$$ {#eq:one}

- one
- two

[^1]: The note.
"""


@pytest.fixture
def one(tmp_path):
    for i, folder in enumerate(("00-main", "01-app")):
        (tmp_path / "doc" / folder).mkdir(parents=True)
        text = (
            TEXT
            if i == 0
            else TEXT.replace(":one", ":two")
            .replace("[^1]", "[^2]")
            .replace("A picture", "Another")
            .replace("A table", "More")
        )
        (tmp_path / "doc" / folder / "text.md").write_text(text, encoding="utf-8")
        Image.new("RGB", (40 + i, 30), "red").save(tmp_path / "doc" / folder / "one.png")
    return OneDoc(tmp_path / "doc", work_dir=tmp_path / "work")


@pytest.fixture
def saves(monkeypatch):
    """The files python-docx saves to."""
    paths, save = [], OpcPackage.save

    def noted(self, pkg_file):
        paths.append(str(pkg_file))
        save(self, pkg_file)

    monkeypatch.setattr(OpcPackage, "save", noted)
    return paths


def _with_header(template, path):
    doc = Document(str(template))
    doc.sections[0].header.paragraphs[0].text = f"Header of {path.stem}"
    doc.save(str(path))
    return path


def _parts(path) -> list:
    with zipfile.ZipFile(path) as file:
        return [(info.filename, info.compress_type, file.read(info)) for info in file.infolist()]


def _requests_update(path) -> bool:
    flag = Document(str(path)).settings.element.find(qn("w:updateFields"))
    return flag is not None and flag.get(qn("w:val")) == "true"


@pytest.mark.parametrize("own_templates", [False, True])
def test_every_part_is_as_when_the_saved_file_is_changed(one, tmp_path, monkeypatch, own_templates):
    twice, save = tmp_path / "twice.docx", exporter.WordExporter._save_document

    def save_both_ways(self, composer, *args):
        if self.document_properties:
            CustomProperties(composer.doc).set_properties(self.document_properties)
        composer.save(twice)
        request_field_update_on_open(twice)
        save(self, composer, *args)

    monkeypatch.setattr(exporter.WordExporter, "_save_document", save_both_ways)
    options = {}
    if own_templates:
        options = {
            "main_tmpl": _with_header(MY_DOCX_TMPL, tmp_path / "main.docx"),
            "app_tmpl": _with_header(MY_DOCX_TMPL_BLANK, tmp_path / "app.docx"),
            "document_properties": {"Revision": "3"},
        }
    one.compile("out", export_format="docx", **options)
    out = one.dist_dir / "out.docx"
    parts = _parts(out)
    assert [name for name, *_ in parts] == [name for name, *_ in _parts(twice)]
    assert parts == _parts(twice)
    assert {"word/footnotes.xml", "word/settings.xml", "word/document.xml"} <= {name for name, *_ in parts}
    assert _requests_update(out)


def test_the_file_is_written_once(one, saves):
    one.compile("out", export_format="docx")
    out = one.dist_dir / "out.docx"
    assert saves.count(str(out)) == 1
    assert _requests_update(out)


@pytest.mark.parametrize("updated", [True, False])
def test_with_word_automation_the_request_is_only_there_when_word_fails(one, monkeypatch, updated):
    seen = []

    def docx_update(path):
        seen.append(_requests_update(path))
        return updated

    monkeypatch.setattr(exporter, "docx_update", docx_update)
    one.compile("out", export_format="docx", enable_word_com_automation=True, update_docx_with_com=False)
    assert seen == [False]
    assert _requests_update(one.dist_dir / "out.docx") is not updated


def test_two_parts_of_the_same_name_are_not_both_written(one, monkeypatch):
    fix = exporter.fix_bookmark_ids

    def add_parts(doc):
        fix(doc)
        for blob in (b"<a/>", b"<b/>"):
            part = Part(PackURI("/word/diagrams/data1.xml"), "application/xml", blob, doc.part.package)
            doc.part.relate_to(part, "http://localhost/diagram")

    monkeypatch.setattr(exporter, "fix_bookmark_ids", add_parts)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")  # zipfile's, of the duplicate name in the first save
        one.compile("out", export_format="docx")
    names = [name for name, *_ in _parts(one.dist_dir / "out.docx")]
    assert names.count("word/diagrams/data1.xml") == 1
    assert _requests_update(one.dist_dir / "out.docx")
