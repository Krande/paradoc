"""The shipped Word templates, and a document exported with them, name no person and no organisation: no
sensitivity label, author, company, comment author or path of a template.

What is found is told by its kind only, without the value, so that a failing test doesn't print it."""

import re
import zipfile

import pytest
from docx import Document
from docx.oxml import parse_xml
from docx.oxml.ns import nsdecls
from lxml import etree

from paradoc import MY_DOCX_TMPL, MY_DOCX_TMPL_BLANK, OneDoc
from paradoc.io.word.compose.properties import CustomProperties

OFFICE = "http://schemas.openxmlformats.org/officeDocument/2006"
PACKAGE = "http://schemas.openxmlformats.org/package/2006"
WORD = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"

#: An export has the template's own; neither paradoc nor python-docx or pandoc adds a value, so none is allowed.
NAMING_PROPERTIES = {
    f"{PACKAGE}/metadata/core-properties": {"creator", "lastModifiedBy"},
    f"{OFFICE}/extended-properties": {"Company", "Manager", "HyperlinkBase"},
}


def personal_data(docx) -> list[str]:
    """What a .docx says about a person or an organisation, as "part: kind". Every part is read, and known
    by its root element, since only the relationships fix a part's name."""
    found = []
    with zipfile.ZipFile(docx) as package:
        for part in package.namelist():
            if part.endswith((".xml", ".rels")):
                root = etree.fromstring(package.read(part))
                found += [f"{part}: {kind}" for kind in _kinds(root)]
    return found


def _kinds(root):
    root_name = etree.QName(root)
    if root_name.namespace == f"{OFFICE}/custom-properties":
        for prop in root:
            name = prop.get("name")
            yield "label property" if name.upper().startswith("MSIP") else f"custom property {name}"
    for el in root.iter(etree.Element):
        tag = etree.QName(el)
        text = (el.text or "").strip()
        if text and tag.localname in NAMING_PROPERTIES.get(root_name.namespace, ()):
            yield tag.localname
        if root_name.namespace == f"{OFFICE}/extended-properties" and tag.localname == "Template":
            if re.search(r"[\\/]", text):
                yield "template path"
        if tag.localname == "Relationship" and el.get("Type", "").endswith("/attachedTemplate"):
            yield "attached template"
        if root_name.namespace == f"{OFFICE}/custom-properties":
            continue
        for attribute, value in el.attrib.items():
            # A drawing's name or alt text, a VML shape's id: the label's text box has its marker in them.
            if re.search(r"\bMSIP", value, re.IGNORECASE):
                yield f"label marker in {tag.localname}/{etree.QName(attribute).localname}"
            # Of a comment, a tracked change or an entry of the people part.
            if etree.QName(attribute).localname == "author" and value.strip():
                yield f"author of {tag.localname}"


@pytest.mark.parametrize("template", [MY_DOCX_TMPL, MY_DOCX_TMPL_BLANK], ids=lambda path: path.stem)
def test_shipped_template_names_nobody(template):
    assert personal_data(template) == []


def _export(tmp_path, **options):
    """A document with a main part and an appendix, so that both templates are used."""
    src = tmp_path / "doc"
    for folder, title in (("00-main", "Introduction"), ("01-app", "Details")):
        (src / folder).mkdir(parents=True)
        (src / folder / "text.md").write_text(
            f"# {title}\n\nText.\n\n| A | B |\n|---|---|\n| 1 | 2 |\n\nTable: {title} {{#tbl:{folder}}}\n",
            encoding="utf-8",
        )
    one = OneDoc(src, work_dir=tmp_path / "work")
    one.compile("report", export_format="docx", update_docx_with_com=False, **options)
    out = one.dist_dir / "report.docx"
    text = [p.text for p in Document(str(out)).paragraphs]
    assert "Introduction" in text and "Details" in text
    return out


def test_export_names_nobody(tmp_path):
    assert personal_data(_export(tmp_path)) == []


def test_export_has_only_the_custom_properties_it_is_given(tmp_path):
    out = _export(tmp_path, document_properties={"Revision": "B"})
    assert personal_data(out) == ["docProps/custom.xml: custom property Revision"]


def test_label_of_a_template_of_ones_own_stays(tmp_path):
    doc = Document(str(MY_DOCX_TMPL))
    CustomProperties(doc)["MSIP_Label_example_Name"] = "Example"
    footer = doc.sections[0].footer.paragraphs[0]
    footer._p.append(parse_xml(f"<w:r {nsdecls('w')}>{VML_BOX}</w:r>"))
    template = tmp_path / "own.docx"
    doc.save(str(template))
    in_template = personal_data(template)
    assert len(in_template) == 2
    assert sorted(personal_data(_export(tmp_path, main_tmpl=template))) == sorted(in_template)


VML_BOX = '<w:pict><v:shape xmlns:v="urn:schemas-microsoft-com:vml" id="MSIPCMexample"/></w:pict>'
DRAWING = (
    '<w:drawing><wp:inline xmlns:wp="http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing">'
    '<wp:docPr id="1" {}/></wp:inline></w:drawing>'
)


def _word(root, inner):
    return f'<w:{root} xmlns:w="{WORD}">{inner}</w:{root}>'


def _core(inner):
    return (
        f'<cp:coreProperties xmlns:cp="{PACKAGE}/metadata/core-properties" '
        f'xmlns:dc="http://purl.org/dc/elements/1.1/">{inner}</cp:coreProperties>'
    )


def _app(inner):
    return f'<Properties xmlns="{OFFICE}/extended-properties">{inner}</Properties>'


def _custom(name):
    return f'<Properties xmlns="{OFFICE}/custom-properties"><property name="{name}"/></Properties>'


def _relationship(kind, target):
    return (
        f'<Relationships xmlns="{PACKAGE}/relationships">'
        f'<Relationship Id="rId1" Type="{OFFICE}/relationships/{kind}" Target="{target}"/></Relationships>'
    )


def _docx(path, part, xml):
    with zipfile.ZipFile(path, "w") as package:
        package.writestr("word/document.xml", _word("document", "<w:body/>"))
        package.writestr(part, xml)
    return path


@pytest.mark.parametrize(
    "part, xml, kind",
    [
        ("docProps/custom.xml", _custom("MSIP_Label_example_Enabled"), "label property"),
        ("docProps/custom.xml", _custom("Example"), "custom property Example"),
        ("word/footer1.xml", _word("ftr", VML_BOX), "label marker in shape/id"),
        ("word/header1.xml", _word("hdr", DRAWING.format('name="MSIPCMexample"')), "label marker in docPr/name"),
        ("word/body.xml", _word("document", DRAWING.format('descr="MSIPCMexample"')), "label marker in docPr/descr"),
        ("docProps/core.xml", _core("<dc:creator>Example</dc:creator>"), "creator"),
        ("docProps/core.xml", _core("<cp:lastModifiedBy>Example</cp:lastModifiedBy>"), "lastModifiedBy"),
        ("docProps/app.xml", _app("<Company>Example</Company>"), "Company"),
        ("docProps/app.xml", _app("<Manager>Example</Manager>"), "Manager"),
        ("docProps/app.xml", _app("<HyperlinkBase>https://example.com</HyperlinkBase>"), "HyperlinkBase"),
        ("docProps/app.xml", _app("<Template>C:\\example\\a.dotx</Template>"), "template path"),
        ("word/comments.xml", _word("comments", '<w:comment w:id="0" w:author="Example"/>'), "author of comment"),
        (
            "word/_rels/settings.xml.rels",
            _relationship("attachedTemplate", "file:///C:/example/a.dotx"),
            "attached template",
        ),
    ],
)
def test_each_kind_is_found(tmp_path, part, xml, kind):
    assert personal_data(_docx(tmp_path / "a.docx", part, xml)) == [f"{part}: {kind}"]


@pytest.mark.parametrize(
    "part, xml",
    [
        ("docProps/core.xml", _core("<dc:creator></dc:creator><cp:lastModifiedBy/>")),
        ("docProps/app.xml", _app("<Template>Normal.dotm</Template><Company></Company>")),
        ("word/_rels/document.xml.rels", _relationship("footer", "footer1.xml")),
        ("word/footer1.xml", _word("ftr", DRAWING.format('name="Picture 1" descr="A cube"'))),
    ],
)
def test_empty_and_neutral_values_are_not_found(tmp_path, part, xml):
    assert personal_data(_docx(tmp_path / "a.docx", part, xml)) == []
