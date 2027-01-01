"""References in table cells, footnotes, captions and text boxes are the same Word fields as those in the text."""

import re

import pytest
from docx.opc.constants import RELATIONSHIP_TYPE as RT
from docx.oxml import parse_xml
from docx.oxml.ns import qn

from .test_numbers_match_html import _table
from .test_references_between_files import export  # noqa: F401  (a fixture)
from .test_references_between_files import ITEMS, LINKS, _items, _same

NO_LINKS = LINKS.replace("linkReferences: true", "linkReferences: false")

#: Every place gets "See" and the reference, which is what the DOCX and the HTML are compared by.
PLACES = {
    "text": "See {ref}.\n",
    "cell": "| x | y |\n|---|---|\n| 1 | See {ref} |\n",
    "header-cell": "| See {ref} | y |\n|---|---|\n| 1 | 2 |\n",
    "nested-table": (
        "+-----------------------------------------+---+\n"
        "| +-------------------------------------+ | b |\n"
        "| | See {ref:<31} | |   |\n"
        "| +-------------------------------------+ |   |\n"
        "+-----------------------------------------+---+\n"
    ),
    "list-in-a-cell": (
        "+---------------------------------------+---+\n"
        "| - See {ref:<31} | b |\n"
        "+---------------------------------------+---+\n"
    ),
    "list": "- item\n\n    1. See {ref}\n",
    "quote": "> See {ref}\n",
    "definition": "Term\n\n:   See {ref}\n",
    "heading": "## See {ref}\n",
    "table-caption": "| x |\n|---|\n| 1 |\n\nTable: See {ref} {{#tbl:own}}\n",
    "figure-caption": "![See {ref}](image.png){{#fig:own}}\n",
    "footnote": "Text.[^n]\n\n[^n]: See {ref}.\n",
    "table-in-a-footnote": "Text.[^n]\n\n[^n]: Note.\n\n    | x |\n    |---|\n    | See {ref} |\n",
    "text-box": (
        '```{{=openxml}}\n<w:p><w:r><w:pict><v:shape xmlns:v="urn:schemas-microsoft-com:vml"><v:textbox>'
        "<w:txbxContent>\n```\n\nSee {ref} in the box.\n\n"
        "```{{=openxml}}\n</w:txbxContent></v:textbox></v:shape></w:pict></w:r></w:p>\n```\n"
    ),
}
REFERENCES = "[@fig:b2], [@tbl:b2], [@eq:b2]"


def _roots(word):
    """The XML of the text and of the footnotes."""
    parts = [r.target_part for r in word.doc.part.rels.values() if r.reltype == RT.FOOTNOTES]
    return [word.doc.element.body, *(parse_xml(part.blob) for part in parts)]


def _links_to_items(word):
    anchors = [link.get(qn("w:anchor")) or "" for root in _roots(word) for link in root.iter(qn("w:hyperlink"))]
    return [anchor for anchor in anchors if re.match("(fig|tbl|eq):", anchor)]


@pytest.mark.parametrize("metadata", [LINKS, NO_LINKS], ids=["links", "plain"])
@pytest.mark.parametrize("place", PLACES.values(), ids=PLACES)
def test_references_show_the_numbers_of_the_html(export, place, metadata):  # noqa: F811
    main = f"{ITEMS}\n# Two\n\n{_items('b')}\n{place.format(ref=REFERENCES)}"
    docx, web, word = export({"00-main/1.md": main}, metadata)

    if place == PLACES["text-box"]:  # its paragraph is read again with the one that holds the box
        assert docx.pop(0) == docx[0]
    if place == PLACES["nested-table"]:
        assert any(t.cell(0, 0).tables for t in word.doc.tables)
    _same(docx, web)
    assert len(docx) == 1 and docx[0].startswith("Figure 2.2, Table 2.2, Eq. 2.2")
    assert len(word.stored) >= 3 and _links_to_items(word) == []


@pytest.mark.parametrize("chapter_numbering", [True, False], ids=["chapters", "running"])
def test_references_between_files_and_in_the_appendix(export, chapter_numbering):  # noqa: F811
    refs = "See {0} See {1}".format("[@fig:a2]", "[@eq:b2]") + " See [@tbl:c1]"
    text = f"| x |\n|---|\n| {refs} |\n\nText.[^1]\n\n[^1]: {refs}\n"
    files = {
        "00-main/1.md": f"{ITEMS}\n{text}",
        "00-main/2.md": f"# Two\n\n{_items('b')}\n{text}",
        "01-app/1.md": f"# Three\n\n{_items('c')}\n{text}",
    }
    docx, web, word = export(files, chapter_numbering=chapter_numbering)

    _same(docx, web)
    numbers = ("1.2", "2.2", "A.1") if chapter_numbering else ("2", "4", "5")
    assert docx == ["Figure {} See Eq. {} See Table {}".format(*numbers)] * 6
    assert _links_to_items(word) == []


def test_words_around_a_number_and_words_of_a_link_stay(export):  # noqa: F811
    refs = "See [compare @fig:b1 *left*] and [the sketch](#fig:b1) and Figure 1"
    main = f"{ITEMS}\n# Two\n\n{_items('b')}\n| x |\n|---|\n| {refs} |\n\nText.[^1]\n\n[^1]: {refs}\n"
    docx, _, word = export({"00-main/1.md": main})

    assert docx == ["compare Figure 2.1 left and the sketch and Figure 1"] * 2
    assert _links_to_items(word) == ["fig:b1"] * 2


def test_plain_words_like_a_reference_stay_without_reference_links(export):  # noqa: F811
    main = f"{ITEMS}\n| x |\n|---|\n| See Figure 1 |\n\nText.[^1]\n\n[^1]: See Figure 1\n"
    docx, _, word = export({"00-main/1.md": main}, NO_LINKS)

    assert docx == ["Figure 1"] * 2 and word.stored == []


def test_field_in_a_cell_has_the_font_of_the_cell(export):  # noqa: F811
    main = f"{ITEMS}\n{_table('Own', 'own').replace('1 | 2', 'words | **[@fig:a1]**')}"
    _, _, word = export({"00-main/1.md": main})

    table = next(t for t in word.doc.tables if t.cell(1, 0).text == "words")
    words, field = table.cell(1, 0).paragraphs[0].runs, table.cell(1, 1).paragraphs[0].runs
    assert len(field) == 5
    assert {(r.font.name, r.font.size) for r in field} == {(r.font.name, r.font.size) for r in words}


def test_reference_without_a_number_in_word_is_reported_and_stays(export, caplog):  # noqa: F811
    group = '<div id="fig:group">\n![Left](image.png){#fig:left}\n\nBoth\n</div>\n'
    main = f"{ITEMS}\n{group}\n| x |\n|---|\n| See [@fig:group] |\n\nText.[^1]\n\n[^1]: See [@fig:group]\n"
    docx, _, word = export({"00-main/1.md": main})

    assert _links_to_items(word) == ["fig:group"] * 2
    assert sum("Hyperlink fig:group has no caption bookmark" in r.getMessage() for r in caplog.records) == 2


def test_unknown_label_is_reported(export, capfd, caplog):  # noqa: F811
    main = f"{ITEMS}\n| x |\n|---|\n| See [@fig:cell] |\n\nSee [@fig:text].[^1]\n\n[^1]: See [@fig:note]\n"
    docx, web, _ = export({"00-main/1.md": main}, missing=("fig:cell", "fig:text", "fig:note"))

    _, err = capfd.readouterr()
    for label in ("fig:cell", "fig:text", "fig:note"):
        assert f"Undefined cross-reference: {label}" in err + caplog.text
        assert sum(label in text for text in docx) == 1
