"""References in the text of a DOCX lead to the item of their label and keep the words and the format around them."""

import re
import zipfile

import pytest
from docx.oxml import parse_xml
from docx.oxml.ns import qn
from docx.text.run import Run

from .test_numbers_match_html import _table
from .test_references_between_files import export  # noqa: F401  (a fixture)
from .test_references_between_files import LINKS, _same

METADATA = {
    "none": None,
    "title": 'title: "A title"\n',
    "chapters": "chapters: true\n",
    "no-links": "linkReferences: false\n",
    "no-links-own-labels": 'linkReferences: false\nfigPrefix: "Figure"\ntblPrefix: "List"\neqnPrefix: "Formula"\n',
    "links-without-names": 'linkReferences: true\nfigPrefix: "Figure"\ntblPrefix: "Table"\n',
    "links": LINKS,
}


def _items(*names: str) -> str:
    """A figure, a table and an equation for each name, which their captions have."""
    return "\n".join(
        f"![Picture {n}](image.png){{#fig:{n}}}\n\n{_table(f'Values {n}', n)}\n$${n} = 0$$ {{#eq:{n}}}\n" for n in names
    )


GROUP = '<div id="fig:group">\n![Left](image.png){#fig:left}\n\nBoth\n</div>\n'

#: What is written, for an item x and an item y.
REFERENCES = (
    "@fig:x, @tbl:x and @eq:x.",
    "[@fig:y], [@tbl:y] and [@eq:y].",
    "[-@fig:x] and Figure [-@fig:y].",
    "[compare @fig:x, left], [see @tbl:y] and [@eq:y on page 3].",
    "[ABC 12 and @tbl:x, 2 rows].",
    "[@fig:x; @fig:y], [@tbl:x; @eq:x; @eq:y].",
    "**[@fig:x]**, **words @tbl:y** and *[see @eq:x]*.",
    "[see [the 2 rows](#tbl:y) and @fig:x].",
    "[the chart](#fig:x), [the 3 charts](#fig:y) and [the balance](#eq:x).",
    "Figure 1 in a standard, Table 2, fig. 1, Eq. 1 and Equation 2.",
)


def _references(x: str, y: str) -> str:
    return "\n".join(re.sub(r"(?<=:)[xy]\b", lambda m: {"x": x, "y": y}[m[0]], f"See {r}\n") for r in REFERENCES)


def _labels(text: str) -> list[str]:
    """The label of each reference in a markdown text, not of the links."""
    return re.findall(r"@((?:fig|tbl|eq):\w+)", text)


def _target_labels(word) -> list[str]:
    """The label of the item that each field in a paragraph with "See" points at, by the item's caption."""
    found = {}
    for p in word.doc.element.body.iter(qn("w:p")):
        text = "".join(t.text or "" for t in p.iter(qn("w:t"), qn("m:t"))).replace("\u2004", " ")
        caption = re.search(r"(Picture|Values) (\w+)$", text) or re.search(r"()(\w+?) ?= ?0", text)
        for start in p.iter(qn("w:bookmarkStart")):
            if caption:
                kind = {"Picture": "fig", "Values": "tbl", "": "eq"}[caption[1]]
                found[start.get(qn("w:name"))] = f"{kind}:{caption[2]}"
    fields = [
        instruction.text.split()
        for p in word.doc.element.body.iter(qn("w:p"))
        if "See " in "".join(t.text or "" for t in p.iter(qn("w:t")))
        for instruction in p.iter(qn("w:instrText"))
    ]
    return [found.get(name, name) for kind, name, *_ in fields if kind == "REF"]


def _assert_targets_exist(word) -> None:
    body = word.doc.element.body
    names = {start.get(qn("w:name")) for start in body.iter(qn("w:bookmarkStart"))}
    instructions = [i.text.split() for i in body.iter(qn("w:instrText"))]
    targets = {i[1] for i in instructions if i[0] == "REF"}
    links = {link.get(qn("w:anchor")) for link in body.iter(qn("w:hyperlink"))} - {None}
    assert targets <= names and links <= names
    assert {i[0] for i in instructions} <= {"REF", "SEQ", "STYLEREF", "TOC", "PAGE", "NUMPAGES", "DOCPROPERTY"}


@pytest.mark.parametrize("metadata", METADATA.values(), ids=METADATA)
@pytest.mark.parametrize("files", ["one", "several"])
def test_words_and_targets_are_those_of_the_html(export, files, metadata):  # noqa: F811
    if files == "one":
        sources = {"00-main/1.md": f"# One\n\n{_items('a')}\n# Two\n\n{_items('b', 'c')}\n{_references('a', 'c')}"}
    else:
        sources = {
            "00-main/1.md": f"# One\n\n{_items('a', 'b')}\n{_references('a', 'b')}",
            "00-main/2.md": f"# Two\n\n{_references('c', 'd')}\n{_items('c', 'd')}",
            "01-app/1.md": f"# Three\n\n{_items('e', 'f')}\n{_references('e', 'f')}",
        }
    docx, web, word = export(sources, metadata)

    _same(docx, web)
    assert len(docx) == len(REFERENCES) * len(sources)
    assert _target_labels(word) == [label for text in sources.values() for label in _labels(text)]
    _assert_targets_exist(word)


def test_a_reference_is_known_by_its_label_not_by_its_number(export):  # noqa: F811
    text = f"# One\n\n{_items('a')}\n# Two\n\n{_items('b', 'c')}\nSee [@fig:a], [@fig:b], [@fig:c].\n"
    docx, web, word = export({"00-main/1.md": text}, "chapters: true\n")

    assert docx == web == ["fig. 1.1, fig. 2.1, fig. 2.2."]
    assert _target_labels(word) == ["fig:a", "fig:b", "fig:c"]


@pytest.mark.parametrize("metadata", METADATA.values(), ids=METADATA)
def test_words_like_a_reference_are_no_reference(export, metadata):  # noqa: F811
    text = f"# One\n\n{_items('a')}\nSee it as Figure 1 in a standard, Table 1, fig. 1 or Eq. 1.\n"
    docx, _, word = export({"00-main/1.md": text}, metadata)

    assert docx == ["it as Figure 1 in a standard, Table 1, fig. 1 or Eq. 1."]
    assert word.stored == []


def _formats(word, start: str) -> list[tuple]:
    """(text, bold, italic) of the runs with text in the paragraph that begins with ``start``, joined where equal."""
    paragraph = next(p for p in word.doc.paragraphs if p.text.startswith(start))
    pieces = []
    for r in paragraph._p.iter(qn("w:r")):
        run = Run(r, paragraph)
        if not run.text:
            continue
        look = (bool(run.bold), bool(run.italic))
        if pieces and pieces[-1][1:] == look:
            pieces[-1] = (pieces[-1][0] + run.text.replace("\xa0", " "), *look)
        else:
            pieces.append((run.text.replace("\xa0", " "), *look))
    return pieces


@pytest.mark.parametrize("metadata", [LINKS, METADATA["links-without-names"]], ids=["names", "no-names"])
def test_bold_and_italics_stay(export, metadata):  # noqa: F811
    text = f"# One\n\n{_items('a')}\nSee **words @fig:a**, *[see @tbl:a, left]* and [***so** in* @eq:a].\n"
    _, _, word = export({"00-main/1.md": text}, metadata)

    assert _formats(word, "See") == [
        ("See ", False, False),
        ("words Figure 1.1", True, False),
        (", ", False, False),
        ("see 1.1, left", False, True),
        (" and ", False, False),
        ("so", True, True),
        (" in", False, True),
        (" 1.1.", False, False),
    ]


@pytest.mark.parametrize("metadata", METADATA.values(), ids=METADATA)
def test_an_item_without_a_number_in_word_stays_as_pandoc_wrote_it(export, metadata, caplog):  # noqa: F811
    text = f"# One\n\n{_items('a')}\n{GROUP}\nSee [@fig:group] and [see @fig:left, left], not @fig:a.\n"
    docx, web, word = export({"00-main/1.md": text}, metadata)

    # pandoc-crossref numbers the files one by one, here the group without its chapter if the metadata has none.
    assert re.sub(r"(?<!\.)\b2(?=[ ,])", "1.2", docx[0]) == web[0]
    assert _target_labels(word) == ["fig:a"]
    for label in ("group", "left"):
        assert sum(f"Hyperlink fig:{label} has no caption bookmark" in r.getMessage() for r in caplog.records) == 1
    _assert_targets_exist(word)


@pytest.mark.parametrize("links", [True, False])
def test_reference_to_a_listing_is_a_link_only_if_the_metadata_says_so(export, links):  # noqa: F811
    text = '# One\n\n```{#lst:code .python caption="Code"}\na = 1\n```\n\nSee @lst:code.\n'
    docx, _, word = export({"00-main/1.md": text}, f"linkReferences: {str(links).lower()}\n")

    assert docx == ["lst. 1."]
    paragraph = next(p for p in word.doc.paragraphs if p.text.startswith("See"))
    assert len(paragraph.hyperlinks) == links


def _assert_parts_are_clean(path) -> None:
    """No part of the file has a mark of the export left, and each link and field in it leads to a bookmark."""
    with zipfile.ZipFile(path) as docx:
        parts = {name: docx.read(name).decode("utf-8") for name in docx.namelist() if name.endswith((".xml", ".rels"))}
    assert [name for name, xml in parts.items() if "PARADOC" in xml] == []
    roots = [parse_xml(xml.encode("utf-8")) for name, xml in parts.items() if name.startswith("word/")]
    names = {start.get(qn("w:name")) for root in roots for start in root.iter(qn("w:bookmarkStart"))}
    links = {link.get(qn("w:anchor")) for root in roots for link in root.iter(qn("w:hyperlink"))} - {None}
    instructions = [i.text.split() for root in roots for i in root.iter(qn("w:instrText")) if (i.text or "").strip()]
    assert links | {i[1] for i in instructions if i[0] == "REF"} <= names


NOTES = {
    "link-to-an-equation": ("[the balance](#eq:a)", "the balance", ()),
    "link-to-a-figure": ("[the chart](#fig:a)", "the chart", ()),
    "group": ("[cf. @fig:group]", "cf. 1.2", ()),
    "unknown-label": ("[cf. @fig:none]", "cf. ¿fig:none?", ("fig:none",)),
}


@pytest.mark.parametrize("note, shown, missing", NOTES.values(), ids=NOTES)
def test_notes_without_a_field_are_complete(export, tmp_path, note, shown, missing):  # noqa: F811
    text = f"# One\n\n{_items('a')}\n{GROUP}\nText.[^n]\n\n[^n]: See {note}\n"
    docx, _, _ = export({"00-main/1.md": text}, f"chapters: true\n{LINKS}", missing)

    assert docx == [shown]
    _assert_parts_are_clean(tmp_path / "work" / "_dist" / "doc.docx")


#: References in every place that pandoc can copy to another part or into an attribute.
EVERYWHERE = """# One with [the chart](#fig:a) and [cf. @fig:a]

{items}
{group}
![Own [the chart](#fig:a), [cf. @tbl:a]](image.png){{#fig:own}}

![Inline [the chart](#fig:a), [cf. @tbl:a]](image.png) in a line.

| [cf. @eq:a] |
|---|
| [the balance](#eq:a) |

Table: Own [the chart](#fig:a), [cf. @tbl:a] {{#tbl:own}}

Text.[^n]

[^n]: [the balance](#eq:a), [cf. @fig:group], [cf. @fig:a]

```{{=openxml}}
<w:p><w:r><w:pict><v:shape xmlns:v="urn:schemas-microsoft-com:vml"><v:textbox><w:txbxContent>
```

[the balance](#eq:a) and [cf. @fig:group]

```{{=openxml}}
</w:txbxContent></v:textbox></v:shape></w:pict></w:r></w:p>
```
"""


def test_no_part_of_the_file_keeps_a_mark(export, tmp_path):  # noqa: F811
    text = EVERYWHERE.format(items=_items("a"), group=GROUP)
    metadata = f'title: "A [cf. @fig:a] [chart](#fig:a)"\nabstract: "[cf. @fig:a] [chart](#fig:a)"\n{LINKS}'
    export({"00-main/1.md": text, "01-app/1.md": "# Two\n\nSee [cf. @fig:a].[^n]\n\n[^n]: [cf. @eq:a]\n"}, metadata)

    _assert_parts_are_clean(tmp_path / "work" / "_dist" / "doc.docx")
