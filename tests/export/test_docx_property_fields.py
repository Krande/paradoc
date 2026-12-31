"""DOCPROPERTY fields of a DOCX template are filled in however their instruction is written, and the build
names those it leaves alone."""

import logging
import zipfile
from datetime import datetime
from xml.sax.saxutils import escape, quoteattr

import pytest
from docx import Document
from docx.oxml import parse_xml
from docx.oxml.ns import nsdecls, qn
from lxml import etree

from paradoc import MY_DOCX_TMPL, MY_DOCX_TMPL_BLANK, OneDoc
from paradoc.io.word.compose.properties import (
    ComplexField,
    CustomProperties,
    SimpleField,
)

GIVEN = {"Rev": "b2 draft", "Doc No": "EX-001", "Issued": datetime(2026, 5, 1)}

# instruction -> the text the field shows
FORMS = {
    r" DOCPROPERTY  Rev  \* MERGEFORMAT ": "b2 draft",
    r" DOCPROPERTY Rev ": "b2 draft",
    r'DOCPROPERTY "Rev"': "b2 draft",
    r'DOCPROPERTY"Rev"': "b2 draft",
    r' DOCPROPERTY "Doc No" ': "EX-001",
    r" DOCPROPERTY REV ": "b2 draft",
    r' DOCPROPERTY Issued \@ "yyyy" ': "2026",
    r' DOCPROPERTY Issued \* MERGEFORMAT \@"d MMMM yyyy"': "1 May 2026",
    r' DOCPROPERTY Issued \@ "d MMMM" \* Upper ': "1 MAY",
    r" DOCPROPERTY Issued ": "05/01/2026",
    r" DOCPROPERTY Rev \* CHARFORMAT ": "b2 draft",
    r" DOCPROPERTY Rev \* Upper \* MERGEFORMAT ": "B2 DRAFT",
    r" DOCPROPERTY Rev \*MERGEFORMAT\*UPPER": "B2 DRAFT",
    r' DOCPROPERTY "Doc No" \* Lower ': "ex-001",
    r" DOCPROPERTY Rev \* FirstCap ": "B2 draft",
    r" DOCPROPERTY Rev \* Caps ": "B2 Draft",
    r" docproperty Rev \* mergeformat ": "b2 draft",
    "\tDOCPROPERTY \t Rev   \\*   MERGEFORMAT\t": "b2 draft",
    r" DOCPROPERTY Missing ": "OLD",
    r" DOCPROPERTY Rev \# 0.00 ": "OLD",
}
PLACES = (
    "header",
    "first_page_header",
    "even_page_header",
    "footer",
    "first_page_footer",
    "even_page_footer",
    "body",
    "table",
    "text box",
    "appendix",
)


def _run(inner: str) -> str:
    return f"<w:r>{inner}</w:r>"


def _char(kind: str) -> str:
    return f'<w:fldChar w:fldCharType="{kind}"/>'


def _instr(text: str) -> str:
    return f'<w:instrText xml:space="preserve">{escape(text)}</w:instrText>'


def _simple(instr: str) -> str:
    return f"<w:fldSimple w:instr={quoteattr(instr)}>{_run('<w:t>OLD</w:t>')}</w:fldSimple>"


def _complex(*instr: str) -> str:
    runs = [_char("begin"), *map(_instr, instr), _char("separate"), "<w:t>OLD</w:t>", _char("end")]
    return "".join(map(_run, runs))


def _split(instr: str) -> str:
    """The instruction in three runs, cut inside the word DOCPROPERTY and in the middle of the rest."""
    return _complex(instr[:5], instr[5:15], instr[15:])


KINDS = {"simple": _simple, "complex": _complex, "split": _split}


def _paragraph(inner: str) -> str:
    return f"<w:p {nsdecls('w')}>{inner}</w:p>"


def _labelled(place: str) -> list[str]:
    """A paragraph for each form and kind of field, which starts with a label to find it by."""
    return [
        _paragraph(_run(f"<w:t>{place}|{kind}|{number}|</w:t>") + field(form))
        for number, form in enumerate(FORMS)
        for kind, field in KINDS.items()
    ]


def _table(paragraphs: list[str]) -> str:
    return (
        f"<w:tbl {nsdecls('w')}><w:tblPr/><w:tblGrid><w:gridCol/></w:tblGrid>"
        f"<w:tr><w:tc>{''.join(paragraphs)}</w:tc></w:tr></w:tbl>"
    )


def _text_box(paragraphs: list[str]) -> str:
    return _paragraph(
        '<w:r><w:pict><v:shape xmlns:v="urn:schemas-microsoft-com:vml"><v:textbox>'
        f"<w:txbxContent>{''.join(paragraphs)}</w:txbxContent></v:textbox></v:shape></w:pict></w:r>"
    )


def _build(tmp_path, properties, main=(), appendix=(), declared=(), margins=(), text="Text.", metadata=""):
    """Export a small document. ``main`` and ``appendix`` are put into the templates' bodies, ``margins``
    (``{name of the header or footer: elements}``) into the main one's headers and footers, and ``declared``
    are custom properties of the appendix template's own. ``text`` is the Markdown of both parts."""
    template = Document(str(MY_DOCX_TMPL))
    section = template.sections[0]
    section.different_first_page_header_footer = True
    for name, elements in dict(margins).items():
        getattr(section, name).is_linked_to_previous = False
        getattr(section, name)._element.extend([parse_xml(xml) for xml in elements])
    for position, xml in enumerate(main):
        template.element.body.insert(position, parse_xml(xml))
    template.save(str(tmp_path / "main.docx"))

    template = Document(str(MY_DOCX_TMPL_BLANK))
    for position, xml in enumerate(appendix):
        template.element.body.insert(position, parse_xml(xml))
    CustomProperties(template).set_properties(dict(declared))
    template.save(str(tmp_path / "appendix.docx"))

    src = tmp_path / "doc"
    for folder in ("00-main", "01-app"):
        (src / folder).mkdir(parents=True)
        (src / folder / "01-text.md").write_text(f"# Heading\n\n{text}\n", encoding="utf-8")
    (src / "metadata.yaml").write_text(metadata, encoding="utf-8")
    one = OneDoc(src, work_dir=tmp_path / "work")
    one.compile(
        "report",
        export_format="docx",
        update_docx_with_com=False,
        main_tmpl=tmp_path / "main.docx",
        app_tmpl=tmp_path / "appendix.docx",
        document_properties=properties,
    )
    return one.dist_dir / "report.docx"


def _paragraphs(path) -> list:
    """``(shown text, instruction)`` of every paragraph of the document, its headers and its footers."""
    found = []
    with zipfile.ZipFile(path) as archive:
        for name in archive.namelist():
            if name.startswith(("word/document", "word/header", "word/footer")) and name.endswith(".xml"):
                for paragraph in etree.fromstring(archive.read(name)).iter(qn("w:p")):
                    own = [n for n in paragraph.iter() if next(n.iterancestors(qn("w:p")), None) is paragraph]
                    shown = "".join(n.text or "" for n in own if n.tag == qn("w:t"))
                    instr = "".join(n.text or "" for n in own if n.tag == qn("w:instrText"))
                    instr += "".join(n.get(qn("w:instr")) for n in own if n.tag == qn("w:fldSimple"))
                    found.append((shown, instr))
    return found


@pytest.fixture
def warnings(caplog, monkeypatch):
    """The texts of the warnings about property fields."""
    monkeypatch.setattr(logging.getLogger("paradoc"), "propagate", True)
    return lambda: [r.getMessage() for r in caplog.records if r.levelname == "WARNING" and "DOCPROPERTY" in r.message]


@pytest.fixture(scope="module")
def exported(tmp_path_factory):
    """``{(place, kind, number of the form): (shown text, instruction)}``"""
    path = _build(
        tmp_path_factory.mktemp("fields"),
        GIVEN,
        main=[*_labelled("body"), _table(_labelled("table")), _text_box(_labelled("text box"))],
        appendix=_labelled("appendix"),
        declared={"Rev": "own"},  # a template usually has the properties its fields show
        margins={place: _labelled(place) for place in PLACES if place.endswith(("header", "footer"))},
    )
    found = {}
    for shown, instr in _paragraphs(path):
        if shown.count("|") == 3:
            place, kind, number, text = shown.split("|")
            assert (place, kind, int(number)) not in found
            found[place, kind, int(number)] = text, instr
    return found


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("place", PLACES)
@pytest.mark.parametrize("number", range(len(FORMS)), ids=[form.strip() for form in FORMS])
def test_a_field_is_filled_in_and_stays_a_field(exported, number, place, kind):
    form, expected = list(FORMS.items())[number]
    shown, instr = exported[place, kind, number]
    assert shown == expected
    assert instr.split() == form.split()


def test_fields_left_alone_are_named_once_for_each_reason(tmp_path, warnings):
    fields = [r"DOCPROPERTY Missing", r"DOCPROPERTY MISSING \* Upper", r"DOCPROPERTY Rev \# 0.00 \* Roman"]
    paragraphs = [_paragraph(field(instr)) for instr in fields for field in (_simple, _complex)]
    _build(tmp_path, GIVEN, main=paragraphs, margins={"header": paragraphs, "first_page_header": paragraphs})
    assert sorted(warnings()) == [
        "[WordExporter] DOCPROPERTY field 'Missing' (header, body) keeps its text: no property of this name was given",
        "[WordExporter] DOCPROPERTY field 'Rev' (header, body) keeps its text: "
        r"paradoc doesn't know its switch \# 0.00 \* Roman",
    ]


def test_a_field_on_a_property_of_the_appendix_template_alone_is_named(tmp_path, warnings):
    field = _paragraph(_complex(r"DOCPROPERTY Other \* MERGEFORMAT"))
    path = _build(tmp_path, GIVEN, appendix=[field], declared={"Other": "OLD"})
    assert ("OLD", "") in _paragraphs(path)  # plain text: the complete document has no such property
    assert warnings() == [
        "[WordExporter] DOCPROPERTY field 'Other' (body) keeps its text: no property of this name was given"
    ]


def test_a_field_in_the_markdown_is_filled_in_when_the_metadata_has_its_name(tmp_path, warnings):
    # pandoc makes the metadata custom properties of the converted file
    instr = r"DOCPROPERTY Rev \* MERGEFORMAT"
    block = f"```{{=openxml}}\n<w:p>{_complex(instr)}</w:p>\n```"
    path = _build(tmp_path, GIVEN, text=block, metadata="Rev: OLD\n")
    assert _paragraphs(path).count(("b2 draft", instr)) == 2  # in the main part and in the appendix
    assert warnings() == []


@pytest.mark.parametrize(
    "properties, names",
    [
        (GIVEN, ["Title", "AUTHOR", "Company", "LastSavedTime", r"Subject \# 0", "Rev"]),
        ({}, ["Missing", r"Rev \# 0"]),
        (None, ["Missing", r"Rev \# 0"]),
    ],
    ids=["Word's own properties", "empty", "none"],
)
def test_no_warning(tmp_path, warnings, properties, names):
    paragraphs = [_paragraph(field(f"DOCPROPERTY {name}")) for name in names for field in (_simple, _complex)]
    path = _build(tmp_path, properties, main=paragraphs, margins={"footer": paragraphs})
    assert warnings() == []
    kept = [name for name in names if not (properties and name == "Rev")]
    assert [shown for shown, _ in _paragraphs(path)].count("OLD") == 4 * len(kept)


def _filled(paragraph_xml: str, properties=GIVEN):
    """The paragraph after its fields were filled in, and the fields that were left alone."""
    doc = Document(str(MY_DOCX_TMPL_BLANK))
    paragraph = parse_xml(paragraph_xml)
    doc.element.body.insert(0, paragraph)
    left_alone = CustomProperties(doc).fill_fields(properties)
    return paragraph, left_alone


def _xml(element) -> bytes:
    return etree.tostring(element, method="c14n", exclusive=True)  # without the namespaces around it


def _text(element) -> str:
    return "".join(t.text or "" for t in element.iter(qn("w:t")))


@pytest.mark.parametrize(
    "instr",
    ["PAGE", r"REF Rev \h", r"SEQ Rev \* ARABIC", r'TOC \o "1-3"', r'STYLEREF "Rev"', "DOCPROPERTYREV Rev", "Rev"],
)
@pytest.mark.parametrize("field", [_simple, _complex])
def test_fields_of_other_kinds_are_not_touched(field, instr):
    before = _paragraph(field(instr))
    paragraph, left_alone = _filled(before)
    assert _xml(paragraph) == _xml(parse_xml(before))
    assert left_alone == []


@pytest.mark.parametrize(
    "inner",
    [
        # the result in several runs, the first of them without text
        _run(_char("begin"))
        + _run(_instr("DOCPROPERTY Rev"))
        + _run(_char("separate"))
        + "<w:r><w:lastRenderedPageBreak/></w:r><w:r><w:t>O</w:t></w:r><w:r><w:t>L</w:t><w:t>D</w:t></w:r>"
        + _run(_char("end")),
        # everything in one run
        _run(_char("begin") + _instr("DOCPROPERTY Rev") + _char("separate") + "<w:t>OLD</w:t>" + _char("end")),
        # no result, with and without a separator
        _run(_char("begin")) + _run(_instr("DOCPROPERTY Rev")) + _run(_char("separate")) + _run(_char("end")),
        _run(_char("begin")) + _run(_instr("DOCPROP")) + _run(_instr("ERTY Rev")) + _run(_char("end")),
        _run(_char("begin") + _instr("DOCPROPERTY Rev") + _char("end")),
        '<w:fldSimple w:instr="DOCPROPERTY Rev"/>',
        '<w:fldSimple w:instr="DOCPROPERTY Rev"><w:r><w:t>O</w:t></w:r><w:r><w:t>LD</w:t></w:r></w:fldSimple>',
    ],
)
def test_the_value_replaces_the_whole_old_text(inner):
    paragraph, left_alone = _filled(_paragraph(inner))
    assert _text(paragraph) == "b2 draft" and left_alone == []
    nodes = [n for n in paragraph.iter(qn("w:fldChar"), qn("w:instrText"), qn("w:t"))]
    order = [n.get(qn("w:fldCharType")) or etree.QName(n).localname for n in nodes]
    order = [kind for i, kind in enumerate(order) if kind != "instrText" or order[i - 1] != "instrText"]
    assert order in (["t"], ["begin", "instrText", "separate", "t", "end"])


def test_a_field_inside_another_one_is_filled_in_and_the_outer_one_kept():
    inner = _complex("DOCPROPERTY Rev")
    outer = (
        _run(_char("begin")) + _run(_instr("IF ")) + inner + _run(_instr(' = "x" "yes" "no"')) + _run(_char("separate"))
    )
    paragraph, left_alone = _filled(_paragraph(outer + _run("<w:t>no</w:t>") + _run(_char("end"))))
    assert _text(paragraph) == "b2 draftno" and left_alone == []


def test_a_field_that_holds_another_one_is_left_alone():
    before = _paragraph(
        _run(_char("begin"))
        + _run(_instr("DOCPROPERTY "))
        + _complex("MERGEFIELD Name")
        + _run(_char("separate"))
        + _run("<w:t>OLD</w:t>")
        + _run(_char("end"))
    )
    paragraph, left_alone = _filled(before)
    assert _xml(paragraph) == _xml(parse_xml(before))
    assert left_alone == [("", "there is another field inside it", "body")]


def test_a_field_over_two_paragraphs_is_left_alone():
    start = _run(_char("begin")) + _run(_instr("DOCPROPERTY Rev")) + _run(_char("separate")) + _run("<w:t>O</w:t>")
    end = _run("<w:t>LD</w:t>") + _run(_char("end"))
    cell, left_alone = _filled(_table([_paragraph(start), _paragraph(end)]))
    assert _text(cell) == "OLD"
    assert left_alone == [("Rev", "it spans several paragraphs", "body")]


@pytest.mark.parametrize(
    "switch, value, expected",
    [
        ("Upper", "straße 3rd", "STRAßE 3RD"),
        ("Lower", "ABC Def", "abc def"),
        ("FirstCap", "(mixed CASE", "(Mixed CASE"),
        ("FirstCap", "3rd floor", "3rd floor"),
        ("Caps", "semi-final CASE o'clock 3rd été", "Semi-Final CASE O'clock 3rd Été"),
        (r"Lower \* Caps", "MIXED case", "Mixed Case"),
    ],
)
def test_text_switches(switch, value, expected):
    paragraph, _ = _filled(_paragraph(_simple(rf"DOCPROPERTY Rev \* {switch}")), {"Rev": value})
    assert _text(paragraph) == expected


def test_a_field_can_be_updated_by_itself():
    paragraph = parse_xml(_paragraph(_simple("DOCPROPERTY Rev") + _split("DOCPROPERTY Rev")))
    SimpleField(paragraph[0]).update("A")
    ComplexField(next(paragraph.iter(qn("w:instrText")))).update("B")
    assert _text(paragraph) == "AB"
