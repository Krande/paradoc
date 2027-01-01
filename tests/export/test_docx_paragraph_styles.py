"""The paragraph styles of an exported DOCX: w:pStyle and w:rStyle hold ids that exist, and the look they give."""

import logging
import re
import zipfile

import pytest
from docx import Document
from docx.enum.style import WD_STYLE_TYPE
from docx.oxml import parse_xml
from docx.oxml.ns import nsdecls, qn

from paradoc import MY_DOCX_TMPL, MY_DOCX_TMPL_BLANK, OneDoc

TEXT = """# {part} heading

{part} first paragraph.

{part} body text with `code`.

- {part} one
- {part} two
    - {part} nested
        - {part} deep
            - {part} deeper
- {part} three

{part} between.

5. {part} five
6. {part} six

{part} between again.

- {part} loose one

- {part} loose two

```python
{part}_code = 1
```

| A | B |
|---|---|
| 1 | 2 |

Table: {part} caption {{#tbl:{part}}}

- {part} after table

{part} after list.

## {part} second level

{part} last[^1].

[^1]: {part} note.
"""


def _source(tmp_path, text=TEXT):
    for folder, part in (("00-main", "Main"), ("01-app", "App")):
        (tmp_path / "doc" / folder).mkdir(parents=True)
        (tmp_path / "doc" / folder / "text.md").write_text(text.format(part=part), encoding="utf-8")
    return tmp_path / "doc"


def _export(tmp_path, templates=None, text=TEXT, **maps):
    one = OneDoc(_source(tmp_path, text), work_dir=tmp_path / "work", **maps)
    one.compile("out", export_format="docx", update_docx_with_com=False, **(templates or {}))
    return one.dist_dir / "out.docx"


def _missing_ids(path) -> set:
    with zipfile.ZipFile(path) as z:
        ids = set(re.findall(r'w:styleId="([^"]+)"', z.read("word/styles.xml").decode("utf-8")))
        parts = [n for n in z.namelist() if re.fullmatch(r"word/(document|footnotes|header\d*|footer\d*)\.xml", n)]
        used = {i for n in parts for i in re.findall(r'<w:[pr]Style w:val="([^"]+)"', z.read(n).decode("utf-8"))}
    assert used
    return used - ids


def _paragraphs(path) -> dict:
    """The body paragraphs by text (a caption without its number)."""
    return {p.text: p for p in Document(path).paragraphs if p.text}


def _spacing(p):
    fmt = p.paragraph_format
    return tuple(None if v is None else v.pt for v in (fmt.space_before, fmt.space_after))


def _template(tmp_path, base, name, *add, remove=()):
    """A copy of a template with the styles ``add`` (their ids differ from their names), without ``remove``."""
    doc = Document(base)
    for style in add:
        new = doc.styles.add_style(style, WD_STYLE_TYPE.PARAGRAPH)
        new._element.set(qn("w:styleId"), "x" + re.sub(r"\W", "", style))
    for style in remove:
        doc.styles[style].delete()
    doc.save(tmp_path / name)
    return tmp_path / name


def test_every_style_id_exists(tmp_path):
    assert _missing_ids(_export(tmp_path)) == set()


def test_the_default_look(tmp_path):
    """Body text and list items have the style Normal and direct formatting."""
    found = _paragraphs(_export(tmp_path))

    assert found["Main first paragraph."].style.name == "Normal Indent"
    body = found["Main body text with code."]
    assert (body.style.name, _spacing(body)) == ("Normal", (12, None))
    assert body.paragraph_format.left_indent.mm == pytest.approx(15, abs=0.1)

    for text, spacing, indent in (
        ("Main one", (12, None), 29),
        ("Main two", (None, None), 29),
        ("Main nested", (None, None), 34),
        ("Main deep", (None, None), None),
        ("Main deeper", (None, None), None),
        ("Main three", (None, 12), 29),
        ("Main five", (12, None), 29),
        ("Main six", (None, 12), 29),
        ("Main after table", (12, 12), 29),
    ):
        item = found[text]
        left = item.paragraph_format.left_indent
        assert (item.style.name, _spacing(item)) == ("Normal", spacing), text
        assert item._p.pPr.numPr is not None, text
        assert left is None if indent is None else left.mm == pytest.approx(indent, abs=0.1), text

    assert found["App heading"].style.name == "Appendix"
    assert found["App second level"].style.name == "Appendix X.1"
    for text in ("App first paragraph.", "App body text with code.", "App one", "App nested"):
        assert (found[text].style.name, _spacing(found[text])) == ("Normal Indent", (2, None)), text


def test_a_callers_map_gives_the_named_styles(tmp_path):
    """Also when the styles are only in the caller's templates, and with an id unlike the name."""
    names = ("Own body", "Own list", "Own first")
    templates = {
        "main_tmpl": _template(tmp_path, MY_DOCX_TMPL, "main.docx", *names),
        "app_tmpl": _template(tmp_path, MY_DOCX_TMPL_BLANK, "app.docx", *names),
    }
    own = {"Body Text": "Own body", "Compact": "Own list", "First Paragraph": "Own first"}
    path = _export(tmp_path, templates, paragraph_style_map=own, appendix_heading_map=own)

    assert _missing_ids(path) == set()
    found = _paragraphs(path)
    for part in ("Main", "App"):
        assert found[f"{part} body text with code."].style.name == "Own body"
        assert found[f"{part} first paragraph."].style.name == "Own first"
        assert {found[f"{part} {i}"].style.name for i in ("one", "nested", "deeper", "five")} == {"Own list"}
    # The spacing around a list does not depend on the style its items get.
    assert [_spacing(found[f"Main {i}"]) for i in ("one", "two", "three")] == [(12, None), (None, None), (None, 12)]


def test_a_style_only_the_main_template_has_reaches_the_appendix(tmp_path):
    templates = {"main_tmpl": _template(tmp_path, MY_DOCX_TMPL, "main.docx", "Own body")}
    path = _export(tmp_path, templates, appendix_heading_map={"Body Text": "Own body"})
    assert _missing_ids(path) == set()
    assert _paragraphs(path)["App body text with code."].style.name == "Own body"


@pytest.mark.parametrize("replaced", ["Body Text", "Compact", "First Paragraph", "Heading 2"])
def test_a_name_that_does_not_exist_warns(tmp_path, caplog, replaced):
    with caplog.at_level(logging.WARNING, logger="paradoc"):
        path = _export(tmp_path, paragraph_style_map={**OneDoc.default_paragraph_map, replaced: "No such style"})
    warnings = [r.getMessage() for r in caplog.records if "No such style" in r.getMessage()]
    assert len(warnings) == 1 and replaced in warnings[0]
    assert _missing_ids(path) == set()


def test_a_template_without_the_default_maps_style(tmp_path, caplog):
    templates = {
        "main_tmpl": _template(tmp_path, MY_DOCX_TMPL, "main.docx", remove=["Normal Indent"]),
        "app_tmpl": _template(tmp_path, MY_DOCX_TMPL_BLANK, "app.docx", remove=["Normal Indent"]),
    }
    with caplog.at_level(logging.WARNING, logger="paradoc"):
        path = _export(tmp_path, templates)
    assert _missing_ids(path) == set()
    assert _paragraphs(path)["Main first paragraph."].style.name == "Normal"
    assert any("Normal Indent" in r.getMessage() for r in caplog.records)


def test_only_the_last_list_item_gets_space_after_with_any_style_id(tmp_path):
    """The id of the template's style "Compact" need not be "Compact"."""
    text = """# {part} heading

- {part} one
- {part} two
- {part} three

{part} between.

- {part} four
- {part} five

| A | B |
|---|---|
| 1 | 2 |
"""
    main = _template(tmp_path, MY_DOCX_TMPL, "main.docx", "Compact")
    assert Document(main).styles["Compact"].style_id == "xCompact"
    default, other = (tmp_path / name for name in ("default", "other"))
    found = _paragraphs(_export(other, {"main_tmpl": main}, text))

    # Only a paragraph after the list gives its last item space: before a table there is none.
    spacing = {"one": (12, None), "two": (None, None), "three": (None, 12), "four": (12, None), "five": (None, None)}
    assert {i: _spacing(found[f"Main {i}"]) for i in spacing} == spacing
    expected = _paragraphs(_export(default, text=text))
    assert {i: _spacing(expected[f"Main {i}"]) for i in spacing} == spacing


def test_a_style_without_a_name_is_not_the_default(tmp_path):
    doc = Document(MY_DOCX_TMPL)
    doc.styles.element.append(parse_xml(f'<w:style {nsdecls("w")} w:type="paragraph" w:styleId="Nameless"/>'))
    doc.save(tmp_path / "main.docx")
    templates = {"main_tmpl": tmp_path / "main.docx"}

    # The map says nothing about "Body Text" and "Compact".
    found = _paragraphs(_export(tmp_path / "left_out", templates, paragraph_style_map={}))
    for text in ("Main body text with code.", "Main one", "Main nested"):
        assert found[text]._p.style is None, text

    # Its id still leads to it.
    found = _paragraphs(_export(tmp_path / "by_id", templates, paragraph_style_map={"Body Text": "Nameless"}))
    assert found["Main body text with code."]._p.style == "Nameless"


def test_display_formula_in_a_list_item(tmp_path):
    """Display maths in a tight list item has style Compact without w:numPr, as does text after it in pandoc >= 3.13."""
    text = """# {part} heading

See @eq:{part}_labeled and @eq:{part}_end.

- {part} bullet before
  $$a + b$$
  {part} bullet after
- {part} bullet last
  $$c + d$$ {{#eq:{part}_end}}

{part} between.

1. {part} first numbered
   $$e = f$$ {{#eq:{part}_labeled}}
   {part} first continued
2. {part} second numbered
    - {part} nested before
      $$g = h$$
      {part} nested after

{part} after.
"""
    templates = {
        "main_tmpl": _template(tmp_path, MY_DOCX_TMPL, "main.docx", "Own list"),
        "app_tmpl": _template(tmp_path, MY_DOCX_TMPL_BLANK, "app.docx", "Own list"),
    }
    default_path = _export(tmp_path / "default", text=text)
    mapped_path = _export(tmp_path / "mapped", templates, text, paragraph_style_map={"Compact": "Own list"})

    assert _missing_ids(default_path) == set()
    assert _missing_ids(mapped_path) == set()

    doc = Document(default_path)
    body = [p for p in doc.paragraphs if p.text or p._p.xpath('.//*[local-name()="oMathPara"]')]
    start = next(i for i, p in enumerate(body) if p.text == "Main heading")
    main_slice = body[start : start + 16]
    entries = [
        (
            p.style.name,
            "".join(p._p.xpath('.//*[local-name()="oMathPara"]//*[local-name()="t"]/text()')).strip() or p.text,
            _spacing(p),
            None if p.paragraph_format.left_indent is None else round(p.paragraph_format.left_indent.mm),
        )
        for p in main_slice
    ]
    assert entries[2:7] == [
        ("Normal", "Main bullet before", (12, None), 29),
        ("Normal", "a+b", (None, None), 29),
        ("Normal", "Main bullet after", (None, None), 29),
        ("Normal", "Main bullet last", (None, None), 29),
        ("Normal", "c+d", (6, 12), 29),
    ]
    assert entries[8:15] == [
        ("Normal", "Main first numbered", (12, None), 29),
        ("Normal", "e=f", (6, 6), 29),
        ("Normal", "Main first continued", (None, None), 29),
        ("Normal", "Main second numbered", (None, None), 29),
        ("Normal", "Main nested before", (None, None), 34),
        ("Normal", "g=h", (None, None), 34),
        ("Normal", "Main nested after", (None, 12), 34),
    ]

    # Numbered items around the formula keep their decimal list numbering; references to labeled formulas resolve.
    first_num = main_slice[8]._p.xpath("./w:pPr/w:numPr/w:numId/@w:val")
    second_num = main_slice[11]._p.xpath("./w:pPr/w:numPr/w:numId/@w:val")
    assert first_num and first_num == second_num
    assert main_slice[9]._p.xpath("./w:pPr/w:numPr") == []
    assert len(main_slice[1]._p.xpath('.//w:instrText[contains(text(), "REF ")]')) == 2

    mapped_doc = Document(mapped_path)
    mapped_body = [p for p in mapped_doc.paragraphs if p.text or p._p.xpath('.//*[local-name()="oMathPara"]')]
    m_start = next(i for i, p in enumerate(mapped_body) if p.text == "Main heading")
    assert {p.style.name for p in mapped_body[m_start + 2 : m_start + 7]} == {"Own list"}
    assert {p.style.name for p in mapped_body[m_start + 8 : m_start + 15]} == {"Own list"}
