"""Reads what a reader sees in an exported DOCX, ODT, HTML or PDF file.

``read_docx``, ``read_odt`` and ``read_html`` return the content as a list of blocks in document
order, in one form for the three formats, so the lists can be compared with each other and with
content written down in a test:

* ``("heading", level, number, title)``      number: "1.1", "Appendix A", "A.1"
* ``("text", text)``
* ``("item", level, label, text)``           label: "•" for a bullet, else the number, "2."
* ``("code", text)``
* ``("table", caption, rows)``               rows: the header first, each a tuple of cell texts
* ``("figure", caption, digest)``            digest: ``digest()`` of the picture in the file
* ``("equation", formula, number)``          formula: "V_x=a+b^2"; number: "1.1" or ""
* ``("footnote", text)``                     after all others

A PDF keeps no such structure: ``read_pdf`` returns its text and the pictures it draws, and
``assert_printed`` compares that text with the blocks. ``assert_same`` compares two lists of blocks.
"""

import hashlib
import itertools
import os
import pathlib
import re
import sys
import unicodedata
import zipfile
from dataclasses import dataclass

import pytest
from lxml import etree, html

from paradoc.exceptions import LatexNotInstalled

BULLET = "•"


def norm(text: str) -> str:
    return re.sub(r"\s+", " ", text.replace("\xa0", " ")).strip()


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()[:16]


def of_kind(blocks, *kinds) -> list[tuple]:
    return [b for b in blocks if b[0] in kinds]


def _equation(text: str) -> tuple:
    """The block for an equation's text, which ends with its number in brackets if it has one."""
    text = re.sub(r"\s+", "", text)
    formula, number = re.fullmatch(r"(.*?)(?:\((?:Eq\.)?((?:\d+|[A-Z])\.\d+)\))?", text).groups()
    return "equation", formula, number or ""


# --- comparing -------------------------------------------------------------------------------


def _fail(what: str, got: str, expected: str, at: int):
    """Fail with a few lines, which show both texts around the character ``at``, the first to differ."""
    __tracebackhide__ = True

    def excerpt(text):
        start, end = max(at - 40, 0), at + 80
        return ("..." if start else "") + text[start:end] + ("..." if end < len(text) else "")

    test = os.environ.get("PYTEST_CURRENT_TEST", "").removesuffix(" (call)")
    raise AssertionError(f"{what}, in {test}\n  got:      {excerpt(got)}\n  expected: {excerpt(expected)}")


def assert_same(got, expected):
    """Both lists are equal; else tell the first difference only, so that a cut log still shows it."""
    __tracebackhide__ = True
    for position, pair in enumerate(itertools.zip_longest(got, expected, fillvalue=_NOTHING)):
        if pair[0] != pair[1]:
            texts = [ascii(value) if value is not _NOTHING else "nothing" for value in pair]
            at = len(os.path.commonprefix(texts))
            _fail(f"entry {position} differs ({len(got)} entries, {len(expected)} expected)", *texts, at)


_NOTHING = object()


# --- DOCX ------------------------------------------------------------------------------------

_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_M = "{http://schemas.openxmlformats.org/officeDocument/2006/math}"
_EMBED = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}embed"


def _omml(node) -> str:
    if node.tag == f"{_M}t":
        return node.text or ""
    if node.tag == f"{_M}sSub":
        return f"{_omml(node.find(f'{_M}e'))}_{_omml(node.find(f'{_M}sub'))}"
    if node.tag == f"{_M}sSup":
        return f"{_omml(node.find(f'{_M}e'))}^{_omml(node.find(f'{_M}sup'))}"
    inner = "".join(_omml(child) for child in node)
    return f"({inner})" if node.tag == f"{_M}d" else inner


class _Numbering:
    """The list numbers Word gives the paragraphs of a document, asked for in document order."""

    def __init__(self, numbering, styles):
        self.styles = {s.get(f"{_W}styleId"): s for s in styles.iter(f"{_W}style")}
        self.levels = {}  # abstractNumId -> level -> (format, text, start, linked style)
        for abstract in numbering.iter(f"{_W}abstractNum"):
            self.levels[abstract.get(f"{_W}abstractNumId")] = {
                int(lvl.get(f"{_W}ilvl")): (
                    self._val(lvl, "numFmt"),
                    self._val(lvl, "lvlText") or "",
                    int(self._val(lvl, "start") or 1),
                    self._val(lvl, "pStyle"),
                )
                for lvl in abstract.iter(f"{_W}lvl")
            }
        self.nums = {}  # numId -> (abstractNumId, level -> restart value)
        for num in numbering.iter(f"{_W}num"):
            restarts = {
                int(o.get(f"{_W}ilvl")): int(self._val(o, "startOverride"))
                for o in num.iter(f"{_W}lvlOverride")
                if o.find(f"{_W}startOverride") is not None
            }
            self.nums[num.get(f"{_W}numId")] = (self._val(num, "abstractNumId"), restarts)
        self.counters = {}  # abstractNumId -> level -> value
        self.restarted = set()

    @staticmethod
    def _val(node, tag):
        found = node.find(f"{_W}{tag}")
        return None if found is None else found.get(f"{_W}val")

    def _num_pr(self, paragraph, style_id):
        """(numId, level): the paragraph's own setting, else that of its style or a parent style."""
        own = paragraph.find(f"{_W}pPr/{_W}numPr")
        if own is not None:
            return self._val(own, "numId"), int(self._val(own, "ilvl") or 0)
        style = self.styles.get(style_id)
        while style is not None:
            num_pr = style.find(f"{_W}pPr/{_W}numPr")
            if num_pr is not None and self._val(num_pr, "numId") is not None:
                num_id = self._val(num_pr, "numId")
                # A style's level is the one that names the style.
                levels = self.levels[self.nums[num_id][0]] if num_id in self.nums else {}
                linked = [n for n, lvl in levels.items() if lvl[3] == style.get(f"{_W}styleId")]
                return num_id, linked[0] if linked else int(self._val(num_pr, "ilvl") or 0)
            style = self.styles.get(self._val(style, "basedOn"))
        return None

    def label(self, paragraph, style_id):
        """(level, label, the level's own number) of a paragraph, or None if it has no number."""
        num_pr = self._num_pr(paragraph, style_id)
        if num_pr is None or num_pr[0] not in self.nums:
            return None
        num_id, level = num_pr
        abstract, restarts = self.nums[num_id]
        levels = self.levels[abstract]
        if levels[level][0] == "bullet":
            return level + 1, BULLET, ""
        counters = self.counters.setdefault(abstract, {})
        if level in restarts and (num_id, level) not in self.restarted:
            self.restarted.add((num_id, level))
            counters[level] = restarts[level]
        else:
            counters[level] = counters.get(level, levels[level][2] - 1) + 1
        for deeper in [n for n in counters if n > level]:
            del counters[deeper]

        def shown(n: int) -> str:
            value = counters.get(n, levels[n][2])
            return chr(64 + value) if levels[n][0] == "upperLetter" else str(value)

        return level + 1, re.sub(r"%(\d)", lambda m: shown(int(m[1]) - 1), levels[level][1]), shown(level)


class _DocxReader:
    """Numbers, captions and references are worked out as Word does when it updates the fields; the
    results stored in the file are placeholders."""

    def __init__(self, path):
        with zipfile.ZipFile(path) as z:
            parts = {n: z.read(n) for n in z.namelist()}

        def xml(name):
            return etree.fromstring(parts[f"word/{name}"])

        self.numbering = _Numbering(xml("numbering.xml"), xml("styles.xml"))
        self.body = xml("document.xml").find(f"{_W}body")
        self.footnotes = {}
        if "word/footnotes.xml" in parts:
            self.footnotes = {f.get(f"{_W}id"): f for f in xml("footnotes.xml").iter(f"{_W}footnote")}
        self.pictures = {
            r.get("Id"): digest(parts[f"word/{r.get('Target')}"])
            for r in xml("_rels/document.xml.rels")
            if r.get("Type").endswith("/image")
        }
        self.chapter = {}  # "Heading 1" / "Appendix" -> number of the last one
        self.counts = {}  # caption counters since the last top-level heading
        self.bookmarks = {}

    def _field(self, instruction: str) -> str:
        words = instruction.split()
        if words[0] == "STYLEREF":
            return self.chapter[re.search(r'"([^"]+)"', instruction)[1]]
        if words[0] == "SEQ":
            restart = re.search(r"\\r (\d+)", instruction)
            self.counts[words[1]] = int(restart[1]) if restart else self.counts.get(words[1], 0) + 1
            return str(self.counts[words[1]])
        if words[0] == "REF":
            return f"\0{words[1]}\0"  # the bookmark can come later in the document
        raise AssertionError(f"field not known here: {instruction}")

    def _text(self, paragraph) -> str:
        """The paragraph's text without equations. Notes the footnotes and bookmarks it holds."""
        out, open_bookmarks, field, in_result = [], {}, None, False
        for node in paragraph.iter():
            if node.tag == f"{_W}bookmarkStart":
                open_bookmarks[node.get(f"{_W}id")] = (node.get(f"{_W}name"), len(out))
            elif node.tag == f"{_W}bookmarkEnd" and node.get(f"{_W}id") in open_bookmarks:
                name, start = open_bookmarks.pop(node.get(f"{_W}id"))
                self.bookmarks[name] = "".join(out[start:])
            elif node.tag == f"{_W}fldChar":
                kind = node.get(f"{_W}fldCharType")
                if kind == "begin":
                    field, in_result = "", False
                elif kind == "separate":
                    in_result = True
                else:
                    out.append(self._field(field))
                    field, in_result = None, False
            elif node.tag == f"{_W}instrText":
                field += node.text
            elif node.tag == f"{_W}footnoteReference":
                self.noted.append(node.get(f"{_W}id"))
            elif in_result:
                continue
            elif node.tag == f"{_W}t":
                out.append(node.text or "")
            elif node.tag == f"{_W}br" and node.get(f"{_W}type") is None:
                out.append("\n")
            elif node.tag == f"{_W}tab" and node.getparent().tag == f"{_W}r":
                out.append("\t")
        return "".join(out)

    def read(self) -> list[tuple]:
        self.noted = []
        elements = list(self.body)
        # The template's front page ends with the table of contents, which Word fills in.
        tocs = [i for i, e in enumerate(elements) if any("TOC " in (t.text or "") for t in e.iter(f"{_W}instrText"))]
        blocks, table_caption = [], None
        for element in elements[tocs[0] + 1 if tocs else 0 :]:
            if element.tag == f"{_W}tbl":
                rows = tuple(
                    tuple(norm(" ".join(self._text(p) for p in cell.iter(f"{_W}p"))) for cell in row.iter(f"{_W}tc"))
                    for row in element.iter(f"{_W}tr")
                )
                blocks.append(("table", table_caption or "", rows))
                table_caption = None
            elif element.tag == f"{_W}p":
                style = element.find(f"{_W}pPr/{_W}pStyle")
                style = "" if style is None else style.get(f"{_W}val")
                if style == "TableCaption":
                    table_caption = norm(self._text(element))
                else:
                    self._paragraph(element, style, blocks)
        if table_caption:
            blocks.append(("text", table_caption))  # its table is missing
        blocks += [("footnote", norm(self._text(self.footnotes[i]))) for i in self.noted]
        return [self._resolved(b) for b in blocks]

    def _resolved(self, value):
        if isinstance(value, tuple):
            return tuple(self._resolved(v) for v in value)
        if isinstance(value, str):
            return re.sub("\0(.*?)\0", lambda m: self.bookmarks.get(m[1], "Error! Reference source not found."), value)
        return value

    def _paragraph(self, element, style, blocks):
        heading = re.fullmatch(r"Heading(\d)|Appendix(?:X(\d))?", style)
        label = self.numbering.label(element, style)
        if heading:
            level = int(heading[1] or int(heading[2] or 0) + 1)
            if level == 1:
                self.chapter["Heading 1" if heading[1] else "Appendix"] = label[2]
                self.counts = {}
            blocks.append(("heading", level, label[1] if label else "", norm(self._text(element))))
            return
        text = self._text(element)
        math = list(element.iter(f"{_M}oMathPara"))
        if math:
            blocks += [_equation(_omml(m) + text) for m in math]
            return
        embedded = [b.get(_EMBED) for b in element.iter() if b.get(_EMBED)]
        if embedded:
            blocks += [("figure", "", self.pictures[r]) for r in embedded]
        if style == "SourceCode":
            blocks.append(("code", text))
        elif style == "ImageCaption" and blocks and blocks[-1][0] == "figure":
            blocks[-1] = ("figure", norm(text), blocks[-1][2])
        elif norm(text):
            blocks.append(("item", label[0], label[1], norm(text)) if label else ("text", norm(text)))


def read_docx(path) -> list[tuple]:
    return _DocxReader(path).read()


def undefined_docx_styles(path) -> set[str]:
    """The paragraph styles the document uses but does not define; Word shows those as Normal."""
    with zipfile.ZipFile(path) as z:
        styles, body = (etree.fromstring(z.read(f"word/{n}.xml")) for n in ("styles", "document"))
    used = {s.get(f"{_W}val") for s in body.iter(f"{_W}pStyle")}
    return used - {s.get(f"{_W}styleId") for s in styles.iter(f"{_W}style")}


# --- MathML, in ODT and HTML ------------------------------------------------------------------


def _mathml(node) -> str:
    """The formula as it is drawn, without the TeX or StarMath source some pandoc versions add."""
    tag = etree.QName(node).localname
    if tag == "annotation":
        return ""
    parts = [_mathml(child) for child in node]
    if tag == "msub":
        return "_".join(parts)
    if tag == "msup":
        return "^".join(parts)
    return (node.text or "").strip() + "".join(parts)


# --- ODT -------------------------------------------------------------------------------------

_ODF = "{urn:oasis:names:tc:opendocument:xmlns:%s:1.0}"
_TEXT, _TABLE, _DRAW, _STYLE = (_ODF % n for n in ("text", "table", "drawing", "style"))
_HREF = "{http://www.w3.org/1999/xlink}href"
_SPACE = "\ue000"  # stands for a <text:s> while the whitespace around it is collapsed


class _OdtReader:
    def __init__(self, path):
        with zipfile.ZipFile(path) as z:
            self.parts = {n: z.read(n) for n in z.namelist()}
        self.root = etree.fromstring(self.parts["content.xml"])
        # Depending on its version, pandoc writes automatic styles (P1, L1) to content.xml or uses
        # the named ones of styles.xml.
        self.parents, self.lists = {}, {}
        for root in (etree.fromstring(self.parts["styles.xml"]), self.root):
            for style in root.iter(f"{_STYLE}style"):
                self.parents[style.get(f"{_STYLE}name")] = style.get(f"{_STYLE}parent-style-name")
            self.lists.update({s.get(f"{_STYLE}name"): s for s in root.iter(f"{_TEXT}list-style")})
        self.footnotes = []

    def _raw_text(self, node) -> str:
        if node.tag == f"{_TEXT}note":
            body = node.find(f"{_TEXT}note-body")
            self.footnotes.append(("footnote", norm("".join(self._text(p) for p in body))))
            return ""
        if node.tag == f"{_TEXT}s":
            return _SPACE * int(node.get(f"{_TEXT}c", "1"))
        return (node.text or "") + "".join(self._raw_text(child) + (child.tail or "") for child in node)

    def _text(self, node) -> str:
        """An element's text with the whitespace ODF keeps: a run of it, line breaks included, is one
        space, and none at the start or end. Only <text:s> gives more."""
        return re.sub(r"[ \t\r\n]+", " ", self._raw_text(node)).strip(" ").replace(_SPACE, " ")

    def _is_code(self, style) -> bool:
        while style and style != "Preformatted_20_Text":
            style = self.parents.get(style)
        return bool(style)

    def read(self) -> list[tuple]:
        self.blocks = []
        self.table_caption = None
        body = next(self.root.iter("{urn:oasis:names:tc:opendocument:xmlns:office:1.0}text"))
        for element in body:
            self._block(element)
        if self.table_caption:
            self.blocks.append(("text", self.table_caption))  # its table is missing
        return self.blocks + self.footnotes

    def _block(self, element):
        if element.tag == f"{_TEXT}h":
            shown = norm(self._text(element))
            number, title = re.fullmatch(r"((?:Appendix )?(?:\d+|[A-Z])(?:\.\d+)*)? ?(.*)", shown).groups()
            self.blocks.append(("heading", int(element.get(f"{_TEXT}outline-level")), number or "", title))
        elif element.tag == f"{_TEXT}list":
            self._list(element, 1, element.get(f"{_TEXT}style-name"))
        elif element.tag == f"{_TABLE}table":
            rows = tuple(
                tuple(norm(self._text(cell)) for cell in row.iter(f"{_TABLE}table-cell"))
                for row in element.iter(f"{_TABLE}table-row")
            )
            self.blocks.append(("table", self.table_caption or "", rows))
            self.table_caption = None
        elif element.tag == f"{_TEXT}p":
            self._paragraph(element)

    def _list(self, element, level, style):
        kind = next(s for s in self.lists[style] if s.get(f"{_TEXT}level") == str(level))
        bullet = kind.tag == f"{_TEXT}list-level-style-bullet"
        if not bullet and kind.get(f"{_STYLE}num-format") != "1":
            raise AssertionError(f"number format not known here: {kind.get(f'{_STYLE}num-format')}")
        suffix = kind.get(f"{_STYLE}num-suffix", "")
        number = int(kind.get(f"{_TEXT}start-value", "1"))
        for item in element.iter(f"{_TEXT}list-item"):
            if item.getparent() is not element:
                continue
            for child in item:
                if child.tag == f"{_TEXT}list":
                    self._list(child, level + 1, child.get(f"{_TEXT}style-name") or style)
                else:
                    label = BULLET if bullet else f"{number}{suffix}"
                    self.blocks.append(("item", level, label, norm(self._text(child))))
            number += 1

    def _paragraph(self, element):
        style = element.get(f"{_TEXT}style-name")
        formulas = [o.get(_HREF) for o in element.iter(f"{_DRAW}object")]
        pictures = [i.get(_HREF) for i in element.iter(f"{_DRAW}image")]
        text = self._text(element)
        for formula in formulas:
            self.blocks.append(_equation(_mathml(etree.fromstring(self.parts[f"{formula}content.xml"]))))
        for picture in pictures:
            self.blocks.append(("figure", "", digest(self.parts[picture])))
        if style == "TableCaption":
            self.table_caption = norm(text)
        elif style == "FigureCaption" and self.blocks and self.blocks[-1][0] == "figure":
            self.blocks[-1] = ("figure", norm(text), self.blocks[-1][2])
        elif self._is_code(style):
            if self.blocks and self.blocks[-1][0] == "code":
                self.blocks[-1] = ("code", f"{self.blocks[-1][1]}\n{text}")
            else:
                self.blocks.append(("code", text))
        elif norm(text):
            self.blocks.append(("text", norm(text)))


def read_odt(path) -> list[tuple]:
    return _OdtReader(path).read()


# --- HTML ------------------------------------------------------------------------------------


def _html_math(node) -> str:
    inner = (node.text or "") + "".join(_html_math(child) + (child.tail or "") for child in node)
    return {"sub": "_", "sup": "^"}.get(node.tag, "") + inner


class _HtmlReader:
    def __init__(self, path):
        self.folder = pathlib.Path(path).parent
        self.root = html.parse(str(path), html.HTMLParser(encoding="utf-8")).getroot()
        start = self.root.xpath('//meta[@name="data-appendix-start"]/@content')
        for source in self.root.xpath("//math//annotation"):
            source.drop_tree()  # the formula's TeX, which a browser does not show
        self.appendix_start = re.sub(r"\s+", "", start[0]) if start else ""
        self.counters, self.in_appendix = [0] * 6, False
        self.blocks = []

    def read(self) -> list[tuple]:
        for element in self.root.xpath('//div[@class="content"]')[0]:
            self._block(element)
        return self.blocks

    def _number(self, level: int, title: str) -> str:
        """The number io/html/js/navbar.js puts before the heading when the page opens."""
        if self.appendix_start and re.sub(r"\s+", "", title) == self.appendix_start:
            self.counters, self.in_appendix = [0] * 6, True
        self.counters[level - 1] += 1
        self.counters[level:] = [0] * (6 - level)
        first = chr(64 + self.counters[0]) if self.in_appendix else str(self.counters[0])
        number = ".".join([first, *map(str, self.counters[1:level])])
        return f"Appendix {number}" if self.in_appendix and level == 1 else number

    def _picture(self, src: str) -> str:
        file = self.folder / src
        return digest(file.read_bytes()) if file.is_file() else f"no such file: {src}"

    def _block(self, element):
        tag = element.tag
        if tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
            title = norm(element.text_content())
            self.blocks.append(("heading", int(tag[1]), self._number(int(tag[1]), title), title))
        elif tag in ("ul", "ol"):
            self._list(element, 1)
        elif tag == "table":
            caption = "".join(c.text_content() for c in element.iter("caption"))
            rows = tuple(
                tuple(norm(cell.text_content()) for cell in row if cell.tag in ("th", "td"))
                for row in element.iter("tr")
            )
            self.blocks.append(("table", norm(caption), rows))
        elif tag == "figure":
            caption = "".join(c.text_content() for c in element.iter("figcaption"))
            self.blocks += [("figure", norm(caption), self._picture(i.get("src"))) for i in element.iter("img")]
        elif tag == "section" and "footnotes" in element.get("class", ""):
            for back in element.xpath('.//a[@class="footnote-back"]'):
                back.drop_tree()
            self.blocks += [("footnote", norm(li.text_content())) for li in element.iter("li")]
        elif tag == "div" and "sourceCode" in element.get("class", ""):
            self.blocks.append(("code", element.text_content().strip("\n")))
        elif tag == "p":
            # Plain HTML or MathML: that is up to pandoc's version, as neither is asked for.
            math = element.xpath('.//span[@class="math display"] | .//math[@display="block"]')
            for ref in element.xpath('.//a[@class="footnote-ref"]'):
                ref.drop_tree()
            self.blocks += [_equation(_mathml(m) if m.tag == "math" else _html_math(m)) for m in math]
            for formula in math:
                formula.drop_tree()
            self.blocks += [("figure", "", self._picture(i.get("src"))) for i in element.iter("img")]
            if norm(element.text_content()):
                self.blocks.append(("text", norm(element.text_content())))
        else:
            for child in element:
                self._block(child)

    def _list(self, element, level):
        number = int(element.get("start", "1"))
        for item in element.iterchildren("li"):
            nested = [child for child in item if child.tag in ("ul", "ol")]
            for child in nested:
                item.remove(child)
            label = BULLET if element.tag == "ul" else f"{number}."
            self.blocks.append(("item", level, label, norm(item.text_content())))
            for child in nested:
                self._list(child, level + 1)
            number += 1


def read_html(path) -> list[tuple]:
    return _HtmlReader(path).read()


# --- PDF -------------------------------------------------------------------------------------


@dataclass
class PdfContent:
    text: str  # see squeezed()
    pictures: list  # PIL images, one for each time a picture is drawn


def squeezed(text: str) -> str:
    """Text without whitespace, which typesetting changes, and with plain letters for math italics."""
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text))


def drawn_images(reader) -> list:
    """The image XObjects a PDF draws, once for each time, including through form XObjects."""
    from pypdf.generic import ContentStream

    def drawn(content, resources):
        found = []
        for operands, operator in ContentStream(content, reader).operations:
            if operator != b"Do":
                continue
            xobject = resources["/XObject"][operands[0]].get_object()
            if xobject["/Subtype"] == "/Image":
                found.append(xobject)
            else:
                found += drawn(xobject, xobject.get("/Resources", resources))
        return found

    return [image for page in reader.pages for image in drawn(page.get_contents(), page["/Resources"])]


def read_pdf(path) -> PdfContent:
    import pypdf

    reader = pypdf.PdfReader(str(path))
    text = squeezed("\n".join(page.extract_text() or "" for page in reader.pages))
    return PdfContent(text, [image.decode_as_image() for image in drawn_images(reader)])


def printed_pieces(blocks) -> list[str]:
    """What a PDF prints for the blocks, piece by piece in reading order, footnotes left out."""
    pieces = []
    for kind, *values in blocks:
        if kind == "heading":
            pieces.append(f"{values[1]} {values[2]}")
        elif kind == "table":
            pieces += [values[0], *(" ".join(row) for row in values[1])]
        elif kind == "figure":
            pieces.append(values[0])
        elif kind == "equation":
            formula = re.sub(r"[_^]", "", values[0])
            pieces.append(f"{formula}({values[1]})" if values[1] else formula)
        elif kind == "item":
            pieces.append(values[2])
        elif kind != "footnote":
            pieces.append(values[0])
    return pieces


def _printed_pattern(piece: str) -> str:
    """The piece as a PDF's text may give it, for a search in ``squeezed()`` text.

    A font can draw the f before an f, i or l with a glyph of its own that has no character. The PDF
    then lacks a ToUnicode entry for it and pypdf returns the glyph's number as a character, so
    "figure" reads "\u03b2igure" where that number is 0x3b2. Any one character outside ASCII is
    taken for such an f, but not for another letter, nor for an f that ends a word.
    """
    words = unicodedata.normalize("NFKC", piece).split()
    return "".join(re.sub("f(?=[fil])", r"(?:f|[^\\x00-\\x7f])", re.escape(word)) for word in words)


def assert_printed(text: str, blocks):
    """A PDF's text has the blocks in this order, footnotes anywhere, and else only numbers: those of
    pages and footnote marks."""
    __tracebackhide__ = True
    footnotes = [text for _, text in of_kind(blocks, "footnote")]
    position = 0
    for number, piece in enumerate(footnotes + printed_pieces(blocks)):
        if number <= len(footnotes):
            position = 0
        found = re.compile(_printed_pattern(piece)).search(text, position)
        if not found:
            piece = squeezed(piece)
            length = next(n for n in range(len(piece), -1, -1) if piece[:n] in text[position:])
            start = text.find(piece[:length], position)
            _fail(f"piece {number} is not printed", text[start:], piece, length)
        text = text[: found.start()] + text[found.end() :]
        position = found.start()
    extra = re.search(r"\D", text)
    if extra:
        _fail("the PDF prints more than expected", text, "", extra.start())


def same_picture(drawn, source: pathlib.Path) -> bool:
    """Whether a picture drawn in a PDF shows the source file, which may be cropped to its content."""
    from PIL import Image, ImageChops, ImageStat

    def content(image):
        image = image.convert("RGBA")
        flat = Image.alpha_composite(Image.new("RGBA", image.size, "white"), image).convert("RGB")
        box = ImageChops.difference(flat, Image.new("RGB", flat.size, "white")).getbbox()
        return flat.crop(box).resize((32, 32))

    with Image.open(source) as image:
        difference = ImageChops.difference(content(drawn), content(image))
    return max(ImageStat.Stat(difference).mean) < 5


# --- exporting -------------------------------------------------------------------------------

READERS = {"docx": read_docx, "odt": read_odt, "html": read_html, "pdf": read_pdf}


def require_pdf_engine():
    """Skip where no PDF engine is installed, but fail where one belongs: every pixi environment of
    this checkout that runs the tests, CI's included, has tectonic."""
    from paradoc.io.pdf.exporter import resolve_pdf_engine

    try:
        resolve_pdf_engine()
    except LatexNotInstalled as exc:
        envs = pathlib.Path(__file__).resolve().parents[1] / ".pixi" / "envs"
        if pathlib.Path(sys.prefix).resolve().parent == envs:
            pytest.fail(f"this pixi environment should have a PDF engine: {exc}")
        pytest.skip(str(exc))


def chromium_available() -> bool:
    """Whether Playwright and a Chromium that it can start are here."""
    try:
        from playwright.sync_api import sync_playwright

        from paradoc.io.pdf.chromium import launch_browser

        with sync_playwright() as p:
            launch_browser(p).close()
        return True
    except Exception:  # noqa: BLE001 -- no playwright, or no browser build
        return False


def export(one, name: str, export_format: str) -> pathlib.Path:
    """Compile a OneDoc and return the file it wrote."""
    if export_format == "pdf":
        require_pdf_engine()
    one.compile(name, export_format=export_format, update_docx_with_com=False)
    file = one.dist_dir / f"{name}.{export_format}"
    assert file.is_file(), f"no {export_format} file was written"
    return file
