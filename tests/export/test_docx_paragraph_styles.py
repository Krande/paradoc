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
