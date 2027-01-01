"""A reference to an item of another markdown file prints in DOCX what it prints in HTML, as a Word field."""

import contextlib
import html
import pathlib
import re

import pypandoc
import pytest
from docx import Document
from docx.oxml import parse_xml
from docx.oxml.ns import qn

from paradoc import OneDoc
from paradoc.exceptions import BuildFailed
from paradoc.io.html.exporter import HTMLExporter
from paradoc.numbering import CROSSREF_FILTERS

from .test_numbers_match_html import _norm, _png, _table, _Word

LINKS = 'linkReferences: true\nnameInLink: true\nfigPrefix: "Figure"\ntblPrefix: "Table"\n'


def _items(prefix: str) -> str:
    """Two figures, two tables and two equations."""
    return "\n".join(
        f"![Picture {prefix}{i}](image.png){{#fig:{prefix}{i}}}\n\n{_table(f'Values {prefix}{i}', f'{prefix}{i}')}\n"
        f"$$a = b$$ {{#eq:{prefix}{i}}}\n"
        for i in (1, 2)
    )


ITEMS = f"# One {{#sec:one}}\n\n{_items('a')}\n## Below one {{#sec:below}}\n\nText.\n"


class _FieldReader(_Word):
    """The document as Word shows it: each field's bookmark is looked up, and its stored text compared."""

    def __init__(self, path):
        super().__init__(path)
        self.headings, self.stored = {}, []
        main, app = [0, 0], [0, 0]
        for p in self.doc.paragraphs:
            if not (match := re.fullmatch(r"Heading ([12])|Appendix( X\.1)?", p.style.name)):
                continue
            counters = main if match[1] else app
            level = int(match[1]) if match[1] else 2 if match[2] else 1
            counters[level - 1] += 1
            counters[level:] = [0] * (2 - level)
            first = str(counters[0]) if match[1] else chr(64 + counters[0])
            for bookmark in p._p.iter(qn("w:bookmarkStart")):
                self.headings[bookmark.get(qn("w:name"))] = first if level == 1 else f"{first}.{counters[1]}"

    def paragraphs(self) -> list[str]:
        """The text of every paragraph that has "See" in it, those in cells and footnotes too."""
        roots = [self.doc.element.body]
        for rel in self.doc.part.rels.values():
            if rel.reltype.endswith("/footnotes"):
                roots.append(parse_xml(rel.target_part.blob))
        texts = [self._shown(p) for root in roots for p in root.iter(qn("w:p"))]
        return [t.partition("See ")[2] for t in texts if "See " in t]

    def _shown(self, p) -> str:
        text = stored = instruction = ""
        state = None
        for el in p.iter(qn("w:t"), qn("m:t"), qn("w:instrText"), qn("w:fldChar")):
            if el.tag == qn("w:instrText"):
                instruction += el.text
            elif el.tag == qn("w:fldChar"):
                state = el.get(qn("w:fldCharType"))
                if state == "end" and instruction.strip().startswith("REF "):
                    name = instruction.split()[1]
                    shown = self.headings[name] if "\\n" in instruction else self._target(name)
                    self.stored.append((stored, shown))
                    text += shown
                if state == "end":
                    stored = instruction = ""
            elif state == "separate":
                stored += el.text or ""
            else:
                text += el.text or ""
        return _norm(text)


@pytest.fixture
def export(tmp_path):
    def _export(files: dict[str, str], metadata: "str | None" = LINKS, missing: tuple[str, ...] = (), **kwargs):
        """The paragraphs with "See" in DOCX and in HTML, and the DOCX. The build fails for the ``missing`` labels."""
        for name, text in files.items():
            path = tmp_path / "doc" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
            (path.parent / "image.png").write_bytes(_png())
        if metadata is not None:
            (tmp_path / "doc" / "metadata.yaml").write_text(metadata, encoding="utf-8")
        one = OneDoc(tmp_path / "doc", work_dir=tmp_path / "work", **kwargs)
        with pytest.raises(BuildFailed) if missing else contextlib.nullcontext():
            one.compile("doc", export_format="docx", update_docx_with_com=False)
        assert [(e.kind, e.name) for e in one.build_errors] == [("reference", label) for label in missing]
        word = _FieldReader(one.dist_dir / "doc.docx")

        body = HTMLExporter(one).render_body()
        blocks = re.split(r"</?(?:p|h\d|li|td|th|caption|figcaption|div|section)\b[^>]*>", body)
        texts = [
            _norm(html.unescape(re.sub(r"<sup>.*?</sup>|<annotation.*?</annotation>|<[^>]+>", "", b))).removesuffix("↩︎")
            for b in blocks
        ]
        return word.paragraphs(), [t.partition("See ")[2] for t in texts if "See " in t], word

    return _export


def _same(docx, web):
    # Word repeats the label of an equation's own caption: "Eq. 1.1".
    assert [t.replace("Eq.", "eq.") for t in docx] == [t.replace("Eq.", "eq.") for t in web]
    assert not any("¿" in t for t in docx)


REFERENCES = {
    "figure": ("@fig:a2", "Figure 1.2"),
    "table": ("[@tbl:a2]", "Table 1.2"),
    "equation": ("@eq:a2", "Eq. 1.2"),
    "chapter": ("@sec:one", "sec. 1"),
    "section": ("@sec:below", "sec. 1.1"),
    "several": ("[@fig:a1; @fig:a2]", "Figure 1.1, 1.2"),
    "several-kinds": ("[@fig:a2; @tbl:a1; @sec:below]", "Figure 1.2, Table 1.1, sec. 1.1"),
    "from-two-files": ("[@fig:a2; @fig:b1]", "Figure 1.2, 2.1"),
    "prefix-and-suffix": ("[compare @fig:a2 *left* p. 3]", "compare 1.2 left p. 3"),
    "no-prefix": ("[-@tbl:a2]", "1.2"),
    "capital": ("@Fig:a2, @Tbl:a2, @Eq:a2 and @Sec:below", "Figure 1.2, Table 1.2, Eq. 1.2 and Sec. 1.1"),
    "bold-and-in-a-link": ("**@fig:a2** and [link @tbl:a2](https://example.com)", "Figure 1.2 and link Table 1.2"),
}


@pytest.mark.parametrize("reference, expected", REFERENCES.values(), ids=REFERENCES)
def test_reference_to_another_file(export, reference, expected):
    two = f"# Two\n\nSee {reference}.\n\n{_items('b')}"
    docx, web, word = export({"00-main/1.md": ITEMS, "00-main/2.md": two})

    _same(docx, web)
    assert docx == [f"{expected}."]
    assert word.stored and all(stored == shown for stored, shown in word.stored)


@pytest.mark.parametrize("chapter_numbering", [True, False], ids=["chapters", "running"])
def test_forward_and_between_main_part_and_appendix(export, chapter_numbering):
    labels = "@fig:{0}2, @tbl:{0}2 and @eq:{0}2"
    main = f"# One\n\nSee {labels.format('b')}.\n\nSee {labels.format('c')}.\n"
    two = f"# Two\n\n{_items('b')}"
    app = f"# Extra\n\n{_items('c')}\nSee {labels.format('b')}.\n"
    docx, web, word = export(
        {"00-main/1.md": main, "00-main/2.md": two, "01-app/1.md": app}, chapter_numbering=chapter_numbering
    )

    _same(docx, web)
    numbers = ["2.2", "A.2", "2.2"] if chapter_numbering else ["2", "4", "2"]
    assert docx == [f"Figure {n}, Table {n} and Eq. {n}." for n in numbers]
    assert all(stored == shown for stored, shown in word.stored)


def test_headings(export):
    one = "# One {#sec:one}\n\nSee @sec:two, @sec:extra and @sec:deep.\n"
    two = "# Two {#sec:two}\n\n## Below two {#sec:below}\n\nSee @sec:below.\n"
    app = (
        "# Extra {#sec:extra}\n\nText.\n\n## First\n\n## Deep {#sec:deep}\n\nSee @sec:extra, @sec:deep and @sec:one.\n"
    )
    docx, web, word = export({"00-main/1.md": one, "00-main/2.md": two, "01-app/1.md": app})

    _same(docx, web)
    assert docx == ["sec. 2, sec. A and sec. A.2.", "sec. 2.1.", "sec. A, sec. A.2 and sec. 1."]
    assert len(word.stored) == 7 and all(stored == shown for stored, shown in word.stored)


def test_heading_with_an_automatic_label(export):
    metadata = LINKS + "autoSectionLabels: true\n"
    files = {"00-main/1.md": "# One\n\n## Long title\n\nText.\n", "00-main/2.md": "# Two\n\nSee @sec:long-title.\n"}
    docx, web, _ = export(files, metadata)

    _same(docx, web)
    assert docx == ["sec. 1.1."]


def test_in_cells_captions_footnotes_lists_and_headings(export):
    two = """# Two

- See @fig:a2 in a list

> See @tbl:a2 in a quote

| See @fig:a2 | b |
|-------------|---|
| See @tbl:a2 | See @sec:below |

Table: Values. See @eq:a2 {#tbl:b1}

![Picture. See @fig:a2](image.png){#fig:b1}

## Title. See @fig:a2

Text.[^1]

[^1]: See @fig:a2 and @sec:below.
"""
    docx, web, word = export({"00-main/1.md": ITEMS, "00-main/2.md": two})

    _same(sorted(docx, key=str.lower), sorted(web, key=str.lower))
    assert len(docx) == 9
    assert all(stored == shown for stored, shown in word.stored)
    descriptions = [el.get("descr") or "" for el in word.doc.element.body.iter(qn("wp:docPr"))]
    assert any(_norm(d).endswith("Picture. See Figure 1.2") for d in descriptions)


def test_prefixes_from_the_metadata(export):
    metadata = LINKS.replace("Figure", "Drawing").replace("Table", "List") + 'eqnPrefix: "Formula"\nsecPrefix: "part"\n'
    two = "# Two\n\nSee @fig:a2, @tbl:a2, @eq:a2 and @sec:below.\n"
    docx, web, _ = export({"00-main/1.md": ITEMS, "00-main/2.md": two}, metadata)

    _same(docx, web)
    assert docx == ["Drawing 1.2, List 1.2, Formula 1.2 and part 1.1."]


@pytest.mark.parametrize("metadata", ["linkReferences: false\n", 'figPrefix: "Figure"\ntblPrefix: "Table"\n'])
def test_without_links_a_file_refers_to_its_own_items(export, metadata):
    two = f"# Two\n\n{_items('b')}\nSee @fig:b1, @tbl:b2 and @eq:b1.\n"
    docx, web, _ = export({"00-main/1.md": ITEMS, "00-main/2.md": two}, metadata)

    _same(docx, web)
    assert re.findall(r"[\d.]*\d", docx[0]) == ["2.1", "2.2", "2.1"]


def test_numbers_of_equations_stay_when_no_reference_has_a_link(export):
    text = f"# One\n\n{_items('a')}\nSee @eq:a1.\n"
    _, _, word = export({"00-main/1.md": text}, "linkReferences: false\n")

    assert word.equations == ["1.1", "1.2"]
    assert len(word.stored) == 1


def test_any_text_in_a_prefix(export, monkeypatch):
    scripts = []
    convert = pypandoc.convert_file

    def read_scripts(*args, filters, **kwargs):
        scripts.extend(
            pathlib.Path(f).read_bytes() for f in filters if f.endswith(".lua") and f not in CROSSREF_FILTERS
        )
        return convert(*args, filters=filters, **kwargs)

    monkeypatch.setattr(pypandoc, "convert_file", read_scripts)
    prefix = r"""\]==\] \]\] \]=\] %s %d \" ' \\ ø 漢"""
    files = {"00-main/1.md": ITEMS, "00-main/2.md": f"# Two\n\nSee [{prefix} @fig:a2 {prefix}] and @tbl:a2.\n"}
    docx, web, word = export(files)

    assert docx == web
    assert len(word.stored) == 2
    assert all(text in docx[0] for text in ("]==]", "]]", "]=]", "%s", "%d", '"', "\\", "ø", "漢"))
    assert len(scripts) == 4  # one for each file, and two for the references of the second
    assert all(script.isascii() and b"io.open" not in script for script in scripts)


def test_unknown_label_stays_visible_and_fails_the_build(export):
    two = "# Two\n\nSee @fig:none, @sec:none and [@fig:a2; @fig:none].\n"
    docx, web, _ = export({"00-main/1.md": ITEMS, "00-main/2.md": two}, missing=("fig:none", "sec:none"))

    assert docx == web == ["Figure ¿fig:none?, sec. ¿sec:none? and Figure ¿fig:none?, 1.2."]


def test_item_without_a_number_in_word_gives_plain_text(export):
    group = '# One\n\n<div id="fig:group">\n![Left](image.png){#fig:left}\n\n![Right](image.png){#fig:right}\n\nBoth\n</div>\n'
    docx, web, word = export({"00-main/1.md": group, "00-main/2.md": "# Two\n\nSee @fig:right.\n"})

    assert docx == web and word.stored == []


def test_subfigures_written_as_html_tags(export):
    tags = '<img src="image.png" id="fig:left" alt="L" width="60">\n<img src="image.png" id="fig:right" alt="R">'
    group = f'# One\n\n<div id="fig:group">\n{tags}\n\nBoth\n</div>\n'
    docx, web, _ = export({"00-main/1.md": group, "00-main/2.md": "# Two\n\nSee @fig:left and @fig:right.\n"})

    assert docx == web == ["Figure 1.1 (a) and Figure 1.1 (b)."]


def test_together_with_a_listing_which_has_no_number_in_word(export):
    one = f'{ITEMS}\n```{{#lst:code .python caption="Code"}}\na = 1\n```\n'
    docx, web, word = export({"00-main/1.md": one, "00-main/2.md": "# Two\n\nSee [@fig:a2; @lst:code].\n"})

    assert docx == web
    assert word.stored == [("1.2", "1.2")]


def test_files_do_not_share_footnotes_links_and_examples(export):
    one = f"""{ITEMS}
See [@fig:b1] in a text.[^1] See [[page][a] @fig:b1] and (@x).

(@x) First

[^1]: See @fig:b1 and [link][a].

[a]: https://example.com/one
"""
    code = "[^1]: See @fig:b2 in code.\n[a]: https://example.com/code\n"
    two = f"""# Two

{_items('b')}
```
{code}```

Text.[^1] See [[page][a] @fig:a2] and (@x).

(@x) Second

[^1]: Note.

[a]: https://example.com/two
"""
    docx, _, word = export({"00-main/1.md": one, "00-main/2.md": two})

    assert docx == [
        "Figure 2.1 in a text. See page 2.1 and (1).",
        "@fig:b2 in code.[a]: https://example.com/code",
        "page 1.2 and (1).",
        "Figure 2.1 and link.",
    ]
    assert len(word.stored) == 4 and all(stored == shown for stored, shown in word.stored)
    targets = [rel.target_ref for rel in word.doc.part.rels.values() if rel.is_external]
    assert {"https://example.com/one", "https://example.com/two"} <= set(targets)


PREFIXES = {
    "code": "`x` Figure",
    "formula": "$x$ Figure",
    "formatting": "*Figure*",
    "formatted-words": "**both** Figure",
    "link": "[Figure](https://example.com)",
    "link-to-an-item": "[there](#sec:below) Figure",
    "raw": "`<w:r><w:t>raw</w:t></w:r>`{=openxml}`<b>raw</b>`{=html} Figure",
    "quotes": '"q" Figure',
    "span": "[s]{.mark} Figure",
}


@pytest.mark.parametrize("prefix", PREFIXES.values(), ids=PREFIXES)
def test_content_of_a_prefix_and_a_suffix_is_kept(export, prefix):
    text = f"# Two\n\nSee [{prefix} @fig:a2 {prefix} end].\n\nSee [{prefix.replace('Figure', 'eq.')} @eq:a2].\n"
    docx, web, word = export({"00-main/1.md": ITEMS, "00-main/2.md": text})

    assert docx == web
    assert [stored for stored, _ in word.stored] == ["1.2", "1.2"]
    assert all(stored == shown for stored, shown in word.stored)


def test_footnote_and_image_in_a_prefix_and_a_suffix(export):
    text = "[Figure^[See @tbl:a2 inside.] ![i](image.png) @fig:a2 ![j](image.png)^[See @sec:below last.]]"
    docx, _, word = export({"00-main/1.md": ITEMS, "00-main/2.md": f"# Two\n\nSee {text}.\n"})

    assert docx == ["Figure 1.2 .", "Table 1.2 inside.", "sec. 1.1 last."]
    paragraph = next(p for p in word.doc.paragraphs if p.text.startswith("See "))
    assert len(list(paragraph._p.iter(qn("w:drawing")))) == 2


TEMPLATES = {"brackets": "($$i$$)$$suf$$", "words": "No. $$i$$$$suf$$", "bold": "**$$i$$**$$suf$$", "code": "`n` $$i$$"}


@pytest.mark.parametrize("template", TEMPLATES.values(), ids=TEMPLATES)
def test_text_around_a_number_from_the_metadata_is_kept(export, template):
    files = {"00-main/1.md": ITEMS, "00-main/2.md": "# Two\n\nSee @fig:a2, @tbl:a2 and @eq:a2.\n"}
    docx, web, word = export(files, f"{LINKS}refIndexTemplate: '{template}'\n")

    _same(docx, web)
    assert all(stored == shown for stored, shown in word.stored)


PROSE = "Compare Figure 1 of a standard and [@fig:a1; @fig:b1]."


@pytest.mark.parametrize("setting", ["linkReferences: true", '"linkReferences": true', "own-block"])
def test_text_like_a_reference_stays_when_references_have_links(export, setting):
    block = "---\nlinkReferences: true\n---\n\n" if setting == "own-block" else ""
    metadata = LINKS.replace("linkReferences: true", "lang: en-GB" if block else setting)
    two = f"{block}# Two\n\n{_items('b')}\nSee this. {PROSE}\n"
    docx, web, _ = export({"00-main/1.md": block + ITEMS, "00-main/2.md": two}, metadata)

    assert docx == web == ["this. Compare Figure 1 of a standard and Figure 1.1, 2.1."]


def test_without_links_the_search_leaves_fields_alone(export):
    one = f"# One\n\n![Picture](image.png){{#fig:figure1}}\n\n{_table('Values', 'table1')}\nSee @fig:figure1.\n"
    two = "# Two\n\nSee @fig:figure1, @tbl:table1 and [Figure @fig:figure1 1].\n"
    metadata = LINKS.replace("linkReferences: true", "linkReferences: false")
    docx, web, word = export({"00-main/1.md": one, "00-main/2.md": two}, metadata)

    assert docx == web == ["Figure 1.1.", "Figure 1.1, Table 1.1 and Figure 1.1 1."]
    assert len(word.stored) == 4


def test_automatic_labels_that_repeat(export):
    metadata = LINKS + "autoSectionLabels: true\n"
    one = "# One\n\n## Overview\n\nText.[^1]\n\n## Overview\n\n## Mine {#sec:mine}\n\n[^1]: Note.\n"
    two = "# Two\n\n## Overview\n\n## Mine\n\n> ## Overview\n\nText.[^1]\n\n[^1]: Note.\n"
    three = (
        "# Three\n\nSee @sec:overview, @sec:overview-1, @sec:overview-2, @sec:overview-3 and @sec:overview-4.\n\n"
        "See @sec:mine.\n\n## Overview\n"
    )
    docx, web, word = export({"00-main/1.md": one, "00-main/2.md": two, "00-main/3.md": three}, metadata)

    assert docx == web
    assert docx[0].startswith("sec. 1.1, sec. 1.2, sec. 2.1, ")
    assert len(word.stored) == 6 and all(stored == shown for stored, shown in word.stored)


def test_one_label_in_two_files_fails_the_build_after_the_docx_is_written(tmp_path):
    for i in (1, 2):
        path = tmp_path / "doc" / "00-main" / f"{i}.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        table = _table(f"Values {i}", "same").replace("| 1 | 2 |", f"| cell {i} | 2 |")
        path.write_text(f"# Chapter {i}\n\nSee @tbl:same.\n\n{table}", encoding="utf-8")
    one = OneDoc(tmp_path / "doc", work_dir=tmp_path / "work")
    with pytest.raises(BuildFailed) as info:
        one.compile("doc", export_format="docx", update_docx_with_com=False)

    (error,) = info.value.errors
    assert error.kind == "web bundle"
    assert "the label tbl:same is given twice, in 00-main/1.md" in error.message and "00-main/2.md" in error.message

    doc = Document(str(one.dist_dir / "doc.docx"))
    assert [p.text for p in doc.paragraphs if p.style.name == "Heading 1"] == ["Chapter 1", "Chapter 2"]
    captions = [p.text for p in doc.paragraphs if "Values" in p.text]
    assert len(captions) == 2 and captions[0].endswith("Values 1") and captions[1].endswith("Values 2")
    cells = [cell.text for table in doc.tables for row in table.rows for cell in row.cells]
    assert [text for text in cells if text.startswith("cell")] == ["cell 1", "cell 2"]


def test_bookmarks_are_valid(export):
    two = "# Two\n\nSee [@fig:a1; @fig:a2], @fig:a1, @sec:one and [@tbl:a1; @eq:a1].\n"
    _, _, word = export({"00-main/1.md": ITEMS, "00-main/2.md": two})

    body = word.doc.element.body
    targets = set(word._ref_targets())
    starts = [b for b in body.iter(qn("w:bookmarkStart")) if b.get(qn("w:name")) in targets]
    ends = [b.get(qn("w:id")) for b in body.iter(qn("w:bookmarkEnd"))]
    assert len(starts) == len(targets) == 6
    assert all(ends.count(b.get(qn("w:id"))) == 1 for b in starts)
    assert "PARADOC" not in body.xml


def test_documents_without_such_references_are_converted_once(tmp_path, monkeypatch):
    from paradoc.io.word import file_references

    monkeypatch.setattr(file_references, "join_files", lambda _: pytest.fail("the whole document was converted"))
    for i in (1, 2):
        path = tmp_path / "doc" / "00-main" / f"{i}.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"# Chapter {i}\n\nSee @tbl:t{i}.\n\n{_table(f'Values {i}', f't{i}')}", encoding="utf-8")
    one = OneDoc(tmp_path / "doc", work_dir=tmp_path / "work")
    one.compile("doc", export_format="docx", update_docx_with_com=False)

    text = "\n".join(p.text for p in Document(str(one.dist_dir / "doc.docx")).paragraphs)
    assert "¿" not in text
