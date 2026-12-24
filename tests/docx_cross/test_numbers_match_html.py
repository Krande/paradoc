"""Tables, figures, equations and the references to them carry the same numbers in DOCX as in HTML.

The DOCX export numbers its captions with Word fields, which only Word evaluates. The tests evaluate
them here (STYLEREF, SEQ, REF) and compare the text a reader sees with the HTML export's.
"""

import html
import logging
import re
import struct
import zlib

import pandas as pd
import pytest
from docx import Document
from docx.oxml.ns import qn

from paradoc import OneDoc
from paradoc.io.html.exporter import HTMLExporter

TABLE = "| a | b |\n|---|---|\n| 1 | 2 |\n"


def _table(caption: str, label: str) -> str:
    return f"{TABLE}\nTable: {caption} {{#tbl:{label}}}\n"


def _png() -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    header = struct.pack(">IIBBBBB", 4, 4, 8, 0, 0, 0, 0)
    pixels = zlib.compress((b"\x00" + b"\x80" * 4) * 4)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", pixels) + chunk(b"IEND", b"")


def _one(tmp_path, main: str, app: str = "# Extra\n\nText.\n", **kwargs) -> OneDoc:
    for folder, text in (("00-main", main), ("01-app", app)):
        directory = tmp_path / "doc" / folder
        directory.mkdir(parents=True)
        (directory / "image.png").write_bytes(_png())
        (directory / "content.md").write_text(text, encoding="utf-8")
    return OneDoc(tmp_path / "doc", work_dir=tmp_path / "work", **kwargs)


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", text.replace("\xa0", " ")).strip()


class _Word:
    """What Word shows for a document's captions and references, once it has updated the fields."""

    def __init__(self, path):
        self.doc = Document(str(path))
        self.chapter, self.main, self.app = "", 0, 0
        self.counters = {}
        self.bookmarks = {}
        self.captions, self.equations = [], []
        paragraphs = [(p.style.name, p._p) for p in self.doc.paragraphs]
        for style, p in paragraphs:
            self._heading(style)
            text = self._text(p, record=True)
            if style in ("Table Caption", "Image Caption") and text:
                self.captions.append(text)
            if match := re.search(r"\(Eq\. ([\w.]+)\)$", text):
                self.equations.append(match.group(1))
        # References can point forward, so they are read once every bookmark is known.
        self.references = [self._target(name) for name in self._ref_targets()]
        self.captions = [re.sub(r"<(_Ref\d+)>", lambda m: self._target(m.group(1)), c) for c in self.captions]

    def _target(self, bookmark: str) -> str:
        return _norm(self.bookmarks.get(bookmark, f"no bookmark {bookmark}"))

    def _heading(self, style):
        if style == "Heading 1":
            self.main += 1
            self.chapter = str(self.main)
        elif style == "Appendix":
            self.app += 1
            self.chapter = chr(64 + self.app)
        else:
            return
        self.new_chapter = {"Table", "Figure", "Equation"}

    def _field(self, instruction: str) -> str:
        kind, *args = instruction.split()
        if kind == "STYLEREF":
            return self.chapter
        if kind == "REF":
            return f"<{args[0]}>"
        if kind != "SEQ":
            return ""
        name = args[0]
        restart = "\\r" in args or ("\\s" in args and name in self.new_chapter)
        self.new_chapter.discard(name)
        self.counters[name] = 1 if restart else self.counters.get(name, 0) + 1
        return str(self.counters[name])

    def _text(self, p, record=False) -> str:
        text, instruction, in_result, open_bookmarks = "", "", False, {}
        for el in p.iter():
            if el.tag == qn("w:fldChar"):
                kind = el.get(qn("w:fldCharType"))
                in_result = kind == "separate"
                if in_result:
                    text += self._field(instruction)
                instruction = ""
            elif el.tag == qn("w:instrText"):
                instruction += el.text
            elif el.tag == qn("w:t") and not in_result:
                text += el.text or ""
            elif el.tag == qn("w:tab"):
                text += " "
            elif el.tag == qn("w:bookmarkStart"):
                open_bookmarks[el.get(qn("w:id"))] = (el.get(qn("w:name")), len(text))
            elif el.tag == qn("w:bookmarkEnd") and el.get(qn("w:id")) in open_bookmarks:
                name, start = open_bookmarks.pop(el.get(qn("w:id")))
                if record and name.startswith("_Ref"):
                    assert name not in self.bookmarks, f"bookmark {name} is used twice"
                    self.bookmarks[name] = text[start:]
        return _norm(text)

    def _ref_targets(self):
        for el in self.doc.element.body.iter(qn("w:instrText")):
            if el.text.split()[0] == "REF":
                yield el.text.split()[1]


def _equation_parts(body: str) -> list[str]:
    """The HTML of each labelled equation: a span around a span, or around MathML in newer pandoc versions."""
    parts = re.findall(r'<span\s+id="eq:[^"]*">(.*?)</(?:span|math)></span>', body, re.S)
    assert len(parts) == len(re.findall(r'\sid="eq:', body)), f"an equation is in a form not known here: {body}"
    return parts


def _equation_number(text: str) -> str:
    """The number an equation's text ends with: "a = b (1.1)", or in MathML's TeX source "a = b\\qquad{(1.1)}"."""
    match = re.search(r"\(([\w.]+)\)\}?$", text)
    assert match, f"no number at the end of the equation {text!r}"
    return match.group(1)


def _export(one):
    """The document's (captions, equation numbers, references) in DOCX and in HTML."""
    one.compile("doc", export_format="docx", update_docx_with_com=False)
    word = _Word(one.dist_dir / "doc.docx")

    body = HTMLExporter(one).render_body()

    def text(xml):
        return _norm(html.unescape(re.sub(r"<[^>]+>", "", xml)))

    captions = [text(c) for c in re.findall(r"<(?:fig)?caption[^>]*>(.*?)</(?:fig)?caption>", body, re.S)]
    equations = [_equation_number(text(part)) for part in _equation_parts(body)]
    references = [text(a) for a in re.findall(r'<a\s+href="#(?:tbl|fig|eq):[^"]*"[^>]*>(.*?)</a>', body, re.S)]
    # Word's bookmark holds "Eq. 1.1"; pandoc-crossref's link reads "eq. 1.1".
    references = [re.sub(r"^eq\.", "Eq.", r) for r in references]
    return (word.captions, word.equations, word.references), (captions, equations, references)


CAPTIONS = {
    "markup": "Mass in kg/m^3^ *net*",
    "straight-quotes": 'The "gross" value',
    "typographic-quotes": "The “gross” value",
    "apostrophe-and-dashes": "Part's range 1--2",
    "colon": "Case: first",
    "leading-number": "2 rows",
    "leading-markup": "**Net** mass",
}


@pytest.mark.parametrize("chapter_numbering", [True, False], ids=["chapters", "running"])
@pytest.mark.parametrize("caption", CAPTIONS.values(), ids=CAPTIONS)
def test_caption_text_does_not_matter(tmp_path, caption, chapter_numbering):
    main = f"""# One

See @tbl:plain, @tbl:odd, @tbl:last, @fig:odd and @fig:last.

{_table("Plain", "plain")}
Text.

{_table(caption, "odd")}
Text.

{_table("Last", "last")}
![{caption}](image.png){{#fig:odd}}

![Last figure](image.png){{#fig:last}}
"""
    app = f"# Extra\n\n{_table(caption, 'extra')}\nSee @tbl:extra.\n"
    docx, web = _export(_one(tmp_path, main, app, chapter_numbering=chapter_numbering))

    assert docx == web
    last, extra = ("Table 1.3", "Table A.1") if chapter_numbering else ("Table 3", "Table 4")
    assert docx[2][2] == last and docx[2][5] == extra


@pytest.mark.parametrize("chapter_numbering", [True, False], ids=["chapters", "running"])
def test_items_with_one_caption(tmp_path, chapter_numbering):
    # OneDoc accepts one figure per caption in the sources; the two become equal when substituted.
    main = f"""# One

See @tbl:first, @tbl:second, @fig:first and @fig:second.

{_table("Same", "first")}
Text.

{_table("Same", "second")}
![{{{{cap_1}}}}](image.png){{#fig:first}}

![{{{{cap_2}}}}](image.png){{#fig:second}}
"""
    app = f"# Extra\n\n{_table('Same', 'extra')}\n![{{{{cap_3}}}}](image.png){{#fig:extra}}\n\nSee @tbl:extra and @fig:extra.\n"
    one = _one(tmp_path, main, app, chapter_numbering=chapter_numbering)
    one.variables.update(cap_1="Same", cap_2="Same", cap_3="Same")
    docx, web = _export(one)

    assert docx == web
    assert len(set(docx[2])) == 6


@pytest.mark.parametrize("chapter_numbering", [True, False], ids=["chapters", "running"])
def test_table_without_caption_between_two_captioned_ones(tmp_path, chapter_numbering):
    main = f"""# One

See @tbl:before and @tbl:after.

{_table("Before", "before")}
{TABLE}
Note: this paragraph is not a caption.

{TABLE}
{_table("After", "after")}
"""
    docx, web = _export(_one(tmp_path, main, chapter_numbering=chapter_numbering))

    assert docx == web
    assert docx[2] == (["Table 1.1", "Table 1.2"] if chapter_numbering else ["Table 1", "Table 2"])


@pytest.mark.parametrize("chapter_numbering", [True, False], ids=["chapters", "running"])
def test_equations(tmp_path, chapter_numbering):
    main = "# One\n\nSee @eq:first and @eq:second.\n\n$$a = b$$ {#eq:first}\n\n$$a = b$$ {#eq:second}\n"
    app = "# Extra\n\n$$a = b$$ {#eq:extra}\n\nSee @eq:extra.\n"
    docx, web = _export(_one(tmp_path, main, app, chapter_numbering=chapter_numbering))

    assert docx == web
    assert docx[1] == (["1.1", "1.2", "A.1"] if chapter_numbering else ["1", "2", "3"])


def test_tables_added_in_python(tmp_path):
    one = _one(tmp_path, "# One\n\nSee @tbl:first and @tbl:second.\n\n{{first}}\n\nText.\n\n{{second}}\n")
    for name in ("first", "second"):
        one.add_table(name, pd.DataFrame({"a": [1], "b": [2]}), "Mass in kg/m^3^ *net*")
    docx, web = _export(one)

    assert docx == web
    assert docx[2] == ["Table 1.1", "Table 1.2"]


def test_label_with_further_attributes_and_reference_in_a_caption(tmp_path):
    main = f"""# One

See @fig:wide.

![First](image.png){{#fig:first}}

![Wide, as @fig:first](image.png){{#fig:wide width=50%}}

{_table("Values of @fig:wide", "values")}
"""
    docx, web = _export(_one(tmp_path, main))

    assert docx == web


def test_caption_keeps_its_formatting(tmp_path):
    one = _one(tmp_path, f"# One\n\n{_table('Mass in kg/m^3^ *net*', 'mass')}")
    one.compile("doc", export_format="docx", update_docx_with_com=False)

    caption = next(p for p in Document(str(one.dist_dir / "doc.docx")).paragraphs if p.style.name == "Table Caption")
    assert [r.text for r in caption.runs if r.font.superscript] == ["3"]
    assert [r.text for r in caption.runs if r.italic] == ["net"]


def test_an_item_that_is_not_numbered_is_logged_with_its_label(tmp_path, caplog):
    main = """# One

<div id="fig:group">
![Left](image.png){#fig:left}

![Right](image.png){#fig:right}

Both
</div>
"""
    one = _one(tmp_path, main)
    with caplog.at_level(logging.WARNING, logger="paradoc"):
        one.compile("doc", export_format="docx", update_docx_with_com=False)

    for label in ("fig:group", "fig:left", "fig:right"):
        assert any(label in r.getMessage() for r in caplog.records), label
